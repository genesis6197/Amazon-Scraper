"""
Enhanced Amazon Scraper - Part 7: Multi-Domain Price Check + LLM Verification
File: scraper_part7_multidomain_verify.py

Given a list of product titles, this script:
  1. Searches for each title on every configured Amazon domain (e.g. .com,
     .in, .ae) using the same fuzzy-match title search logic as
     scraper_part5_title_search.py.
  2. For any domain where a candidate clears the fuzzy match threshold,
     scrapes that product's price and title/brand off the product page.
  3. Sends the ORIGINAL search title against the CANDIDATE title/brand to a
     local Ollama model as a second, independent check that they're really
     the same product (fuzzy string matching alone can be fooled by things
     like "50ml" vs "100ml" variants, bundles, or similarly-named products).
  4. Anything where the fuzzy match passed but Ollama disagrees (or Ollama's
     own confidence is too low, or Ollama/the page scrape fails) gets written
     to a separate "flagged for review" CSV instead of being silently
     trusted, along with a reason.

Import from previous parts:
    from scraper_part1_config import *
    from scraper_part2_browser import BrowserAutomation
    from scraper_part5_title_search import TitleSearchHandler

Usage:
    python scraper_part7_multidomain_verify.py
    (edit MULTI_DOMAIN_CONFIG below, or drive it from app.py)

KNOWN LIMITATIONS / ASSUMPTIONS (please read):
  - Price-selector coverage is best-effort. Amazon changes markup by locale
    and by page A/B test, and this was written without being able to load
    live amazon.in / amazon.ae pages against your account. If prices come
    back empty, check PRICE_SELECTORS below against the actual page source
    and add selectors.
  - Country-accurate pricing on Amazon typically requires a proxy IP that is
    physically located in that country (Amazon does show different prices/
    availability by detected region). The proxy pool wired up here reuses
    whatever MULTIPORT_ISP_CONFIG in scraper_part1_config.py points at — if
    those are not India/UAE located proxies, treat .in/.ae prices as
    provisional and verify manually before trusting them for decisions.
  - Ollama verification assumes a local Ollama server is running
    (`ollama serve`, default http://localhost:11434) with the configured
    model already pulled (`ollama pull llama3.1` or similar). If Ollama is
    unreachable, every fuzzy-matched candidate is automatically flagged
    rather than silently accepted — verification failing closed, not open.
"""

import re
import time
from pathlib import Path
from urllib.parse import quote_plus
from datetime import datetime

import requests

from scraper_part1_config import *  # noqa: F401,F403  (logger, By, csv, etc.)
from scraper_part2_browser import BrowserAutomation
from scraper_part3_support import BrowserPool
from scraper_part5_title_search import TitleSearchHandler


# ════════════════════════════════════════════════════════════════════════════
# ██  CONFIG — edit and run, or drive this from app.py  ██
# ════════════════════════════════════════════════════════════════════════════

MULTI_DOMAIN_CONFIG = {
    "INPUT_TITLES_CSV": Path("input_titles.csv"),  # must have a 'title' column
    "OUTPUT_CSV": Path("output/multidomain_price_check.csv"),
    "OUTPUT_JSON": Path("output/multidomain_price_check.json"),
    "FLAGGED_CSV": Path("output/multidomain_flagged_for_review.csv"),

    "DOMAINS": {
        "US": {"base": "https://www.amazon.com", "currency": "USD"},
        "IN": {"base": "https://www.amazon.in", "currency": "INR"},
        "AE": {"base": "https://www.amazon.ae", "currency": "AED"},
    },

    "MATCH_THRESHOLD": 90.0,   # fuzzy title match required before we even
                                # bother checking price / calling the LLM
    "POOL_SIZE": 6,
    "HEADLESS": False,

    "OLLAMA": {
        "enabled": True,
        "host": "http://localhost:11434",
        "model": "qwen3:4b",
        "timeout": 60,
        # If Ollama's own confidence is below this, treat as unverified
        # and flag for manual review even if it said "same_product": true.
        "min_confidence_to_pass": 70,
    },
}

# Amazon shows price in several possible places depending on page layout,
# locale, deal status, etc. Tried roughly in order of reliability.
PRICE_SELECTORS = [
    "#corePriceDisplay_desktop_feature_div span.a-price span.a-offscreen",
    "#corePrice_feature_div span.a-price span.a-offscreen",
    "#apex_desktop span.a-price span.a-offscreen",
    "span.a-price span.a-offscreen",
    "#priceblock_ourprice",
    "#priceblock_dealprice",
    "#priceblock_saleprice",
]


# ============================================================================
# OLLAMA VERIFICATION
# ============================================================================

class OllamaVerifier:
    """Second-opinion check: is the candidate product actually the same item
    as what was searched for? Fails closed — any error/parse failure counts
    as 'could not verify', which the caller treats as flagged."""

    def __init__(self, host: str, model: str, timeout: int = 60):
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout

    @staticmethod
    def _extract_json_object(raw: str) -> dict:
        """Models don't always return clean JSON even when asked to, even
        with format='json'. Handles: empty response, markdown code fences
        (```json ... ```), and leading/trailing chatter around the object."""
        if not raw or not raw.strip():
            raise ValueError("Ollama returned an empty 'response' field")

        text = raw.strip()

        fence_match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL | re.IGNORECASE)
        if fence_match:
            text = fence_match.group(1).strip()

        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        brace_match = re.search(r"\{.*\}", text, re.DOTALL)
        if brace_match:
            return json.loads(brace_match.group(0))

        raise ValueError(f"Could not find valid JSON in Ollama response: {text[:200]!r}")

    def _call_once(self, prompt: str) -> dict:
        resp = requests.post(
            f"{self.host}/api/generate",
            json={
                "model": self.model,
                "prompt": prompt,
                "stream": False,
                "format": "json",
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        raw = body.get("response", "")
        logger.debug(f"[OLLAMA] raw response field: {raw!r}")
        return self._extract_json_object(raw)

    def verify(self, search_title: str, candidate_title: str, candidate_brand: str) -> dict:
        prompt = (
            "You are checking whether two e-commerce listings refer to the "
            "exact same product (same item, same variant/size/count — not just "
            "a similar or related product). Respond with ONLY a JSON object, "
            "no other text, no markdown formatting, no code fences, in exactly "
            "this shape:\n"
            '{"same_product": true or false, "confidence": 0-100, '
            '"reasoning": "one short sentence"}\n\n'
            f'Original search title: "{search_title}"\n'
            f'Candidate listing title: "{candidate_title}"\n'
            f'Candidate listing brand: "{candidate_brand or "unknown"}"\n'
        )

        last_error = ""
        for attempt in (1, 2):  # one retry - first Ollama call after model
                                  # load can occasionally come back empty
            try:
                parsed = self._call_once(prompt)
                same = bool(parsed.get("same_product", False))
                confidence = float(parsed.get("confidence", 0))
                reasoning = str(parsed.get("reasoning", ""))[:300]

                return {
                    "ok": True,
                    "same_product": same,
                    "confidence": confidence,
                    "reasoning": reasoning,
                    "error": "",
                }
            except requests.exceptions.ConnectionError as e:
                last_error = f"Cannot reach Ollama at {self.host} - is `ollama serve` running? ({e})"
                logger.warning(f"[OLLAMA] {last_error}")
                break  # no point retrying a connection failure
            except requests.exceptions.HTTPError as e:
                body_text = ""
                try:
                    body_text = e.response.text[:300]
                except Exception:
                    pass
                last_error = f"HTTP {e.response.status_code if e.response is not None else '?'} from Ollama: {body_text}"
                logger.warning(f"[OLLAMA] {last_error}")
                break  # e.g. model not found - retrying won't help
            except Exception as e:
                last_error = str(e)[:200]
                logger.warning(f"[OLLAMA] Verification attempt {attempt} failed: {last_error}")
                time.sleep(1)

        return {
            "ok": False,
            "same_product": False,
            "confidence": 0.0,
            "reasoning": "",
            "error": last_error,
        }


# ============================================================================
# PER-DOMAIN SEARCH + PRICE SCRAPE
# ============================================================================

class DomainProductSearcher:
    """Reuses TitleSearchHandler's card-parsing/sponsored-filtering logic but
    points it at an arbitrary Amazon domain instead of the hardcoded .com
    URL, then also scrapes price off the resulting product page."""

    def __init__(self, browser: BrowserAutomation, domain_base: str):
        self.browser = browser
        self.domain_base = domain_base.rstrip("/")
        self.title_handler = TitleSearchHandler(browser)
        # Override the class-level template with an instance-level one
        # pointed at this domain (Python attribute lookup finds the
        # instance attribute first, so this doesn't affect other domains).
        self.title_handler.SEARCH_URL_TEMPLATE = f"{self.domain_base}/s?k={{query}}"

    def search(self, title: str, match_threshold: float):
        """Returns (asin, candidate_title, match_score) or (None, None, 0.0)."""
        original_threshold = TitleSearchHandler.MATCH_THRESHOLD
        try:
            self.title_handler.MATCH_THRESHOLD = match_threshold  # instance override
            return self.title_handler.search_and_extract_asin(title)
        finally:
            TitleSearchHandler.MATCH_THRESHOLD = original_threshold

    def scrape_product_page(self, asin: str) -> dict:
        """Navigates to the product page on this domain and pulls price,
        title, and brand. Returns a dict; fields are '' on failure."""
        url = f"{self.domain_base}/dp/{asin}"
        result = {"url": url, "price_raw": "", "title": "", "brand": ""}

        if not self.browser.navigate(url, maxretries=2):
            return result

        time.sleep(1)

        result["title"] = self.browser.extracttext(
            AMAZON_CONFIG["selectors"]["title"], field_type="title", timeout=8
        )
        result["brand"] = self.browser.extracttext(
            AMAZON_CONFIG["selectors"]["brand"], field_type="brand", timeout=6
        )

        for selector in PRICE_SELECTORS:
            try:
                el = self.browser.driver.find_element(By.CSS_SELECTOR, selector)
                text = (el.get_attribute("innerText") or el.text or "").strip()
                if text:
                    result["price_raw"] = normalize_to_utf8(text)
                    break
            except Exception:
                continue

        return result


# ============================================================================
# ORCHESTRATOR
# ============================================================================

class MultiDomainPriceCollector:
    def __init__(self, config: dict):
        self.config = config
        self.proxymanager = MultiPortISPProxyManager(MULTIPORT_ISP_CONFIG)
        self.browserpoolsize = config["POOL_SIZE"]
        self.ollama = OllamaVerifier(
            host=config["OLLAMA"]["host"],
            model=config["OLLAMA"]["model"],
            timeout=config["OLLAMA"]["timeout"],
        )
        self.rows = []       # every attempted (title, domain) result
        self.flagged = []    # subset that needs manual review
        self.lock = threading.Lock()

    # ── input ────────────────────────────────────────────────────────────

    def _load_titles(self) -> List[str]:
        path = Path(self.config["INPUT_TITLES_CSV"])
        if not path.exists():
            raise FileNotFoundError(f"Input titles CSV not found: {path}")

        with open(path, "rb") as f:
            encoding = chardet.detect(f.read(4096))["encoding"] or "utf-8"

        titles = []
        with open(path, "r", encoding=encoding, newline="") as f:
            reader = csv.DictReader(f)
            col = None
            for candidate in ("title", "Title", "product_title", "name"):
                if reader.fieldnames and candidate in reader.fieldnames:
                    col = candidate
                    break
            if not col:
                raise ValueError(f"No title-like column found. Headers: {reader.fieldnames}")

            for row in reader:
                v = (row.get(col) or "").strip()
                if v:
                    titles.append(normalize_to_utf8(v))

        logger.info(f"Loaded {len(titles)} title(s) from {path}")
        return titles

    # ── one (title, domain) job ─────────────────────────────────────────

    def _process_one(self, title: str, domain_key: str, domain_cfg: dict, browserpool):
        browserinfo = browserpool.getbrowser()
        browser = browserinfo["instance"]
        row = {
            "search_title": title,
            "domain": domain_key,
            "currency": domain_cfg["currency"],
            "asin": "",
            "candidate_title": "",
            "candidate_brand": "",
            "match_score": 0.0,
            "price_raw": "",
            "url": "",
            "llm_enabled": self.config["OLLAMA"]["enabled"],
            "llm_same_product": None,
            "llm_confidence": None,
            "llm_reasoning": "",
            "status": "not_found",
            "flagged": False,
            "flag_reason": "",
            "scraped_at": datetime.now().isoformat(),
        }

        try:
            searcher = DomainProductSearcher(browser, domain_cfg["base"])
            asin, candidate_title, match_score = searcher.search(title, self.config["MATCH_THRESHOLD"])

            if not asin:
                row["status"] = "not_found"
                logger.info(f"[{domain_key}] No match >= {self.config['MATCH_THRESHOLD']}% for '{title[:60]}'")
                self._store(row)
                return

            row["asin"] = asin
            row["candidate_title"] = candidate_title or ""
            row["match_score"] = round(match_score, 1)
            row["status"] = "candidate_found"

            page_info = searcher.scrape_product_page(asin)
            row["url"] = page_info["url"]
            row["price_raw"] = page_info["price_raw"]
            row["candidate_brand"] = page_info["brand"]
            if page_info["title"]:
                row["candidate_title"] = page_info["title"]  # prefer full product-page title

            if not page_info["price_raw"]:
                row["flagged"] = True
                row["flag_reason"] = "Price could not be scraped from product page"

            # Second opinion via local LLM
            if self.config["OLLAMA"]["enabled"]:
                verdict = self.ollama.verify(title, row["candidate_title"], row["candidate_brand"])
                row["llm_same_product"] = verdict["same_product"] if verdict["ok"] else None
                row["llm_confidence"] = verdict["confidence"] if verdict["ok"] else None
                row["llm_reasoning"] = verdict["reasoning"] or verdict["error"]

                min_conf = self.config["OLLAMA"]["min_confidence_to_pass"]
                if not verdict["ok"]:
                    row["flagged"] = True
                    row["flag_reason"] = (row["flag_reason"] + "; " if row["flag_reason"] else "") + \
                        f"Ollama unreachable/unparseable: {verdict['error']}"
                elif not verdict["same_product"]:
                    row["flagged"] = True
                    row["flag_reason"] = (row["flag_reason"] + "; " if row["flag_reason"] else "") + \
                        f"LLM says NOT the same product: {verdict['reasoning']}"
                elif verdict["confidence"] < min_conf:
                    row["flagged"] = True
                    row["flag_reason"] = (row["flag_reason"] + "; " if row["flag_reason"] else "") + \
                        f"LLM confidence {verdict['confidence']:.0f}% below threshold {min_conf}%"

            status_word = "FLAGGED" if row["flagged"] else "OK"
            logger.info(
                f"[{domain_key}] {status_word}: '{title[:40]}' -> ASIN {asin} "
                f"(match {row['match_score']}%, price='{row['price_raw']}')"
            )

        except Exception as e:
            row["status"] = "error"
            row["flagged"] = True
            row["flag_reason"] = f"Exception: {e}"
            logger.error(f"[{domain_key}] Error processing '{title[:40]}': {e}")
        finally:
            browserpool.releasebrowser(browserinfo)
            self._store(row)

    def _store(self, row: dict):
        with self.lock:
            self.rows.append(row)
            if row.get("flagged"):
                self.flagged.append(row)

    # ── output ───────────────────────────────────────────────────────────

    def _write_outputs(self):
        out_csv = Path(self.config["OUTPUT_CSV"])
        out_json = Path(self.config["OUTPUT_JSON"])
        flagged_csv = Path(self.config["FLAGGED_CSV"])
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        flagged_csv.parent.mkdir(parents=True, exist_ok=True)

        fieldnames = [
            "search_title", "domain", "currency", "asin", "candidate_title",
            "candidate_brand", "match_score", "price_raw", "url",
            "llm_enabled", "llm_same_product", "llm_confidence", "llm_reasoning",
            "status", "flagged", "flag_reason", "scraped_at",
        ]

        with open(out_csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in self.rows:
                writer.writerow(row)

        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(self.rows, f, indent=2, ensure_ascii=False)

        with open(flagged_csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in self.flagged:
                writer.writerow(row)

        logger.info(f"Wrote {len(self.rows)} row(s) -> {out_csv}")
        logger.info(f"Wrote {len(self.flagged)} flagged row(s) -> {flagged_csv}")

    # ── main entry point ────────────────────────────────────────────────

    def run(self):
        logger.info("=" * 90)
        logger.info("MULTI-DOMAIN PRICE CHECK + LLM VERIFICATION".center(90))
        logger.info("=" * 90)
        logger.info(f"• Domains: {list(self.config['DOMAINS'].keys())}")
        logger.info(f"• Match threshold: {self.config['MATCH_THRESHOLD']}%")
        logger.info(f"• Ollama verification: {self.config['OLLAMA']['enabled']} "
                     f"(model={self.config['OLLAMA']['model']}, host={self.config['OLLAMA']['host']})")

        titles = self._load_titles()
        if not titles:
            logger.warning("No titles to process.")
            return

        jobs = [(title, dk, dc) for title in titles for dk, dc in self.config["DOMAINS"].items()]
        logger.info(f"Total (title x domain) jobs: {len(jobs)}")

        browser_config = {
            "headless": self.config["HEADLESS"],
            "windowsize": SELENIUM_CONFIG.get("windowsize", "1920,1080"),
            "implicitwait": SELENIUM_CONFIG.get("implicitwait", 5),
            "pageloadtimeout": SELENIUM_CONFIG.get("pageloadtimeout", 30),
            "useragent": AntiDetectionConfig.getrandomuseragent(),
        }

        with BrowserPool(
            poolsize=self.browserpoolsize,
            proxymanager=self.proxymanager,
            browserconfig=browser_config,
        ) as browserpool:
            if TQDM_AVAILABLE:
                with tqdm(total=len(jobs), desc="Checking", unit="job") as pbar:
                    with ThreadPoolExecutor(max_workers=self.browserpoolsize) as executor:
                        futures = [
                            executor.submit(self._process_one, title, dk, dc, browserpool)
                            for title, dk, dc in jobs
                        ]
                        for future in as_completed(futures):
                            try:
                                future.result()
                            except Exception as e:
                                logger.error(f"Thread exception: {e}")
                            pbar.update(1)
                            pbar.set_postfix({"flagged": len(self.flagged)})
            else:
                with ThreadPoolExecutor(max_workers=self.browserpoolsize) as executor:
                    futures = [
                        executor.submit(self._process_one, title, dk, dc, browserpool)
                        for title, dk, dc in jobs
                    ]
                    for future in as_completed(futures):
                        try:
                            future.result()
                        except Exception as e:
                            logger.error(f"Thread exception: {e}")

        self._write_outputs()

        logger.info("=" * 90)
        logger.info("SUMMARY".center(90))
        logger.info("=" * 90)
        logger.info(f"Total jobs: {len(jobs)}")
        logger.info(f"Candidates found: {sum(1 for r in self.rows if r['status'] == 'candidate_found')}")
        logger.info(f"Not found: {sum(1 for r in self.rows if r['status'] == 'not_found')}")
        logger.info(f"Errors: {sum(1 for r in self.rows if r['status'] == 'error')}")
        logger.info(f"Flagged for manual review: {len(self.flagged)}")
        if self.flagged:
            logger.warning("⚠ Items flagged for review — check FLAGGED_CSV before trusting these prices:")
            for r in self.flagged[:20]:
                logger.warning(f"  - [{r['domain']}] '{r['search_title'][:50]}' -> {r['flag_reason']}")
            if len(self.flagged) > 20:
                logger.warning(f"  ... and {len(self.flagged) - 20} more, see {self.config['FLAGGED_CSV']}")


def main():
    collector = MultiDomainPriceCollector(MULTI_DOMAIN_CONFIG)
    collector.run()


if __name__ == "__main__":
    main()