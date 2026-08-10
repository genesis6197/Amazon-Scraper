"""
Enhanced Amazon Scraper - Part 2: Browser Automation & Image Extraction
File: scraper_part2_browser.py

This file contains:
- BrowserAutomation class with enhanced anti-detection (#14)
- NEW: Immersive view image extraction (main feature)
- NEW: Smart scrolling for lazy-loaded content (#15)
- NEW: Variant detection (#19)
- Image validation (#18)

Import from Part 1:
from scraper_part1_config import *
"""

from scraper_part1_config import *


class BrowserAutomation:
    def __init__(self, proxymanager: MultiPortISPProxyManager, proxyindex: int = 0, **kwargs):
        self.proxymanager = proxymanager
        self.proxyindex = proxyindex
        self.headless = kwargs.get("headless", True)
        self.windowsize = kwargs.get("windowsize", AntiDetectionConfig.getrandomscreensize())
        self.useragent = kwargs.get("useragent", AntiDetectionConfig.getrandomuseragent())
        self.implicitwait = kwargs.get("implicitwait", 5)
        self.pageloadtimeout = kwargs.get("pageloadtimeout", 30)
        self.driver = None
        self.relay_server = None
        self.local_port = proxymanager.get_local_relay_port(proxyindex)
        self.proxyport = 0
        self.timezone = AntiDetectionConfig.getrandomtimezone()  # NEW (#14)

        creds = proxymanager.get_proxy_credentials(proxyindex)
        self.proxyport = creds["port"]

    def start(self):
        """Start browser with enhanced anti-detection (#14)"""
        if self.driver is None:
            options = ChromeOptions()

            if self.headless:
                options.add_argument("--headless=new")
                options.add_argument("--disable-gpu")
                options.add_argument("--no-sandbox")
                options.add_argument("--disable-dev-shm-usage")
                options.add_argument("--disable-blink-features=AutomationControlled")

            if isinstance(self.windowsize, str):
                options.add_argument(f"--window-size={self.windowsize}")
            else:
                options.add_argument(f"--window-size={self.windowsize[0]},{self.windowsize[1]}")

            options.add_experimental_option("excludeSwitches", ["enable-automation"])
            options.add_experimental_option('useAutomationExtension', False)
            options.add_argument(f"--user-agent={self.useragent}")
            options.add_argument("--disable-logging")
            options.add_argument("--log-level=3")
            options.add_argument("--disable-web-security")
            options.add_argument("--disable-extensions-except")
            options.add_argument("--disable-plugins")
            options.page_load_strategy = 'eager'

            creds = self.proxymanager.get_proxy_credentials(self.proxyindex)
            try:
                # Same method as helium_10.py: a local pure-Python CONNECT
                # relay injects Proxy-Authorization and forwards to the
                # upstream Oxylabs proxy. Chrome only ever talks to
                # 127.0.0.1:{local_port} via --proxy-server, so there is no
                # extension involved and no path to a direct connection.
                self.relay_server = start_local_relay_proxy(
                    local_port=self.local_port,
                    upstream_host=creds["host"],
                    upstream_port=creds["port"],
                    user=creds["username"],
                    passwd=creds["password"],
                )
                options.add_argument(f"--proxy-server=http://127.0.0.1:{self.local_port}")
                options.add_argument("--ignore-certificate-errors")
                logger.debug(f"Browser {self.proxyindex + 1} → local relay 127.0.0.1:{self.local_port} → upstream port {creds['port']}")
            except Exception as e:
                logger.error(f"PROXY RELAY FAILED: {e}")
                raise RuntimeError(f"Proxy setup failed - port {creds['port']}")

            self.driver = webdriver.Chrome(options=options)
            self.driver.implicitly_wait(self.implicitwait)
            self.driver.set_page_load_timeout(self.pageloadtimeout)

            # Enhanced anti-detection scripts (#14)
            self._inject_anti_detection_scripts()

    def _inject_anti_detection_scripts(self):
        """Inject advanced anti-detection JavaScript (#14)"""
        anti_detection_script = """
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
            Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
            window.chrome = {runtime: {}};
            Object.defineProperty(navigator, 'permissions', {get: () => ({query: () => Promise.resolve({state: 'granted'})})});
        """

        if ADVANCED_ANTI_DETECTION.get("randomize_canvas", True):
            anti_detection_script += """
                const originalToDataURL = HTMLCanvasElement.prototype.toDataURL;
                HTMLCanvasElement.prototype.toDataURL = function(type) {
                    const shift = Math.random() * 0.0000001;
                    const context = this.getContext('2d');
                    if (context) {
                        const imageData = context.getImageData(0, 0, this.width, this.height);
                        for (let i = 0; i < imageData.data.length; i++) {
                            imageData.data[i] = imageData.data[i] + shift;
                        }
                        context.putImageData(imageData, 0, 0);
                    }
                    return originalToDataURL.apply(this, arguments);
                };
            """

        if ADVANCED_ANTI_DETECTION.get("randomize_webgl", True):
            anti_detection_script += """
                const getParameter = WebGLRenderingContext.prototype.getParameter;
                WebGLRenderingContext.prototype.getParameter = function(parameter) {
                    if (parameter === 37445) {
                        return 'Intel Inc.';
                    }
                    if (parameter === 37446) {
                        return 'Intel Iris OpenGL Engine';
                    }
                    return getParameter.apply(this, arguments);
                };
            """

        self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': anti_detection_script})

        # Set timezone (#14)
        if ADVANCED_ANTI_DETECTION.get("randomize_timezone", True):
            self.driver.execute_cdp_cmd('Emulation.setTimezoneOverride', {'timezoneId': self.timezone})

    def stop(self):
        if self.driver:
            try:
                self.driver.quit()
            except:
                pass
            self.driver = None
        if self.relay_server:
            try:
                self.relay_server.shutdown()
                self.relay_server.server_close()
            except:
                pass
            self.relay_server = None

    def iscaptcha_page(self) -> bool:
        try:
            captchaform = self.driver.find_elements(By.CSS_SELECTOR, "form[action*='errors/validateCaptcha']")
            if captchaform:
                return True
            currenturl = self.driver.current_url
            if "errors/validateCaptcha" in currenturl or "api/captcha" in currenturl:
                return True
            return False
        except:
            return False

    def is404_page(self) -> bool:
        try:
            title = self.driver.title.lower()
            if title.startswith("404") or "page not found" in title:
                return True
            pagetext = self.driver.page_source.lower()
            strict404indicators = [
                "page you requested cannot be found",
                "looking for something",
                "dogs of amazon"
            ]
            if any(indicator in pagetext for indicator in strict404indicators):
                return True
            try:
                titleelement = self.driver.find_element(By.CSS_SELECTOR, "#productTitle")
                if titleelement and titleelement.text.strip():
                    return False
            except:
                pass
            return False
        except:
            return False

    def handlecaptcha(self) -> bool:
        """Enhanced CAPTCHA handling (#3)"""
        if not self.iscaptcha_page():
            return True
        logger.warning("CAPTCHA detected - attempting bypass...")

        # Mark CAPTCHA for this proxy
        self.proxymanager.health_monitor.mark_captcha(self.proxyport)

        try:
            time.sleep(2)
            captchaselectors = ["button[type='submit']", "button[alt='Continue']", "input[type='submit']"]
            for selector in captchaselectors:
                try:
                    button = self.driver.find_element(By.CSS_SELECTOR, selector)
                    self.driver.execute_script("arguments[0].click();", button)
                    time.sleep(3)
                    if not self.iscaptcha_page():
                        logger.info("CAPTCHA bypassed")
                        return True
                except:
                    continue
            return False
        except:
            return False

    def navigate(self, url: str, maxretries: int = 2) -> bool:
        if not self.driver:
            self.start()

        for attempt in range(maxretries):
            try:
                self.driver.get(url)
                time.sleep(1)

                if self.is404_page():
                    logger.warning("404 detected")
                    return False

                if self.iscaptcha_page():
                    if not self.handlecaptcha():
                        if attempt < maxretries - 1:
                            time.sleep(random.uniform(2, 4))
                            continue
                        return False
                return True
            except TimeoutException:
                logger.warning(f"Timeout (attempt {attempt + 1})")
            except Exception as e:
                logger.error(f"Navigation error: {e}")
            if attempt < maxretries - 1:
                time.sleep(1)
        return False

    def waitforelement(self, selector: str, timeout: int = 10) -> Optional[Any]:
        if not self.driver:
            return None
        try:
            return WebDriverWait(self.driver, timeout).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, selector))
            )
        except:
            return None

    def smart_scroll_to_load(self, max_scrolls: int = 5) -> None:
        """NEW: Smart scrolling for lazy-loaded content (#15)"""
        if not self.driver:
            return

        try:
            last_height = self.driver.execute_script("return document.body.scrollHeight")

            for i in range(max_scrolls):
                # Scroll incrementally
                scroll_position = (i + 1) * (last_height / max_scrolls)
                self.driver.execute_script(f"window.scrollTo(0, {scroll_position});")
                time.sleep(0.5)

                # Check if new content loaded
                new_height = self.driver.execute_script("return document.body.scrollHeight")
                if new_height > last_height:
                    last_height = new_height
                    logger.debug(f"New content loaded at scroll {i+1}")

            # Scroll back to top
            self.driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(0.3)
        except Exception as e:
            logger.debug(f"Smart scroll error: {e}")

    def extracttext(self, selectors: List[str], field_type: str = "generic", timeout: int = 10,
                    default: str = "") -> str:
        """Extract text with minimal scrolling - IMPROVED for full description and encoding"""
        if not self.driver:
            return default

        if field_type in ["title", "brand"]:
            try:
                self.driver.execute_script("window.scrollTo(0, 0);")
                time.sleep(0.3)  # Reduced from 0.5s
            except:
                pass
        elif field_type == "description":
            try:
                # Scroll to description area
                self.driver.execute_script("window.scrollTo(0, 800);")
                time.sleep(0.5)  # Reduced from 1s
            except:
                pass

        for selector in selectors:
            try:
                element = WebDriverWait(self.driver, timeout).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, selector))
                )

                # IMPROVED: For descriptions, get ALL text, not just first line
                if field_type == "description":
                    all_text_parts = []

                    # Method 1: Try to get all bullet points individually
                    try:
                        # Find the container
                        bullets_container = element

                        # Try multiple bullet selectors
                        bullet_selectors = [
                            "li span.a-list-item",
                            "li",
                            "ul li",
                            ".a-unordered-list li",
                            "span.a-list-item"
                        ]

                        bullet_elements = []
                        for bullet_sel in bullet_selectors:
                            bullet_elements = bullets_container.find_elements(By.CSS_SELECTOR, bullet_sel)
                            if bullet_elements:
                                logger.debug(f"Found bullets with: {bullet_sel}")
                                break

                        if bullet_elements:
                            for bullet_elem in bullet_elements:
                                # Get text using multiple methods
                                bullet_text = ""
                                try:
                                    # Try innerText first (most complete)
                                    bullet_text = bullet_elem.get_attribute("innerText") or ""
                                except:
                                    pass

                                if not bullet_text:
                                    try:
                                        bullet_text = bullet_elem.get_attribute("textContent") or ""
                                    except:
                                        pass

                                if not bullet_text:
                                    try:
                                        bullet_text = bullet_elem.text or ""
                                    except:
                                        pass

                                bullet_text = bullet_text.strip()

                                # Clean up the text and fix encoding
                                if bullet_text and len(bullet_text) > 3:
                                    # Remove extra whitespace
                                    bullet_text = re.sub(r'\s+', ' ', bullet_text)

                                    # CRITICAL: Fix broken UTF-8 encoding with ftfy
                                    if FTFY_AVAILABLE:
                                        try:
                                            bullet_text = ftfy.fix_text(bullet_text)
                                        except:
                                            pass

                                    # Additional UTF-8 normalization
                                    try:
                                        bullet_text = bullet_text.encode('utf-8', errors='ignore').decode('utf-8', errors='ignore')
                                    except:
                                        pass

                                    all_text_parts.append(bullet_text)

                            if all_text_parts:
                                full_text = " | ".join(all_text_parts)
                                logger.debug(f"Extracted {len(all_text_parts)} bullet points ({len(full_text)} chars)")
                                return full_text[:2000]
                    except Exception as e:
                        logger.debug(f"Bullet extraction error: {e}")

                    # Method 2: Get all text from container using innerText
                    try:
                        full_text = element.get_attribute("innerText") or ""
                        if not full_text:
                            full_text = element.get_attribute("textContent") or ""
                        if not full_text:
                            full_text = element.text or ""

                        full_text = full_text.strip()

                        if full_text and len(full_text) > 10:
                            # Clean up
                            full_text = re.sub(r'\s+', ' ', full_text)

                            # CRITICAL: Fix broken UTF-8 encoding with ftfy
                            if FTFY_AVAILABLE:
                                try:
                                    full_text = ftfy.fix_text(full_text)
                                except:
                                    pass

                            # Additional normalization
                            try:
                                full_text = full_text.encode('utf-8', errors='ignore').decode('utf-8', errors='ignore')
                            except:
                                pass

                            logger.debug(f"Extracted full description ({len(full_text)} chars)")
                            return full_text[:2000]
                    except Exception as e:
                        logger.debug(f"Full text extraction error: {e}")

                # For non-description fields, get text normally with encoding fix
                text = ""
                try:
                    text = element.get_attribute("innerText") or element.get_attribute("textContent") or element.text or ""
                except:
                    try:
                        text = element.text or ""
                    except:
                        pass

                text = text.strip()

                if text and len(text) > 2:
                    # CRITICAL: Fix broken UTF-8 encoding with ftfy
                    if FTFY_AVAILABLE:
                        try:
                            text = ftfy.fix_text(text)
                        except:
                            pass

                    # Additional normalization
                    try:
                        text = text.encode('utf-8', errors='ignore').decode('utf-8', errors='ignore')
                    except:
                        pass

                    return text[:2000]
            except Exception as e:
                logger.debug(f"Extract text error for selector {selector}: {e}")
                continue

        return default

    def extractimages_immersive_view(self) -> Tuple[str, List[str], int]:
        """
        NEW: Extract images using immersive view (main feature)
        OPTIMIZED: Faster extraction with reduced wait times

        Process:
        1. Click main product image to open immersive view
        2. Count thumbnails (ivImage_0, ivImage_1, etc.)
        3. Click each thumbnail sequentially
        4. Wait for large image to update
        5. Extract high-res URL
        6. Close immersive view

        Returns: (main_image_url, all_image_urls, count)
        """
        if not self.driver:
            return "", [], 0

        try:
            # OPTIMIZED: Reduced scroll wait times
            self.smart_scroll_to_load(max_scrolls=2)  # Reduced from 3
            self.driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(1)  # Reduced from 2s

            # Step 1: Find main image trigger
            selectors = [
                # Amazon's own instrumentation marks the exact click target
                # with this data attribute - present on the <li> for EVERY
                # main-view item (item0, item1, item2...), regardless of
                # whether that item renders an <img> (item0) or a
                # lazy-loaded background-image <div> (item1+).
                "li[data-csa-c-action*='click-to-open-iv']",
                "#imgTagWrapperId",
                "div.imgTagWrapper[role='button']",
                "#landingImage",
                "#main-image-container img",
                "img.a-dynamic-image",
                # desktop-media-mainView markup variant
                "li[data-csa-c-media-block-entity='primaryView'] #imgTagWrapperId",
                "ul.desktop-media-mainView #imgTagWrapperId",
                "li.image.item.variant-MAIN .imgTagWrapper",
                "img.media-block-image-tag"
            ]
            main_image_element = None

            for selector in selectors:
                try:
                    elements = self.driver.find_elements(By.CSS_SELECTOR, selector)
                    if not elements:
                        continue
                    # On the desktop-media-mainView carousel, several <li>
                    # items can match "click-to-open-iv" - clicking the
                    # CURRENTLY SELECTED tile (class "selected", normally
                    # item0/"variant-MAIN") opens IV directly, so prefer it
                    # over just taking the first match.
                    selected = [el for el in elements if "selected" in (el.get_attribute("class") or "")]
                    main_image_element = selected[0] if selected else elements[0]
                    logger.debug(f"Found main image with selector: {selector}")
                    break
                except:
                    continue

            if not main_image_element:
                logger.warning("Main image trigger not found - no images extracted (fallback removed)")
                return "", [], 0

            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", main_image_element)
            time.sleep(0.5)

            # Step 2: Click the main image to open immersive view
            try:
                ActionChains(self.driver).move_to_element(main_image_element).click().perform()
                logger.debug("Clicked main image")
            except Exception as e:
                logger.warning(f"Failed to click main image: {e} (fallback removed)")
                return "", [], 0

            # Step 3: Wait 1-2s for immersive view to load
            time.sleep(1.5)

            overlay_selectors = [
                "#ivMain",
                "#ivImageOverlay",
                "#imageBlockThumbs",
                "#ivLargeImage",
                "div#ivLargeImage",
                "#imageBlock_feature_div #ivLargeImage",
                "div.ivLargeImage"
            ]

            def _find_overlay_element():
                # FIXED: find_element() matches hidden elements too. Amazon
                # ships hidden placeholder/template nodes with these same
                # ids/classes in the DOM at all times (e.g. the
                # auiImmersiveViewDiv container shown in the page source,
                # class="a-hidden"), even on products where IV never
                # actually opens. Without an is_displayed() check, this
                # would report the overlay as "found" on every product,
                # skip the static fallback, and then try to extract images
                # from an overlay that's empty/hidden - producing junk or
                # no downloadable URLs while still logging a "found" count.
                for sel in overlay_selectors:
                    try:
                        els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                        for el in els:
                            if el.is_displayed():
                                return el
                    except:
                        continue
                return None

            overlay_element = _find_overlay_element()

            if not overlay_element:
                # NEW: Some products never populate the immersive view modal
                # at all (auiImmersiveViewDiv stays empty even though the
                # click registers fine) - Amazon simply doesn't offer IV for
                # every ASIN. Rather than fail, fall back to reading the
                # full-res URLs straight off the static desktop-media-mainView
                # carousel, which already carries every image's data-old-hires
                # URL in the DOM without needing IV to open at all.
                logger.warning("Immersive view overlay did not appear - trying static main-view fallback")
                fallback_urls = self._extract_static_mainview_images()
                if fallback_urls:
                    logger.info(f"✓ Extracted {len(fallback_urls)} images from static main-view list (no IV)")
                    return fallback_urls[0], fallback_urls, len(fallback_urls)
                logger.warning("Static main-view fallback found no images either - no images extracted")
                return "", [], 0

            # Step 3: Find all thumbnails - IMPROVED, scoped to the overlay
            time.sleep(0.5)  # Reduced from 1s
            thumbnail_selectors = [
                "div.ivThumb[id^='ivImage_']",
                "#ivThumbs div.ivThumb",
                "div[id*='ivImage']"
            ]

            thumbnails = []
            thumb_selector = None
            for thumb_sel in thumbnail_selectors:
                # FIXED: same hidden-element issue as the overlay check -
                # filter to visible thumbnails only, otherwise a hidden
                # template thumbnail can be counted as real.
                candidates = overlay_element.find_elements(By.CSS_SELECTOR, thumb_sel)
                thumbnails = [t for t in candidates if t.is_displayed()]
                if thumbnails:
                    thumb_selector = thumb_sel
                    logger.debug(f"Found thumbnails with: {thumb_sel}")
                    break

            if not thumbnails:
                logger.warning("No thumbnails found in immersive view - extracting current image")
                # Try to get at least the currently displayed image.
                # overlay_element may itself BE #ivLargeImage (single-image
                # products, no thumbnail strip) OR a wider wrapper that
                # contains #ivLargeImage as a descendant - try both shapes.
                try:
                    single_image_selectors = [
                        "#ivLargeImage img.fullscreen",
                        "#ivLargeImage img",
                        "img.fullscreen",
                        "img",
                    ]
                    image_url = None
                    for sel in single_image_selectors:
                        try:
                            # FIXED: require the element to actually be
                            # visible before trusting its src - a broad
                            # selector like plain "img" can otherwise match
                            # a hidden decorative/icon image inside the
                            # overlay wrapper instead of the real product image.
                            candidates = overlay_element.find_elements(By.CSS_SELECTOR, sel)
                            large_image = next((c for c in candidates if c.is_displayed()), None)
                            if large_image:
                                image_url = large_image.get_attribute("src")
                                if image_url:
                                    break
                        except:
                            continue
                    self._close_immersive_view()
                    if image_url:
                        logger.info(f"Extracted 1 image from immersive view (no thumbnails)")
                        return image_url, [image_url], 1
                except:
                    pass
                self._close_immersive_view()
                # NEW: still fall back to the static main-view list rather
                # than failing outright, in case the "overlay" we detected
                # was real but genuinely has no usable image inside it.
                logger.warning("No usable image found in immersive view - trying static main-view fallback")
                fallback_urls = self._extract_static_mainview_images()
                if fallback_urls:
                    logger.info(f"✓ Extracted {len(fallback_urls)} images from static main-view list (no IV)")
                    return fallback_urls[0], fallback_urls, len(fallback_urls)
                logger.warning("No thumbnails and no current image found - no images extracted (fallback removed)")
                return "", [], 0

            thumbnail_count = len(thumbnails)
            logger.info(f"Found {thumbnail_count} thumbnails in immersive view")

            # Step 4: Extract images by clicking each thumbnail - IMPROVED & OPTIMIZED
            all_image_urls = []
            seen_urls = set()

            # Same dual-shape reasoning as above: try the nested-wrapper form
            # first, then fall back to overlay_element being #ivLargeImage itself.
            large_image_selectors = [
                "#ivLargeImage img.fullscreen",
                "#ivLargeImage img",
                "div#ivLargeImage img",
                "img.fullscreen",
                "img",
            ]

            for idx in range(thumbnail_count):
                try:
                    # Re-find thumbnails to avoid stale element reference —
                    # scoped to the overlay, with a fresh overlay lookup as
                    # a safety net in case the overlay element itself went
                    # stale (e.g. DOM re-render) between clicks.
                    time.sleep(0.2)  # Reduced from 0.3s
                    try:
                        thumbnails = overlay_element.find_elements(By.CSS_SELECTOR, thumb_selector)
                    except Exception:
                        overlay_element = _find_overlay_element() or overlay_element
                        thumbnails = overlay_element.find_elements(By.CSS_SELECTOR, thumb_selector)
                    if idx >= len(thumbnails):
                        logger.debug(f"Thumbnail {idx} not found (re-query)")
                        break

                    thumbnail = thumbnails[idx]

                    # IMPROVED: Click thumbnail with multiple methods
                    try:
                        self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", thumbnail)
                        time.sleep(0.1)  # Reduced from 0.2s

                        # Try JS click first
                        try:
                            self.driver.execute_script("arguments[0].click();", thumbnail)
                        except:
                            # Fallback to ActionChains
                            ActionChains(self.driver).move_to_element(thumbnail).click().perform()

                        logger.debug(f"Clicked thumbnail {idx}/{thumbnail_count}")
                    except Exception as e:
                        logger.debug(f"Failed to click thumbnail {idx}: {e}")
                        continue

                    # OPTIMIZED: Wait for large image to update
                    time.sleep(0.8)  # Reduced from 1.2s

                    # Extract large image URL - try multiple selectors, scoped to the overlay
                    image_url = None
                    for large_selector in large_image_selectors:
                        try:
                            large_image = overlay_element.find_element(By.CSS_SELECTOR, large_selector)
                            image_url = large_image.get_attribute("src")
                            if image_url:
                                break
                        except:
                            continue

                    if image_url and image_url not in seen_urls:
                        # NEW: filter removed per user request — keep every
                        # unique image URL found in immersive view, no
                        # pattern/quality gate.
                        seen_urls.add(image_url)
                        all_image_urls.append(image_url)
                        logger.debug(f"✓ Extracted image {len(all_image_urls)}/{thumbnail_count}: {image_url[:80]}...")
                    else:
                        logger.debug(f"No new image URL from thumbnail {idx}")

                except Exception as e:
                    logger.debug(f"Error processing thumbnail {idx}: {e}")
                    continue

            # Step 5: Close immersive view
            self._close_immersive_view()

            if all_image_urls:
                logger.info(f"✓ Successfully extracted {len(all_image_urls)} unique images via immersive view")
                return all_image_urls[0], all_image_urls, len(all_image_urls)
            else:
                logger.warning("No images extracted from immersive view (fallback removed)")
                return "", [], 0

        except Exception as e:
            logger.error(f"Immersive view extraction failed: {e}")
            self._close_immersive_view()
            return "", [], 0

    def _extract_static_mainview_images(self) -> List[str]:
        """
        NEW: Fallback for products where immersive view never opens (the
        auiImmersiveViewDiv modal stays empty - Amazon doesn't offer IV for
        every ASIN). The desktop-media-mainView carousel already carries
        each item's full-resolution URL directly in the DOM via
        data-old-hires - present on the <img> for item0 (the selected/
        landing image) and on the lazy-loaded <div class="a-image-wrapper">
        for the remaining items (item1, item2, ...). No click or overlay
        is needed to read these; they're on the page as soon as it loads.

        Returns: list of full-res image URLs, item0/selected first.
        """
        urls = []
        seen = set()
        try:
            # NEW: scoped strictly to data-csa-c-action="mediaBlock-primaryView-mainView-click-to-open-iv"
            # (exact match, not just data-block-entity='primaryView') so this
            # can never pick up unrelated _SL1200_/_SL1500_ images elsewhere
            # on the page (A+ content, related products, etc) that happen to
            # also carry data-old-hires.
            items = self.driver.find_elements(
                By.CSS_SELECTOR,
                "ul.desktop-media-mainView li[data-csa-c-action='mediaBlock-primaryView-mainView-click-to-open-iv']"
            )
            if not items:
                return []

            # Put the selected/landing item first so it becomes mainimageurl.
            selected = [el for el in items if "selected" in (el.get_attribute("class") or "")]
            ordered = selected + [el for el in items if el not in selected]

            for item in ordered:
                try:
                    hires_el = item.find_element(By.CSS_SELECTOR, "[data-old-hires]")
                    url = hires_el.get_attribute("data-old-hires")
                    if url and url not in seen:
                        seen.add(url)
                        urls.append(url)
                except:
                    continue
        except Exception as e:
            logger.debug(f"Static main-view fallback failed: {e}")

        return urls

    def _close_immersive_view(self):
        """Close the immersive view overlay"""
        try:
            # Try ESC key first
            from selenium.webdriver.common.keys import Keys
            body = self.driver.find_element(By.TAG_NAME, "body")
            body.send_keys(Keys.ESCAPE)
            time.sleep(0.5)
            logger.debug("Closed immersive view with ESC")
        except:
            # Try close button
            try:
                close_selector = AMAZON_CONFIG["selectors"]["immersive_view"]["close_button"]
                close_btn = self.driver.find_element(By.CSS_SELECTOR, close_selector)
                self.driver.execute_script("arguments[0].click();", close_btn)
                time.sleep(0.5)
                logger.debug("Closed immersive view with button")
            except:
                logger.debug("Could not close immersive view")

    def extractimages(self, mainselectors: List[str], additionalselectors: List[str],
                      thumbnailselectors: List[str], dataattrselectors: List[str]) -> Tuple[str, List[str], int]:
        """
        Main entry point for image extraction.
        Uses immersive view ONLY - the fallback extraction method has been
        removed per user request. If immersive view fails at any stage,
        this returns ("", [], 0) with no fallback attempt.
        """
        return self.extractimages_immersive_view()

    def extract_bg_aplus_images(self) -> List[str]:
        """
        NEW: Additive extraction of "BG" images from the SAME product page,
        run alongside (never instead of) the existing main/additional image
        extraction above. Does not alter that logic or its return values in
        any way.

        Selector covered:
          .a-section.a-spacing-none.background-image
             -> image URL lives on a child <img> tag, preferring the
                data-src attribute (real lazy-load source) and falling back
                to src; inline/computed background-image style is also
                checked as a legacy fallback for other markup shapes.

        NOTE: .a-section.a-spacing-none.aplus-card-image was previously
        also collected here but has been REMOVED per user request -
        background-image is now the sole source for BG images.

        Grabs ALL matches for the selector on the page (not just one).
        No resolution/file-size filtering happens here - that is handled
        (or in this case, skipped) downstream in ImageDownloader.

        Returns a de-duplicated, ordered list of image URLs.
        """
        if not self.driver:
            return []

        urls: List[str] = []
        seen_hashes = set()

        def _add(url: Optional[str]):
            if not url:
                return
            url = url.strip()
            if not url.lower().startswith("http"):
                return
            h = hashlib.md5(url.encode()).hexdigest()
            if h not in seen_hashes:
                seen_hashes.add(h)
                urls.append(url)

        # ── Selector 1: background-image element(s) ─────────────────────
        try:
            bg_elements = self.driver.find_elements(
                By.CSS_SELECTOR, ".a-section.a-spacing-none.background-image"
            )
            for el in bg_elements:
                try:
                    # NEW: the observed real-world markup for this class is a
                    # plain <img> child with data-src/src attributes, e.g.
                    # <div class="a-section a-spacing-none background-image">
                    #   <img src="..." data-src="...">
                    # </div>
                    # data-src is preferred since it's the lazy-load source
                    # (the real, final image URL); src is the fallback.
                    found_child_img = False
                    for child in el.find_elements(By.TAG_NAME, "img"):
                        src = child.get_attribute("data-src") or child.get_attribute("src")
                        if src:
                            _add(src)
                            found_child_img = True
                    if found_child_img:
                        continue

                    # Fallback 1: inline style, e.g. style="background-image:url(...)"
                    style = el.get_attribute("style") or ""
                    match = re.search(
                        r'background-image\s*:\s*url\(\s*["\']?(https?://[^"\')]+)',
                        style, re.IGNORECASE
                    )
                    if match:
                        _add(match.group(1))
                        continue

                    # Fallback 2: style set via CSS class rather than inline
                    computed = self.driver.execute_script(
                        "return window.getComputedStyle(arguments[0]).backgroundImage;", el
                    )
                    if computed and computed != "none":
                        match2 = re.search(r'url\(\s*["\']?(https?://[^"\')]+)', computed, re.IGNORECASE)
                        if match2:
                            _add(match2.group(1))
                except Exception as e:
                    logger.debug(f"[BG] background-image element extraction failed: {e}")
                    continue
        except Exception as e:
            logger.debug(f"[BG] background-image selector failed: {e}")

        # ── aplus-card-image selector removed per user request ──────────
        # (previously Selector 2 here; background-image above is now the
        # only source for BG images. Main pipeline / immersive-view
        # extraction is completely untouched.)

        if urls:
            logger.info(f"[BG] Extracted {len(urls)} background/aplus-card image(s)")

        return urls

    def detect_variants(self) -> bool:
        """NEW: Detect if product has variants (#19)"""
        if not self.driver:
            return False

        try:
            variant_selectors = [
                AMAZON_CONFIG["selectors"]["variants"]["size_selector"],
                AMAZON_CONFIG["selectors"]["variants"]["color_selector"]
            ]

            for selector in variant_selectors:
                elements = self.driver.find_elements(By.CSS_SELECTOR, selector)
                if elements:
                    logger.debug(f"Product has variants: {selector}")
                    return True

            return False
        except Exception as e:
            logger.debug(f"Variant detection error: {e}")
            return False

    def extractcategoryinfo(self, categoryelement: Any) -> Tuple[str, str, str]:
        if not categoryelement:
            return "", "", ""
        try:
            links = categoryelement.find_elements(By.TAG_NAME, "a")
            tags = []
            categoryid = ""
            for link in links:
                text = link.text.strip()
                if text:
                    tags.append(text)
                href = link.get_attribute("href") or ""
                if "node/" in href and not categoryid:
                    categoryid = href.split("node/")[1].split("?")[0]
            return " | ".join(tags), ", ".join(tags), categoryid
        except:
            return "", "", ""

    def extract_vendor_info(self) -> Tuple[str, str]:
        """
        NEW: Extract seller and shipping information
        Returns: (sold_by, ships_from)
        """
        if not self.driver:
            return "", ""

        sold_by = ""
        ships_from = ""

        # Extract "Sold by" information
        sold_by_selectors = AMAZON_CONFIG["selectors"]["vendor"]["sold_by"]
        for selector in sold_by_selectors:
            try:
                element = self.driver.find_element(By.CSS_SELECTOR, selector)
                sold_by = element.text.strip()
                if sold_by and len(sold_by) > 1:
                    # Fix encoding
                    if FTFY_AVAILABLE:
                        try:
                            sold_by = ftfy.fix_text(sold_by)
                        except:
                            pass
                    logger.debug(f"Found 'Sold by': {sold_by}")
                    break
            except:
                continue

        # Fallback: Look in merchant-info container
        if not sold_by:
            try:
                # Pattern match for "Sold by XYZ"
                page_text = self.driver.page_source
                sold_match = re.search(r'Sold by[:\s]+([^<>"]+)', page_text, re.IGNORECASE)
                if sold_match:
                    sold_by = sold_match.group(1).strip()
                    sold_by = re.sub(r'</[^>]+>', '', sold_by)  # Remove any HTML tags
                    sold_by = sold_by.split('\n')[0].strip()  # Take first line
                    if FTFY_AVAILABLE:
                        try:
                            sold_by = ftfy.fix_text(sold_by)
                        except:
                            pass
                    logger.debug(f"Found 'Sold by' via pattern: {sold_by}")
            except:
                pass

        # Extract "Ships from" information
        ships_from_selectors = AMAZON_CONFIG["selectors"]["vendor"]["ships_from"]

        # First, try to find the "Ships from" label, then get the next text
        try:
            ships_label = self.driver.find_element(By.XPATH, "//*[contains(text(), 'Ships from')]")
            # Get parent and look for the value
            parent = ships_label.find_element(By.XPATH, "./ancestor::div[@class='offer-display-feature-label']/..")
            value_elem = parent.find_element(By.CSS_SELECTOR, ".offer-display-feature-text-message")
            ships_from = value_elem.text.strip()
            if ships_from:
                if FTFY_AVAILABLE:
                    try:
                        ships_from = ftfy.fix_text(ships_from)
                    except:
                        pass
                logger.debug(f"Found 'Ships from': {ships_from}")
        except:
            pass

        # Fallback: Try direct selectors
        if not ships_from:
            for selector in ships_from_selectors:
                try:
                    elements = self.driver.find_elements(By.CSS_SELECTOR, selector)
                    # Look for the one near "Ships from" text
                    for elem in elements:
                        text = elem.text.strip()
                        if text and text.lower() != "ships from" and len(text) > 1:
                            # Check if this is actually the ships_from value (not sold_by)
                            parent_html = elem.find_element(By.XPATH, "./..").get_attribute("innerHTML")
                            if "fulfiller" in parent_html.lower() or "ships" in parent_html.lower():
                                ships_from = text
                                if FTFY_AVAILABLE:
                                    try:
                                        ships_from = ftfy.fix_text(ships_from)
                                    except:
                                        pass
                                logger.debug(f"Found 'Ships from' via selector: {ships_from}")
                                break
                    if ships_from:
                        break
                except:
                    continue

        # Final fallback: Pattern match
        if not ships_from:
            try:
                page_text = self.driver.page_source
                ships_match = re.search(r'Ships from[:\s]+([^<>"]+)', page_text, re.IGNORECASE)
                if ships_match:
                    ships_from = ships_match.group(1).strip()
                    ships_from = re.sub(r'</[^>]+>', '', ships_from)
                    ships_from = ships_from.split('\n')[0].strip()
                    if FTFY_AVAILABLE:
                        try:
                            ships_from = ftfy.fix_text(ships_from)
                        except:
                            pass
                    logger.debug(f"Found 'Ships from' via pattern: {ships_from}")
            except:
                pass

        return sold_by, ships_from

    def extract_details(self) -> Dict[str, str]:
        """Extract product details from product details table"""
        if not self.driver:
            return {}

        details: Dict[str, str] = {}

        try:
            # Scroll to product details section
            try:
                self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(0.5)
            except:
                pass

            # Try multiple table selectors
            table_selectors = [
                "#productDetails_techSpec_section_1",
                "#productDetails_detailBullets_sections1",
                "table.prodDetTable",
                "#detailBullets_feature_div",
                ".product-facts-detail"
            ]

            tables = []
            for selector in table_selectors:
                try:
                    found_tables = self.driver.find_elements(By.CSS_SELECTOR, selector)
                    tables.extend(found_tables)
                except:
                    continue

            logger.debug(f"Found {len(tables)} product detail tables")

            for tbl in tables:
                rows = tbl.find_elements(By.CSS_SELECTOR, "tr")
                logger.debug(f"Processing {len(rows)} rows in table")

                for row in rows:
                    try:
                        # Try multiple selectors for key (th)
                        th_selectors = ["th", "td.prodDetSectionEntry", "span.a-text-bold"]
                        th_element = None
                        for th_sel in th_selectors:
                            try:
                                th_element = row.find_element(By.CSS_SELECTOR, th_sel)
                                if th_element:
                                    break
                            except:
                                continue

                        if not th_element:
                            continue

                        # Try multiple selectors for value (td)
                        td_selectors = ["td", "td.prodDetAttrValue", "span.a-list-item"]
                        td_element = None
                        for td_sel in td_selectors:
                            try:
                                # Get sibling or next element
                                td_element = row.find_element(By.CSS_SELECTOR, td_sel)
                                if td_element and td_element != th_element:
                                    break
                            except:
                                continue

                        if not td_element:
                            continue

                        # Extract text
                        k = (th_element.text or th_element.get_attribute("innerText") or "").strip()
                        v = (td_element.text or td_element.get_attribute("innerText") or "").strip()

                        if k and v and len(k) > 0 and len(v) > 0:
                            # Normalize key (lowercase, single spaces)
                            k_normalized = re.sub(r'\s+', ' ', k.lower())
                            v_normalized = re.sub(r'\s+', ' ', v)

                            details[k_normalized] = v_normalized
                            logger.debug(f"Extracted detail: '{k_normalized}' = '{v_normalized}'")

                    except Exception as e:
                        logger.debug(f"Error extracting row: {e}")
                        continue

            # Also try detail bullets (alternative format)
            try:
                bullets = self.driver.find_elements(By.CSS_SELECTOR, "#detailBullets_feature_div li")
                for bullet in bullets:
                    text = bullet.text.strip()
                    if ":" in text:
                        parts = text.split(":", 1)
                        if len(parts) == 2:
                            k = parts[0].strip().lower()
                            v = parts[1].strip()
                            if k and v:
                                details[k] = v
                                logger.debug(f"Extracted from bullets: '{k}' = '{v}'")
            except:
                pass

            logger.info(f"Total details extracted: {len(details)}")

        except Exception as e:
            logger.error(f"Error in extract_details: {e}")

        return details

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exctype, excval, exctb):
        self.stop()