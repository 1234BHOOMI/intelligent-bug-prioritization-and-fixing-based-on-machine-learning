# crawler.py (concurrent, sitemap-aware, session + threadpool optimized)
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import time
import tldextract
import concurrent.futures
import logging

# optional selenium imports left disabled by default
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.desired_capabilities import DesiredCapabilities
    from webdriver_manager.chrome import ChromeDriverManager
    SELENIUM_AVAILABLE = True
except Exception:
    SELENIUM_AVAILABLE = False

DEFAULT_TIMEOUT = 8.0
HEADERS = {"User-Agent": "bugtriage-scanner/1.0 (+https://example.com)"}
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("SiteScanner")

class SiteScanner:
    def __init__(self, start_url, max_pages=10, timeout=8.0, slow_threshold=2.0,
                 use_selenium=False, max_workers=10, follow_sitemap=True):
        self.start_url = start_url.rstrip('/')
        self.parsed_start = urlparse(self.start_url)
        self.root_domain = tldextract.extract(self.start_url).registered_domain
        self.max_pages = max_pages
        self.timeout = timeout
        self.slow_threshold = slow_threshold
        self.use_selenium = use_selenium and SELENIUM_AVAILABLE
        self.max_workers = max_workers
        self.follow_sitemap = follow_sitemap

        # session reused across requests for keepalive
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    def _in_domain(self, url):
        try:
            p = urlparse(url)
            if p.netloc == "":
                return True
            return tldextract.extract(p.netloc).registered_domain == self.root_domain
        except Exception:
            return False

    def _fetch(self, url, method="GET"):
        """Fetch URL with given method; return (response or None, elapsed_seconds)."""
        try:
            start = time.time()
            if method == "HEAD":
                r = self.session.head(url, timeout=self.timeout, allow_redirects=True)
            else:
                r = self.session.get(url, timeout=self.timeout, allow_redirects=True)
            elapsed = time.time() - start
            return r, elapsed
        except Exception as e:
            logger.debug("Fetch error %s %s", url, e)
            return None, None

    def _try_sitemap(self):
        """Try to obtain sitemap.xml and parse URLs (fast path)."""
        sitemap_url = urljoin(self.start_url, "/sitemap.xml")
        try:
            r = self.session.get(sitemap_url, timeout=5, headers=HEADERS)
            if r.status_code == 200 and "xml" in r.headers.get("Content-Type", ""):
                urls = []
                soup = BeautifulSoup(r.text, "xml")
                for loc in soup.find_all("loc"):
                    u = loc.text.strip()
                    if self._in_domain(u):
                        urls.append(u)
                        if len(urls) >= self.max_pages:
                            break
                if urls:
                    logger.info("Found %d urls from sitemap.xml", len(urls))
                    return urls
        except Exception:
            pass
        return None

    def _selenium_console_errors(self, url):
        """Return list of console error messages using headless Chrome if requested."""
        if not self.use_selenium:
            return []
        try:
            chrome_options = Options()
            chrome_options.headless = True
            caps = DesiredCapabilities.CHROME
            caps["goog:loggingPrefs"] = {"browser": "ALL"}
            driver = webdriver.Chrome(ChromeDriverManager().install(), options=chrome_options, desired_capabilities=caps)
            driver.set_page_load_timeout(self.timeout)
            driver.get(url)
            logs = driver.get_log("browser")
            errors = [l for l in logs if l.get("level") in ("SEVERE", "ERROR")]
            messages = [f"{e.get('level')}: {e.get('message')}" for e in errors]
            driver.quit()
            return messages
        except Exception as e:
            logger.debug("Selenium error: %s", e)
            return []

    def scan(self):
        """Main scan routine using concurrency and optional sitemap fast-path."""
        # Fast-path: try sitemap first (very useful on large sites)
        if self.follow_sitemap:
            sitemap_urls = self._try_sitemap()
            if sitemap_urls:
                return self._scan_url_list(sitemap_urls[:self.max_pages])

        # otherwise do concurrent crawl up to max_pages
        to_visit = [self.start_url]
        visited = set()
        found_urls = []

        while to_visit and len(visited) < self.max_pages:
            url = to_visit.pop(0)
            if url in visited:
                continue
            visited.add(url)
            found_urls.append(url)

            # fetch page quickly to extract internal links (use GET with timeout)
            r, elapsed = self._fetch(url, method="GET")
            if r is None or r.status_code >= 500:
                continue

            content_type = r.headers.get("Content-Type", "")
            if "html" in content_type:
                soup = BeautifulSoup(r.text, "html.parser")
                for a in soup.find_all("a", href=True):
                    href = a["href"].strip()
                    if href.startswith("mailto:") or href.startswith("tel:") or href.startswith("javascript:"):
                        continue
                    full = urljoin(url, href)
                    if self._in_domain(full) and full not in visited and full not in to_visit:
                        to_visit.append(full)
            if len(found_urls) >= self.max_pages:
                break

        # now run checks on found_urls concurrently for speed
        return self._scan_url_list(found_urls[:self.max_pages])

    def _scan_url_list(self, url_list):
        """Perform link/image/status checks concurrently for a list of URLs."""
        issues = []
        def analyze_page(u):
            local_issues = []
            r, elapsed = self._fetch(u, method="GET")
            if r is None:
                local_issues.append({"type": "Broken Page", "url": u, "detail": "Request failed or timed out", "severity_hint": "Major"})
                return local_issues

            status = r.status_code
            if status >= 400:
                local_issues.append({"type": "HTTP Error", "url": u, "detail": f"Status code {status}", "severity_hint": "High" if status >= 500 else "Medium"})

            if elapsed and elapsed > self.slow_threshold:
                local_issues.append({"type": "Slow Page", "url": u, "detail": f"Load time {elapsed:.2f}s", "severity_hint": "Medium"})

            ct = r.headers.get("Content-Type","" )
            if "html" in ct:
                soup = BeautifulSoup(r.text, "html.parser")
                for img in soup.find_all("img"):
                    src = img.get("src")
                    if not img.get("alt"):
                        local_issues.append({"type": "Accessibility", "url": u, "detail": "Image without alt attribute", "severity_hint": "Low"})
                    if src:
                        full = urljoin(u, src)
                        try:
                            ir, _ = self._fetch(full, method="HEAD")
                            if ir is None or ir.status_code >= 400:
                                local_issues.append({"type": "Missing Image", "url": full, "detail": f"Referenced on {u} returned {None if ir is None else ir.status_code}", "severity_hint": "Low"})
                        except Exception:
                            local_issues.append({"type": "Missing Image", "url": full, "detail": f"Referenced on {u} — HEAD failed", "severity_hint": "Low"})
                for a in soup.find_all("a", href=True):
                    href = a["href"].strip()
                    if href.startswith("mailto:") or href.startswith("tel:") or href.startswith("javascript:"):
                        continue
                    full = urljoin(u, href)
                    if not self._in_domain(full):
                        continue
                    try:
                        lr, _ = self._fetch(full, method="HEAD")
                        if lr is None or lr.status_code >= 400:
                            local_issues.append({"type": "Broken Link", "url": full, "detail": f"Linked from {u} returned {None if lr is None else lr.status_code}", "severity_hint": "Medium"})
                    except Exception:
                        local_issues.append({"type": "Broken Link", "url": full, "detail": f"Linked from {u} - HEAD failed", "severity_hint": "Medium"})
                for form in soup.find_all("form"):
                    action = (form.get("action") or "").strip()
                    if action == "" or action == "#":
                        local_issues.append({"type": "Form Issue", "url": u, "detail": "Form with empty or placeholder action", "severity_hint": "Medium"})
            if self.use_selenium:
                try:
                    console_msgs = self._selenium_console_errors(u)
                    for m in console_msgs:
                        local_issues.append({"type": "JS Console Error", "url": u, "detail": m, "severity_hint": "Major"})
                except Exception:
                    pass
            return local_issues

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as ex:
            future_to_url = {ex.submit(analyze_page, u): u for u in url_list}
            for fut in concurrent.futures.as_completed(future_to_url):
                try:
                    res = fut.result()
                    if res:
                        issues.extend(res)
                except Exception as e:
                    logging.debug("Worker error: %s", e)

        seen = set()
        uniq = []
        for it in issues:
            key = (it.get("type"), it.get("url"), it.get("detail"))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(it)
        return uniq
