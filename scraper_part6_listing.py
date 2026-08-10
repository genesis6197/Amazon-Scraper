"""
Enhanced Amazon Scraper - Part 6: Listing/Search Page Scraper
File: scraper_part6_listing.py

Give this script an Amazon URL (search results, category, bestseller list,
etc.) and a number of pages, and it will:
  1. Walk that many pages by incrementing the `page` query parameter on the
     given URL (page=1, page=2, page=3, ...), which is how Amazon search
     results and category listings paginate.
  2. Extract every non-sponsored product's ASIN from each page
  3. Scrape full product details for each ASIN using the exact same
     ProductScraper / browser pool / proxy / storage pipeline as the
     ASIN-based and title-based scrapers (parts 1-5) — same fields,
     same CSV/JSON output, same retry + checkpoint behaviour.
  4. Download and save every product's images to disk immediately after
     that product is scraped — same as the ASIN/title pipeline — using
     ImageDownloader from part 3.

Fields collected per product (identical to the existing pipeline):
    identifier, title, brand, sold_by, ships_from, category, categorytags,
    categoryid, fullcategorypath, description, mainimageurl,
    additionalimages, imagecount, item_weight, ean_upc, url, scrapedat,
    status, errormessage, proxyport, responsetime, encoding, retry_count,
    has_variants

Usage (URL/pages set below in LISTING_CONFIG — just run the script):
    python scraper_part6_listing.py

Usage (CLI override — takes priority over LISTING_CONFIG if a URL is given):
    python scraper_part6_listing.py "<amazon_listing_url>" --pages 5
    python scraper_part6_listing.py "<amazon_listing_url>" --pages 5 --pool-size 4 --headless

Import from previous parts:
    from scraper_part1_config import *
    from scraper_part2_browser import BrowserAutomation
    from scraper_part3_support import DataProcessor, StorageHandler, ProductScraper, BrowserPool, ImageDownloader
"""

import re
import time
from urllib.parse import urlparse, urlunparse, parse_qs, urlencode


# ════════════════════════════════════════════════════════════════════════════
# ██  LISTING CONFIG — edit these and just run the script, no CLI needed  ██
# ════════════════════════════════════════════════════════════════════════════

LISTING_CONFIG = {
    # Paste the Amazon search results / category / bestseller URL here.
    "URL": "https://www.amazon.com/s?k=DHC&rh=p_123%3A94326&dc&page=1&xpid=qEjGaS8cwIYc-&qid=1785809141&rnid=85457740011&ref=sr_pg_2",

    # How many pages deep to scrape.
    "PAGES": 2,

    # Optional overrides — leave as None to use the defaults from
    # scraper_part1_config.py (SELENIUM_CONFIG / BROWSER_POOL_CONFIG).
    "POOL_SIZE": 10,        # e.g. 4
    "HEADLESS": False,         # e.g. True / False
    "PARALLEL": True,         # e.g. True / False
    "USE_CHECKPOINT": False,   # e.g. True / False
}

# ════════════════════════════════════════════════════════════════════════════

from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation
from scraper_part3_support import DataProcessor, StorageHandler, ProductScraper, BrowserPool, ImageDownloader


# ============================================================================
# LISTING PAGE HANDLER — pagination + ASIN extraction
# ============================================================================

class ListingPageHandler:
    """
    Walks N pages of an Amazon listing URL (search results, category page,
    bestseller list, etc.) and extracts non-sponsored product ASINs from
    each page.

    Pagination strategy: increment the `page` query parameter on the given
    URL (page=1, page=2, page=3, ...) and navigate directly to each one.
    This matches how Amazon's search results and category listings paginate.
    """

    CARD_SELECTORS = [
        "div[data-component-type='s-search-result']",  # Search results grid
        "div[data-csa-c-type='item'][data-csa-c-item-id]",  # List view
        "div.s-result-item[data-asin]",  # Generic listing/category fallback
        "div[cel_widget_id*='SEARCH_RESULTS']",
    ]

    def __init__(self, browser: BrowserAutomation):
        self.browser = browser

    # ── URL helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _build_page_url(base_url: str, page_num: int) -> str:
        """Set/replace the `page` query param on the given URL, preserving
        every other query param exactly as given."""
        parsed = urlparse(base_url)
        query = parse_qs(parsed.query)
        query["page"] = [str(page_num)]
        new_query = urlencode(query, doseq=True)
        return urlunparse(parsed._replace(query=new_query))

    # ── sponsored filtering (same logic as TitleSearchHandler) ──────────

    def _is_sponsored(self, card_element) -> bool:
        try:
            card_html = card_element.get_attribute("outerHTML").lower()

            if "sponsored" in card_html:
                sponsored_indicators = [
                    'span[data-component-type="s-sponsored-label"]',
                    '.s-sponsored-label',
                    'div.puis-sponsored-label-text',
                ]
                for indicator in sponsored_indicators:
                    try:
                        elem = card_element.find_element(By.CSS_SELECTOR, indicator)
                        if "sponsored" in elem.text.lower():
                            return True
                    except:
                        continue

                non_sponsored_badges = [
                    "amazon's choice", "overall pick", "best seller",
                    "amazon's best", "#1 best seller",
                ]
                for badge in non_sponsored_badges:
                    if badge in card_html:
                        return False

                if re.search(r'\bsponsored\s', card_html):
                    return True

            item_id = card_element.get_attribute("data-csa-c-item-id") or ""
            if "sp-" in item_id.lower() or "sponsored" in item_id.lower():
                return True

            if card_element.get_attribute("data-ad-id"):
                return True

            return False
        except Exception:
            return False

    @staticmethod
    def _extract_asin_from_item_id(item_id: str) -> Optional[str]:
        if not item_id:
            return None
        if re.match(r'^B[0-9A-Z]{9}$', item_id):
            return item_id
        for part in reversed(item_id.split(".")):
            if re.match(r'^B[0-9A-Z]{9}$', part):
                return part
        match = re.search(r'(B[0-9A-Z]{9})', item_id)
        return match.group(1) if match else None

    # ── card extraction on the currently-loaded page ────────────────────

    def _extract_asins_from_current_page(self) -> List[str]:
        """Return the ordered, de-duplicated list of non-sponsored ASINs
        found on the page that's currently loaded in the browser."""
        if not self.browser.driver:
            return []

        cards = []
        for selector in self.CARD_SELECTORS:
            try:
                found = self.browser.driver.find_elements(By.CSS_SELECTOR, selector)
                if found:
                    cards = found
                    logger.debug(f"Listing page: found {len(found)} cards via '{selector}'")
                    break
            except:
                continue

        if not cards:
            # Last-resort fallback: any element carrying a bare data-asin
            try:
                cards = self.browser.driver.find_elements(By.CSS_SELECTOR, "[data-asin]")
            except:
                cards = []

        asins = []
        seen = set()
        for card in cards:
            try:
                if self._is_sponsored(card):
                    continue

                item_id = card.get_attribute("data-csa-c-item-id") or card.get_attribute("data-asin")
                if not item_id:
                    continue

                asin = self._extract_asin_from_item_id(item_id)
                if not asin or asin in seen:
                    continue

                seen.add(asin)
                asins.append(asin)
            except Exception as e:
                logger.debug(f"Listing page: error reading card: {e}")
                continue

        return asins

    # ── public entry point ───────────────────────────────────────────────

    def collect_asins(self, base_url: str, num_pages: int) -> List[str]:
        """
        Walk `num_pages` pages of `base_url` (incrementing `page=N` each
        time) and return the combined, de-duplicated, order-preserved list
        of product ASINs found.
        """
        all_asins = []
        seen = set()
        previous_page_asins: Optional[List[str]] = None

        for page_num in range(1, num_pages + 1):
            page_url = self._build_page_url(base_url, page_num)
            logger.info(f"Listing page {page_num}/{num_pages}: {page_url}")

            navigated = self.browser.navigate(page_url, maxretries=2)
            if not navigated:
                logger.warning(f"Failed to load listing page {page_num}")

            time.sleep(1.5)
            self.browser.smart_scroll_to_load(max_scrolls=2)
            self.browser.driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(0.5)

            page_asins = self._extract_asins_from_current_page()

            if not page_asins:
                logger.warning(f"Page {page_num}: no products found, stopping pagination")
                break

            # Safety net: if a page returns the exact same set as the page
            # before it, we've likely run past the last real page (Amazon
            # re-serving page N's results for any page beyond the end).
            if page_num > 1 and page_asins == previous_page_asins:
                logger.info(f"Page {page_num}: same results as previous page, stopping pagination")
                break

            logger.info(f"Page {page_num}: found {len(page_asins)} product(s)")

            for asin in page_asins:
                if asin not in seen:
                    seen.add(asin)
                    all_asins.append(asin)

            previous_page_asins = page_asins

        logger.info(f"Listing scan complete: {len(all_asins)} unique product(s) across up to {num_pages} page(s)")
        return all_asins


# ============================================================================
# MAIN COLLECTOR — listing scan + full product scrape
# ============================================================================

class ListingWebDataCollector:
    """Scrapes every product across N pages of a given Amazon listing URL,
    reusing the exact same scraping/storage/proxy pipeline as the ASIN and
    title-based collectors."""

    def __init__(self, listing_url: str, num_pages: int = 1, browserpoolsize: int = None):
        self.listing_url = listing_url
        self.num_pages = max(1, num_pages)

        self.proxymanager = MultiPortISPProxyManager(MULTIPORT_ISP_CONFIG)
        self.ratelimiter = AdaptiveRateLimiter(
            requestsperminute=RATE_LIMIT_CONFIG["requestsperminute"],
            requestsperhour=RATE_LIMIT_CONFIG["requestsperhour"],
        )
        self.dataprocessor = DataProcessor()
        self.storagehandler = StorageHandler(OUTPUT_CSV_PATH, OUTPUT_JSON_PATH)
        self.scraper = ProductScraper(self.dataprocessor, self.proxymanager)
        self.browserpoolsize = browserpoolsize or BROWSER_POOL_CONFIG["poolsize"]

        self.imagedownloader = ImageDownloader(
            base_dir=IMAGE_DOWNLOAD_CONFIG["base_dir"],
            inventory_csv=IMAGE_INVENTORY_CSV,
        )

        self.checkpoint_manager = None
        if CHECKPOINT_CONFIG["enabled"]:
            self.checkpoint_manager = CheckpointManager(CHECKPOINT_CONFIG["checkpoint_file"])

        self.stats_lock = threading.Lock()
        self.successcount = 0
        self.failedcount = 0
        self.notfoundcount = 0
        self.captchablocked = 0

    # ── step 1: collect ASINs from the listing pages ────────────────────

    def _collect_asins(self) -> List[str]:
        logger.info("=" * 90)
        logger.info(f"Scanning listing: {self.listing_url}")
        logger.info(f"Pages requested: {self.num_pages}")
        logger.info("=" * 90)

        temp_browser = BrowserAutomation(
            proxymanager=self.proxymanager,
            proxyindex=0,
            headless=SELENIUM_CONFIG["headless"],
            windowsize=SELENIUM_CONFIG.get("windowsize", "1920,1080"),
            implicitwait=SELENIUM_CONFIG.get("implicitwait", 5),
            pageloadtimeout=SELENIUM_CONFIG.get("pageloadtimeout", 30),
        )
        try:
            temp_browser.start()
            handler = ListingPageHandler(temp_browser)
            asins = handler.collect_asins(self.listing_url, self.num_pages)
        finally:
            temp_browser.stop()

        return asins

    # ── step 2: scrape full details for each ASIN (mirrors part4) ───────

    def _process_single_asin(self, asin: str, idx: int, total: int, browserpool, retry_count: int = 0):
        browserinfo = browserpool.getbrowser()
        browser = browserinfo["instance"]

        try:
            self.ratelimiter.waitifneeded()

            if self.checkpoint_manager and self.checkpoint_manager.is_completed(asin):
                return

            logger.info(f"[{idx}/{total}] Scraping ASIN: {asin}")
            product = self.scraper.scrape(asin, encoding="utf-8", browser=browser, retry_count=retry_count)
            self.storagehandler.saveproduct(product)

            # Download and save this product's images immediately — same as
            # the ASIN/title pipeline (part 4). Each image is written to
            # disk as soon as it downloads; nothing is batched to the end.
            if product.status == "success":
                try:
                    add_imgs = json.loads(product.additionalimages) if product.additionalimages else []
                except Exception:
                    add_imgs = []

                try:
                    bg_imgs = json.loads(product.bg_images) if product.bg_images else []
                except Exception:
                    bg_imgs = []

                self.imagedownloader.download_for_product(
                    asin=product.identifier,
                    product_title=product.title or product.identifier,
                    main_image=product.mainimageurl,
                    additional_images=add_imgs,
                    proxy_port=browser.proxyport,
                    bg_images=bg_imgs,
                )

            with self.stats_lock:
                if product.status == "success":
                    self.successcount += 1
                elif product.status == "notfound":
                    self.notfoundcount += 1
                elif product.status == "captchablocked":
                    self.captchablocked += 1
                else:
                    self.failedcount += 1

            if self.checkpoint_manager:
                self.checkpoint_manager.mark_completed(asin)

            browserinfo["requestscount"] += 1
            if browserinfo["requestscount"] >= BROWSER_POOL_CONFIG.get("restartafterrequests", 20):
                logger.info(f"Restarting browser {browserinfo['id']} after {browserinfo['requestscount']} requests")
                browser.stop()
                browser.start()
                browserinfo["requestscount"] = 0

        except Exception as e:
            logger.error(f"Error processing {asin}: {e}")
            with self.stats_lock:
                self.failedcount += 1
        finally:
            browserpool.releasebrowser(browserinfo)

    # ── orchestration ────────────────────────────────────────────────────

    def run(self):
        logger.info("=" * 90)
        logger.info("AMAZON LISTING-PAGE SCRAPER".center(90))
        logger.info("=" * 90)
        logger.info(f"• URL: {self.listing_url}")
        logger.info(f"• Pages: {self.num_pages}")
        logger.info(f"• Browser Pool: {self.browserpoolsize}")
        logger.info(f"• Headless Mode: {SELENIUM_CONFIG['headless']}")
        logger.info(f"• Checkpoint/Resume: {CHECKPOINT_CONFIG['enabled']}")

        asins = self._collect_asins()
        if not asins:
            logger.warning("No products found across the requested pages. Nothing to scrape.")
            return

        if self.checkpoint_manager:
            original_count = len(asins)
            asins = [a for a in asins if not self.checkpoint_manager.is_completed(a)]
            skipped = original_count - len(asins)
            if skipped:
                logger.info(f"Skipping {skipped} already-completed product(s)")

        if not asins:
            logger.info("All discovered products already completed!")
            return

        total = len(asins)
        self.storagehandler.initializecsv()

        browser_config = {
            "headless": SELENIUM_CONFIG["headless"],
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

            if BROWSER_POOL_CONFIG.get("parallel_execution", True):
                logger.info(f"Scraping {total} product(s) with {self.browserpoolsize} parallel browser(s)...")

                if TQDM_AVAILABLE:
                    with tqdm(total=total, desc="Scraping", unit="product") as pbar:
                        with ThreadPoolExecutor(max_workers=self.browserpoolsize) as executor:
                            futures = {
                                executor.submit(self._process_single_asin, asin, idx, total, browserpool): asin
                                for idx, asin in enumerate(asins, 1)
                            }
                            for future in as_completed(futures):
                                try:
                                    future.result()
                                except Exception as e:
                                    logger.error(f"Thread exception: {e}")
                                pbar.update(1)
                                pbar.set_postfix({
                                    'Success': self.successcount,
                                    'Failed': self.failedcount,
                                    'NotFound': self.notfoundcount,
                                    'CAPTCHA': self.captchablocked,
                                    'Images': self.imagedownloader.stats['downloaded'],
                                })
                                if self.checkpoint_manager and pbar.n % CHECKPOINT_CONFIG["save_interval"] == 0:
                                    self.checkpoint_manager.save()
                else:
                    with ThreadPoolExecutor(max_workers=self.browserpoolsize) as executor:
                        futures = [
                            executor.submit(self._process_single_asin, asin, idx, total, browserpool)
                            for idx, asin in enumerate(asins, 1)
                        ]
                        for future in as_completed(futures):
                            try:
                                future.result()
                            except Exception as e:
                                logger.error(f"Thread exception: {e}")
            else:
                logger.info(f"Scraping {total} product(s) sequentially...")
                iterator = tqdm(asins, desc="Scraping", unit="product") if TQDM_AVAILABLE else asins
                for idx, asin in enumerate(iterator, 1):
                    self._process_single_asin(asin, idx, total, browserpool)

            if self.checkpoint_manager:
                self.checkpoint_manager.save()

        self.storagehandler.finalize()
        self.imagedownloader.close()

        img_stats = self.imagedownloader.stats
        logger.info("=" * 90)
        logger.info("LISTING SCRAPE COMPLETE".center(90))
        logger.info("=" * 90)
        logger.info(f"• Products found:   {total}")
        logger.info(f"• Success:          {self.successcount}")
        logger.info(f"• Failed:           {self.failedcount}")
        logger.info(f"• Not Found:        {self.notfoundcount}")
        logger.info(f"• CAPTCHA Blocked:  {self.captchablocked}")
        logger.info(f"• Images Downloaded:{img_stats['downloaded']}")
        logger.info(f"• Images Skipped:   {img_stats['skipped_existing']}")
        logger.info(f"• Images Failed:    {img_stats['failed']}")
        logger.info(f"• Output CSV:       {OUTPUT_CSV_PATH}")
        logger.info(f"• Output JSON:      {OUTPUT_JSON_PATH}")
        logger.info(f"• Image Inventory:  {IMAGE_INVENTORY_CSV}")
        logger.info(f"• Image Folder:     {IMAGE_DOWNLOAD_CONFIG['base_dir']}")


# ============================================================================
# CLI
# ============================================================================

def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Scrape every product across N pages of an Amazon listing URL "
                    "(search results, category page, bestseller list, etc.). "
                    "If no URL is given, uses LISTING_CONFIG at the top of this file."
    )
    parser.add_argument("url", nargs="?", default=None,
                        help="Amazon listing URL to scrape. Omit to use LISTING_CONFIG['URL'] instead.")
    parser.add_argument("--pages", type=int, default=None,
                        help="Number of pages to scrape. Omit to use LISTING_CONFIG['PAGES'].")
    parser.add_argument("--pool-size", type=int, default=None, help="Browser pool size")
    parser.add_argument("--headless", action="store_true", help="Force headless mode ON")
    parser.add_argument("--no-headless", action="store_true", help="Force headless mode OFF")
    parser.add_argument("--sequential", action="store_true", help="Disable parallel execution")
    parser.add_argument("--no-checkpoint", action="store_true", help="Disable checkpoint/resume")
    parser.add_argument("--clear-checkpoint", action="store_true", help="Clear existing checkpoint")
    args = parser.parse_args()

    # URL/pages: CLI arg wins if given, otherwise fall back to LISTING_CONFIG.
    url = args.url or LISTING_CONFIG["URL"]
    pages = args.pages if args.pages is not None else LISTING_CONFIG["PAGES"]
    pool_size = args.pool_size if args.pool_size is not None else LISTING_CONFIG["POOL_SIZE"]

    if not url:
        logger.error("No URL provided. Either pass one on the command line or set LISTING_CONFIG['URL'].")
        return

    # Headless: CLI flag > LISTING_CONFIG override > existing SELENIUM_CONFIG default
    if args.headless:
        SELENIUM_CONFIG["headless"] = True
    elif args.no_headless:
        SELENIUM_CONFIG["headless"] = False
    elif LISTING_CONFIG["HEADLESS"] is not None:
        SELENIUM_CONFIG["headless"] = LISTING_CONFIG["HEADLESS"]

    # Parallel execution: CLI flag > LISTING_CONFIG override > existing default
    if args.sequential:
        BROWSER_POOL_CONFIG["parallel_execution"] = False
    elif LISTING_CONFIG["PARALLEL"] is not None:
        BROWSER_POOL_CONFIG["parallel_execution"] = LISTING_CONFIG["PARALLEL"]

    # Checkpoint enabled: CLI flag > LISTING_CONFIG override > existing default
    if args.no_checkpoint:
        CHECKPOINT_CONFIG["enabled"] = False
    elif LISTING_CONFIG["USE_CHECKPOINT"] is not None:
        CHECKPOINT_CONFIG["enabled"] = LISTING_CONFIG["USE_CHECKPOINT"]

    if args.clear_checkpoint and CHECKPOINT_CONFIG["checkpoint_file"].exists():
        CHECKPOINT_CONFIG["checkpoint_file"].unlink()
        logger.info("Checkpoint cleared")

    logger.info("Configuration:")
    logger.info(f"  URL:      {url}")
    logger.info(f"  Pages:    {pages}")
    logger.info(f"  Browsers: {pool_size or BROWSER_POOL_CONFIG['poolsize']}")
    logger.info(f"  Headless: {SELENIUM_CONFIG['headless']}")
    logger.info(f"  Parallel: {BROWSER_POOL_CONFIG.get('parallel_execution', True)}")

    try:
        collector = ListingWebDataCollector(
            listing_url=url,
            num_pages=pages,
            browserpoolsize=pool_size,
        )
        collector.run()
    except KeyboardInterrupt:
        logger.info("Interrupted")
    except Exception as e:
        logger.error(f"Fatal: {e}", exc_info=True)


if __name__ == "__main__":
    main()