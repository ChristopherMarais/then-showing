# Then Showing

**Live site:** https://gcmarais.com/then-showing/

Pick a date (today by default) and a number of years. The site lists the best-rated films that opened in that week, that many years ago, with a toggle for films in the US public domain.

## How it works

* `scripts/build_data.py` downloads the [IMDb non-commercial datasets](https://developer.imdb.com/non-commercial-datasets/) (titles, ratings, vote counts, runtimes, genres, directors) and asks [Wikidata](https://query.wikidata.org) for each film's exact release dates (by country), US public-domain status and Internet Archive id, joined on the IMDb id. IMDb's free data only has release *years*, so the day comes from Wikidata.
* It writes one small JSON file per release year to `site/data/`. The page (`site/index.html`, no build step, no dependencies) loads only the years it needs.
* A film is listed if it has at least 100 IMDb votes (50 for public-domain or pre-1931 films) and Wikidata knows the day it opened. Wikidata has the exact day for about 95% of films with 50,000+ votes but only about one in five with fewer than 500.
* Original language also comes from Wikidata (P364) and drives the English / Not English filter.
* "Hidden gems" lists films with fewer than 25,000 votes first, ranked by `(votes × rating + 150 × 6.4) / (votes + 150)`.
* "Best overall" is a vote-weighted rating: `(votes × rating + 1500 × 6.4) / (votes + 1500)`.
* Public domain (US): everything published 96+ years ago (1930 or earlier during 2026; the page moves the cutoff forward every January 1), plus later films Wikidata marks as public domain in the US.

Letterboxd has no public API, so the site links to each film's Letterboxd page (`letterboxd.com/imdb/<id>`) instead of pulling data from it.

## Hosting

`.github/workflows/pages.yml` rebuilds the data every Monday and deploys `site/` to GitHub Pages. One-time setup: **Settings → Pages → Build and deployment → Source: GitHub Actions**. GitHub pauses scheduled workflows in repositories with no activity for 60 days; re-enable it from the Actions tab if that happens.

## Run locally

```sh
python3 scripts/build_data.py          # ~2 minutes, downloads ~550 MB of IMDb data into .cache/
cd site && python3 -m http.server 8000 # then open http://localhost:8000
```

## Credits

Information courtesy of IMDb (https://www.imdb.com), used under its non-commercial licence. Release dates and public-domain status from Wikidata (CC0).
