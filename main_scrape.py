#!/usr/bin/env python3
"""
company_finder.py

Find companies by country and sector and dump contact info into CSV.
Parallelized, cache-enabled, supports SerpAPI + Selenium fallback.
NLP-enhanced query expansion included.

Usage:
    python company_finder.py --country "Germany" --sector "drone company" --out results.csv

Author: Aytekin Yenilmez
Date: 2024-06-20
Updated: 2025-09-17
Fixed: 2025-09-17 (bad company filtering + email extraction improvements)
"""

import argparse
import csv
import logging
import os
import random
import re
import shelve
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse, urljoin, parse_qs

import requests
from bs4 import BeautifulSoup
import phonenumbers

# ---------------- Configuration ----------------
FILTER_DIRECTORY_EMAILS = True
DIRECTORY_EMAIL_DOMAINS = ["crunchbase.com", "linkedin.com", "f6s.com", "medium.com"]
MIN_PHONE_DIGITS = 7
MAX_PHONE_DIGITS = 16
BAD_COMPANY_NAMES = set([
    "one moment, please…", "linkedin", "page has moved", "crunchbase", "f6s", "medium",
    "insights, trends & forecast strategy 2033", "artificial intelligence to protect our democracies",
    "support", "news", "home", "404 not found", "error", "untitled", "company overview"
])

# Optional: selenium import only if used
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.chrome.options import Options
    from webdriver_manager.chrome import ChromeDriverManager
    SELENIUM_AVAILABLE = True
except Exception:
    SELENIUM_AVAILABLE = False

# NLP for query expansion
try:
    from sentence_transformers import SentenceTransformer, util
    NLP_AVAILABLE = True
    NLP_MODEL = SentenceTransformer('all-MiniLM-L6-v2')
except Exception:
    NLP_AVAILABLE = False

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36"
]

DEFAULT_TIMEOUT = 15
RETRY_COUNT = 3
RETRY_BACKOFF = 2.0

EMAIL_RE = re.compile(r"[a-zA-Z0-9.\-+_]{1,64}@[a-zA-Z0-9.\-+_]+\.[a-zA-Z]{2,}", re.I)
PHONE_RE = re.compile(r"(?:(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{2,5}\)?[\s-]?)?\d{3,4}[\s-]?\d{2,4})")

DIRECTORY_KEYWORDS = [
    "site:linkedin.com \"{}\" \"{}\"",
    "site:crunchbase.com \"{}\" \"{}\"",
    "site:opencorporates.com \"{}\" \"{}\"",
    "{} {} company",
    "{} {} \"company\"",
    "{} {} \"installation\"",
    "{} {} \"supplier\"",
    "{} {} \"manufacturer\"",
    "{} {} \"distributor\"",
    "{} {} \"headquarters\"",
    "{} {} \"contact\"",
]

SERPAPI_KEY = os.environ.get("SERPAPI_KEY")
CACHE_DIR = "./fetch_cache"
os.makedirs(CACHE_DIR, exist_ok=True)

# ---------------- Logging ----------------
LOGFILE = f"company_finder_{time.strftime('%Y%m%d_%H%M%S')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOGFILE, encoding="utf-8")
    ]
)
logger = logging.getLogger("company_finder")

# ---------------- Utilities ----------------
def get_random_headers():
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept-Language": "en-US,en;q=0.9",
    }

def safe_request_get(session: requests.Session, url: str, timeout=DEFAULT_TIMEOUT,
                     allow_redirects=True, use_cache=True) -> Tuple[int, Optional[str]]:
    cache_key = re.sub(r'[^0-9a-zA-Z]+', '_', url)[:200]
    cache_path = os.path.join(CACHE_DIR, cache_key + ".html")
    if use_cache and os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8", errors="ignore") as f:
            return 200, f.read()

    last_exc = None
    backoff = 1.0
    for attempt in range(1, RETRY_COUNT + 1):
        try:
            resp = session.get(url, timeout=timeout, allow_redirects=allow_redirects)
            text = resp.text
            if resp.status_code == 200 and use_cache:
                with open(cache_path, "w", encoding="utf-8") as f:
                    f.write(text)
            return resp.status_code, text
        except Exception as e:
            last_exc = e
            logger.warning(f"Request failed ({url}) attempt {attempt}: {e}")
            time.sleep(backoff)
            backoff *= RETRY_BACKOFF
    logger.error(f"Failed to fetch {url} after {RETRY_COUNT} attempts. Last error: {last_exc}")
    return 0, None

def extract_emails(text: str, domain_filter=True) -> List[str]:
    emails = set()
    # fix HTML/JS encoding artifacts
    text = text.replace("&gt;", ">").replace("&lt;", "<").replace("u003e", ">")
    for m in EMAIL_RE.finditer(text):
        email = m.group(0).strip().lower()
        if domain_filter and any(email.endswith("@" + d) for d in DIRECTORY_EMAIL_DOMAINS):
            continue
        emails.add(email)
    return sorted(emails)

def extract_phones(text: str) -> List[str]:
    phones = set()
    for m in PHONE_RE.finditer(text):
        candidate = re.sub(r'\s+', ' ', m.group(0)).strip()
        digits = re.sub(r'\D', '', candidate)
        try:
            parsed = phonenumbers.parse(candidate, None)
            if phonenumbers.is_possible_number(parsed) and phonenumbers.is_valid_number(parsed):
                formatted = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
                if MIN_PHONE_DIGITS <= len(digits) <= MAX_PHONE_DIGITS:
                    phones.add(formatted)
        except Exception:
            continue
    return sorted(phones)

def normalize_url(url: str, base: Optional[str] = None) -> str:
    if base and not urlparse(url).netloc:
        return urljoin(base, url)
    return url

def extract_company_name(soup: BeautifulSoup, url: str) -> Optional[str]:
    title = None
    try:
        site_name = soup.find("meta", property="og:site_name")
        if site_name and site_name.get("content"):
            title = site_name["content"].strip()
        if not title:
            app_name = soup.find("meta", attrs={"name": "application-name"})
            if app_name and app_name.get("content"):
                title = app_name["content"].strip()
        if not title:
            t = soup.find("title")
            if t:
                title = t.get_text().strip()
        if title:
            cleaned = re.split(r'[-|•—:]', title)[-1].strip()
            if len(cleaned) < len(title):
                title = cleaned
        if not title:
            h1 = soup.find("h1")
            if h1:
                title = h1.get_text().strip()
    except Exception:
        pass
    if not title:
        try:
            domain = urlparse(url).netloc
            if domain:
                title = domain.replace("www.", "")
        except Exception:
            title = None
    # final bad company name filter
    if title:
        cname_lower = title.lower()
        if any(bad.lower() in cname_lower for bad in BAD_COMPANY_NAMES):
            return None
    return title

def guess_country_from_text(text: str, provided_country: str = "") -> Optional[str]:
    if provided_country and provided_country.lower() in text.lower():
        return provided_country
    common_countries = ["Germany", "France", "United Kingdom", "United States", "Turkey", "Spain",
                        "Italy", "Netherlands", "Switzerland", "Austria"]
    for c in common_countries:
        if c.lower() in text.lower():
            return c
    return None

# ---------------- NLP Query Expansion ----------------
def extract_keywords(text: str) -> List[str]:
    try:
        import spacy
        nlp = spacy.load("en_core_web_sm")
        doc = nlp(text)
        keywords = [token.lemma_ for token in doc
                    if token.pos_ in ("NOUN", "PROPN") and not token.is_stop]
        return keywords or [text]
    except Exception:
        return [text]

def expand_queries(sector: str, country: str) -> List[str]:
    base_queries = [t.format(sector, country) for t in DIRECTORY_KEYWORDS]
    if NLP_AVAILABLE:
        sector_emb = NLP_MODEL.encode(sector, convert_to_tensor=True)
        scored_queries = []
        for q in base_queries:
            q_emb = NLP_MODEL.encode(q, convert_to_tensor=True)
            sim = util.pytorch_cos_sim(sector_emb, q_emb).item()
            scored_queries.append((sim, q))
        scored_queries.sort(reverse=True)
        queries = [q for _, q in scored_queries[:20]]
    else:
        queries = base_queries[:20]
    return list(dict.fromkeys(queries))

# ---------------- Search Engine Adapter ----------------
class SearchEngine:
    def __init__(self, session=None, serpapi_key: str = None, polite_delay: float = 1.0):
        self.session = session or requests.Session()
        self.serpapi_key = serpapi_key
        self.polite_delay = polite_delay

    def search(self, query: str, num_results: int = 10) -> list[str]:
        if self.serpapi_key:
            try:
                return self._search_serpapi(query, num_results)
            except Exception as e:
                logger.warning(f"SerpAPI failed for query '{query}': {e}")
        if SELENIUM_AVAILABLE:
            try:
                return self._search_google_selenium(query, num_results)
            except Exception as e:
                logger.error(f"Selenium search failed for query '{query}': {e}")
        logger.warning(f"No search results for query '{query}'")
        return []

    def _search_serpapi(self, query: str, num_results: int = 10) -> list[str]:
        url = "https://serpapi.com/search"
        params = {"engine": "google", "q": query, "api_key": self.serpapi_key, "num": num_results}
        resp = self.session.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        results = []
        for item in data.get("organic_results", []):
            link = item.get("link")
            if link:
                results.append(link)
                if len(results) >= num_results:
                    break
        time.sleep(self.polite_delay * random.uniform(1.0, 2.0))
        logger.info(f"[SerpAPI] Found {len(results)} results for query: {query}")
        return results

    def _search_google_selenium(self, query: str, num_results: int = 10) -> list[str]:
        logger.warning(f"[Selenium] Fetching query: {query}")
        options = Options()
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("user-agent=" + random.choice(USER_AGENTS))
        service = Service(ChromeDriverManager().install())
        driver = webdriver.Chrome(service=service, options=options)
        results = []
        try:
            query_encoded = query.replace(" ", "+")
            start = 0
            while len(results) < num_results:
                url = f"https://www.google.com/search?q={query_encoded}&start={start}"
                driver.get(url)
                time.sleep(self.polite_delay * random.uniform(1.0, 2.0))
                soup = BeautifulSoup(driver.page_source, "html.parser")
                for g in soup.select("div.g"):
                    a_tag = g.find("a", href=True)
                    if a_tag:
                        href = a_tag["href"]
                        if href.startswith("/url?"):
                            parsed = parse_qs(urlparse(href).query)
                            href = parsed.get("q", [href])[0]
                        if href.startswith("http") and href not in results:
                            results.append(href)
                            if len(results) >= num_results:
                                break
                start += 10
        finally:
            driver.quit()
        logger.info(f"[Selenium] Found {len(results)} results for query: {query}")
        return results[:num_results]

# ---------------- Page Fetch & Parse Pipeline ----------------
class CompanyScraper:
    def __init__(self, use_selenium=False, proxies: Optional[List[str]] = None, max_workers: int = 8):
        self.session = requests.Session()
        self.session.headers.update(get_random_headers())
        self.searcher = SearchEngine(self.session, serpapi_key=SERPAPI_KEY)
        self.use_selenium = use_selenium and SELENIUM_AVAILABLE
        self.proxies = proxies or []
        self.cache_db = shelve.open("company_finder_cache.db")
        self.lock = threading.Lock()
        self.max_workers = max_workers
        logger.info(f"Selenium available: {SELENIUM_AVAILABLE}, use_selenium={self.use_selenium}")

    def __del__(self):
        try:
            self.cache_db.close()
        except Exception:
            pass

    def _maybe_rotate_proxy(self):
        if not self.proxies:
            return None
        return {"http": random.choice(self.proxies), "https": random.choice(self.proxies)}

    def fetch_page(self, url: str) -> Tuple[int, Optional[str]]:
        key = f"page::{url}"
        if key in self.cache_db:
            return 200, self.cache_db[key]
        session = self.session
        session.headers.update(get_random_headers())
        proxy = self._maybe_rotate_proxy()
        if proxy:
            session.proxies.update(proxy)
        status, text = safe_request_get(session, url)
        if text:
            with self.lock:
                self.cache_db[key] = text
        return status, text

    def parse_company_from_url(self, url: str, provided_country: str) -> Dict:
        result = {"url": url, "company_name": None, "country": None,
                  "emails": [], "phones": [], "errors": [], "emails_text": ""}
        status, text = self.fetch_page(url)
        if status == 0 or text is None:
            result["errors"].append(f"fetch_failed_status_{status}")
            return result
        try:
            soup = BeautifulSoup(text, "html.parser")
        except Exception as e:
            result["errors"].append(f"bs4_parse_error:{e}")
            return result

        company_name = extract_company_name(soup, url)
        if not company_name:
            result["errors"].append("bad_company_name")
            return result

        result["company_name"] = company_name
        all_text = (soup.get_text(separator=" ") or "") + "\n" + text
        result["emails_text"] = all_text
        result["emails"] = extract_emails(all_text, domain_filter=FILTER_DIRECTORY_EMAILS)
        result["phones"] = extract_phones(all_text)  # untouched as requested
        result["country"] = guess_country_from_text(all_text, provided_country)
        if not result["country"]:
            tld = urlparse(url).netloc.split('.')[-1].upper()
            tld_map = {"DE": "Germany", "TR": "Turkey", "UK": "United Kingdom", "US": "United States"}
            result["country"] = tld_map.get(tld, None)
        return result

    def run_search_and_parse(self, country: str, sector: str, max_companies: int = 200) -> List[Dict]:
        queries = expand_queries(sector, country)
        candidate_urls = []

        for q in queries:
            try:
                urls = self.searcher.search(q, num_results=15)
            except Exception as e:
                logger.error(f"Search failed for {q}: {e}")
                urls = []
            for u in urls:
                if u not in candidate_urls:
                    candidate_urls.append(u)
            time.sleep(random.uniform(1.0, 2.5))
            if len(candidate_urls) >= max_companies * 3:
                break
        logger.info(f"Collected {len(candidate_urls)} candidate URLs")

        results = []
        seen_company_names = set()

        def process_url(url):
            parsed = self.parse_company_from_url(url, provided_country=country)
            cname = (parsed.get("company_name") or "").strip().lower()
            domain = urlparse(url).netloc.lower()
            dedupe_key = cname or domain
            with self.lock:
                if not dedupe_key or dedupe_key in seen_company_names:
                    return None
                seen_company_names.add(dedupe_key)
            time.sleep(random.uniform(0.5, 1.2))
            return parsed

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_to_url = {executor.submit(process_url, url): url for url in candidate_urls}
            for future in as_completed(future_to_url):
                res = future.result()
                if res:
                    results.append(res)
                    if len(results) >= max_companies:
                        break

        logger.info(f"Parsed {len(results)} unique companies")
        return results

# ---------------- CSV ----------------
def write_csv(results: List[Dict], out_file: str):
    fieldnames = ["company_name", "country", "emails", "phones", "url", "errors"]
    with open(out_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow({
                "company_name": r.get("company_name") or "",
                "country": r.get("country") or "",
                "emails": ";".join(r.get("emails") or []),
                "phones": ";".join(r.get("phones") or []),
                "url": r.get("url") or "",
                "errors": ";".join(r.get("errors") or []),
            })

# ---------------- Main ----------------
def main():
    parser = argparse.ArgumentParser(description="Company Finder Script")
    parser.add_argument("--country", type=str, required=True)
    parser.add_argument("--sector", type=str, required=True)
    parser.add_argument("--out", type=str, default="results.csv")
    parser.add_argument("--max", type=int, default=200)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    scraper = CompanyScraper(max_workers=args.workers)
    results = scraper.run_search_and_parse(args.country, args.sector, max_companies=args.max)
    write_csv(results, args.out)
    logger.info(f"Done. Results saved to {args.out}")

if __name__ == "__main__":
    main()
