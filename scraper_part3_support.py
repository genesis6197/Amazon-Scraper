"""
Enhanced Amazon Scraper - Part 3: Image Download & Support Classes
File: scraper_part3_support.py

This file contains:
- DataProcessor class
- ImageDownloader class with validation (#9, #13, #18)
- ProductScraper class
- StorageHandler class (#9 - memory optimization)
- BrowserPool class

Import from Part 1 and 2:
from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation
"""

from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation


class DataProcessor:
    @staticmethod
    def cleantext(text: str) -> str:
        """
        Normalize text to clean UTF-8 using normalize_to_utf8() from part1.

        - Fixes CP1252/Latin-1 mojibake (e.g. Ã© -> é, â€™ -> ')
        - Converts Mathematical Bold/Italic Unicode to plain ASCII (𝑶𝑵𝑬 -> ONE)
        - Preserves line breaks exactly as scraped
        - No silent data loss — lone surrogates become U+FFFD
        """
        return normalize_to_utf8(text)

    @staticmethod
    def validateproductdata(product: ProductData) -> bool:
        for field in DATA_PROCESSING_CONFIG.get("validaterequiredfields", []):
            if not getattr(product, field, ""):
                return False
        return True


class ImageDownloader:
    """Enhanced with parallel downloads and validation (#9, #13, #18)"""
    def __init__(self, base_dir: Path, inventory_csv: Path):
        if DRIVE_IMAGE_BASE_DIR and Path(DRIVE_IMAGE_BASE_DIR).exists():
            self.base_dir = Path(DRIVE_IMAGE_BASE_DIR)
        else:
            self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.inventory_csv = inventory_csv
        self._inventory_file = None
        self._inventory_writer = None
        self._inventory_lock = threading.Lock()
        self.stats = {
            "total_urls": 0,
            "downloaded": 0,
            "skipped_existing": 0,
            "failed": 0,
            "validation_failed": 0,  # NEW (#18)
        }
        self.proxymanager = MultiPortISPProxyManager(MULTIPORT_ISP_CONFIG)
        self._init_inventory()

    def _init_inventory(self) -> None:
        new_file = not self.inventory_csv.exists()
        self._inventory_file = open(self.inventory_csv, "a", encoding="utf-8", newline="")
        self._inventory_writer = csv.writer(self._inventory_file)
        if new_file:
            self._inventory_writer.writerow([
                "asin", "product_title", "image_index", "variant", "source_url",
                "local_path", "file_hash", "resolution", "file_size",  # NEW: resolution, file_size
                "status", "error", "timestamp"
            ])
            self._inventory_file.flush()

    def _compute_hash(self, data: bytes) -> str:
        """Compute MD5 hash of image data for deduplication"""
        return hashlib.md5(data).hexdigest()

    def _validate_image_quality(self, image_data: bytes, url: str) -> Tuple[bool, str, Optional[Tuple[int, int]]]:
        """
        NEW: Validate image quality (#18)
        Returns: (is_valid, error_message, resolution)
        """
        if not IMAGE_DOWNLOAD_CONFIG.get("validate_quality", True):
            return True, "", None

        # Check file size
        file_size = len(image_data)
        min_size = IMAGE_DOWNLOAD_CONFIG.get("min_file_size", 10240)
        if file_size < min_size:
            return False, f"File too small: {file_size} bytes", None

        # Validate image integrity with PIL
        if PIL_AVAILABLE and IMAGE_DOWNLOAD_CONFIG.get("validate_integrity", True):
            try:
                img = Image.open(BytesIO(image_data))
                width, height = img.size

                # Check minimum resolution
                min_res = IMAGE_DOWNLOAD_CONFIG.get("min_resolution", 500)
                if width < min_res or height < min_res:
                    return False, f"Resolution too low: {width}x{height}", (width, height)

                # Verify image can be loaded
                img.verify()

                return True, "", (width, height)
            except Exception as e:
                return False, f"Image validation failed: {str(e)[:50]}", None

        return True, "", None

    def _sanitize_name(self, text: str) -> str:
        if not text:
            return "unknown"
        text = text.strip().replace("\n", " ")
        text = re.sub(r"[^\w\-]+", "_", text)
        text = re.sub(r"_+", "_", text).strip("_")
        return text[:200] or "unknown"

    def _build_filename(self, asin: str, idx: int, url_hash: str) -> str:
        """Use ASIN + index + URL hash for unique filenames"""
        ext = ".jpg"
        if ".png" in url_hash:
            ext = ".png"
        return f"{asin}_{idx:03d}_{url_hash[:8]}{ext}"

    def _log_inventory(self, asin: str, product_title: str, idx: int, variant: str,
                       url: str, local_path: Optional[Path], file_hash: str,
                       resolution: Optional[Tuple[int, int]], file_size: int,
                       status: str, error: str = "") -> None:
        if not self._inventory_writer:
            return

        res_str = f"{resolution[0]}x{resolution[1]}" if resolution else "unknown"

        with self._inventory_lock:
            self._inventory_writer.writerow([
                asin, product_title, idx, variant, url,
                str(local_path) if local_path else "",
                file_hash, res_str, file_size,
                status, (error or "")[:200], datetime.now().isoformat()
            ])
            self._inventory_file.flush()

    def _download_single(self, session: requests.Session, asin: str, product_title: str,
                         variant: str, url: str, target_dir: Path, idx: int,
                         skip_validation: bool = False) -> None:
        """Download single image with validation (#18).

        skip_validation=True bypasses min_file_size/min_resolution/integrity
        checks entirely (used for "BG" images per user request) — everything
        else (retry, dedupe-by-hash, inventory logging) behaves identically.
        """
        self.stats["total_urls"] += 1

        if not url:
            self.stats["failed"] += 1
            return

        if "m.media-amazon.com" not in url and "images-amazon.com" not in url:
            logger.info(f"[IMAGE] Skip (not Amazon CDN): {url}")
            return

        url_hash = hashlib.md5(url.encode()).hexdigest()
        filename = self._build_filename(asin, idx, url_hash)
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / filename

        if dest.exists():
            logger.debug(f"[IMAGE] Skip existing: {dest.name}")
            self.stats["skipped_existing"] += 1
            self._log_inventory(asin, product_title, idx, variant, url, dest, url_hash,
                              None, dest.stat().st_size, "exists", "")
            return

        for attempt in range(1, IMAGE_DOWNLOAD_CONFIG["max_retries"] + 1):
            try:
                resp = session.get(url, timeout=IMAGE_DOWNLOAD_CONFIG["timeout"])
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")

                image_data = resp.content
                file_hash = self._compute_hash(image_data)

                # NEW: Validate image quality (#18) — skipped entirely for BG images
                if skip_validation:
                    is_valid, error_msg, resolution = True, "", None
                else:
                    is_valid, error_msg, resolution = self._validate_image_quality(image_data, url)
                if not is_valid:
                    logger.debug(f"[IMAGE] Validation failed: {error_msg}")
                    self.stats["validation_failed"] += 1
                    self._log_inventory(asin, product_title, idx, variant, url, None,
                                      file_hash, resolution, len(image_data), "validation_failed", error_msg)
                    return

                # Check for duplicates by hash
                existing_files = list(target_dir.glob(f"{asin}_*_{file_hash[:8]}.*"))
                if existing_files:
                    logger.debug(f"[IMAGE] Duplicate image by hash: {existing_files[0].name}")
                    self.stats["skipped_existing"] += 1
                    self._log_inventory(asin, product_title, idx, variant, url, existing_files[0],
                                      file_hash, resolution, len(image_data), "duplicate", "")
                    return

                # Save image
                with open(dest, "wb") as f:
                    f.write(image_data)

                self.stats["downloaded"] += 1
                self._log_inventory(asin, product_title, idx, variant, url, dest,
                                  file_hash, resolution, len(image_data), "downloaded", "")
                logger.debug(f"[IMAGE] Saved: {dest.name} ({resolution[0]}x{resolution[1]} if resolution else 'unknown')")
                time.sleep(IMAGE_DOWNLOAD_CONFIG["per_download_delay"])
                return

            except Exception as e:
                logger.debug(f"[IMAGE] Failed attempt {attempt}: {e}")
                if attempt == IMAGE_DOWNLOAD_CONFIG["max_retries"]:
                    self.stats["failed"] += 1
                    self._log_inventory(asin, product_title, idx, variant, url, dest, "",
                                      None, 0, "failed", str(e))
                else:
                    time.sleep(IMAGE_DOWNLOAD_CONFIG["retry_delay"])

    def download_for_product(self, asin: str, product_title: str, main_image: str,
                             additional_images: List[str], proxy_port: int = None,
                             bg_images: List[str] = None) -> None:
        """Parallel image downloads (#13).

        bg_images: NEW — optional list of extra images (from the
        background-image / aplus-card-image page elements). These are
        saved into a `BG` subfolder under the product's existing image
        folder (base_dir/<ASIN>/BG/) so the existing main/additional image
        folder structure is completely untouched. Labeled "BG" in the
        inventory CSV and always run whenever IMAGE_DOWNLOAD_CONFIG is
        enabled — no min file size / min resolution validation applied.
        """
        if not IMAGE_DOWNLOAD_CONFIG["enabled"]:
            return

        target_dir = self.base_dir / asin
        bg_target_dir = target_dir / "BG"

        try:
            if proxy_port is None:
                proxy_index = 0
            else:
                proxy_index = self.proxymanager.PROXY_PORTS.index(proxy_port)

            proxy_creds = self.proxymanager.get_proxy_credentials(proxy_index)
            proxy_url = f"http://{proxy_creds['username']}:{proxy_creds['password']}@{proxy_creds['host']}:{proxy_creds['port']}"
            proxies = {"http": proxy_url, "https": proxy_url}
        except Exception as e:
            logger.error(f"[IMAGE] Proxy error for {asin}: {e}")
            return

        session = requests.Session()
        session.headers.update({"User-Agent": AntiDetectionConfig.getrandomuseragent()})
        session.proxies = proxies

        all_urls = []
        seen_hashes = set()

        if main_image:
            url_hash = hashlib.md5(main_image.encode()).hexdigest()
            if url_hash not in seen_hashes:
                seen_hashes.add(url_hash)
                all_urls.append((0, "MAIN", main_image))

        for i, img_url in enumerate(additional_images, 1):
            url_hash = hashlib.md5(img_url.encode()).hexdigest()
            if url_hash not in seen_hashes:
                seen_hashes.add(url_hash)
                all_urls.append((i, "PT", img_url))

        logger.info(f"[IMAGE] Downloading {len(all_urls)} unique images for {asin}")

        # Parallel downloads (#13)
        if IMAGE_DOWNLOAD_CONFIG.get("parallel_downloads", True) and len(all_urls) > 3:
            with ThreadPoolExecutor(max_workers=IMAGE_DOWNLOAD_CONFIG.get("max_workers", 8)) as executor:
                futures = []
                for idx, variant, url in all_urls:
                    future = executor.submit(
                        self._download_single, session, asin, product_title, variant, url, target_dir, idx
                    )
                    futures.append(future)

                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception as e:
                        logger.error(f"[IMAGE] Download thread error: {e}")
        else:
            for idx, variant, url in all_urls:
                self._download_single(session, asin, product_title, variant, url, target_dir, idx)

        # ── NEW: "BG" images (background-image / aplus-card-image) ──────
        # Completely separate from the block above: own target_dir
        # (base_dir/<ASIN>/BG/), own dedupe set, own filename indices, and
        # validation skipped entirely. Existing main/additional image
        # handling above is untouched.
        bg_images = bg_images or []
        bg_urls = []
        bg_seen_hashes = set()
        for i, img_url in enumerate(bg_images, 1):
            url_hash = hashlib.md5(img_url.encode()).hexdigest()
            if url_hash not in bg_seen_hashes:
                bg_seen_hashes.add(url_hash)
                bg_urls.append((i, "BG", img_url))

        if bg_urls:
            logger.info(f"[IMAGE] Downloading {len(bg_urls)} unique BG image(s) for {asin}")

            if IMAGE_DOWNLOAD_CONFIG.get("parallel_downloads", True) and len(bg_urls) > 3:
                with ThreadPoolExecutor(max_workers=IMAGE_DOWNLOAD_CONFIG.get("max_workers", 8)) as executor:
                    bg_futures = []
                    for idx, variant, url in bg_urls:
                        future = executor.submit(
                            self._download_single, session, asin, product_title, variant, url,
                            bg_target_dir, idx, True  # skip_validation=True
                        )
                        bg_futures.append(future)

                    for future in as_completed(bg_futures):
                        try:
                            future.result()
                        except Exception as e:
                            logger.error(f"[IMAGE] BG download thread error: {e}")
            else:
                for idx, variant, url in bg_urls:
                    self._download_single(session, asin, product_title, variant, url,
                                          bg_target_dir, idx, True)  # skip_validation=True

        session.close()

    def close(self) -> None:
        if self._inventory_file:
            self._inventory_file.close()
            self._inventory_file = None
            self._inventory_writer = None


class ProductScraper:
    def __init__(self, dataprocessor, proxymanager: MultiPortISPProxyManager):
        self.dataprocessor = dataprocessor
        self.proxymanager = proxymanager

    def buildproducturl(self, identifier: str) -> str:
        return AMAZON_CONFIG["producturltemplate"].format(identifier=identifier)

    def scrape(self, identifier: str, encoding: str, browser: BrowserAutomation, retry_count: int = 0) -> ProductData:
        """Scrape product with retry count tracking (#1)"""
        starttime = time.time()
        product = ProductData(
            identifier=identifier,
            url=self.buildproducturl(identifier),
            scrapedat=datetime.now().isoformat(),
            proxyport=browser.proxyport,
            encoding=encoding,
            retry_count=retry_count  # NEW (#1)
        )

        try:
            if not browser.navigate(product.url, maxretries=2):
                if browser.is404_page():
                    product.status = "notfound"
                    product.errormessage = "Product not found (404)"
                elif browser.iscaptcha_page():
                    product.status = "captchablocked"
                    product.errormessage = "CAPTCHA not bypassed"
                else:
                    product.status = "navigationfailed"
                    product.errormessage = "Failed to load page"
                return product

            # Smart scroll to load content (#15)
            # Fewer scrolls needed when image extraction is disabled
            scroll_count = 3 if IMAGE_DOWNLOAD_CONFIG.get("enabled", False) else 1
            browser.smart_scroll_to_load(max_scrolls=scroll_count)
            browser.driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(1)

            # Extract title
            title = browser.extracttext(AMAZON_CONFIG["selectors"]["title"], field_type="title", timeout=10)
            if not title or len(title) < 5:
                title = identifier
            product.title = self.dataprocessor.cleantext(title) if DATA_PROCESSING_CONFIG["cleantext"] else title

            # NEW: Extract images using immersive view (only if image download is enabled)
            if IMAGE_DOWNLOAD_CONFIG.get("enabled", False):
                mainimg, addimgs, imgcount = browser.extractimages(
                    AMAZON_CONFIG["selectors"]["mainimage"],
                    AMAZON_CONFIG["selectors"]["additionalimages"],
                    AMAZON_CONFIG["selectors"]["imagethumbnails"],
                    AMAZON_CONFIG["selectors"]["imagedataattrs"]
                )

                if not mainimg and imgcount == 0:
                    product.status = "failed_image_extraction"
                    product.errormessage = "Failed to extract images"
                    # Continue with other fields extraction

                product.mainimageurl = mainimg
                product.additionalimages = json.dumps(addimgs)
                product.imagecount = imgcount

                # NEW: Additive "BG" extraction from the same page — does not
                # touch mainimg/addimgs/imgcount above in any way. Always runs
                # whenever IMAGE_DOWNLOAD_CONFIG['enabled'] is True.
                try:
                    bgimgs = browser.extract_bg_aplus_images()
                except Exception as e:
                    logger.debug(f"[BG] extraction failed: {e}")
                    bgimgs = []
                product.bg_images = json.dumps(bgimgs)
            else:
                logger.debug(f"Image extraction skipped (IMAGE_DOWNLOAD_CONFIG['enabled'] = False)")
                product.mainimageurl = ""
                product.additionalimages = json.dumps([])
                product.imagecount = 0
                product.bg_images = json.dumps([])

            # NEW: Detect variants (#19)
            product.has_variants = browser.detect_variants()

            # Extract brand
            product.brand = browser.extracttext(AMAZON_CONFIG["selectors"]["brand"], field_type="brand", timeout=8)
            if DATA_PROCESSING_CONFIG["cleantext"] and product.brand:
                product.brand = self.dataprocessor.cleantext(product.brand)

            # Extract category
            cat_elem = browser.waitforelement(", ".join(AMAZON_CONFIG["selectors"]["category"]), timeout=8)
            category_text, category_tags, category_id = browser.extractcategoryinfo(cat_elem)
            product.category = category_text or ""
            product.categorytags = category_tags or ""
            product.categoryid = category_id or ""

            # Extract description
            description = browser.extracttext(
                AMAZON_CONFIG["selectors"]["description"],
                field_type="description",
                timeout=8
            )
            if not description or len(description) < 30:
                try:
                    fb = browser.driver.find_element(By.CSS_SELECTOR, "#feature-bullets")
                    lis = fb.find_elements(By.CSS_SELECTOR, "ul li span.a-list-item")
                    bullets = [li.text.strip() for li in lis if li.text.strip()]
                    if bullets:
                        description = " ".join(bullets)
                except:
                    pass

            product.description = description
            if DATA_PROCESSING_CONFIG["cleantext"] and product.description:
                product.description = self.dataprocessor.cleantext(product.description)
            if len(product.description) > DATA_PROCESSING_CONFIG["maxdescriptionlength"]:
                product.description = product.description[:DATA_PROCESSING_CONFIG["maxdescriptionlength"]] + "..."

            # Extract details
            details = browser.extract_details()

            def get_detail(name_options: List[str]) -> str:
                """Search for detail with case-insensitive matching"""
                for opt in name_options:
                    opt_lower = opt.lower()
                    for k, v in details.items():
                        k_lower = k.lower()
                        if opt_lower in k_lower:
                            logger.debug(f"Found '{opt}' -> '{k}': {v}")
                            return v
                return "N/A"

            # Extract item weight with multiple variations
            product.item_weight = get_detail([
                "item weight",
                "shipping weight",
                "product weight",
                "package weight",
                "weight"
            ])

            # If still N/A, try a more aggressive search
            if product.item_weight == "N/A":
                for k, v in details.items():
                    if "weight" in k.lower() and v != "N/A":
                        product.item_weight = v
                        logger.debug(f"Found weight via aggressive search: {k} = {v}")
                        break

            # NEW: Extract EAN/UPC with all variations and combine if both found
            ean_value = "N/A"
            upc_value = "N/A"
            gtin_value = "N/A"
            isbn_value = "N/A"

            # Search for all identifier types
            for k, v in details.items():
                k_lower = k.lower()
                if "ean" in k_lower and ean_value == "N/A":
                    ean_value = v
                elif "upc" in k_lower and upc_value == "N/A":
                    upc_value = v
                elif "gtin" in k_lower and gtin_value == "N/A":
                    gtin_value = v
                elif "isbn" in k_lower and isbn_value == "N/A":
                    isbn_value = v

            # Combine if both EAN and UPC found
            identifiers_found = []
            if ean_value != "N/A":
                identifiers_found.append(f"EAN: {ean_value}")
            if upc_value != "N/A":
                identifiers_found.append(f"UPC: {upc_value}")
            if gtin_value != "N/A" and ean_value == "N/A" and upc_value == "N/A":
                identifiers_found.append(f"GTIN: {gtin_value}")
            if isbn_value != "N/A" and not identifiers_found:
                identifiers_found.append(f"ISBN: {isbn_value}")

            product.ean_upc = ", ".join(identifiers_found) if identifiers_found else "N/A"

            product.item_weight = get_detail(["item weight", "shipping weight", "product weight"])

            if not product.brand:
                brand_val = get_detail(["brand", "brand name", "manufacturer"])
                product.brand = "" if brand_val == "N/A" else brand_val

            # NEW: Extract additional named product-detail fields from the
            # same `details` dict (already scraped by extract_details() from
            # both the main "Product information" table and the
            # "Additional Information" dropdown table - both share the same
            # prodDetTable structure). Purely additive - does not touch any
            # of the extraction/assignment logic above.
            named_detail_fields = {
                "product_dimensions": ["product dimensions"],
                "item_model_number": ["item model number", "model number"],
                "special_features": ["special features", "special feature"],
                "other_display_features": ["other display features"],
                "colour": ["colour", "color"],
                "department": ["department"],
                "manufacturer": ["manufacturer"],
                "warranty_description": ["warranty description", "warranty"],
                "compatible_devices": ["compatible devices"],
                "battery_average_life": ["battery average life", "battery life"],
                "sensor_type": ["sensor type"],
                "battery_description": ["battery description", "batteries"],
            }

            # Track which raw detail keys got consumed by a named field so the
            # catch-all below doesn't duplicate them.
            consumed_keys = set()
            for field_name, name_options in named_detail_fields.items():
                value = "N/A"
                for opt in name_options:
                    opt_lower = opt.lower()
                    for k, v in details.items():
                        if k in consumed_keys:
                            continue
                        if opt_lower in k.lower():
                            value = v
                            consumed_keys.add(k)
                            break
                    if value != "N/A":
                        break
                setattr(product, field_name, value)

            # Catch-all: any remaining label:value pairs found in the same
            # tables that aren't one of the named fields above (e.g. "Brand
            # Name", "UPC", "ASIN", "Best Sellers Rank", "Included
            # Components", "Date First Available", etc.) - nothing on the
            # page gets silently dropped.
            leftover_details = {k: v for k, v in details.items() if k not in consumed_keys}
            product.other_product_details = json.dumps(leftover_details) if leftover_details else ""

            # NEW: Extract vendor information (sold_by, ships_from)
            sold_by, ships_from = browser.extract_vendor_info()
            product.sold_by = sold_by if sold_by else ""
            product.ships_from = ships_from if ships_from else ""

            # Validate product data
            if not self.dataprocessor.validateproductdata(product):
                if product.status != "failed_image_extraction":  # Don't override image extraction failure
                    product.status = "incomplete"
                    product.errormessage = "Missing required fields"
            else:
                if product.status != "failed_image_extraction":
                    product.status = "success"

        except Exception as e:
            logger.error(f"Error scraping {identifier}: {e}")
            product.status = "error"
            product.errormessage = str(e)[:100]
        finally:
            product.responsetime = time.time() - starttime
            return product


class StorageHandler:
    """Enhanced with memory optimization (#9)"""
    def __init__(self, csvpath: Path, jsonpath: Path):
        self.csvpath = csvpath
        self.jsonpath = jsonpath
        self.csvwriter = None
        self.csvfile = None
        self.products = []  # Will be cleared periodically (#9)
        self.lock = threading.Lock()
        self.json_products = []  # Separate list for JSON

    def initializecsv(self):
        self.csvpath.parent.mkdir(parents=True, exist_ok=True)
        # utf-8-sig writes a UTF-8 BOM so Excel opens it correctly on Windows
        # without garbling accented characters or Unicode content.
        self.csvfile = open(self.csvpath, "w", encoding="utf-8-sig", newline="")
        fieldnames = [
            "identifier", "title", "brand", "sold_by", "ships_from",
            "category", "categorytags", "categoryid",
            "fullcategorypath", "description", "mainimageurl", "additionalimages",
            "imagecount", "item_weight", "ean_upc",
            "url", "scrapedat", "status", "errormessage",
            "proxyport", "responsetime", "encoding", "retry_count", "has_variants",
            "product_dimensions", "item_model_number", "special_features",
            "other_display_features", "colour", "department", "manufacturer",
            "warranty_description", "compatible_devices", "battery_average_life",
            "sensor_type", "battery_description", "other_product_details"
        ]
        self.csvwriter = csv.writer(self.csvfile)
        self.csvwriter.writerow(fieldnames)

    def saveproduct(self, product: ProductData):
        with self.lock:
            product_dict = product.todict()

            # Normalize every string field through normalize_to_utf8 once —
            # fixes mojibake, converts bold/italic Unicode, handles surrogates.
            # Line breaks are preserved. No silent data loss.
            for key, value in product_dict.items():
                if isinstance(value, str):
                    product_dict[key] = normalize_to_utf8(value)

            self.json_products.append(product_dict)

            if self.csvwriter:
                csv_row = product.tocsvrow()
                # Normalize each field in the CSV row the same way
                normalized_row = [
                    normalize_to_utf8(item) if isinstance(item, str) else item
                    for item in csv_row
                ]
                self.csvwriter.writerow(normalized_row)
                self.csvfile.flush()

            self.products.append({
                "identifier": product.identifier,
                "status": product.status,
                "imagecount": product.imagecount
            })

    def finalize(self):
        if self.csvfile:
            self.csvfile.close()

        # JSON uses plain utf-8 (no BOM — BOM is invalid in JSON)
        with open(self.jsonpath, "w", encoding="utf-8") as f:
            json.dump(self.json_products, f, indent=2, ensure_ascii=False)

        logger.info(f"Saved {len(self.json_products)} products")

        # Clear memory (#9)
        self.json_products.clear()
        self.products.clear()


class BrowserPool:
    """Supports parallel execution"""

    def __init__(self, poolsize: int, proxymanager: MultiPortISPProxyManager, browserconfig: Dict):
        self.poolsize = min(poolsize, 10)
        self.proxymanager = proxymanager
        self.browserconfig = browserconfig
        self.browsers = []
        self.currentindex = 0
        self.lock = threading.Lock()

    def initialize_pool(self):
        logger.info(f"Starting {self.poolsize} browsers...")
        for i in range(self.poolsize):
            browser = BrowserAutomation(
                proxymanager=self.proxymanager,
                proxyindex=i,
                **self.browserconfig
            )
            browser.start()
            self.browsers.append({
                "instance": browser,
                "requestscount": 0,
                "id": i,
                "port": browser.proxyport,
                "in_use": False
            })
        logger.info(f"{self.poolsize} browsers ready. Ports: {[b['port'] for b in self.browsers]}")

    def getbrowser(self):
        """Thread-safe browser acquisition"""
        with self.lock:
            if not self.browsers:
                raise RuntimeError("Pool not initialized")

            for _ in range(len(self.browsers)):
                browserinfo = self.browsers[self.currentindex]
                self.currentindex = (self.currentindex + 1) % self.poolsize

                if not browserinfo["in_use"]:
                    browserinfo["in_use"] = True
                    browserinfo["requestscount"] += 1
                    return browserinfo

            logger.debug("All browsers busy, waiting...")
            time.sleep(0.5)
            return self.getbrowser()

    def releasebrowser(self, browserinfo: Dict):
        """Mark browser as available"""
        with self.lock:
            browserinfo["in_use"] = False

    def shutdownall(self):
        for browserinfo in self.browsers:
            try:
                browserinfo["instance"].stop()
            except:
                pass
        self.browsers.clear()

    def __enter__(self):
        self.initialize_pool()
        return self

    def __exit__(self, exctype, excval, exctb):
        self.shutdownall()