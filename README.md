# WebScrape Project

## Overview
This project scrapes company information (name, country, emails, phones, etc.) by searching the web for companies in a given country and sector. It supports Google (via SerpAPI) and Bing search, and can optionally use Selenium for JavaScript-heavy pages.

## Usage
```
python main_scrape.py --country "Germany" --sector "solar installers" --out results.csv
```

### Options
- `--country`: Country name (required)
- `--sector`: Sector/keyword (required)
- `--out`: Output CSV file (default: companies.csv)
- `--max`: Max companies to collect (default: 100)
- `--use-selenium`: Use Selenium for JS-heavy pages (optional)
- `--proxies-file`: Path to file with HTTP proxies (optional)

## Environment Variables
- `SERPAPI_KEY`: (optional) Your SerpAPI key for Google search
- `CHROMEDRIVER_PATH`: (optional) Path to chromedriver for Selenium
- `PROXIES_FILE`: (optional) Path to proxies file

Copy `.env.example` to `.env` and fill in your secrets.

## Requirements
- Python 3.7+
- `requests`, `beautifulsoup4`, `selenium` (if using Selenium)

## Notes
- Use responsibly. Respect robots.txt and website terms.
- For best results, use a SerpAPI key.
