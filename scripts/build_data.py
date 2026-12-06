#!/usr/bin/env python3
"""Build the static movie data for the site.

Sources
  * IMDb non-commercial datasets (https://developer.imdb.com/non-commercial-datasets/):
    titles, ratings, vote counts, runtimes, genres, directors.
  * Wikidata (CC0, https://query.wikidata.org): day-level release dates (with the
    country of release), US public-domain status, and Internet Archive identifiers.

IMDb only knows the release *year* of a film, so the exact day comes from Wikidata,
joined on the IMDb id (Wikidata property P345).

Output: site/data/<year>.json (one file per release year) and site/data/meta.json.
Each film is a compact array, see FIELDS below.

Usage: python3 scripts/build_data.py [--cache DIR] [--out site/data]
Only the Python standard library is needed.
"""
import argparse
import csv
import datetime as dt
import gzip
import io
import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

IMDB = "https://datasets.imdbws.com/"
FILES = ["title.basics.tsv.gz", "title.ratings.tsv.gz", "title.crew.tsv.gz", "name.basics.tsv.gz"]
WDQS = "https://query.wikidata.org/sparql"
UA = "movie-time-machine-databuild/1.0 (static site data build; https://www.wikidata.org/wiki/Wikidata:Data_access)"

MIN_VOTES = 100          # general threshold for a film to be listed
MIN_VOTES_OLD_OR_PD = 50  # lower threshold for public-domain / pre-1931 films
US = "http://www.wikidata.org/entity/Q30"

FIELDS = ["id", "title", "originalTitle", "firstRelease", "usRelease", "rating10",
          "votes", "runtime", "genres", "director", "pdUS", "archiveId", "languages"]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def download(cache):
    os.makedirs(cache, exist_ok=True)
    for name in FILES:
        path = os.path.join(cache, name)
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < 20 * 3600:
            continue
        log("downloading", name)
        req = urllib.request.Request(IMDB + name, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=600) as r, open(path + ".part", "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        os.replace(path + ".part", path)


def tsv(path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        header = f.readline().rstrip("\n").split("\t")
        for line in f:
            yield header, line.rstrip("\n").split("\t")


def sparql(query, tries=6):
    data = urllib.parse.urlencode({"query": query}).encode()
    for attempt in range(tries):
        try:
            req = urllib.request.Request(WDQS, data=data, headers={
                "User-Agent": UA, "Accept": "text/csv",
                "Content-Type": "application/x-www-form-urlencoded"})
            with urllib.request.urlopen(req, timeout=120) as r:
                text = r.read().decode("utf-8")
            return list(csv.DictReader(io.StringIO(text)))
        except Exception as e:  # rate limits, timeouts: back off and retry
            wait = 5 * 2 ** attempt
            retry_after = getattr(e, "headers", None) and e.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                wait = max(wait, min(int(retry_after), 300))
            log(f"  sparql error ({e}); retry in {wait}s")
            time.sleep(wait)
    raise RuntimeError("Wikidata query failed repeatedly")


def batched(fn, chunks, workers):
    """Run fn over chunks in a few threads (Wikidata allows little parallelism).
    On failure, queued chunks are dropped instead of being retried one by one."""
    ex = ThreadPoolExecutor(workers)
    try:
        yield from ex.map(fn, chunks)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def wikidata_public_domain():
    rows = sparql('SELECT ?imdb ?jur WHERE { ?item wdt:P345 ?imdb ; p:P6216 ?s . '
                  '?s ps:P6216 wd:Q19652 . OPTIONAL { ?s pq:P1001 ?jur } '
                  'FILTER(STRSTARTS(?imdb,"tt")) }')
    return {r["imdb"] for r in rows if r["jur"] == US}


def wikidata_archive_ids():
    rows = sparql('SELECT ?imdb ?ia WHERE { ?item wdt:P724 ?ia ; wdt:P345 ?imdb . '
                  'FILTER(STRSTARTS(?imdb,"tt")) }')
    out = {}
    for r in rows:
        out.setdefault(r["imdb"], r["ia"])
    return out


def wikidata_languages(ids, batch=400, workers=2):
    """imdb id -> original language names (English labels), as recorded on Wikidata (P364)."""
    chunks = [ids[i:i + batch] for i in range(0, len(ids), batch)]
    out = defaultdict(list)

    def run(chunk):
        values = " ".join(f'"{t}"' for t in chunk)
        return sparql('SELECT ?imdb ?name WHERE { VALUES ?imdb { ' + values + ' } '
                      '?item wdt:P345 ?imdb ; wdt:P364 ?lang . ?lang rdfs:label ?name . '
                      'FILTER(LANG(?name) = "en") }')

    for rows in batched(run, chunks, workers):
        for r in rows:
            name = r["name"][:1].upper() + r["name"][1:]
            if name.endswith(" language"):
                name = name[:-9]
            if name not in out[r["imdb"]]:
                out[r["imdb"]].append(name)
    return out


def wikidata_dates(ids, batch=350, workers=2):
    """imdb id -> list of (YYYYMMDD int, is_us)."""
    chunks = [ids[i:i + batch] for i in range(0, len(ids), batch)]
    out = defaultdict(list)

    def run(i_chunk):
        i, chunk = i_chunk
        values = " ".join(f'"{t}"' for t in chunk)
        q = ('SELECT ?imdb ?date ?prec ?place WHERE { VALUES ?imdb { ' + values + ' } '
             '?item wdt:P345 ?imdb ; p:P577 ?st . '
             '?st psv:P577 [ wikibase:timeValue ?date ; wikibase:timePrecision ?prec ] ; '
             'wikibase:rank ?rank . FILTER(?rank != wikibase:DeprecatedRank) '
             'OPTIONAL { ?st pq:P291 ?place } }')
        rows = sparql(q)
        if i % 20 == 0:
            log(f"  dates batch {i + 1}/{len(chunks)}")
        return rows

    for rows in batched(run, enumerate(chunks), workers):
        for r in rows:
            if r["prec"] != "11" or not r["date"] or r["date"].startswith("-"):
                continue
            y, m, d = r["date"][:10].split("-")
            if m == "01" and d == "01":
                continue  # almost always a year-only date stored with day precision
            out[r["imdb"]].append((int(y + m + d), r["place"] == US))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default=".cache/imdb")
    ap.add_argument("--out", default="site/data")
    args = ap.parse_args()

    download(args.cache)
    c = lambda n: os.path.join(args.cache, n)

    log("reading ratings")
    ratings = {}
    for _, p in tsv(c("title.ratings.tsv.gz")):
        ratings[p[0]] = (float(p[1]), int(p[2]))

    log("querying Wikidata for public-domain status and Internet Archive ids")
    pd_us = wikidata_public_domain()
    archive = wikidata_archive_ids()
    log(f"  {len(pd_us)} US public-domain titles, {len(archive)} archive ids")

    log("reading titles")
    films = {}
    for _, p in tsv(c("title.basics.tsv.gz")):
        tconst, ttype, primary, original, adult, start = p[0], p[1], p[2], p[3], p[4], p[5]
        if ttype != "movie" or adult == "1" or start == "\\N" or tconst not in ratings:
            continue
        rating, votes = ratings[tconst]
        year = int(start)
        if votes < MIN_VOTES and not ((year <= 1930 or tconst in pd_us) and votes >= MIN_VOTES_OLD_OR_PD):
            continue
        films[tconst] = {
            "title": primary, "orig": original if original != primary else "",
            "year": year, "rating": rating, "votes": votes,
            "runtime": int(p[7]) if p[7].isdigit() else 0,
            "genres": "" if p[8] == "\\N" else p[8],
        }
    log(f"  {len(films)} candidate films")

    log("reading directors")
    director_ids = {}
    for _, p in tsv(c("title.crew.tsv.gz")):
        if p[0] in films and p[1] != "\\N":
            director_ids[p[0]] = p[1].split(",")[:2]
    wanted = {n for ds in director_ids.values() for n in ds}
    names = {}
    for _, p in tsv(c("name.basics.tsv.gz")):
        if p[0] in wanted:
            names[p[0]] = p[1]

    log("querying Wikidata for release dates")
    dates = wikidata_dates(sorted(films))

    by_year = defaultdict(dict)
    kept = 0
    for tconst, f in films.items():
        ds = dates.get(tconst)
        if not ds:
            continue
        # IMDb's year is the first public showing. Dates before it are usually planned
        # dates that slipped; dates long after it are re-releases. A first release must
        # fall in IMDb's year (otherwise Wikidata only knows some later foreign release);
        # a US release may follow up to two years later.
        y0 = f["year"]
        us = [d for d, is_us in ds if is_us and y0 <= d // 10000 <= y0 + 2]
        us_first = min(us) if us else 0
        first_ok = [d for d, _ in ds if d // 10000 == y0]
        first = min(first_ok) if first_ok else us_first
        if not first:
            continue
        director = " & ".join(names[n] for n in director_ids.get(tconst, []) if n in names)
        rec = [int(tconst[2:]), f["title"], f["orig"], first, us_first,
               round(f["rating"] * 10), f["votes"], f["runtime"], f["genres"], director,
               1 if tconst in pd_us else 0, archive.get(tconst, ""), ""]
        for d in {first, us_first} - {0}:
            by_year[d // 10000][rec[0]] = rec
        kept += 1
    log(f"  {kept} films with a day-precise release date")

    log("querying Wikidata for original languages")
    dated = sorted({"tt%07d" % r[0] for recs in by_year.values() for r in recs.values()})
    langs = wikidata_languages(dated)
    for recs in by_year.values():
        for r in recs.values():
            # English first when present, then at most two names
            names = sorted(langs.get("tt%07d" % r[0], []), key=lambda n: n != "English")
            r[12] = ", ".join(names[:2])
    log(f"  original language known for {sum(1 for t in dated if t in langs)} of {len(dated)} films")

    # Write everything to a scratch folder first, then swap it in, so an interrupted
    # build never leaves the site with half its data.
    tmp = args.out.rstrip("/") + ".new"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    counts = {}
    for year, recs in sorted(by_year.items()):
        rows = sorted(recs.values(), key=lambda r: -r[6])
        with open(os.path.join(tmp, f"{year}.json"), "w", encoding="utf-8") as fh:
            fh.write("[\n" + ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows) + "\n]\n")
        counts[year] = len(rows)
    meta = {
        "built": dt.date.today().isoformat(),
        "films": kept,
        "fields": FIELDS,
        "years": counts,
        "minVotes": MIN_VOTES,
        "minVotesOldOrPublicDomain": MIN_VOTES_OLD_OR_PD,
    }
    with open(os.path.join(tmp, "meta.json"), "w") as fh:
        json.dump(meta, fh, separators=(",", ":"))
    os.makedirs(args.out, exist_ok=True)
    for name in os.listdir(args.out):
        if name.endswith(".json"):
            os.remove(os.path.join(args.out, name))
    for name in os.listdir(tmp):
        os.replace(os.path.join(tmp, name), os.path.join(args.out, name))
    os.rmdir(tmp)
    log(f"wrote {len(counts)} year files to {args.out}")


if __name__ == "__main__":
    main()
