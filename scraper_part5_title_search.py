"""
Enhanced Amazon Scraper - Part 5: Title-Based Search with Fuzzy Matching
File: scraper_part5_title_search.py

This file contains:
- TitleSearchHandler class - Amazon search and ASIN extraction
- CSVDetector class - Auto-detect CSV input type
- Enhanced ProductData with match_score field
- Integration with existing scraping pipeline

Import from previous parts:
from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation
"""

from scraper_part1_config import *
from scraper_part2_browser import BrowserAutomation
from urllib.parse import quote_plus
import re

try:
    from rapidfuzz import fuzz
    RAPIDFUZZ_AVAILABLE = True
except ImportError:
    RAPIDFUZZ_AVAILABLE = False
    logger.error("RapidFuzz not installed. Run: pip install rapidfuzz")
    raise ImportError("RapidFuzz is required for title-based search")


# ============================================================================
# ENHANCED PRODUCT DATA WITH MATCH SCORE
# ============================================================================

@dataclass
class EnhancedProductData(ProductData):
    """Extended ProductData with title matching score"""
    title_match_score: float = 0.0  # Fuzzy match score (0-100)
    search_title: str = ""  # Original search title from CSV
    search_method: str = "asin"  # "asin" or "title"
    
    def tocsvrow(self):
        """Override to include new fields"""
        base_row = super().tocsvrow()
        # Insert new fields after retry_count, has_variants
        return base_row + (
            str(self.title_match_score) if self.title_match_score > 0 else "",
            self.search_title,
            self.search_method
        )


# ============================================================================
# CSV TYPE DETECTION
# ============================================================================

class CSVDetector:
    """Auto-detect CSV input type (ASIN-based or Title-based)"""
    
    @staticmethod
    def detect_csv_type(csvpath: Path) -> Tuple[str, str]:
        """
        Detect CSV type by checking column headers
        
        Returns: (input_type, column_name)
            input_type: "asin" or "title"
            column_name: actual column name found
        """
        if not csvpath.exists():
            raise FileNotFoundError(f"CSV not found: {csvpath}")
        
        # Detect encoding
        encoding = CSVDetector._detect_encoding(csvpath)
        
        with open(csvpath, 'r', encoding=encoding, newline='') as f:
            reader = csv.reader(f)
            header = next(reader, None)
            
            if not header:
                raise ValueError("CSV is empty or has no header row")
            
            # Normalize headers (lowercase, strip)
            header_normalized = [col.lower().strip() for col in header]
            
            # Get column variants from config
            try:
                asin_variants = [v.lower() for v in INPUT_CSV_CONFIG.get("asin_variants", 
                    ["asin", "identifier", "product_id", "id"])]
                title_variants = [v.lower() for v in INPUT_CSV_CONFIG.get("title_variants", 
                    ["title", "product_title", "name", "product_name"])]
            except NameError:
                # Fallback if INPUT_CSV_CONFIG not defined
                asin_variants = ["asin", "identifier", "product_id", "id"]
                title_variants = ["title", "product_title", "name", "product_name"]
            
            # Check for ASIN column (priority)
            for variant in asin_variants:
                if variant in header_normalized:
                    idx = header_normalized.index(variant)
                    actual_name = header[idx]
                    logger.info(f"✓ Detected ASIN-based CSV (column: '{actual_name}')")
                    return "asin", actual_name
            
            # Check for Title column
            for variant in title_variants:
                if variant in header_normalized:
                    idx = header_normalized.index(variant)
                    actual_name = header[idx]
                    logger.info(f"✓ Detected Title-based CSV (column: '{actual_name}')")
                    return "title", actual_name
            
            # Fallback: check first column
            logger.warning(f"Could not detect CSV type from headers: {header}")
            logger.warning("Assuming first column is ASIN")
            return "asin", header[0]
    
    @staticmethod
    def _detect_encoding(filepath: Path) -> str:
        """Detect file encoding"""
        with open(filepath, 'rb') as f:
            result = chardet.detect(f.read(4096))
        return result['encoding'] or 'utf-8'


# ============================================================================
# TITLE SEARCH HANDLER
# ============================================================================

class TitleSearchHandler:
    """Handle Amazon title-based search and ASIN extraction"""
    
    # Amazon search URL template
    SEARCH_URL_TEMPLATE = "https://www.amazon.com/s?k={query}"
    
    # Match threshold (configurable via config or CLI)
    # Check if TITLE_SEARCH_CONFIG exists in config, otherwise use default
    try:
        MATCH_THRESHOLD = TITLE_SEARCH_CONFIG.get("match_threshold", 100.0)
    except NameError:
        MATCH_THRESHOLD = 100.0  # Default if config not set
    
    def __init__(self, browser: BrowserAutomation):
        self.browser = browser
    
    def search_and_extract_asin(self, title: str) -> Tuple[Optional[str], Optional[str], float]:
        """
        Search Amazon by title and extract first non-sponsored ASIN
        
        Args:
            title: Product title to search
        
        Returns:
            (asin, product_title, match_score)
            - asin: Extracted ASIN or None if not found
            - product_title: Title from product card or None
            - match_score: Fuzzy match score (0-100) or 0 if failed
        """
        if not title or len(title.strip()) < 2:
            logger.warning("Search title too short or empty")
            return None, None, 0.0
        
        try:
            # Build search URL
            encoded_title = quote_plus(title.strip())
            search_url = self.SEARCH_URL_TEMPLATE.format(query=encoded_title)
            
            logger.info(f"Searching Amazon for: '{title}'")
            logger.debug(f"Search URL: {search_url}")
            
            # Navigate to search results
            if not self.browser.navigate(search_url, maxretries=2):
                logger.error("Failed to load search results page")
                return None, None, 0.0
            
            # Wait for results to load
            time.sleep(2)
            
            # Log page title for debugging
            try:
                page_title = self.browser.driver.title
                logger.debug(f"Search page title: {page_title}")
            except:
                pass

            # Check if we're on an error page
            try:
                if "404" in self.browser.driver.title.lower() or "page not found" in self.browser.driver.page_source.lower()[:1000]:
                    logger.error("Search landed on 404 page - Amazon may have blocked the request")
                    return None, None, 0.0
            except:
                pass

            # Extract product cards from search results
            product_cards = self._extract_product_cards()

            if not product_cards:
                logger.warning("No product cards found in search results")

                # Additional debugging
                try:
                    # Check if there are ANY divs with data-asin
                    all_asins = self.browser.driver.find_elements(By.CSS_SELECTOR, "[data-asin]")
                    logger.debug(f"Found {len(all_asins)} elements with data-asin attribute")

                    # Check for common error indicators
                    page_source_sample = self.browser.driver.page_source[:2000].lower()
                    if "no results" in page_source_sample or "did you mean" in page_source_sample:
                        logger.warning("Search returned 'No results' or suggestions")
                except:
                    pass

                return None, None, 0.0

            logger.info(f"Found {len(product_cards)} non-sponsored product cards")

            # Get first non-sponsored product
            for idx, card_data in enumerate(product_cards, 1):
                asin = card_data.get("asin")
                card_title = card_data.get("title")

                if not asin or not card_title:
                    logger.debug(f"Card {idx}: Missing ASIN or title, skipping")
                    continue

                # Calculate fuzzy match score
                match_score = self._calculate_match_score(title, card_title)

                logger.info(f"Card {idx}: ASIN={asin}, Match={match_score:.1f}%, Title='{card_title[:60]}...'")

                # Check if match meets threshold
                if match_score >= self.MATCH_THRESHOLD:
                    logger.info(f"✓ Match found! ASIN={asin}, Score={match_score:.1f}%")
                    return asin, card_title, match_score
                else:
                    logger.debug(f"Match score {match_score:.1f}% below threshold {self.MATCH_THRESHOLD}%")

            # No match found
            logger.warning(f"No products matched threshold {self.MATCH_THRESHOLD}% for: '{title}'")
            return None, None, 0.0

        except Exception as e:
            logger.error(f"Error in title search: {e}")
            return None, None, 0.0

    def _extract_product_cards(self) -> List[Dict[str, str]]:
        """
        Extract non-sponsored product cards from search results

        Returns: List of dicts with 'asin' and 'title' keys
        """
        if not self.browser.driver:
            return []

        product_cards = []

        try:
            # UPDATED SELECTORS: Amazon uses multiple structures
            # Try multiple card container selectors
            card_selectors = [
                "div[data-component-type='s-search-result']",  # Grid view
                "div[data-csa-c-type='item'][data-csa-c-item-id]",  # List view (from your HTML)
                "div.s-result-item[data-asin]",  # Alternative
                "div[cel_widget_id*='SEARCH_RESULTS']",  # Widget-based (your HTML)
            ]

            cards = []
            for selector in card_selectors:
                try:
                    found_cards = self.browser.driver.find_elements(By.CSS_SELECTOR, selector)
                    if found_cards:
                        cards = found_cards
                        logger.debug(f"Found {len(cards)} cards using selector: {selector}")
                        break
                except:
                    continue

            if not cards:
                logger.warning("No product cards found with any selector")
                return []

            logger.debug(f"Processing {len(cards)} total product cards")

            for card in cards:
                try:
                    # Check if sponsored
                    if self._is_sponsored(card):
                        logger.debug("Skipping sponsored product")
                        continue

                    # Extract ASIN from data-csa-c-item-id attribute
                    # Format: "amzn1.asin.1.B01CB0UPZ6" or "amzn1.asin.B01CB0UPZ6"
                    item_id = card.get_attribute("data-csa-c-item-id")

                    # Fallback: try data-asin attribute
                    if not item_id:
                        item_id = card.get_attribute("data-asin")

                    if not item_id:
                        logger.debug("Card missing data-csa-c-item-id and data-asin")
                        continue

                    # Extract ASIN from item_id
                    asin = self._extract_asin_from_item_id(item_id)

                    if not asin:
                        logger.debug(f"Could not extract ASIN from: {item_id}")
                        continue

                    # Extract product title - UPDATED SELECTORS
                    title_selectors = [
                        "h2 a span",  # Most common
                        "h2.a-size-medium span",  # Your HTML structure
                        "h2 span.a-text-normal",
                        "h2.a-size-mini a span",
                        "h2 a",  # Fallback: get link text
                        "a.s-link-style span",  # Alternative
                    ]

                    title = None
                    for selector in title_selectors:
                        try:
                            title_elem = card.find_element(By.CSS_SELECTOR, selector)
                            title = title_elem.text.strip()
                            if title and len(title) > 3:
                                break
                        except:
                            continue

                    if not title:
                        logger.debug(f"Could not extract title for ASIN {asin}")
                        continue

                    # Add to results
                    product_cards.append({
                        "asin": asin,
                        "title": title
                    })

                    logger.debug(f"Extracted: ASIN={asin}, Title='{title[:50]}...'")

                except Exception as e:
                    logger.debug(f"Error processing card: {e}")
                    continue

        except Exception as e:
            logger.error(f"Error extracting product cards: {e}")

        return product_cards

    def _is_sponsored(self, card_element) -> bool:
        """
        Check if product card is sponsored

        IMPORTANT: Amazon's Choice, Best Seller, etc. are NOT sponsored!
        """
        try:
            card_html = card_element.get_attribute("outerHTML").lower()

            # Method 1: Check for actual "Sponsored" text (case-insensitive)
            # CRITICAL: Don't confuse "Amazon's Choice" or "Overall Pick" with sponsored
            if "sponsored" in card_html:
                # Double-check it's actually the word "sponsored", not part of another word
                # Look for the sponsored badge specifically
                try:
                    # Check for sponsored badge/label
                    sponsored_indicators = [
                        'span[data-component-type="s-sponsored-label"]',
                        '.s-sponsored-label',
                        'span.puis-label-popover-default:contains("Sponsored")',
                        'div.puis-sponsored-label-text',
                    ]

                    for indicator in sponsored_indicators:
                        try:
                            elem = card_element.find_element(By.CSS_SELECTOR, indicator)
                            elem_text = elem.text.lower()
                            if "sponsored" in elem_text:
                                logger.debug(f"Sponsored: found indicator '{elem_text}'")
                                return True
                        except:
                            continue

                    # If "sponsored" is in HTML but no sponsored badge found,
                    # it might be Amazon's Choice, Best Seller, etc.
                    # Check for these badges explicitly
                    non_sponsored_badges = [
                        "amazon's choice",
                        "overall pick",
                        "best seller",
                        "amazon's best",
                        "#1 best seller",
                    ]

                    for badge in non_sponsored_badges:
                        if badge in card_html:
                            logger.debug(f"Not sponsored: found '{badge}' badge")
                            return False

                    # If we found "sponsored" text but not in a badge, might be false positive
                    # Look for actual sponsored pattern: "Sponsored<space>"
                    import re
                    if re.search(r'\bsponsored\s', card_html):
                        logger.debug("Sponsored: found 'Sponsored ' pattern")
                        return True

                except Exception as e:
                    logger.debug(f"Error in sponsored badge check: {e}")

            # Method 2: Check data attributes for sponsored items
            item_id = card_element.get_attribute("data-csa-c-item-id") or ""
            if "sp-" in item_id.lower() or "sponsored" in item_id.lower():
                logger.debug(f"Sponsored: item_id contains 'sp-' or 'sponsored'")
                return True

            # Method 3: Check for AdId attribute (sponsored ads have this)
            ad_id = card_element.get_attribute("data-ad-id")
            if ad_id:
                logger.debug(f"Sponsored: has data-ad-id attribute")
                return True

            # Not sponsored
            return False

        except Exception as e:
            logger.debug(f"Error in _is_sponsored: {e}")
            return False  # If error, assume not sponsored (don't skip)

    def _extract_asin_from_item_id(self, item_id: str) -> Optional[str]:
        """
        Extract ASIN from data-csa-c-item-id or data-asin

        Examples:
            "amzn1.asin.1.B01CB0UPZ6" -> "B01CB0UPZ6"
            "amzn1.asin.B01CB0UPZ6" -> "B01CB0UPZ6"
            "B0C7SJFDXK" -> "B0C7SJFDXK" (direct ASIN)
        """
        if not item_id:
            return None

        # If it's already just an ASIN (10 chars, starts with B)
        if re.match(r'^B[0-9A-Z]{9}$', item_id):
            return item_id

        # Pattern: ASIN is alphanumeric, typically 10 chars starting with B
        # Extract last part after "asin"
        parts = item_id.split(".")

        for part in reversed(parts):
            # Check if looks like ASIN (B + 9 chars, or 10 alphanumeric)
            if re.match(r'^B[0-9A-Z]{9}$', part):
                return part

        # Fallback: try regex extraction anywhere in string
        asin_match = re.search(r'(B[0-9A-Z]{9})', item_id)
        if asin_match:
            return asin_match.group(1)

        logger.debug(f"Could not extract ASIN from: {item_id}")
        return None

    def _calculate_match_score(self, search_title: str, product_title: str) -> float:
        """
        Calculate fuzzy match score using RapidFuzz

        Returns: Score from 0-100
        """
        if not RAPIDFUZZ_AVAILABLE:
            logger.error("RapidFuzz not available")
            return 0.0

        # Normalize titles
        search_normalized = search_title.lower().strip()
        product_normalized = product_title.lower().strip()

        # Use token_sort_ratio for better matching (ignores word order)
        score = fuzz.token_sort_ratio(search_normalized, product_normalized)

        return float(score)


# ============================================================================
# ENHANCED INPUT HANDLER
# ============================================================================

class EnhancedInputHandler:
    """Enhanced input handler supporting both ASIN and Title inputs"""

    def __init__(self, csvpath: Optional[Path] = None):
        # Use provided path or fall back to config
        if csvpath is None:
            try:
                csvpath = INPUT_CSV_CONFIG.get("filepath", INPUT_CSV_PATH)
                logger.info(f"Using CSV path from config: {csvpath}")
            except (NameError, KeyError):
                csvpath = INPUT_CSV_PATH
                logger.info(f"Using default CSV path: {csvpath}")

        self.csvpath = csvpath

        # Check if auto-detection is enabled
        try:
            auto_detect = INPUT_CSV_CONFIG.get("auto_detect_column", True)
        except NameError:
            auto_detect = True

        if auto_detect:
            # Auto-detect column type
            self.input_type, self.column_name = CSVDetector.detect_csv_type(csvpath)
        else:
            # Use explicit column names from config
            try:
                # Check which column exists in the CSV
                encoding = self._detect_encoding(csvpath)
                with open(csvpath, 'r', encoding=encoding, newline='') as f:
                    reader = csv.DictReader(f)
                    headers = reader.fieldnames or []

                    asin_col = INPUT_CSV_CONFIG.get("asin_column", "asin")
                    title_col = INPUT_CSV_CONFIG.get("title_column", "title")

                    if asin_col in headers:
                        self.input_type = "asin"
                        self.column_name = asin_col
                        logger.info(f"✓ Using explicit ASIN column: '{asin_col}'")
                    elif title_col in headers:
                        self.input_type = "title"
                        self.column_name = title_col
                        logger.info(f"✓ Using explicit Title column: '{title_col}'")
                    else:
                        raise ValueError(
                            f"Neither '{asin_col}' nor '{title_col}' found in CSV headers: {headers}"
                        )
            except NameError:
                # Fallback to auto-detection if config not available
                self.input_type, self.column_name = CSVDetector.detect_csv_type(csvpath)

    def get_products(self) -> List[Tuple[str, str, str]]:
        """
        Read CSV and return products

        Returns: List of (identifier_or_title, encoding, input_type)
        """
        if not self.csvpath or not self.csvpath.exists():
            raise FileNotFoundError(f"CSV not found: {self.csvpath}")

        logger.info(f"Reading {self.csvpath}")
        encoding = self._detect_encoding(self.csvpath)

        products = []

        with open(self.csvpath, 'r', encoding=encoding, newline='') as f:
            reader = csv.DictReader(f)

            # Verify column exists
            if self.column_name not in reader.fieldnames:
                raise ValueError(f"Column '{self.column_name}' not found in CSV. Available: {reader.fieldnames}")

            for row_num, row in enumerate(reader, 2):
                value = row.get(self.column_name, "").strip()

                if value:
                    products.append((value, encoding, self.input_type))

        logger.info(f"Loaded {len(products)} products (type: {self.input_type})")
        return products

    @staticmethod
    def _detect_encoding(filepath: Path) -> str:
        with open(filepath, 'rb') as f:
            result = chardet.detect(f.read(4096))
        return result['encoding'] or 'utf-8'


# ============================================================================
# ENHANCED STORAGE HANDLER
# ============================================================================

class EnhancedStorageHandler:
    """Enhanced storage handler with match_score support"""

    def __init__(self, csvpath: Path, jsonpath: Path):
        self.csvpath = csvpath
        self.jsonpath = jsonpath
        self.csvwriter = None
        self.csvfile = None
        self.json_products = []
        self.lock = threading.Lock()

    def initializecsv(self):
        self.csvpath.parent.mkdir(parents=True, exist_ok=True)
        # utf-8-sig writes UTF-8 BOM so Excel opens correctly on Windows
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
            "sensor_type", "battery_description", "other_product_details",
            "title_match_score", "search_title", "search_method"
        ]

        self.csvwriter = csv.writer(self.csvfile)
        self.csvwriter.writerow(fieldnames)

    def saveproduct(self, product: EnhancedProductData):
        with self.lock:
            product_dict = product.todict()

            # Normalize every string field — fixes mojibake, converts bold/italic
            # Unicode to plain ASCII, handles surrogates. No silent data loss.
            for key, value in product_dict.items():
                if isinstance(value, str):
                    product_dict[key] = normalize_to_utf8(value)

            self.json_products.append(product_dict)

            if self.csvwriter:
                csv_row = product.tocsvrow()
                normalized_row = [
                    normalize_to_utf8(item) if isinstance(item, str) else item
                    for item in csv_row
                ]
                self.csvwriter.writerow(normalized_row)
                self.csvfile.flush()

    def finalize(self):
        if self.csvfile:
            self.csvfile.close()

        # JSON uses plain utf-8 (no BOM — BOM is invalid in JSON)
        with open(self.jsonpath, "w", encoding="utf-8") as f:
            json.dump(self.json_products, f, indent=2, ensure_ascii=False)

        logger.info(f"Saved {len(self.json_products)} products")
        self.json_products.clear()


# ============================================================================
# ENHANCED PRODUCT SCRAPER
# ============================================================================

class EnhancedProductScraper:
    """Enhanced scraper supporting both ASIN and Title-based search"""

    def __init__(self, dataprocessor, proxymanager: MultiPortISPProxyManager):
        self.dataprocessor = dataprocessor
        self.proxymanager = proxymanager

    def scrape_by_asin(self, identifier: str, encoding: str, browser: BrowserAutomation,
                       retry_count: int = 0) -> EnhancedProductData:
        """Scrape product by ASIN (existing logic)"""
        from scraper_part3_support import ProductScraper

        # Use original scraper
        original_scraper = ProductScraper(self.dataprocessor, self.proxymanager)
        original_product = original_scraper.scrape(identifier, encoding, browser, retry_count)

        # Convert to EnhancedProductData
        enhanced = EnhancedProductData(**original_product.todict())
        enhanced.search_method = "asin"
        enhanced.search_title = ""
        enhanced.title_match_score = 0.0

        return enhanced

    def scrape_by_title(self, title: str, encoding: str, browser: BrowserAutomation,
                        retry_count: int = 0) -> EnhancedProductData:
        """
        Scrape product by searching for title

        Workflow:
        1. Search Amazon with title
        2. Extract first non-sponsored ASIN
        3. Verify fuzzy match (100% threshold)
        4. If match -> scrape product page
        5. If no match -> return N/A product
        """
        starttime = time.time()

        # Create title search handler
        search_handler = TitleSearchHandler(browser)

        # Search and extract ASIN
        asin, product_title, match_score = search_handler.search_and_extract_asin(title)

        if not asin:
            # Failed to find matching product
            logger.warning(f"Failed to find ASIN for title: '{title}'")

            # Create N/A product
            product = EnhancedProductData(
                identifier="N/A",
                title="N/A",
                brand="N/A",
                sold_by="N/A",
                ships_from="N/A",
                category="N/A",
                categorytags="N/A",
                categoryid="N/A",
                fullcategorypath="N/A",
                description="N/A",
                mainimageurl="N/A",
                additionalimages="N/A",
                imagecount=0,
                item_weight="N/A",
                ean_upc="N/A",
                url="N/A",
                scrapedat=datetime.now().isoformat(),
                status="not_found_by_title",
                errormessage=f"No product found matching title with {TitleSearchHandler.MATCH_THRESHOLD}% threshold",
                proxyport=browser.proxyport,
                responsetime=time.time() - starttime,
                encoding=encoding,
                retry_count=retry_count,
                has_variants=False,
                title_match_score=0.0,
                search_title=title,
                search_method="title"
            )

            return product

        # Found ASIN - now scrape product page
        logger.info(f"Found ASIN {asin} for title '{title}' (match: {match_score:.1f}%)")

        # Scrape using ASIN
        product = self.scrape_by_asin(asin, encoding, browser, retry_count)

        # Update with search metadata
        product.search_title = title
        product.search_method = "title"
        product.title_match_score = match_score

        return product

    def scrape(self, input_value: str, input_type: str, encoding: str,
               browser: BrowserAutomation, retry_count: int = 0) -> EnhancedProductData:
        """
        Main entry point - routes to ASIN or Title scraper

        Args:
            input_value: ASIN or Title
            input_type: "asin" or "title"
            encoding: File encoding
            browser: Browser instance
            retry_count: Retry attempt number
        """
        if input_type == "title":
            return self.scrape_by_title(input_value, encoding, browser, retry_count)
        else:
            return self.scrape_by_asin(input_value, encoding, browser, retry_count)