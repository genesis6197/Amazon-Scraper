"""
Enhanced Amazon Scraper - Part 4: Main Orchestration (WITH TITLE SEARCH)
File: scraper_part4_main.py

This file contains:
- WebDataCollector class with title search support
- Auto-detection of CSV type (ASIN vs Title)
- Progress bar integration
- Configuration validation
- CAPTCHA pause management
- Main execution

Import all previous parts:
from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation
from scraper_part3_support import *
from scraper_part5_title_search import *

CHANGES IN THIS VERSION:
- FIX 1: input_value normalized via normalize_to_utf8() before entering the
          pipeline — handles any encoding in the input CSV (CP1252, Latin-1,
          ASCII, mixed) and converts bold/italic Unicode to plain ASCII.
- FIX 2: Checkpoint skip check moved BEFORE ratelimiter.waitifneeded() so
          already-completed products don't pay the rate-limit sleep cost.
- FIX 3: _retry_failed_products() now receives only genuinely failed products
          (pre-filtered by checkpoint) instead of the full product list,
          preventing the retry phase from taking longer than the main run.
"""

from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation
from scraper_part3_support import DataProcessor, ImageDownloader, BrowserPool
from scraper_part5_title_search import (
    EnhancedInputHandler,
    EnhancedStorageHandler,
    EnhancedProductScraper,
    EnhancedProductData,
    RAPIDFUZZ_AVAILABLE
)


class EnhancedWebDataCollector:
    """Enhanced collector supporting both ASIN and Title-based scraping"""

    def __init__(self, inputpath: Optional[Path] = None, browserpoolsize: int = None):
        # Use provided path, or get from config, or use default
        if inputpath is None:
            try:
                inputpath = INPUT_CSV_CONFIG.get("filepath", INPUT_CSV_PATH)
                logger.info(f"Using input CSV from config: {inputpath}")
            except (NameError, KeyError):
                inputpath = INPUT_CSV_PATH
                logger.info(f"Using default input CSV: {inputpath}")

        # Auto-detect CSV type
        self.inputhandler = EnhancedInputHandler(csvpath=inputpath)
        self.input_type = self.inputhandler.input_type

        self.proxymanager = MultiPortISPProxyManager(MULTIPORT_ISP_CONFIG)

        # Adaptive rate limiter
        self.ratelimiter = AdaptiveRateLimiter(
            requestsperminute=RATE_LIMIT_CONFIG["requestsperminute"],
            requestsperhour=RATE_LIMIT_CONFIG["requestsperhour"],
        )

        self.dataprocessor = DataProcessor()
        self.storagehandler = EnhancedStorageHandler(OUTPUT_CSV_PATH, OUTPUT_JSON_PATH)
        self.scraper = EnhancedProductScraper(self.dataprocessor, self.proxymanager)
        self.browserpoolsize = browserpoolsize or BROWSER_POOL_CONFIG["poolsize"]

        self.imagedownloader = ImageDownloader(
            base_dir=IMAGE_DOWNLOAD_CONFIG["base_dir"],
            inventory_csv=IMAGE_INVENTORY_CSV,
        )

        # Checkpoint manager
        self.checkpoint_manager = None
        if CHECKPOINT_CONFIG["enabled"]:
            self.checkpoint_manager = CheckpointManager(CHECKPOINT_CONFIG["checkpoint_file"])

        # Stats
        self.stats_lock = threading.Lock()
        self.successcount = 0
        self.failedcount = 0
        self.notfoundcount = 0
        self.captchablocked = 0
        self.retried_count = 0
        self.skipped_count = 0
        self.title_not_found_count = 0

        # CAPTCHA management
        self.captcha_consecutive_count = 0
        self.captcha_pause_event = threading.Event()
        self.captcha_pause_event.set()

    def _validate_configuration(self) -> bool:
        """Configuration validation"""
        logger.info("Validating configuration...")

        # Check RapidFuzz for title search
        if self.input_type == "title" and not RAPIDFUZZ_AVAILABLE:
            logger.error("RapidFuzz not installed! Required for title-based search.")
            logger.error("Install with: pip install rapidfuzz")
            return False

        # Check proxy credentials
        if MULTIPORT_ISP_CONFIG["enabled"]:
            if not MULTIPORT_ISP_CONFIG["username"] or not MULTIPORT_ISP_CONFIG["password"]:
                logger.error("Proxy credentials missing!")
                return False
            logger.info("✓ Proxy credentials present")

        # Check input file
        if not self.inputhandler.csvpath.exists():
            logger.error(f"Input CSV not found: {self.inputhandler.csvpath}")
            return False
        logger.info(f"✓ Input CSV found: {self.inputhandler.csvpath}")
        logger.info(f"✓ Input type: {self.input_type.upper()}")

        # Check output paths
        try:
            OUTPUT_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
            test_file = OUTPUT_CSV_PATH.parent / ".test_write"
            test_file.touch()
            test_file.unlink()
            logger.info(f"✓ Output directory writable: {OUTPUT_CSV_PATH.parent}")
        except Exception as e:
            logger.error(f"Output directory not writable: {e}")
            return False

        # Test browser
        logger.info("Testing browser initialization...")
        try:
            test_browser = BrowserAutomation(
                proxymanager=self.proxymanager,
                proxyindex=0,
                headless=SELENIUM_CONFIG["headless"],
                windowsize=SELENIUM_CONFIG.get("windowsize", "1920,1080"),
            )
            test_browser.start()
            logger.info("✓ Browser test successful")
            test_browser.stop()
        except Exception as e:
            logger.error(f"Browser initialization failed: {e}")
            return False

        logger.info("✓ Configuration validation passed")
        return True

    def _handle_captcha_pause(self):
        """Pause scraping on high CAPTCHA rate"""
        with self.stats_lock:
            self.captcha_consecutive_count += 1

            if self.captcha_consecutive_count >= CAPTCHA_CONFIG["max_captcha_before_pause"]:
                if CAPTCHA_CONFIG["pause_on_captcha"]:
                    pause_duration = CAPTCHA_CONFIG["pause_duration"]
                    logger.warning(f"🛑 HIGH CAPTCHA RATE! Pausing for {pause_duration}s...")
                    self.captcha_pause_event.clear()

                    time.sleep(pause_duration)

                    self.captcha_pause_event.set()
                    self.captcha_consecutive_count = 0
                    logger.info("✅ Resuming after CAPTCHA pause")

    def _reset_captcha_counter(self):
        """Reset CAPTCHA counter on successful scrape"""
        with self.stats_lock:
            self.captcha_consecutive_count = 0

    def _process_single_product(self, input_value: str, input_type: str, encoding: str,
                                idx: int, total: int, browserpool, retry_count: int = 0) -> EnhancedProductData:
        """Process a single product (ASIN or Title)"""

        # Wait if CAPTCHA pause active
        self.captcha_pause_event.wait()

        # FIX 1: Normalize input_value before anything else.
        # This handles any encoding that survived from the input CSV
        # (CP1252, Latin-1, ASCII, mixed) and converts bold/italic Unicode
        # to plain ASCII. ASINs are pure ASCII so this is a no-op for them.
        input_value = normalize_to_utf8(input_value)

        checkpoint_key = input_value

        # FIX 2: Check checkpoint BEFORE paying the rate-limit sleep cost.
        # Previously this check happened after waitifneeded(), so every
        # already-completed product still burned a rate-limit delay slot.
        if self.checkpoint_manager and self.checkpoint_manager.is_completed(checkpoint_key):
            with self.stats_lock:
                self.skipped_count += 1
            logger.info(f"[{idx}/{total}] ⏭️  Skipping {input_value[:50]} (already completed)")
            return None

        # Only pay the rate-limit cost for products that will actually be scraped
        self.ratelimiter.waitifneeded()

        retry_suffix = f" (Retry {retry_count}/{RETRY_CONFIG['max_retries']})" if retry_count > 0 else ""
        logger.info(f"[{idx}/{total}] Processing {input_value[:50]}{retry_suffix} [Type: {input_type}]")

        browserinfo = browserpool.getbrowser()
        browser = browserinfo["instance"]

        try:
            # Scrape (auto-routes to ASIN or Title scraper)
            product = self.scraper.scrape(input_value, input_type, encoding, browser, retry_count)

            # Update adaptive rate limiter
            had_captcha = product.status == "captchablocked"
            was_success = product.status == "success"
            self.ratelimiter.update_metrics(had_captcha, was_success)

            # Update proxy health
            if was_success:
                self.proxymanager.health_monitor.mark_success(browser.proxyport)
                self._reset_captcha_counter()
            elif had_captcha:
                self.proxymanager.health_monitor.mark_captcha(browser.proxyport)
                self._handle_captcha_pause()
            else:
                self.proxymanager.health_monitor.mark_failure(browser.proxyport)

            # Save product — normalize_to_utf8 is applied inside saveproduct()
            self.storagehandler.saveproduct(product)

            # Download images if successful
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
                    bg_images=bg_imgs
                )

                with self.stats_lock:
                    self.successcount += 1

                if self.checkpoint_manager:
                    self.checkpoint_manager.mark_completed(checkpoint_key)

                match_info = f" (Match: {product.title_match_score:.1f}%)" if product.title_match_score > 0 else ""
                logger.info(f"✓ SUCCESS: {product.title[:50]} ({product.imagecount} images){match_info}")

            elif product.status in ("notfound", "not_found_by_title"):
                with self.stats_lock:
                    if product.status == "not_found_by_title":
                        self.title_not_found_count += 1
                    else:
                        self.notfoundcount += 1

                if self.checkpoint_manager:
                    self.checkpoint_manager.mark_completed(checkpoint_key)  # Don't retry not found

                logger.warning(f"✗ NOT FOUND: {input_value[:50]}")

            elif product.status == "captchablocked":
                with self.stats_lock:
                    self.captchablocked += 1
                if self.checkpoint_manager:
                    self.checkpoint_manager.mark_failed(checkpoint_key)
                logger.warning(f"✗ CAPTCHA: {input_value[:50]}")

            else:
                with self.stats_lock:
                    self.failedcount += 1
                if self.checkpoint_manager:
                    self.checkpoint_manager.mark_failed(checkpoint_key)
                logger.warning(f"✗ FAILED: {product.errormessage}")

            return product

        except Exception as e:
            logger.error(f"Exception processing {input_value[:50]}: {e}")
            with self.stats_lock:
                self.failedcount += 1
            if self.checkpoint_manager:
                self.checkpoint_manager.mark_failed(checkpoint_key)
            return None
        finally:
            browserpool.releasebrowser(browserinfo)

    def _retry_failed_products(self, failed_products: List[Tuple[str, str, str]], browserpool) -> None:
        """
        Retry failed products.
        Receives only the pre-filtered list of genuinely failed products
        (built in run() via checkpoint.should_retry) — NOT the full product list.
        """
        if not RETRY_CONFIG["max_retries"] or not failed_products:
            return

        logger.info("=" * 90)
        logger.info(f"RETRY PHASE: {len(failed_products)} products")
        logger.info("=" * 90)

        for retry_attempt in range(1, RETRY_CONFIG["max_retries"] + 1):
            # Re-filter in case some were resolved by a previous retry attempt
            products_to_retry = [
                (input_value, encoding, input_type)
                for input_value, encoding, input_type in failed_products
                if self.checkpoint_manager and self.checkpoint_manager.should_retry(input_value)
            ]

            if not products_to_retry:
                logger.info(f"No products need retry attempt {retry_attempt}")
                break

            logger.info(f"Retry attempt {retry_attempt}/{RETRY_CONFIG['max_retries']}: {len(products_to_retry)} products")

            if RETRY_CONFIG["exponential_backoff"]:
                delay = RETRY_CONFIG["retry_delay_base"] * (2 ** (retry_attempt - 1))
                logger.info(f"Waiting {delay}s before retry...")
                time.sleep(delay)

            if TQDM_AVAILABLE:
                iterator = tqdm(products_to_retry, desc=f"Retry {retry_attempt}", unit="product")
            else:
                iterator = products_to_retry

            for idx, (input_value, encoding, input_type) in enumerate(iterator, 1):
                product = self._process_single_product(
                    input_value, input_type, encoding, idx, len(products_to_retry),
                    browserpool, retry_count=retry_attempt
                )

                if product:
                    with self.stats_lock:
                        self.retried_count += 1

            if self.checkpoint_manager:
                self.checkpoint_manager.save()
                logger.info(f"Checkpoint saved after retry {retry_attempt}")

    def run(self):
        logger.info("=" * 90)
        logger.info("ENHANCED AMAZON SCRAPER - WITH TITLE SEARCH".center(90))
        logger.info("=" * 90)

        # Validation
        if not self._validate_configuration():
            logger.error("Configuration validation failed. Exiting.")
            return

        logger.info(f"• Input Mode: {self.input_type.upper()}")
        logger.info(f"• Parallel Execution: {BROWSER_POOL_CONFIG.get('parallel_execution', True)}")
        logger.info(f"• Browser Pool: {self.browserpoolsize}")
        logger.info(f"• Headless Mode: {SELENIUM_CONFIG['headless']}")
        logger.info(f"• Immersive View Extraction: Enabled")
        logger.info(f"• Image Validation: {IMAGE_DOWNLOAD_CONFIG.get('validate_quality', True)}")
        logger.info(f"• Retry Logic: {RETRY_CONFIG['max_retries']} attempts")
        logger.info(f"• Checkpoint/Resume: {CHECKPOINT_CONFIG['enabled']}")
        logger.info(f"• Adaptive Rate Limiting: {ADAPTIVE_RATE_LIMIT['enabled']}")
        logger.info(f"• Text Normalization: UTF-8 output, bold/italic Unicode -> ASCII")

        if self.input_type == "title":
            from scraper_part5_title_search import TitleSearchHandler
            logger.info(f"• Fuzzy Match Threshold: {TitleSearchHandler.MATCH_THRESHOLD}%")

        self.storagehandler.initializecsv()

        try:
            products = self.inputhandler.get_products()
            total = len(products)

            if total == 0:
                logger.warning("No products found in CSV")
                return

            # Filter completed products
            if self.checkpoint_manager:
                original_count = len(products)
                products = [
                    (val, enc, typ) for val, enc, typ in products
                    if not self.checkpoint_manager.is_completed(val)
                ]
                skipped = original_count - len(products)
                if skipped > 0:
                    logger.info(f"Skipping {skipped} already completed products")
                    self.skipped_count = skipped

            if not products:
                logger.info("All products already completed!")
                return

            browser_config = {
                "headless": SELENIUM_CONFIG["headless"],
                "windowsize": SELENIUM_CONFIG.get("windowsize", "1920,1080"),
                "implicitwait": SELENIUM_CONFIG.get("implicitwait", 5),
                "pageloadtimeout": SELENIUM_CONFIG.get("pageloadtimeout", 30),
                "useragent": AntiDetectionConfig.getrandomuseragent()
            }

            with BrowserPool(
                poolsize=self.browserpoolsize,
                proxymanager=self.proxymanager,
                browserconfig=browser_config
            ) as browserpool:

                # Main scraping
                if BROWSER_POOL_CONFIG.get("parallel_execution", True):
                    logger.info(f"Starting parallel scraping with {self.browserpoolsize} threads...")

                    if TQDM_AVAILABLE:
                        with tqdm(total=len(products), desc="Scraping", unit="product") as pbar:
                            with ThreadPoolExecutor(max_workers=self.browserpoolsize) as executor:
                                futures = {}
                                for idx, (input_value, encoding, input_type) in enumerate(products, 1):
                                    future = executor.submit(
                                        self._process_single_product,
                                        input_value, input_type, encoding, idx, total, browserpool, 0
                                    )
                                    futures[future] = input_value

                                for future in as_completed(futures):
                                    try:
                                        future.result()
                                        pbar.update(1)

                                        pbar.set_postfix({
                                            'Success': self.successcount,
                                            'Failed': self.failedcount,
                                            'CAPTCHA': self.captchablocked,
                                            'Not Found': self.title_not_found_count,
                                            'Images': self.imagedownloader.stats['downloaded']
                                        })

                                        if self.checkpoint_manager and pbar.n % CHECKPOINT_CONFIG["save_interval"] == 0:
                                            self.checkpoint_manager.save()

                                    except Exception as e:
                                        logger.error(f"Thread exception: {e}")
                                        pbar.update(1)
                    else:
                        with ThreadPoolExecutor(max_workers=self.browserpoolsize) as executor:
                            futures = []
                            for idx, (input_value, encoding, input_type) in enumerate(products, 1):
                                future = executor.submit(
                                    self._process_single_product,
                                    input_value, input_type, encoding, idx, total, browserpool, 0
                                )
                                futures.append(future)

                            for future in as_completed(futures):
                                try:
                                    future.result()
                                except Exception as e:
                                    logger.error(f"Thread exception: {e}")
                else:
                    # Sequential
                    logger.info("Sequential scraping mode...")
                    if TQDM_AVAILABLE:
                        iterator = tqdm(products, desc="Scraping", unit="product")
                    else:
                        iterator = products

                    for idx, (input_value, encoding, input_type) in enumerate(iterator, 1):
                        self._process_single_product(input_value, input_type, encoding, idx, total, browserpool, 0)

                # Save checkpoint
                if self.checkpoint_manager:
                    self.checkpoint_manager.save()
                    logger.info("Final checkpoint saved")

                # FIX 3: Build the failed list here, pass only genuinely failed
                # products to _retry_failed_products instead of the full list.
                # Previously the full `products` list was passed, causing the
                # retry phase to iterate every product and pay rate-limit cost
                # for each one even if only a handful actually failed.
                if RETRY_CONFIG["max_retries"] > 0:
                    failed = [
                        (val, enc, typ) for val, enc, typ in products
                        if self.checkpoint_manager
                        and self.checkpoint_manager.should_retry(val)
                    ]
                    if failed:
                        logger.info(f"Retry phase: {len(failed)} product(s) to retry")
                        self._retry_failed_products(failed, browserpool)
                    else:
                        logger.info("Retry phase: no failed products to retry")

                # Image stats
                if IMAGE_DOWNLOAD_CONFIG["enabled"]:
                    img_stats = self.imagedownloader.stats
                    logger.info("-" * 90)
                    logger.info("IMAGE DOWNLOAD STATS".center(90))
                    logger.info(
                        f"Total: {img_stats['total_urls']} | "
                        f"Downloaded: {img_stats['downloaded']} | "
                        f"Existing/Dupes: {img_stats['skipped_existing']} | "
                        f"Validation Failed: {img_stats.get('validation_failed', 0)} | "
                        f"Failed: {img_stats['failed']}"
                    )

                # Proxy stats
                logger.info("-" * 90)
                logger.info(self.proxymanager.health_monitor.get_stats_summary())

        except KeyboardInterrupt:
            logger.info("Interrupted by user")
            if self.checkpoint_manager:
                self.checkpoint_manager.save()
                logger.info("Checkpoint saved before exit")
        except Exception as e:
            logger.error(f"Fatal error: {e}", exc_info=True)
            raise
        finally:
            self.storagehandler.finalize()
            if hasattr(self, "imagedownloader"):
                self.imagedownloader.close()

        # Final summary
        logger.info("=" * 90)
        logger.info("SCRAPING SUMMARY".center(90))
        logger.info("=" * 90)
        logger.info(f"Total Products: {total}")
        logger.info(f"Skipped (completed): {self.skipped_count}")
        logger.info(f"Processed: {total - self.skipped_count}")
        logger.info(f"Successful: {self.successcount} ({self.successcount / max(total - self.skipped_count, 1) * 100:.1f}%)")
        logger.info(f"Not Found (404): {self.notfoundcount}")
        if self.input_type == "title":
            logger.info(f"Not Found (Title Search): {self.title_not_found_count}")
        logger.info(f"CAPTCHA Blocked: {self.captchablocked}")
        logger.info(f"Other Errors: {self.failedcount}")
        logger.info(f"Retried: {self.retried_count}")
        logger.info(f"Output Files:")
        logger.info(f"  CSV: {OUTPUT_CSV_PATH}")
        logger.info(f"  JSON: {OUTPUT_JSON_PATH}")
        logger.info(f"  Image Inventory: {IMAGE_INVENTORY_CSV}")
        if self.checkpoint_manager:
            logger.info(f"  Checkpoint: {CHECKPOINT_CONFIG['checkpoint_file']}")
        logger.info("=" * 90)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Enhanced Amazon Scraper with Title Search Support")
    parser.add_argument("csvfile", nargs="?", help="CSV file with ASINs or Titles")
    parser.add_argument("--pool-size", type=int, default=None, help="Browser pool size")
    parser.add_argument("--headless", action="store_true", help="Force headless mode ON")
    parser.add_argument("--no-headless", action="store_true", help="Force headless mode OFF")
    parser.add_argument("--sequential", action="store_true", help="Disable parallel execution")
    parser.add_argument("--no-checkpoint", action="store_true", help="Disable checkpoint/resume")
    parser.add_argument("--clear-checkpoint", action="store_true", help="Clear existing checkpoint")
    parser.add_argument("--match-threshold", type=float, default=None,
                       help="Fuzzy match threshold for title search (0-100, default: 100)")
    args = parser.parse_args()

    # Apply command-line arguments
    if args.headless:
        SELENIUM_CONFIG["headless"] = True
        logger.info("Headless mode: ENABLED (from --headless flag)")
    elif args.no_headless:
        SELENIUM_CONFIG["headless"] = False
        logger.info("Headless mode: DISABLED (from --no-headless flag)")
    else:
        logger.info(f"Headless mode: {'ENABLED' if SELENIUM_CONFIG['headless'] else 'DISABLED'} (from config)")

    if args.sequential:
        BROWSER_POOL_CONFIG["parallel_execution"] = False
    if args.no_checkpoint:
        CHECKPOINT_CONFIG["enabled"] = False

    # Set match threshold if provided
    if args.match_threshold is not None:
        from scraper_part5_title_search import TitleSearchHandler
        TitleSearchHandler.MATCH_THRESHOLD = args.match_threshold
        logger.info(f"Match threshold set to: {args.match_threshold}%")

    if args.clear_checkpoint and CHECKPOINT_CONFIG["checkpoint_file"].exists():
        CHECKPOINT_CONFIG["checkpoint_file"].unlink()
        logger.info("Checkpoint cleared")

    csvpath = Path(args.csvfile) if args.csvfile else None

    if csvpath is None:
        try:
            csvpath = INPUT_CSV_CONFIG.get("filepath", INPUT_CSV_PATH)
        except (NameError, KeyError):
            csvpath = INPUT_CSV_PATH

    if not csvpath.exists():
        logger.error(f"File not found: {csvpath}")
        return

    logger.info("Configuration:")
    logger.info(f"  Input: {csvpath}")
    logger.info(f"  Browsers: {args.pool_size or BROWSER_POOL_CONFIG['poolsize']}")
    logger.info(f"  Headless: {SELENIUM_CONFIG['headless']}")
    logger.info(f"  Parallel: {not args.sequential}")
    logger.info(f"  Checkpoint: {CHECKPOINT_CONFIG['enabled']}")

    try:
        scraper = EnhancedWebDataCollector(
            inputpath=csvpath,
            browserpoolsize=args.pool_size
        )
        scraper.run()
    except KeyboardInterrupt:
        logger.info("Interrupted")
    except Exception as e:
        logger.error(f"Fatal: {e}", exc_info=True)


if __name__ == "__main__":
    main()