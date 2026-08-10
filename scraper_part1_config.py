import os
import sys
import csv
import json
import time
import logging
import re
import random
import tempfile
import shutil
import socket
import base64
import select
from socketserver import ThreadingMixIn
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Optional, Dict, List, Iterator, Any, Tuple
from datetime import datetime
from collections import deque, defaultdict
from dataclasses import dataclass, asdict
import chardet
import requests
import hashlib
from urllib.parse import urlparse, unquote
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
from io import BytesIO

load_dotenv()

try:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.chrome.options import Options as ChromeOptions
    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.keys import Keys
    from selenium.common.exceptions import TimeoutException, NoSuchElementException, WebDriverException, \
        StaleElementReferenceException, ElementNotInteractableException
except ImportError as e:
    raise ImportError("Selenium not installed. Run: pip install selenium") from e

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
    print("WARNING: PIL not available. Image validation disabled. Run: pip install Pillow")

try:
    from tqdm import tqdm
    TQDM_AVAILABLE = True
except ImportError:
    TQDM_AVAILABLE = False
    print("WARNING: tqdm not available. Progress bar disabled. Run: pip install tqdm")

try:
    import ftfy
    FTFY_AVAILABLE = True
except ImportError:
    FTFY_AVAILABLE = False
    print("WARNING: ftfy not available. Text encoding fixes disabled. Run: pip install ftfy")
    print("         Emojis and special characters may not display correctly without ftfy!")

# ============================================================================
# CONFIGURATION SECTION
# ============================================================================

MULTIPORT_ISP_CONFIG = {
    "enabled": True,
    "host": "isp.oxylabs.io",
    "username": "genesis123445_7wvaU",
    "password": "Harikrishna619+",
    "username_prefix": "user",
    "ports": [8001, 8002, 8003, 8004, 8005, 8006, 8007, 8008, 8009, 8010],
    # Base local port for the pure-Python CONNECT relay proxy (same method as
    # helium_10.py). Each browser instance gets its own local relay on
    # LOCAL_PORT_START + proxyindex, so up to BROWSER_POOL_CONFIG["poolsize"]
    # browsers can run in parallel without colliding on a local port.
    "local_port_start": 18001,
}

SELENIUM_CONFIG = {
    "browsertype": "chrome",
    "headless": False,
    "windowsize": "1920,1080",
    "implicitwait": 3,  # Reduced from 5
    "pageloadtimeout": 25  # Reduced from 30
}

BROWSER_POOL_CONFIG = {
    "poolsize": 10,
    "restartafterrequests": 20,
    "parallel_execution": True
}

RATE_LIMIT_CONFIG = {
    "requestsperminute": 150,  # Increased from 120
    "requestsperhour": 7500,   # Increased from 6000
    "per_browser_delay": 0.3   # Reduced from 0.5
}

# NEW: Adaptive rate limiting (#20)
ADAPTIVE_RATE_LIMIT = {
    "enabled": True,
    "slow_down_on_captcha_rate": 0.10,
    "speed_up_on_success_rate": 0.90,
    "min_delay": 0.2,  # Reduced from 0.3
    "max_delay": 2.5,  # Reduced from 3.0
    "current_delay": 0.3  # Reduced from 0.5
}

# NEW: Retry configuration (#1)
RETRY_CONFIG = {
    "max_retries": 1,
    "retry_delay_base": 1,
    "retry_on_statuses": ["failed", "captchablocked", "failed_image_extraction", "navigationfailed"],
    "exponential_backoff": False
}

# NEW: Checkpoint configuration (#2)
CHECKPOINT_CONFIG = {
    "enabled": True,
    "checkpoint_file": Path("output/checkpoint.json"),
    "save_interval": 50
}

# NEW: CAPTCHA handling (#3)
CAPTCHA_CONFIG = {
    "solver_service": None,
    "api_key": "",
    "pause_on_captcha": True,
    "pause_duration": 180,
    "rotate_proxy_on_captcha": True,
    "max_captcha_before_pause": 3
}

ANTI_DETECTION_CONFIG = {
    "enabled": True,
    "randomdelays": False,
    "humanscrolling": False,
    "mousemovements": False,
    "mindelayseconds": 0.5,
    "maxdelayseconds": 1.5
}

# NEW: Advanced anti-detection (#14)
ADVANCED_ANTI_DETECTION = {
    "randomize_canvas": True,
    "randomize_webgl": True,
    "randomize_screen_resolution": True,
    "randomize_timezone": True
}

LOGGING_CONFIG = {
    "level": "INFO",
    "format": "%(asctime)s - [%(threadName)-10s] - %(levelname)s - %(message)s",
    "file": Path("logs/scraper.log")
}

DATA_PROCESSING_CONFIG = {
    "cleantext": True,
    "validaterequiredfields": ["identifier", "title"],
    "maxdescriptionlength": 2000,
    "maximages": 7
}

AMAZON_CONFIG = {
    "producturltemplate": "https://www.amazon.com/dp/{identifier}",
    "imagehoverdelay": 0.5,
    "selectors": {
        "title": [
            "#productTitle", "h1#title", "span#productTitle",
            "#productTitle a", ".a-size-large.product-title",
            "h1.a-size-large span", "#titleSection h1 span"
        ],
        "brand": [
            "#bylineInfo", "a#bylineInfo", "#brand", ".brand",
            "#sellerProfileTriggerId", "a[data-a-size='l']",
            ".a-size-base-plus"
        ],
        "category": [
            "#wayfinding-breadcrumbs_container", "#wayfinding-breadcrumbs_feature_div",
            "[data-component-type='s-wayfinding-breadcrumbs']",
            ".a-unordered-list.a-horizontal.a-size-mini",
            ".a-unordered-list.a-horizontal.a-size-small"
        ],
        "description": [
            "#feature-bullets", "#productDescription", "#feature-bullets ul",
            "#product-feature-bullets", ".a-unordered-list.a-vertical",
            "#bulletPoints_feature_div ul"
        ],
        "mainimage": [
            "#landingImage", "#imgBlkFront", "#main-image", ".a-dynamic-image",
            # NEW (additive): desktop-media-mainView markup variant
            "img.media-block-image-tag",
            "li[data-csa-c-media-block-entity='primaryView'] img",
            "ul.desktop-media-mainView img"
        ],
        "additionalimages": ["#altImages img", ".a-button-list img", ".thumbnail-image img"],
        "imagethumbnails": ["#altImages img", ".a-button-list img", ".thumbnail-image img"],
        "imagedataattrs": ["[data-a-dynamic-image]", "[data-old-hires]", "[data-zoom-url]"],
        # NEW: Immersive view selectors (main feature)
        "immersive_view": {
            "main_image_trigger": (
                "#imgTagWrapperId, div.imgTagWrapper[role='button'], "
                # NEW (additive): desktop-media-mainView markup variant -
                # covers <ul class="...desktop-media-mainView"><li data-csa-c-media-block-entity="primaryView">...#imgTagWrapperId
                "li[data-csa-c-media-block-entity='primaryView'] #imgTagWrapperId, "
                "ul.desktop-media-mainView #imgTagWrapperId, "
                "li.image.item.variant-MAIN .imgTagWrapper"
            ),
            "overlay_container": "#ivLargeImage, div#ivLargeImage",
            "large_image": "#ivLargeImage img",
            "thumbnail_pattern": "div.ivThumb[id^='ivImage_']",
            "close_button": "button[aria-label*='Close'], .ivCloseButton, button.ivCloseButton"
        },
        # NEW: Variant selectors (#19)
        "variants": {
            "size_selector": "#native_dropdown_selected_size_name, select[name='dropdown_selected_size_name']",
            "color_selector": "#native_dropdown_selected_color_name, .swatchElement",
            "variant_images": "img[data-a-dynamic-image]"
        },
        # NEW: Vendor/Seller selectors (v2.3)
        "vendor": {
            "sold_by": [
                "#sellerProfileTriggerId",
                "a.offer-display-feature-text-message",
                ".offer-display-feature-text-message",
                "#merchant-info a",
                "[id*='merchant'] a"
            ],
            "ships_from": [
                ".offer-display-feature-text-message",
                "#fulfillerInfoFeature_feature_div .offer-display-feature-text-message",
                "[offer-display-feature-name='desktop-fulfiller-info'] .offer-display-feature-text-message"
            ]
        }
    }
}

IMAGE_DOWNLOAD_CONFIG = {
    "enabled": True,
    "base_dir": Path(r"C:\Users\User\PycharmProjects\amazon_scraper_v2\output\DHC_images"),
    "max_retries": 2,
    "retry_delay": 1.0,
    "per_download_delay": 0.2,
    "timeout": 150,
    "parallel_downloads": True,
    "max_workers": 8,  # Increased from 5 (#13)
    # NEW: Image validation
    "validate_quality": False,
    "min_resolution": 0,
    "min_file_size": 0,
    "validate_integrity": False
}

IMAGE_INVENTORY_CSV = Path(r"C:\Users\User\PycharmProjects\amazon_scraper_v2\data\img_inv\ftimex_img_inv.csv")
INPUT_CSV_PATH = Path(r"C:\Users\User\PycharmProjects\amazon_scraper_v2\data\errors run2.csv")
OUTPUT_CSV_PATH = Path(r"C:\Users\User\PycharmProjects\amazon_scraper_v2\output\DHC.csv")
OUTPUT_JSON_PATH = Path(r"C:\Users\User\PycharmProjects\amazon product scraper\output\run2.json")

DRIVE_IMAGE_BASE_DIR = ""

TITLE_SEARCH_CONFIG = {
    "match_threshold": 90.0,  # Fuzzy match threshold (0-100)
    # 100 = exact match required
    # 90-95 = allow minor variations
    # 85-90 = fuzzy matching
    # <85 = very loose (risk of false positives)

    "max_search_results": 30,  # How many results to check (first page)
    "skip_sponsored": False,  # Skip sponsored products (always True)
}

# NEW: Input CSV Configuration (for auto-detection)
INPUT_CSV_CONFIG = {
    "filepath": INPUT_CSV_PATH,  # Uses existing INPUT_CSV_PATH variable

    # Auto-detection settings
    "auto_detect_column": True,  # Auto-detect ASIN vs Title column

    # Explicit column names (optional - only used if auto_detect_column = False)
    "asin_column": "asin",  # Column name for ASIN mode
    "title_column": "title",  # Column name for Title mode

    # Column name variations to check (for auto-detection)
    "asin_variants": ["asin", "identifier", "product_id", "id", "ASIN"],
    "title_variants": ["title", "product_title", "name", "product_name", "Title"],
}

# Create directories
for dirpath in [Path("data"), Path("logs"), Path("output")]:
    dirpath.mkdir(exist_ok=True)

# Setup logging
log_level = getattr(logging, LOGGING_CONFIG["level"].upper(), logging.INFO)
logging.basicConfig(
    level=log_level,
    format=LOGGING_CONFIG["format"],
    handlers=[
        logging.FileHandler(LOGGING_CONFIG["file"], encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


# ============================================================================
# TEXT NORMALIZATION
# Single function used everywhere in the pipeline.
#
# Goals:
#   1. Accept text in any encoding (CP1252, Latin-1, ASCII, mixed) and
#      produce clean UTF-8 Python str — no data loss.
#   2. Convert Mathematical Bold/Italic/Script/Fraktur Unicode letters
#      (e.g. 𝑶𝑵𝑬 → ONE, 𝗕𝗼𝗹𝗱 → Bold) to their plain ASCII equivalents
#      using unicodedata NFKC normalization, which collapses compatibility
#      characters to their canonical base forms.
#   3. Preserve line breaks (\n) exactly — do NOT collapse whitespace.
#   4. Strip only genuinely invalid bytes: null bytes and bare \r.
#   5. Never silently drop characters — lone surrogates → U+FFFD replacement.
#
# How encoding normalization works:
#   Selenium returns Python str (already Unicode). However, if the page or
#   input CSV was originally CP1252/Latin-1 and was mis-decoded somewhere
#   upstream, you get mojibake — e.g. Ã© instead of é. We detect this
#   by attempting to re-encode as Latin-1 and re-decode as CP1252/UTF-8.
#   ftfy is NOT used — it mangles Supplementary Multilingual Plane chars.
# ============================================================================

import unicodedata as _unicodedata


def normalize_to_utf8(text: str) -> str:
    """
    Normalize any text to clean UTF-8, preserving line breaks and content.

    Steps (in order):
      1. Guard: return immediately if empty.
      2. Strip null bytes and bare carriage returns.
      3. Fix mojibake: if text looks like CP1252/Latin-1 mis-decoded as UTF-8,
         re-encode to Latin-1 bytes and re-decode as CP1252 to recover the
         original characters (e.g. â€™ -> ', Ã© -> é).
      4. Handle lone surrogate code points via surrogateescape -> replace.
      5. NFKC normalization: collapses Mathematical Bold/Italic/Script letters
         and other compatibility characters to their plain ASCII equivalents
         (𝑶𝑵𝑬 -> ONE, fi ligature -> fi, superscript 2 -> 2, etc.)
         without touching normal text, accented chars, CJK, or emoji.
      6. Final UTF-8 round-trip with replace to catch any residual issues.
    """
    if not text:
        return ""

    # Step 1: Strip invalid control characters — preserve newlines and tabs
    text = text.replace('\x00', '').replace('\r', '')

    # Step 2: Fix mojibake (CP1252/Latin-1 mis-decoded as UTF-8)
    # Heuristic: re-encoding to latin-1 only succeeds if every character is
    # in that range. If it does succeed, re-decode as CP1252 (superset of
    # Latin-1, handles smart quotes, em-dash, euro sign, etc.).
    # Accept the fix only if it reduces undefined/control Unicode categories.
    try:
        latin1_bytes = text.encode('latin-1')
        candidate = latin1_bytes.decode('cp1252')

        def _noise(s):
            return sum(1 for c in s
                       if _unicodedata.category(c) in ('Cc', 'Cs', 'Co', 'Cn'))

        if _noise(candidate) < _noise(text):
            text = candidate
    except (UnicodeEncodeError, UnicodeDecodeError):
        # Text contains chars outside Latin-1 range — already proper Unicode,
        # no mojibake fix needed
        pass

    # Step 3: Handle lone surrogates safely (can appear from Windows clipboard)
    try:
        text = text.encode('utf-8', errors='surrogateescape').decode('utf-8', errors='replace')
    except Exception:
        try:
            text = text.encode('utf-8', errors='replace').decode('utf-8', errors='replace')
        except Exception:
            pass

    # Step 4: NFKC normalization — converts compatibility Unicode characters
    # to their plain equivalents without touching normal text:
    #   Mathematical Bold Italic  𝑶𝑵𝑬  -> ONE
    #   Mathematical Sans-Serif   𝗕𝗼𝗹𝗱 -> Bold
    #   Script capital            ℌ    -> H
    #   fi ligature               ﬁ    -> fi
    #   Superscript               ²    -> 2
    #   Fullwidth letters         Ａ   -> A
    # Normal ASCII, accented (é ü), CJK, and emoji are unaffected by NFKC.
    try:
        text = _unicodedata.normalize('NFKC', text)
    except Exception:
        pass

    return text


# ============================================================================
# ANTI-DETECTION CONFIGURATION
# ============================================================================

class AntiDetectionConfig:
    USER_AGENTS = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    ]
    ACCEPT_LANGUAGES = "en-US,en;q=0.9"
    SCREEN_SIZES = [(1920, 1080), (1366, 768), (1536, 864), (1440, 900), (2560, 1440)]
    RANDOM_DELAY_RANGE = (0.5, 1.5)
    PAGELOAD_WAIT_RANGE = (1.0, 2.0)
    TIMEZONES = ["America/New_York", "America/Chicago", "America/Los_Angeles", "America/Denver"]

    @staticmethod
    def getrandomuseragent():
        return random.choice(AntiDetectionConfig.USER_AGENTS)

    @staticmethod
    def getrandomscreensize():
        return random.choice(AntiDetectionConfig.SCREEN_SIZES)

    @staticmethod
    def getrandomdelay():
        return random.uniform(*AntiDetectionConfig.RANDOM_DELAY_RANGE)

    @staticmethod
    def getrandomtimezone():
        return random.choice(AntiDetectionConfig.TIMEZONES)


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def _make_relay_handler(upstream_host: str, upstream_port: int, user: str, passwd: str):
    """Build a BaseHTTPRequestHandler that tunnels CONNECT/HTTP requests to the
    upstream Oxylabs proxy, injecting Proxy-Authorization itself. This is the
    exact relay method used by helium_10.py — verified to route requests
    through the proxy correctly."""
    auth = base64.b64encode(f"{user}:{passwd}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *a): pass

        def do_CONNECT(self):
            """
            HTTPS tunnel:
            1. Open socket to upstream proxy
            2. Send CONNECT with Proxy-Authorization
            3. On 200, tell Chrome 'Connection established'
            4. Relay bytes in both directions until one side closes
            """
            try:
                up = socket.create_connection((upstream_host, upstream_port), timeout=15)
            except Exception as e:
                self.send_error(502, f"Cannot reach upstream: {e}")
                return

            try:
                req = (
                    f"CONNECT {self.path} HTTP/1.1\r\n"
                    f"Host: {self.path}\r\n"
                    f"Proxy-Authorization: Basic {auth}\r\n"
                    f"Proxy-Connection: Keep-Alive\r\n"
                    f"\r\n"
                )
                up.sendall(req.encode())

                resp = b""
                while True:
                    chunk = up.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
                    if b"\r\n\r\n" in resp:
                        break

                if b" 200 " not in resp.split(b"\r\n")[0]:
                    self.send_error(502, f"Upstream refused: {resp[:80]}")
                    up.close()
                    return

                self.send_response(200, "Connection Established")
                self.send_header("Proxy-Agent", "PythonProxy/1.0")
                self.end_headers()

                client = self.connection
                client.setblocking(True)
                up.setblocking(True)
                self._relay(client, up)

            except Exception:
                try: up.close()
                except: pass

        def _relay(self, a: socket.socket, b: socket.socket):
            """Relay bytes between two sockets until either closes."""
            sockets = [a, b]
            try:
                while True:
                    readable, _, exceptional = select.select(sockets, [], sockets, 60)
                    if exceptional:
                        break
                    if not readable:
                        break  # timeout
                    for s in readable:
                        other = b if s is a else a
                        try:
                            data = s.recv(65536)
                            if not data:
                                return
                            other.sendall(data)
                        except Exception:
                            return
            finally:
                for s in sockets:
                    try: s.close()
                    except: pass

        def do_GET(self):  self._http_forward()
        def do_POST(self): self._http_forward()
        def do_HEAD(self): self._http_forward()

        def _http_forward(self):
            """Forward plain HTTP through upstream proxy."""
            try:
                up = socket.create_connection((upstream_host, upstream_port), timeout=15)

                headers = (
                    f"{self.command} {self.path} HTTP/1.1\r\n"
                    f"Host: {self.headers.get('Host', '')}\r\n"
                    f"Proxy-Authorization: Basic {auth}\r\n"
                )
                for k, v in self.headers.items():
                    if k.lower() not in ("proxy-authorization", "proxy-connection"):
                        headers += f"{k}: {v}\r\n"
                headers += "\r\n"
                up.sendall(headers.encode())

                length = int(self.headers.get("Content-Length", 0))
                if length:
                    up.sendall(self.rfile.read(length))

                self._relay(up, self.connection)
            except Exception as e:
                self.send_error(502, str(e))

    return Handler


class _ThreadedRelayServer(ThreadingMixIn, HTTPServer):
    """Handle each connection in its own thread."""
    daemon_threads = True
    allow_reuse_address = True


def start_local_relay_proxy(local_port: int, upstream_host: str, upstream_port: int,
                             user: str, passwd: str) -> _ThreadedRelayServer:
    """Start a local CONNECT-relay proxy on 127.0.0.1:local_port that forwards
    to the upstream Oxylabs proxy with auth baked in. Chrome is pointed at
    this local proxy via --proxy-server, so it never needs (or gets) a direct
    connection to the target site."""
    handler = _make_relay_handler(upstream_host, upstream_port, user, passwd)
    server  = _ThreadedRelayServer(("127.0.0.1", local_port), handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


# ============================================================================
# DATA STRUCTURES
# ============================================================================

@dataclass
class ProductData:
    identifier: str
    title: str = ""
    brand: str = ""
    sold_by: str = ""  # NEW v2.3
    ships_from: str = ""  # NEW v2.3
    category: str = ""
    categorytags: str = ""
    categoryid: str = ""
    fullcategorypath: str = ""
    description: str = ""
    mainimageurl: str = ""
    additionalimages: str = ""
    imagecount: int = 0
    bg_images: str = ""  # NEW: JSON list of extra "BG" images (background-image / aplus-card-image), additive only
    item_weight: str = "N/A"  # CHANGED: "na" → "N/A"
    ean_upc: str = "N/A"  # RENAMED: ean → ean_upc, CHANGED: "na" → "N/A"
    url: str = ""
    scrapedat: str = ""
    status: str = "success"
    errormessage: str = ""
    proxyport: int = 0
    responsetime: float = 0.0
    encoding: str = ""
    retry_count: int = 0
    has_variants: bool = False
    # NEW: extra product-detail fields pulled from the "Product information" /
    # "Additional Information" tables (both share the same prodDetTable
    # structure already parsed by extract_details()). Additive only - none
    # of the fields/logic above are touched.
    product_dimensions: str = "N/A"
    item_model_number: str = "N/A"
    special_features: str = "N/A"
    other_display_features: str = "N/A"
    colour: str = "N/A"
    department: str = "N/A"
    manufacturer: str = "N/A"
    warranty_description: str = "N/A"
    compatible_devices: str = "N/A"
    battery_average_life: str = "N/A"
    sensor_type: str = "N/A"
    battery_description: str = "N/A"
    other_product_details: str = ""  # JSON catch-all for any remaining label:value pairs found in the same tables

    def todict(self):
        return asdict(self)

    def tocsvrow(self):
        return (
            self.identifier,
            self.title,
            self.brand,
            self.sold_by,  # NEW v2.3
            self.ships_from,  # NEW v2.3
            self.category,
            self.categorytags,
            self.categoryid,
            self.fullcategorypath,
            self.description,
            self.mainimageurl,
            self.additionalimages,
            str(self.imagecount),
            self.item_weight,
            self.ean_upc,  # RENAMED: ean → ean_upc
            self.url,
            self.scrapedat,
            self.status,
            self.errormessage,
            str(self.proxyport),
            str(self.responsetime),
            self.encoding,
            str(self.retry_count),
            str(self.has_variants),
            self.product_dimensions,
            self.item_model_number,
            self.special_features,
            self.other_display_features,
            self.colour,
            self.department,
            self.manufacturer,
            self.warranty_description,
            self.compatible_devices,
            self.battery_average_life,
            self.sensor_type,
            self.battery_description,
            self.other_product_details
        )


# ============================================================================
# PROXY HEALTH MONITORING (#4)
# ============================================================================

class ProxyHealthMonitor:
    """Monitor proxy performance and health"""
    def __init__(self):
        self.proxy_stats = defaultdict(lambda: {"success": 0, "failed": 0, "captcha": 0, "total": 0})
        self.lock = threading.Lock()

    def mark_success(self, port: int):
        with self.lock:
            self.proxy_stats[port]["success"] += 1
            self.proxy_stats[port]["total"] += 1

    def mark_failure(self, port: int):
        with self.lock:
            self.proxy_stats[port]["failed"] += 1
            self.proxy_stats[port]["total"] += 1

    def mark_captcha(self, port: int):
        with self.lock:
            self.proxy_stats[port]["captcha"] += 1
            self.proxy_stats[port]["total"] += 1

    def get_success_rate(self, port: int) -> float:
        with self.lock:
            stats = self.proxy_stats[port]
            if stats["total"] == 0:
                return 1.0
            return stats["success"] / stats["total"]

    def get_captcha_rate(self, port: int) -> float:
        with self.lock:
            stats = self.proxy_stats[port]
            if stats["total"] == 0:
                return 0.0
            return stats["captcha"] / stats["total"]

    def get_healthy_proxies(self, min_success_rate: float = 0.7) -> List[int]:
        with self.lock:
            healthy = []
            for port, stats in self.proxy_stats.items():
                if stats["total"] >= 5:
                    if stats["success"] / stats["total"] >= min_success_rate:
                        healthy.append(port)
            return healthy

    def get_stats_summary(self) -> str:
        with self.lock:
            lines = ["Proxy Health Stats:"]
            for port, stats in sorted(self.proxy_stats.items()):
                if stats["total"] > 0:
                    success_rate = stats["success"] / stats["total"] * 100
                    captcha_rate = stats["captcha"] / stats["total"] * 100
                    lines.append(
                        f"  Port {port}: {stats['total']} requests | "
                        f"Success: {success_rate:.1f}% | CAPTCHA: {captcha_rate:.1f}%"
                    )
            return "\n".join(lines) if len(lines) > 1 else "No proxy stats yet"


# ============================================================================
# PROXY MANAGER
# ============================================================================

class MultiPortISPProxyManager:
    def __init__(self, config: Dict):
        self.config = config
        self.enabled = config.get("enabled", True)
        self.usernamebase = config.get("username", "")
        self.password = config.get("password", "")
        self.host = config.get("host", "isp.oxylabs.io")
        self.usernameprefix = config.get("username_prefix", "user")
        self.PROXY_PORTS = config.get("ports", [8001, 8002, 8003, 8004, 8005, 8006, 8007, 8008, 8009, 8010])
        self.numproxies = len(self.PROXY_PORTS)
        self.local_port_start = config.get("local_port_start", 18001)
        self.health_monitor = ProxyHealthMonitor()  # NEW (#4)

        if self.enabled:
            logger.info(f"PROXY MODE: {self.numproxies} ISP IPs - Ports: {self.PROXY_PORTS}")

    def get_proxy_credentials(self, proxyindex: int = 0) -> Optional[Dict]:
        if not self.enabled:
            raise RuntimeError("STRICT MODE: Proxy required")

        proxyindex = proxyindex % self.numproxies
        port = self.PROXY_PORTS[proxyindex]
        username = f"{self.usernameprefix}-{self.usernamebase}"

        return {
            "host": self.host,
            "port": port,
            "username": username,
            "password": self.password,
            "proxyindex": proxyindex,
        }

    def get_proxy_port(self, proxyindex: int = 0) -> int:
        creds = self.get_proxy_credentials(proxyindex)
        return creds["port"] if creds else 0

    def get_local_relay_port(self, proxyindex: int) -> int:
        """Each browser slot (proxyindex, 0-based, not modulo'd) gets a unique
        local relay port so parallel browsers never collide. Mirrors
        helium_10.py's `LOCAL_PORT_START + session_index - 1` scheme."""
        return self.local_port_start + proxyindex


# ============================================================================
# ADAPTIVE RATE LIMITER (#20)
# ============================================================================

class AdaptiveRateLimiter:
    """Adaptive rate limiting based on success/CAPTCHA rates"""
    def __init__(self, requestsperminute: int = 120, requestsperhour: int = 6000):
        self.requestsperminute = requestsperminute
        self.requestsperhour = requestsperhour
        self.minutetimestamps = deque()
        self.hourtimestamps = deque()
        self.lock = threading.Lock()
        self.current_delay = ADAPTIVE_RATE_LIMIT["current_delay"]
        self.captcha_counter = 0
        self.success_counter = 0
        self.total_counter = 0

    def update_metrics(self, had_captcha: bool, was_success: bool):
        """Update success/CAPTCHA metrics for adaptive rate limiting"""
        with self.lock:
            self.total_counter += 1
            if had_captcha:
                self.captcha_counter += 1
            if was_success:
                self.success_counter += 1

            if self.total_counter >= 20 and ADAPTIVE_RATE_LIMIT["enabled"]:
                captcha_rate = self.captcha_counter / self.total_counter
                success_rate = self.success_counter / self.total_counter

                if captcha_rate > ADAPTIVE_RATE_LIMIT["slow_down_on_captcha_rate"]:
                    self.current_delay = min(self.current_delay * 1.5, ADAPTIVE_RATE_LIMIT["max_delay"])
                    logger.warning(f"High CAPTCHA rate ({captcha_rate:.1%}), slowing down to {self.current_delay:.2f}s")
                elif success_rate > ADAPTIVE_RATE_LIMIT["speed_up_on_success_rate"]:
                    self.current_delay = max(self.current_delay * 0.8, ADAPTIVE_RATE_LIMIT["min_delay"])
                    logger.info(f"High success rate ({success_rate:.1%}), speeding up to {self.current_delay:.2f}s")

                self.captcha_counter = 0
                self.success_counter = 0
                self.total_counter = 0

    def waitifneeded(self):
        with self.lock:
            now = time.time()
            while self.minutetimestamps and now - self.minutetimestamps[0] > 60:
                self.minutetimestamps.popleft()
            while self.hourtimestamps and now - self.hourtimestamps[0] > 3600:
                self.hourtimestamps.popleft()

            if len(self.minutetimestamps) >= self.requestsperminute:
                sleeptime = 60 - (now - self.minutetimestamps[0]) + random.uniform(0.5, 2)
                if sleeptime > 0:
                    logger.debug(f"Rate limit: waiting {sleeptime:.1f}s")
                    time.sleep(sleeptime)
                    return self.waitifneeded()

            if len(self.hourtimestamps) >= self.requestsperhour:
                sleeptime = 3600 - (now - self.hourtimestamps[0]) + random.uniform(1, 5)
                if sleeptime > 0:
                    logger.warning(f"Hourly limit: waiting {sleeptime:.1f}s")
                    time.sleep(sleeptime)
                    return self.waitifneeded()

            time.sleep(self.current_delay)

            self.minutetimestamps.append(now)
            self.hourtimestamps.append(now)


# ============================================================================
# CHECKPOINT MANAGER (#2)
# ============================================================================

class CheckpointManager:
    """Manage scraping checkpoints for resume capability"""
    def __init__(self, checkpoint_file: Path):
        self.checkpoint_file = checkpoint_file
        self.completed_asins = set()
        self.failed_asins = set()
        self.lock = threading.Lock()
        self.load()

    def load(self):
        """Load checkpoint from disk"""
        if self.checkpoint_file.exists():
            try:
                with open(self.checkpoint_file, 'r') as f:
                    data = json.load(f)
                    self.completed_asins = set(data.get("completed", []))
                    self.failed_asins = set(data.get("failed", []))
                logger.info(f"Loaded checkpoint: {len(self.completed_asins)} completed, {len(self.failed_asins)} failed")
            except Exception as e:
                logger.error(f"Failed to load checkpoint: {e}")

    def save(self):
        """Save checkpoint to disk"""
        with self.lock:
            try:
                self.checkpoint_file.parent.mkdir(parents=True, exist_ok=True)
                with open(self.checkpoint_file, 'w') as f:
                    json.dump({
                        "completed": list(self.completed_asins),
                        "failed": list(self.failed_asins),
                        "timestamp": datetime.now().isoformat()
                    }, f, indent=2)
            except Exception as e:
                logger.error(f"Failed to save checkpoint: {e}")

    def is_completed(self, asin: str) -> bool:
        with self.lock:
            return asin in self.completed_asins

    def mark_completed(self, asin: str):
        with self.lock:
            self.completed_asins.add(asin)
            if asin in self.failed_asins:
                self.failed_asins.remove(asin)

    def mark_failed(self, asin: str):
        with self.lock:
            self.failed_asins.add(asin)

    def should_retry(self, asin: str) -> bool:
        """Check if ASIN should be retried"""
        with self.lock:
            return asin in self.failed_asins and asin not in self.completed_asins


class InputHandler:
    def __init__(self, csvpath: Optional[Path] = None):
        self.csvpath = csvpath

    def readfromcsv(self, identifiercolumn: str = "identifier") -> Iterator[Tuple[str, str]]:
        if not self.csvpath or not self.csvpath.exists():
            raise FileNotFoundError(f"CSV not found: {self.csvpath}")
        logger.info(f"Reading {self.csvpath}")
        encoding = self.detect_encoding(self.csvpath)
        count = 0
        with open(self.csvpath, 'r', encoding=encoding, newline='') as f:
            reader = csv.reader(f)
            first_row = next(reader, None)
            for row_num, row in enumerate(reader, 2 if first_row else 1):
                if row:
                    identifier = row[0].strip()
                    if identifier:
                        count += 1
                        yield identifier, encoding
        logger.info(f"Loaded {count} products")

    def getidentifiers(self, identifiercolumn: str = "identifier") -> List[Tuple[str, str]]:
        return list(self.readfromcsv(identifiercolumn))

    @staticmethod
    def detect_encoding(filepath: Path) -> str:
        with open(filepath, 'rb') as f:
            result = chardet.detect(f.read(4096))
        return result['encoding'] or 'utf-8'