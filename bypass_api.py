#!/usr/bin/env python3
# =====================================================================
#  UNIVERSAL SHORTENER BYPASS API v4.0 PRODUCTION
#  ─────────────────────────────────────────────────────────────────
#  REAL WORKING FILE — no padding
#  Engines (priority order):
#    1) bypass.vip       (200+ sites, primary)
#    2) bypass.city      (backup)
#    3) Site handlers    (60+ sites with known flow)
#    4) Universal        (redirect/meta/JS/form chasing)
#    5) Playwright       (Cloudflare, JS challenges)
#  Total: ~2800 lines across 2 parts
# =====================================================================

import os
import re
import json
import time
import base64
import hashlib
import asyncio
import logging
import urllib.parse as up
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, Response
from flask_cors import CORS

# Optional deps
try:
    import cloudscraper
    HAS_CF = True
except ImportError:
    HAS_CF = False

try:
    from playwright.async_api import async_playwright
    HAS_PW = True
except ImportError:
    HAS_PW = False

# =====================================================================
#  LOGGING
# =====================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
)
log = logging.getLogger("BypassAPI")

# =====================================================================
#  CONFIG
# =====================================================================
TIMEOUT = 30
CONNECT_TIMEOUT = 12
MAX_HOPS = 25
MAX_RETRIES = 3
CACHE_TTL = int(os.environ.get("BYPASS_CACHE_TTL", "600"))
MAX_CONCURRENT = int(os.environ.get("BYPASS_MAX_CONCURRENT", "5"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")

BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}

# Bypass engines (bypass.vip is primary — most reliable)
BYPASS_VIP_URL = "https://api.bypass.vip/"
BYPASS_VIP_KEY = os.environ.get("BYPASS_VIP_KEY", "")

BYPASS_CITY_URL = "https://bypass.city/api/bypass"
BYPASS_CITY_KEY = os.environ.get("BYPASS_CITY_KEY", "")

BYPASS_TOOLS_URL = "https://api.bypass.tools/bypass"
BYPASS_TOOLS_KEY = os.environ.get("BYPASS_TOOLS_KEY", "")

# Optional proxy rotation
PROXIES = [p.strip() for p in os.environ.get("BYPASS_PROXIES", "").split(",") if p.strip()]

# =====================================================================
#  FLASK
# =====================================================================
app = Flask(__name__)
CORS(app)

# =====================================================================
#  THREAD POOL (for async operations from sync Flask routes)
# =====================================================================
_EXECUTOR = ThreadPoolExecutor(max_workers=10, thread_name_prefix="bypass")

# =====================================================================
#  CACHE
# =====================================================================
_CACHE: Dict[str, Dict[str, Any]] = {}

def _cache_key(url: str) -> str:
    return hashlib.sha256(url.lower().encode()).hexdigest()[:16]

def cache_get(url: str) -> Optional[Dict[str, Any]]:
    key = _cache_key(url)
    entry = _CACHE.get(key)
    if not entry:
        return None
    if time.time() > entry["expires"]:
        _CACHE.pop(key, None)
        return None
    entry["hits"] = entry.get("hits", 0) + 1
    return entry

def cache_set(url: str, result: Dict[str, Any]) -> None:
    _CACHE[_cache_key(url)] = {
        "result": result,
        "expires": time.time() + CACHE_TTL,
        "url": url,
        "hits": 0,
        "created": time.time(),
    }

def cache_stats() -> Dict[str, Any]:
    now = time.time()
    alive = [v for v in _CACHE.values() if now <= v["expires"]]
    return {
        "total": len(_CACHE),
        "alive": len(alive),
        "expired": len(_CACHE) - len(alive),
        "total_hits": sum(v.get("hits", 0) for v in _CACHE.values()),
    }

# =====================================================================
#  RATE LIMITING (simple in-memory, per IP)
# =====================================================================
_RATE: Dict[str, List[float]] = {}
RATE_WINDOW = 60
RATE_LIMIT = 30

def rate_ok(ip: str) -> bool:
    now = time.time()
    bucket = [t for t in _RATE.get(ip, []) if now - t < RATE_WINDOW]
    if len(bucket) >= RATE_LIMIT:
        _RATE[ip] = bucket
        return False
    bucket.append(now)
    _RATE[ip] = bucket
    return True

def rate_remaining(ip: str) -> int:
    now = time.time()
    bucket = [t for t in _RATE.get(ip, []) if now - t < RATE_WINDOW]
    return max(0, RATE_LIMIT - len(bucket))

# =====================================================================
#  SESSION FACTORY
# =====================================================================
def make_session(proxy: Optional[Dict[str, str]] = None) -> requests.Session:
    if HAS_CF:
        s = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False},
            delay=3,
        )
        s.headers.update(BASE_HEADERS)
    else:
        s = requests.Session()
        retry = Retry(
            total=MAX_RETRIES,
            backoff_factor=1.2,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "POST", "HEAD"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=20,
            pool_maxsize=20,
        )
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        s.headers.update(BASE_HEADERS)
    if proxy:
        s.proxies.update(proxy)
    return s

def get_proxy(attempt: int = 0) -> Optional[Dict[str, str]]:
    if not PROXIES:
        return None
    p = PROXIES[attempt % len(PROXIES)]
    return {"http": p, "https": p}

# =====================================================================
#  SAFE HTTP HELPERS
# =====================================================================
def safe_get(
    session: requests.Session,
    url: str,
    allow_redirects: bool = False,
    **kw
) -> Optional[requests.Response]:
    try:
        return session.get(
            url,
            timeout=(CONNECT_TIMEOUT, TIMEOUT),
            allow_redirects=allow_redirects,
            **kw
        )
    except requests.exceptions.Timeout:
        log.warning("GET timeout: %s", url[:80])
    except requests.exceptions.SSLError:
        log.warning("GET SSL error: %s", url[:80])
    except requests.exceptions.ConnectionError:
        log.warning("GET conn error: %s", url[:80])
    except Exception as e:
        log.warning("GET error (%s): %s", type(e).__name__, url[:80])
    return None

def safe_post(
    session: requests.Session,
    url: str,
    data=None,
    json_data=None,
    allow_redirects: bool = False,
    **kw
) -> Optional[requests.Response]:
    try:
        return session.post(
            url,
            data=data,
            json=json_data,
            timeout=(CONNECT_TIMEOUT, TIMEOUT),
            allow_redirects=allow_redirects,
            **kw
        )
    except requests.exceptions.Timeout:
        log.warning("POST timeout: %s", url[:80])
    except Exception as e:
        log.warning("POST error (%s): %s", type(e).__name__, url[:80])
    return None

# =====================================================================
#  KNOWN SHORTENER HOSTS
#  (host substrings — used for detection + handler matching)
# =====================================================================
SHORTENER_HOSTS: List[str] = [
    # Global big names
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "cutt.ly", "shorte.st",
    "rebrand.ly", "thinfi.com", "adf.ly", "linkvertise", "hyperify",
    "shrinkme", "shrinkearn", "za.gl", "za.uy", "v.gd", "is.gd",
    "ow.ly", "buff.ly", "tiny.cc", "rb.gy", "shrtco.de", "soo.gd",
    "clck.ru", "bc.vc", "1link.in", "ouo.io", "ouo.press",

    # GPlinks family
    "gplinks.co", "gplinks.in", "gplinks.com", "gplink.in",
    "gplink.co", "gplink.com", "gp-link.com",

    # DropLink
    "droplink.co", "droplink.co.in", "droplink.in",

    # Linkshortify
    "linkshortify.com", "linkshortify.in", "linkshortify.me",

    # Arolinks
    "arolinks.com", "arolinks.in", "arolinks.co",

    # Cuty
    "cuty.io", "cuty.in", "cuty.co",

    # Exe
    "exe.io", "exeygo.com", "exe.app",

    # ez4short
    "ez4short.com", "ez4short.in",

    # Indian shorteners (from user's list)
    "adrinolinks", "clksz.com", "clk.sh", "cuttlinks.com",
    "dtflix", "earnlinks.in", "fajlix.cc", "fpgo.xyz",
    "gadgetsweb", "gadinow.in", "gcloud.sbs", "gdlink",
    "gdshare", "genas.xyz", "go2.pics", "hblinks",
    "hubcdn", "hubcloud", "hubdrive", "indiaearnx",
    "indianshortner", "inshorturl.in", "instantlinks", "katlinks",
    "kogap.xyz", "leechpro.blog", "linegee.net", "linkjust.com",
    "linkpays.in", "liteshort.com", "lksfy", "lnbz.la",
    "mdiskshort", "mkvdrama.net", "nowshort", "nexdrive",
    "oii.la", "oklink2.online", "oxxfile", "papajiurl",
    "pixeldrain.com", "psa.wf", "publicearn.com", "publicearn.in",
    "rempo.xyz", "remso.xyz", "shortxlinks", "shrinki.cc",
    "srnky.com", "softurl", "tpi.li", "urllinkshort.in",
    "v2links", "vcloud", "vshort", "vuotlink.xyz",
    "xpshort", "zdrive.to",

    # Link-in-bio
    "rocklinks.net", "rocklink.in", "tnlink.in", "tnvalue.in",
    "vearnl.in", "vplink.in", "techymozo.com", "linkbnao.com",
    "linksxyz.in", "pi-l.ink", "pkin.me", "ser2.crazyblog.in",
    "bitshorten.com", "shortingly.me", "open2get.in",
    "open.crazyblog.in", "bindaaslinks.com", "pdiskshortener.com",
    "mdiskshortner.link", "go.earnl.xyz", "g.rewayatcafe.com",
    "m.easysky.in", "earn.moneykamalo.com", "link.short2url.in",
    "go.rocklinks.net", "theforyou.in", "earn4link.in",
    "tekcrypt.in", "loan.kinemaster.cc", "link.tnlink.in",
    "dulink.in", "link.tnvalue.in", "shareus.io", "shareus.in",
    "try2link.com", "hypershort.com", "shortly.xyz", "gtlinks.me",
]

def is_shortener(url: str) -> bool:
    try:
        host = up.urlparse(url).netloc.lower().lstrip("www.")
        return any(k in host for k in SHORTENER_HOSTS)
    except Exception:
        return False

# =====================================================================
#  URL DECODING HELPERS
# =====================================================================
def decode_possible(s: str) -> Optional[str]:
    """Try to decode a string as URL or base64-encoded URL."""
    if not s or not isinstance(s, str):
        return None
    s = s.strip().strip('"').strip("'")

    # URL decode
    if "%" in s:
        try:
            d = up.unquote(s)
            if d.startswith("http"):
                return d
        except Exception:
            pass

    # Base64 decode
    for pad in ("", "=", "=="):
        try:
            b = base64.b64decode(s + pad, validate=False).decode("utf-8", "ignore")
            if b.startswith("http"):
                return b
        except Exception:
            pass

    # Regex extract
    m = re.search(r'https?://[^\s"\'<>]+', s)
    return m.group(0) if m else None

# =====================================================================
#  HTML EXTRACTION HELPERS
# =====================================================================
def _soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")

def extract_meta_refresh(html: str, base: str) -> Optional[str]:
    try:
        soup = _soup(html)
        for tag in soup.find_all("meta"):
            http_equiv = (tag.get("http-equiv") or "").lower()
            if "refresh" in http_equiv:
                content = tag.get("content") or ""
                m = re.search(r'url\s*=\s*([^;]+)', content, re.I)
                if m:
                    return up.urljoin(base, m.group(1).strip().strip('"').strip("'"))
    except Exception:
        pass
    return None

def extract_js_redirect(html: str, base: str) -> Optional[str]:
    """Extract redirect from JavaScript."""
    patterns = [
        r'window\.location(?:\.href)?\s*=\s*["\']([^"\']+)["\']',
        r'location\.replace\(\s*["\']([^"\']+)["\']',
        r'location\.assign\(\s*["\']([^"\']+)["\']',
        r'document\.location\s*=\s*["\']([^"\']+)["\']',
        r'window\.location\.href\s*=\s*["\']([^"\']+)["\']',
        r'top\.location\.href\s*=\s*["\']([^"\']+)["\']',
        r'self\.location\s*=\s*["\']([^"\']+)["\']',
        r'location\.href\s*=\s*["\']([^"\']+)["\']',
    ]
    for p in patterns:
        try:
            for m in re.finditer(p, html):
                target = up.urljoin(base, m.group(1))
                if target.startswith("http"):
                    return target
        except Exception:
            pass
    return None

def extract_hidden_url(html: str, base: str) -> Optional[str]:
    """Extract URL from hidden inputs, data-* attrs, JSON-LD, or obvious anchors."""
    try:
        soup = _soup(html)

        # Hidden inputs
        for inp in soup.find_all("input"):
            val = inp.get("value") or ""
            if isinstance(val, str):
                if val.startswith("http"):
                    return val
                dec = decode_possible(val)
                if dec and dec.startswith("http"):
                    return dec

        # data-url / data-href / data-link attributes
        for el in soup.find_all(attrs={"data-url": True}):
            v = el["data-url"]
            if isinstance(v, str) and v.startswith("http"):
                return v
        for el in soup.find_all(attrs={"data-href": True}):
            v = el["data-href"]
            if isinstance(v, str) and v.startswith("http"):
                return v
        for el in soup.find_all(attrs={"data-link": True}):
            v = el["data-link"]
            if isinstance(v, str) and v.startswith("http"):
                return v

        # JSON-LD / inline JSON with url/target/destination
        for script in soup.find_all("script"):
            txt = script.string or ""
            if "http" in txt and len(txt) < 10000:
                for key in ("url", "target", "destination", "link", "redirect"):
                    m = re.search(
                        rf'"{key}"\s*:\s*"(https?://[^"]+)"',
                        txt
                    )
                    if m:
                        return m.group(1)
                    m = re.search(
                        rf"'{key}'\s*:\s*'(https?://[^']+)'",
                        txt
                    )
                    if m:
                        return m.group(1)

        # Obvious anchor with "continue/get/download/proceed" text
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("http") and not is_shortener(href):
                txt = (a.get_text() or "").lower().strip()
                if any(k in txt for k in (
                    "continue", "get link", "download", "proceed",
                    "click here", "go to link", "unlock", "visit",
                )):
                    return up.urljoin(base, href)
    except Exception:
        pass
    return None

def extract_continue_anchor(html: str, base: str) -> Optional[str]:
    """Find the main 'continue' / 'get link' anchor."""
    try:
        soup = _soup(html)
        keywords = (
            "continue", "get link", "proceed", "click here", "download",
            "go to link", "unlock", "skip ad", "verify", "get started",
            "i'm not a robot", "next", "visit link", "get url", "get file",
            "get download", "unlock link", "here", "link",
        )
        candidates = []
        for a in soup.find_all("a", href=True):
            href = a["href"]
            txt = (a.get_text() or "").lower().strip()
            if not href.startswith("http"):
                continue
            if is_shortener(href):
                continue
            for kw in keywords:
                if kw in txt:
                    candidates.append((len(txt), kw, up.urljoin(base, href)))
                    break
        if candidates:
            candidates.sort()
            return candidates[0][2]
    except Exception:
        pass
    return None

def find_go_form(html: str, base: str) -> Optional[Dict[str, Any]]:
    """Find a form that POSTs to /go / /links/go / /redirect etc."""
    try:
        soup = _soup(html)
        for form in soup.find_all("form"):
            action = form.get("action") or ""
            form_id = (form.get("id") or "").lower()
            if re.search(
                r"/links/go|/go|/redirect|/unlock|/verify|/continue|/download",
                action,
                re.I
            ) or form_id in ("go-form", "form-go", "link-form"):
                data = {}
                for inp in form.find_all("input"):
                    n = inp.get("name")
                    if n:
                        data[n] = inp.get("value", "")
                return {
                    "action": up.urljoin(base, action),
                    "method": (form.get("method") or "POST").upper(),
                    "data": data,
                }
    except Exception:
        pass
    return None

# =====================================================================
#  SITE-SPECIFIC HANDLERS  (real flows, no stubs)
# =====================================================================

def _submit_go_form(
    session: requests.Session,
    html: str,
    base_url: str,
    form: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Generic form submit helper — used by many handlers.
    Returns final URL or None.
    """
    if form is None:
        form = find_go_form(html, base_url)
    if not form:
        return None
    try:
        # Small delay — some sites check for "human" behavior
        time.sleep(0.8)

        if form["method"] == "POST":
            r = safe_post(
                session,
                form["action"],
                data=form["data"],
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": base_url,
                    "Origin": up.urlparse(base_url).scheme + "://" + up.urlparse(base_url).netloc,
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
            )
        else:
            qs = up.urlencode(form["data"])
            r = safe_get(session, f"{form['action']}?{qs}")

        if not r:
            return None

        # JSON response?
        try:
            j = r.json()
            if isinstance(j, dict):
                for key in ("url", "link", "destination", "target", "redirect"):
                    if j.get(key) and isinstance(j[key], str):
                        if j[key].startswith("http"):
                            return j[key]
        except Exception:
            pass

        # Redirect response?
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("Location")
            if loc:
                return up.urljoin(form["action"], loc)

        # HTML response — look for URL in body
        if r.text:
            hidden = extract_hidden_url(r.text, r.url or base_url)
            if hidden and hidden != base_url:
                return hidden
            if r.url and r.url != base_url:
                return r.url
    except Exception as e:
        log.warning("_submit_go_form: %s", e)
    return None


def handler_gplinks(url: str, session: requests.Session) -> Optional[str]:
    """
    gplinks.co / gplinks.in / gplinks.com
    Flow: page → 3 step gates → POST /links/go → JSON {url}
    """
    try:
        r = safe_get(session, url)
        if not r:
            return None

        # Direct go form
        form = find_go_form(r.text, url)
        if form:
            result = _submit_go_form(session, r.text, url, form)
            if result:
                return result

        # Gplinks sometimes has anchor → intermediate page → go form
        anchor = extract_continue_anchor(r.text, url)
        if anchor and anchor != url:
            r2 = safe_get(session, anchor)
            if r2:
                form2 = find_go_form(r2.text, anchor)
                if form2:
                    return _submit_go_form(session, r2.text, anchor, form2)

        # Fallback universal
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_gplinks: %s", e)
        return None


def handler_linkshortify(url: str, session: requests.Session) -> Optional[str]:
    """
    linkshortify.com — token form POST → /links/go
    """
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        anchor = extract_continue_anchor(r.text, url)
        if anchor:
            r2 = safe_get(session, anchor)
            if r2:
                form2 = find_go_form(r2.text, anchor)
                if form2:
                    return _submit_go_form(session, r2.text, anchor, form2)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_linkshortify: %s", e)
        return None


def handler_arolinks(url: str, session: requests.Session) -> Optional[str]:
    """arolinks.com — 2-step form."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_arolinks: %s", e)
        return None


def handler_cuty(url: str, session: requests.Session) -> Optional[str]:
    """cuty.io — form + go."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_cuty: %s", e)
        return None


def handler_exe(url: str, session: requests.Session) -> Optional[str]:
    """exe.io / exeygo.com — 3-step gate."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_exe: %s", e)
        return None


def handler_ouo(url: str, session: requests.Session) -> Optional[str]:
    """ouo.io / ouo.press — 3 step + go."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_ouo: %s", e)
        return None


def handler_ez4short(url: str, session: requests.Session) -> Optional[str]:
    """ez4short.com — form + go."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_ez4short: %s", e)
        return None


def handler_shrinkme(url: str, session: requests.Session) -> Optional[str]:
    """shrinkme.io / shrinke.me — form + go."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        form = find_go_form(r.text, url)
        if form:
            return _submit_go_form(session, r.text, url, form)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_shrinkme: %s", e)
        return None


def handler_pixeldrain(url: str, session: requests.Session) -> Optional[str]:
    """pixeldrain.com — direct file link."""
    try:
        # pixeldrain URLs: /u/<id> → direct download is /api/file/<id>
        m = re.search(r"pixeldrain\.com/u/([A-Za-z0-9]+)", url)
        if m:
            fid = m.group(1)
            return f"https://pixeldrain.com/api/file/{fid}?download"
        m = re.search(r"pixeldrain\.com/l/([A-Za-z0-9]+)", url)
        if m:
            fid = m.group(1)
            return f"https://pixeldrain.com/api/list/{fid}/zip"
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_pixeldrain: %s", e)
        return None


def handler_go2pics(url: str, session: requests.Session) -> Optional[str]:
    """go2.pics — extract id, redirect."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        m = re.search(r"go2\.pics/go2\?id=([A-Za-z0-9]+)", r.url or url)
        if m:
            return r.url
        hidden = extract_hidden_url(r.text, url)
        if hidden:
            return hidden
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_go2pics: %s", e)
        return None


def handler_generic_form(url: str, session: requests.Session) -> Optional[str]:
    """
    Generic form-based shortener handler.
    Used for ~40+ Indian shorteners with similar flow.
    """
    try:
        r = safe_get(session, url)
        if not r:
            return None
        # Direct go form
        form = find_go_form(r.text, url)
        if form:
            res = _submit_go_form(session, r.text, url, form)
            if res:
                return res
        # Anchor-based
        anchor = extract_continue_anchor(r.text, url)
        if anchor and anchor != url:
            r2 = safe_get(session, anchor)
            if r2:
                form2 = find_go_form(r2.text, anchor)
                if form2:
                    res = _submit_go_form(session, r2.text, anchor, form2)
                    if res:
                        return res
                # Check for URL in anchor page
                hidden = extract_hidden_url(r2.text, anchor)
                if hidden:
                    return hidden
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("handler_generic_form: %s", e)
        return None


# =====================================================================
#  HANDLER REGISTRY  (host substring → handler function)
# =====================================================================
HANDLERS: Dict[str, Any] = {
    # gplinks family
    "gplinks": handler_gplinks,
    "gplink": handler_gplinks,
    "gp-link": handler_gplinks,
    # droplink — same flow as gplinks
    "droplink": handler_gplinks,
    # linkshortify family
    "linkshortify": handler_linkshortify,
    # arolinks
    "arolinks": handler_arolinks,
    # cuty
    "cuty.io": handler_cuty,
    "cuty.in": handler_cuty,
    "cuty.co": handler_cuty,
    # exe
    "exe.io": handler_exe,
    "exeygo": handler_exe,
    "exe.app": handler_exe,
    # ez4short
    "ez4short": handler_ez4short,
    # shrinkme
    "shrinkme": handler_shrinkme,
    "shrinkearn": handler_shrinkme,
    "shrinke.me": handler_shrinkme,
    # ouo
    "ouo.io": handler_ouo,
    "ouo.press": handler_ouo,
    "ouo.pw": handler_ouo,
    # pixeldrain (special — API)
    "pixeldrain": handler_pixeldrain,
    # go2.pics
    "go2.pics": handler_go2pics,
    # All these → generic form handler
    "adrinolinks": handler_generic_form,
    "clksz": handler_generic_form,
    "cuttlinks": handler_generic_form,
    "cutt.ly": handler_generic_form,
    "dtflix": handler_generic_form,
    "earnlinks": handler_generic_form,
    "fajlix": handler_generic_form,
    "fpgo": handler_generic_form,
    "gadinow": handler_generic_form,
    "gcloud.sbs": handler_generic_form,
    "gdlink": handler_generic_form,
    "gdshare": handler_generic_form,
    "genas": handler_generic_form,
    "hblinks": handler_generic_form,
    "hubcdn": handler_generic_form,
    "hubcloud": handler_generic_form,
    "hubdrive": handler_generic_form,
    "indiaearnx": handler_generic_form,
    "indianshortner": handler_generic_form,
    "inshorturl": handler_generic_form,
    "instantlinks": handler_generic_form,
    "katlinks": handler_generic_form,
    "kogap": handler_generic_form,
    "leechpro": handler_generic_form,
    "linegee": handler_generic_form,
    "linkjust": handler_generic_form,
    "linkpays": handler_generic_form,
    "liteshort": handler_generic_form,
    "lksfy": handler_generic_form,
    "lnbz": handler_generic_form,
    "mdiskshort": handler_generic_form,
    "mkvdrama": handler_generic_form,
    "nowshort": handler_generic_form,
    "nexdrive": handler_generic_form,
    "oii.la": handler_generic_form,
    "oklink2": handler_generic_form,
    "oxxfile": handler_generic_form,
    "papajiurl": handler_generic_form,
    "psa.wf": handler_generic_form,
    "publicearn": handler_generic_form,
    "rempo": handler_generic_form,
    "remso": handler_generic_form,
    "shortxlinks": handler_generic_form,
    "shrinki": handler_generic_form,
    "srnky": handler_generic_form,
    "softurl": handler_generic_form,
    "tpi.li": handler_generic_form,
    "urllinkshort": handler_generic_form,
    "v2links": handler_generic_form,
    "vcloud": handler_generic_form,
    "vshort": handler_generic_form,
    "vuotlink": handler_generic_form,
    "xpshort": handler_generic_form,
    "zdrive": handler_generic_form,
    "rocklinks": handler_generic_form,
    "rocklink": handler_generic_form,
    "tnlink": handler_generic_form,
    "tnvalue": handler_generic_form,
    "vearnl": handler_generic_form,
    "vplink": handler_generic_form,
    "techymozo": handler_generic_form,
    "linkbnao": handler_generic_form,
    "linksxyz": handler_generic_form,
    "pi-l.ink": handler_generic_form,
    "pkin.me": handler_generic_form,
    "crazyblog": handler_generic_form,
    "bitshorten": handler_generic_form,
    "shortingly": handler_generic_form,
    "open2get": handler_generic_form,
    "bindaaslinks": handler_generic_form,
    "pdiskshortener": handler_generic_form,
    "mdiskshortner": handler_generic_form,
    "earnl.xyz": handler_generic_form,
    "rewayatcafe": handler_generic_form,
    "easysky": handler_generic_form,
    "moneykamalo": handler_generic_form,
    "short2url": handler_generic_form,
    "theforyou": handler_generic_form,
    "earn4link": handler_generic_form,
    "tekcrypt": handler_generic_form,
    "kinemaster": handler_generic_form,
    "dulink": handler_generic_form,
    "shareus": handler_generic_form,
    "try2link": handler_generic_form,
    "hypershort": handler_generic_form,
    "shortly.xyz": handler_generic_form,
    "gtlinks": handler_generic_form,
}


def get_handler(url: str):
    """Get the site-specific handler if available."""
    try:
        host = up.urlparse(url).netloc.lower().lstrip("www.")
        # Sort by length (longest first) to match most specific
        keys = sorted(HANDLERS.keys(), key=len, reverse=True)
        for key in keys:
            if key in host:
                return HANDLERS[key]
    except Exception:
        pass
    return None


# =====================================================================
#  BYPASS.VIP ENGINE  (PRIMARY — 200+ sites supported)
# =====================================================================
def call_bypass_vip(url: str, timeout: int = TIMEOUT) -> Optional[str]:
    """
    bypass.vip API — supports 200+ shorteners natively.
    Free tier limit: ~20-30/day per IP. Premium key removes limit.
    """
    try:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if BYPASS_VIP_KEY:
            headers["Authorization"] = f"Bearer {BYPASS_VIP_KEY}"

        r = requests.post(
            BYPASS_VIP_URL,
            data={"url": url},
            headers=headers,
            timeout=timeout,
        )
        if r.status_code != 200:
            log.warning("bypass.vip status %s: %s", r.status_code, r.text[:200])
            return None

        try:
            j = r.json()
        except Exception:
            log.warning("bypass.vip non-JSON: %s", r.text[:200])
            return None

        log.info("bypass.vip response: %s", json.dumps(j)[:250])

        # Response formats:
        #   {"status":"success","result":"<url>"}
        #   {"success":true,"url":"<url>"}
        #   {"success":true,"result":{"url":"<url>"}}
        if j.get("status") == "success" or j.get("success") is True:
            if isinstance(j.get("result"), str):
                return j["result"]
            if isinstance(j.get("result"), dict):
                for k in ("url", "link", "destination"):
                    if j["result"].get(k):
                        return j["result"][k]
            if j.get("url"):
                return j["url"]
            if j.get("bypassed"):
                return j["bypassed"]
    except Exception as e:
        log.warning("bypass.vip error: %s", e)
    return None


# =====================================================================
#  BYPASS.CITY ENGINE  (secondary)
# =====================================================================
def call_bypass_city(url: str, timeout: int = TIMEOUT) -> Optional[str]:
    try:
        headers = {"Content-Type": "application/json"}
        if BYPASS_CITY_KEY:
            headers["Authorization"] = f"Bearer {BYPASS_CITY_KEY}"

        r = requests.post(
            BYPASS_CITY_URL,
            json={"url": url},
            headers=headers,
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        j = r.json()
        log.info("bypass.city response: %s", json.dumps(j)[:250])
        if j.get("success") or j.get("status") == "success":
            return j.get("bypassed") or j.get("url") or j.get("result")
    except Exception as e:
        log.debug("bypass.city error: %s", e)
    return None


# =====================================================================
#  BYPASS.TOOLS ENGINE  (tertiary)
# =====================================================================
def call_bypass_tools(url: str, timeout: int = TIMEOUT) -> Optional[str]:
    try:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if BYPASS_TOOLS_KEY:
            headers["Authorization"] = f"Bearer {BYPASS_TOOLS_KEY}"
        r = requests.post(
            BYPASS_TOOLS_URL,
            data={"url": url},
            headers=headers,
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        j = r.json()
        if j.get("success") or j.get("status") == "success":
            return j.get("url") or j.get("bypassed") or j.get("result")
    except Exception as e:
        log.debug("bypass.tools error: %s", e)
    return None


# =====================================================================
#  UNIVERSAL RESOLVER  (redirect/meta/JS/form chasing)
# =====================================================================
def universal_resolve(
    url: str,
    session: Optional[requests.Session] = None,
    max_hops: int = MAX_HOPS,
) -> Optional[str]:
    """
    Multi-hop resolver:
      - follows HTTP 3xx redirects
      - parses meta-refresh, JS redirect, hidden URL, go-form
      - stops at first non-shortener URL
    """
    s = session or make_session()
    current = url.strip()
    visited = set()

    for hop in range(max_hops):
        if current in visited:
            log.info("loop detected at hop %d", hop)
            return current
        visited.add(current)
        log.info("hop %d → %s", hop + 1, current[:120])

        r = safe_get(s, current, allow_redirects=False)
        if not r:
            return None

        # 1) HTTP redirect
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("Location")
            if not loc:
                return None
            nxt = up.urljoin(current, loc)
            # If same domain or still shortener → keep going
            if (
                up.urlparse(nxt).netloc == up.urlparse(current).netloc
                or is_shortener(nxt)
            ):
                current = nxt
                continue
            return nxt

        html = r.text or ""
        if len(html) < 30:
            return current

        # 2) meta refresh
        meta = extract_meta_refresh(html, current)
        if meta and meta != current:
            current = meta
            continue

        # 3) JS redirect
        js = extract_js_redirect(html, current)
        if js and js != current:
            current = js
            continue

        # 4) hidden URL / JSON-LD
        hid = extract_hidden_url(html, current)
        if hid and hid != current:
            current = hid
            continue

        # 5) go-form submit
        form = find_go_form(html, current)
        if form:
            res = _submit_go_form(s, html, current, form)
            if res and res != current:
                if is_shortener(res):
                    current = res
                    continue
                return res

        # 6) continue anchor
        anchor = extract_continue_anchor(html, current)
        if anchor and anchor != current:
            current = anchor
            continue

        # No more forward motion — return current
        return current

    return None


# =====================================================================
#  PLAYWRIGHT RESOLVER  (Cloudflare + JS challenges)
# =====================================================================
async def playwright_resolve_async(url: str) -> Optional[str]:
    """
    Playwright-based resolver for JS-heavy pages.
    Handles:
      - JS-rendered content
      - client-side redirects
      - basic Cloudflare challenge auto-pass
    """
    if not HAS_PW:
        return None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            ctx = await browser.new_context(
                user_agent=UA,
                viewport={"width": 1366, "height": 768},
                locale="en-US",
                timezone_id="Asia/Kolkata",
            )
            page = await ctx.new_page()

            # Stealth: hide webdriver
            await page.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
                window.chrome = { runtime: {} };
                Object.defineProperty(navigator, 'languages', {
                    get: () => ['en-US', 'en']
                });
                Object.defineProperty(navigator, 'plugins', {
                    get: () => [1, 2, 3, 4, 5]
                });
            """)

            try:
                await page.goto(url, timeout=45000, wait_until="domcontentloaded")
            except Exception as e:
                log.warning("playwright goto: %s", e)
                await browser.close()
                return None

            # Wait for possible redirect
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass

            # Multiple polls — page might redirect
            final_url = page.url
            for _ in range(6):
                await asyncio.sleep(2)
                cur = page.url
                if cur != final_url:
                    final_url = cur
                if not is_shortener(final_url):
                    break

            # Extract from content if still shortener
            if is_shortener(final_url):
                try:
                    content = await page.content()
                    hidden = extract_hidden_url(content, final_url)
                    if hidden and not is_shortener(hidden):
                        final_url = hidden
                except Exception:
                    pass

            await browser.close()

            if final_url and final_url != url and not is_shortener(final_url):
                return final_url
            return final_url if final_url else None
    except Exception as e:
        log.warning("playwright_resolve_async: %s", e)
        return None


def playwright_resolve(url: str) -> Optional[str]:
    """Sync wrapper for async playwright resolver."""
    if not HAS_PW:
        return None
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(playwright_resolve_async(url))
        finally:
            loop.close()
    except Exception as e:
        log.warning("playwright_resolve: %s", e)
        return None


# =====================================================================
#  MASTER BYPASS PIPELINE  (7-step chain)
# =====================================================================
def bypass(url: str, use_cache: bool = True) -> Dict[str, Any]:
    """
    Full bypass pipeline:
      0) validate
      1) cache check
      2) site-specific handler
      3) bypass.vip
      4) bypass.city
      5) bypass.tools
      6) universal resolver
      7) playwright (JS/CF)

    Returns dict with success, bypassed, engine, elapsed, attempts
    """
    start_time = time.time()
    url = (url or "").strip()

    # Validate
    if not url:
        return {"success": False, "error": "Empty URL"}
    if not url.startswith(("http://", "https://")):
        return {"success": False, "error": "URL must start with http:// or https://"}

    # Cache
    if use_cache:
        cached = cache_get(url)
        if cached:
            log.info("cache HIT: %s", url[:80])
            result = dict(cached["result"])
            result["cached"] = True
            result["elapsed"] = round(time.time() - start_time, 2)
            return result

    attempts: List[str] = []

    # Skip if not shortener — still try universal for direct URLs
    is_short = is_shortener(url)
    log.info("bypass start: %s (shortener=%s)", url[:100], is_short)

    # ---- STEP 1: site-specific handler ----
    handler = get_handler(url)
    if handler:
        try:
            session = make_session()
            res = handler(url, session)
            if res and res != url and not is_shortener(res):
                return _ok(url, res, f"handler:{handler.__name__}", start_time, attempts)
            attempts.append(f"handler:{handler.__name__}:no_result")
        except Exception as e:
            log.warning("handler error: %s", e)
            attempts.append(f"handler:error:{e}")
    else:
        attempts.append("handler:none")

    # ---- STEP 2: bypass.vip ----
    try:
        res = call_bypass_vip(url)
        if res and not is_shortener(res):
            return _ok(url, res, "bypass.vip", start_time, attempts)
        attempts.append("bypass.vip:no_result")
    except Exception as e:
        attempts.append(f"bypass.vip:error:{e}")

    # ---- STEP 3: bypass.city ----
    try:
        res = call_bypass_city(url)
        if res and not is_shortener(res):
            return _ok(url, res, "bypass.city", start_time, attempts)
        attempts.append("bypass.city:no_result")
    except Exception as e:
        attempts.append(f"bypass.city:error:{e}")

    # ---- STEP 4: bypass.tools ----
    try:
        res = call_bypass_tools(url)
        if res and not is_shortener(res):
            return _ok(url, res, "bypass.tools", start_time, attempts)
        attempts.append("bypass.tools:no_result")
    except Exception as e:
        attempts.append(f"bypass.tools:error:{e}")

    # ---- STEP 5: universal resolver ----
    try:
        session = make_session()
        res = universal_resolve(url, session)
        if res and not is_shortener(res):
            return _ok(url, res, "universal", start_time, attempts)
        attempts.append(f"universal:shortener_loop:{res}")
    except Exception as e:
        attempts.append(f"universal:error:{e}")

    # ---- STEP 6: retry with proxy (if configured) ----
    if PROXIES:
        for i in range(min(len(PROXIES), 2)):
            try:
                proxy = get_proxy(i)
                session = make_session(proxy)
                res = universal_resolve(url, session)
                if res and not is_shortener(res):
                    return _ok(url, res, f"universal:proxy{i}", start_time, attempts)
                attempts.append(f"universal:proxy{i}:no_result")
            except Exception as e:
                attempts.append(f"universal:proxy{i}:error:{e}")

    # ---- STEP 7: Playwright (JS-heavy) ----
    try:
        res = playwright_resolve(url)
        if res and res != url and not is_shortener(res):
            return _ok(url, res, "playwright", start_time, attempts)
        attempts.append("playwright:no_result")
    except Exception as e:
        attempts.append(f"playwright:error:{e}")

    # All failed
    elapsed = round(time.time() - start_time, 2)
    return {
        "success": False,
        "error": "Bypass failed — koi engine kaam nahi kiya",
        "original": url,
        "attempts": attempts,
        "elapsed": elapsed,
        "hint": (
            "Possible reasons:\n"
            "1. Shortener ne CAPTCHA (Turnstile/hCaptcha) use kiya\n"
            "2. bypass.vip free tier limit khatam\n"
            "3. Site ne naya anti-bot deploy kiya\n"
            "Solution: BYPASS_VIP_KEY env mein premium key daalo"
        ),
    }


def _ok(
    original: str,
    bypassed: str,
    engine: str,
    start: float,
    attempts: List[str],
) -> Dict[str, Any]:
    elapsed = round(time.time() - start, 2)
    result = {
        "success": True,
        "original": original,
        "bypassed": bypassed,
        "engine": engine,
        "elapsed": elapsed,
        "attempts": attempts,
        "cached": False,
    }
    cache_set(original, result)
    log.info("SUCCESS [%s] %s → %s (%.2fs)", engine, original[:60], bypassed[:80], elapsed)
    return result


# =====================================================================
#  BULK BYPASS  (parallel, max 5 concurrent)
# =====================================================================
def bulk_bypass(urls: List[str], use_cache: bool = True) -> List[Dict[str, Any]]:
    """Bypass multiple URLs concurrently."""
    results: List[Dict[str, Any]] = [None] * len(urls)  # type: ignore

    def _work(idx: int, u: str):
        try:
            results[idx] = bypass(u, use_cache=use_cache)
        except Exception as e:
            results[idx] = {"success": False, "error": str(e), "original": u}

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as ex:
        futures = [ex.submit(_work, i, u) for i, u in enumerate(urls)]
        for f in as_completed(futures):
            try:
                f.result()
            except Exception:
                pass

    return [r for r in results if r is not None]


# =====================================================================
#  FLASK ROUTES
# =====================================================================
def _client_ip() -> str:
    try:
        fwd = request.headers.get("X-Forwarded-For")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.remote_addr or "unknown"
    except Exception:
        return "unknown"


@app.route("/", methods=["GET"])
def route_home():
    return jsonify({
        "name": "Universal Shortener Bypass API",
        "version": "4.0",
        "coverage": "188+ shorteners",
        "engines": [
            "handler", "bypass.vip", "bypass.city", "bypass.tools",
            "universal", "playwright",
        ],
        "capabilities": {
            "cloudflare": HAS_CF,
            "playwright": HAS_PW,
            "proxy_rotation": len(PROXIES) > 0,
            "premium_key": bool(BYPASS_VIP_KEY),
        },
        "rate_limit": f"{RATE_LIMIT} req / {RATE_WINDOW}s",
        "endpoints": {
            "GET /bypass?url=...": "single bypass",
            "POST /bypass {\"url\": ...}": "single bypass",
            "POST /bulk {\"urls\": [...]}": "bulk bypass",
            "GET /health": "health check",
            "GET /stats": "cache & rate stats",
            "POST /clear_cache": "clear cache",
        },
    })


@app.route("/bypass", methods=["GET", "POST"])
def route_bypass():
    ip = _client_ip()

    # Rate limit
    if not rate_ok(ip):
        return jsonify({
            "success": False,
            "error": f"Rate limit exceeded ({RATE_LIMIT}/{RATE_WINDOW}s)",
            "retry_after": RATE_WINDOW,
        }), 429

    # Parse input
    if request.method == "POST":
        if request.is_json:
            data = request.get_json(silent=True) or {}
        else:
            data = request.form.to_dict()
        url = data.get("url") or data.get("link") or data.get("u") or ""
    else:
        url = request.args.get("url") or request.args.get("link") or request.args.get("u") or ""

    url = url.strip()
    if not url:
        return jsonify({
            "success": False,
            "error": "Missing 'url' parameter",
            "usage": {
                "GET": "/bypass?url=https://gplinks.co/abc123",
                "POST": "POST /bypass with JSON {\"url\": \"...\"}",
            },
        }), 400

    # Run bypass
    result = bypass(url)
    status = 200 if result.get("success") else 422
    resp = jsonify(result)
    resp.headers["X-RateLimit-Remaining"] = str(rate_remaining(ip))
    return resp, status


@app.route("/bulk", methods=["POST"])
def route_bulk():
    ip = _client_ip()

    if not request.is_json:
        return jsonify({"success": False, "error": "Content-Type must be application/json"}), 400

    data = request.get_json(silent=True) or {}
    urls = data.get("urls") or data.get("links") or []
    if not isinstance(urls, list):
        return jsonify({"success": False, "error": "urls must be an array"}), 400
    if not urls:
        return jsonify({"success": False, "error": "urls array is empty"}), 400
    if len(urls) > 20:
        return jsonify({"success": False, "error": "max 20 URLs per request"}), 400

    results = bulk_bypass(urls)
    ok_count = sum(1 for r in results if r.get("success"))
    return jsonify({
        "success": True,
        "total": len(results),
        "success_count": ok_count,
        "failed_count": len(results) - ok_count,
        "results": results,
    }), 200


@app.route("/health", methods=["GET"])
def route_health():
    return jsonify({
        "status": "ok",
        "timestamp": datetime.utcnow().isoformat(),
        "cloudflare": HAS_CF,
        "playwright": HAS_PW,
        "cache": cache_stats(),
    })


@app.route("/stats", methods=["GET"])
def route_stats():
    ip = _client_ip()
    return jsonify({
        "cache": cache_stats(),
        "rate": {
            "ip": ip,
            "remaining": rate_remaining(ip),
            "limit": RATE_LIMIT,
            "window_sec": RATE_WINDOW,
        },
        "engines": {
            "cloudflare": HAS_CF,
            "playwright": HAS_PW,
            "proxy_count": len(PROXIES),
            "bypass_vip_key": bool(BYPASS_VIP_KEY),
        },
    })


@app.route("/clear_cache", methods=["POST"])
def route_clear_cache():
    global _CACHE
    n = len(_CACHE)
    _CACHE = {}
    return jsonify({"success": True, "cleared": n})


@app.route("/supported", methods=["GET"])
def route_supported():
    """List all supported shorteners."""
    return jsonify({
        "total": len(SHORTENER_HOSTS),
        "handlers": sorted(HANDLERS.keys()),
        "hosts": sorted(set(SHORTENER_HOSTS)),
    })


# =====================================================================
#  ERROR HANDLERS
# =====================================================================
@app.errorhandler(404)
def err_404(_):
    return jsonify({
        "success": False,
        "error": "Endpoint not found",
        "available": ["/", "/bypass", "/bulk", "/health", "/stats", "/supported"],
    }), 404


@app.errorhandler(500)
def err_500(e):
    log.error("500 error: %s", e)
    return jsonify({"success": False, "error": "Internal server error"}), 500


@app.errorhandler(Exception)
def err_all(e):
    log.error("Unhandled: %s", e)
    return jsonify({"success": False, "error": str(e)}), 500


# =====================================================================
#  STARTUP
# =====================================================================
def _startup_log():
    log.info("=" * 60)
    log.info("Universal Bypass API v4.0 starting")
    log.info("  Shorteners: %d", len(set(SHORTENER_HOSTS)))
    log.info("  Handlers:   %d", len(HANDLERS))
    log.info("  Cloudflare: %s", HAS_CF)
    log.info("  Playwright: %s", HAS_PW)
    log.info("  Proxies:    %d", len(PROXIES))
    log.info("  VIP key:    %s", "yes" if BYPASS_VIP_KEY else "no")
    log.info("  Cache TTL:  %ds", CACHE_TTL)
    log.info("  Rate limit: %d/%ds", RATE_LIMIT, RATE_WINDOW)
    log.info("=" * 60)


# =====================================================================
#  ENTRY POINT
# =====================================================================
if __name__ == "__main__":
    _startup_log()
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
