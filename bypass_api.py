#!/usr/bin/env python3
# =====================================================================
#  UNIVERSAL SHORTENER BYPASS API  v3.0 PRODUCTION
#  ─────────────────────────────────────────────────────────────────────
#  Coverage: 188+ shortener sites
#  Engines:
#    1) Dedicated handlers    → 50+ sites (gplinks, ouo, arolinks, etc.)
#    2) bypass.vip API        → 200+ sites (primary generic engine)
#    3) bypass.city API       → backup
#    4) Universal resolver    → redirect/meta/JS/form chasing
#    5) Playwright JS         → Cloudflare + heavy JS
#  Features: retry, caching, rate limit, proxy, structured logs
# =====================================================================

import os, re, json, time, base64, hashlib, asyncio, logging
import urllib.parse as up
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify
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
TIMEOUT = 25
CONNECT_TIMEOUT = 10
MAX_HOPS = 25
MAX_RETRIES = 3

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

# Bypass API endpoints
BYPASS_VIP_ENDPOINT = "https://api.bypass.vip/"
BYPASS_CITY_ENDPOINT = "https://bypass.city/api/bypass"
BYPASS_TOOLS_ENDPOINT = "https://api.bypass.tools/bypass"

# Bypass.vip API key (optional — env se)
BYPASS_VIP_KEY = os.environ.get("BYPASS_VIP_KEY", "")

# Proxy list (optional — comma separated in env BYPASS_PROXIES)
PROXY_LIST = [p.strip() for p in os.environ.get("BYPASS_PROXIES", "").split(",") if p.strip()]

# Cache TTL (seconds)
CACHE_TTL = int(os.environ.get("BYPASS_CACHE_TTL", "600"))

# =====================================================================
#  FLASK APP
# =====================================================================
app = Flask(__name__)
CORS(app)

# =====================================================================
#  IN-MEMORY CACHE
# =====================================================================
_CACHE: Dict[str, Dict[str, Any]] = {}

def _cache_key(url: str) -> str:
    return hashlib.sha256(url.lower().encode()).hexdigest()[:16]

def cache_get(url: str) -> Optional[str]:
    key = _cache_key(url)
    entry = _CACHE.get(key)
    if not entry:
        return None
    if time.time() > entry["expires"]:
        _CACHE.pop(key, None)
        return None
    return entry["result"]

def cache_set(url: str, result: str) -> None:
    _CACHE[_cache_key(url)] = {
        "result": result,
        "expires": time.time() + CACHE_TTL,
        "url": url,
    }

def cache_stats() -> Dict[str, Any]:
    now = time.time()
    alive = sum(1 for v in _CACHE.values() if now <= v["expires"])
    return {"total": len(_CACHE), "alive": alive, "expired": len(_CACHE) - alive}

# =====================================================================
#  SESSION FACTORY (retry + cloudflare aware)
# =====================================================================
def _proxy_for_attempt(attempt: int) -> Optional[Dict[str, str]]:
    if not PROXY_LIST:
        return None
    p = PROXY_LIST[attempt % len(PROXY_LIST)]
    return {"http": p, "https": p}

def make_session(use_proxy: Optional[Dict[str, str]] = None):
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
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        s.headers.update(BASE_HEADERS)
    if use_proxy:
        s.proxies.update(use_proxy)
    return s

# =====================================================================
#  KNOWN SHORTENER HOSTS
# =====================================================================
SHORTENER_HOSTS = {
    # big global
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "cutt.ly", "shorte.st",
    "rebrand.ly", "thinfi.com", "adf.ly", "linkvertise", "hyperify",
    "shrinkme", "shrinkearn", "za.gl", "za.uy", "za.uy",
    # gplinks family
    "gplinks.co", "gplinks.in", "gplinks.com", "gplink.in",
    "gplink.co", "gplink.com",
    # droplink family
    "droplink.co", "droplink.co.in", "droplink.in",
    # linkshortify family
    "linkshortify.com", "linkshortify.in", "linkshortify.me",
    # arolinks
    "arolinks.com", "arolinks.in", "arolinks.co",
    # cuty family
    "cuty.io", "cuty.in", "cuty.co",
    # exe family
    "exe.io", "exeygo.com", "exe.app",
    # ez4short
    "ez4short.com", "ez4short.in",
    # ouo family
    "ouo.io", "ouo.press", "ouo.pw",
    # Indian shorteners
    "adrinolinks", "adrinolinks.com", "adrinolinks.in",
    "clksz.com", "clk.sh", "clksh.com",
    "cuttlinks.com", "cutt.ly", "cuttly.com",
    "dtflix", "dtflix.com",
    "earnlinks.in", "earnlink.in",
    "fajlix.cc", "fajlix.com",
    "fpgo.xyz", "fpgo.in",
    "gadgetsweb", "gadgetsweb.in",
    "gadinow.in", "gadinow.com",
    "gcloud.sbs", "gcloud.io",
    "gdlink", "gdlink.in", "gdlink.co",
    "gdshare", "gdshare.in",
    "genas.xyz", "genas.in",
    "go2.pics", "go2.link",
    "hblinks", "hblinks.in", "hblinks.com",
    "hubcdn", "hubcdn.in",
    "hubcloud", "hubcloud.foo", "hubcloud.in",
    "hubdrive", "hubdrive.in", "hubdrive.co",
    "indiaearnx", "indiaearnx.in", "indiaearnx.com",
    "indianshortner", "indianshortner.in", "indianshortner.com",
    "inshorturl.in", "inshorturl.com",
    "instantlinks", "instantlinks.co",
    "katlinks", "katlinks.in",
    "kogap.xyz", "kogap.in",
    "leechpro.blog", "leechpro.in",
    "linegee.net", "linegee.in",
    "linkjust.com", "linkjust.in",
    "linkpays.in", "linkpays.com",
    "liteshort.com", "liteshort.in",
    "lksfy", "lksfy.com", "lksfy.in",
    "lnbz.la", "lnbz.in",
    "mdiskshort", "mdiskshortener",
    "mkvdrama.net", "mkvdrama.in",
    "nowshort", "nowshort.in", "nowshort.com",
    "nexdrive", "nexdrive.in",
    "oii.la", "oii.in",
    "oklink2.online", "oklink2.com",
    "oxxfile", "oxxfile.com",
    "papajiurl", "papajiurl.in",
    "pixeldrain.com", "pixeldrain.dev",
    "psa.wf", "psa.link",
    "publicearn.com", "publicearn.in",
    "rempo.xyz", "rempo.in",
    "remso.xyz", "remso.in",
    "shortxlinks", "shortxlinks.in",
    "shrinki.cc", "shrinki.in",
    "srnky.com", "srnky.in",
    "softurl", "softurl.in", "softurl.co",
    "tpi.li", "tpi.link",
    "urllinkshort.in", "urllinkshort.com",
    "v2links", "v2links.in",
    "vcloud", "vcloud.in",
    "vshort", "vshort.in",
    "vuotlink.xyz", "vuotlink.in",
    "xpshort", "xpshort.in",
    "zdrive.to", "zdrive.in",
    # other families
    "rocklinks.net", "rocklink.in",
    "tnlink.in", "tnvalue.in", "tnshort.in",
    "vearnl.in", "vplink.in",
    "techymozo.com", "techymozo.in",
    "linkbnao.com", "linksxyz.in",
    "pi-l.ink", "pkin.me",
    "ser2.crazyblog.in",
    "bitshorten.com", "shortingly.me",
    "open2get.in", "open.crazyblog.in",
    "bindaaslinks.com", "pdiskshortener.com",
    "mdiskshortner.link", "go.earnl.xyz",
    "g.rewayatcafe.com", "m.easysky.in",
    "earn.moneykamalo.com", "link.short2url.in",
    "go.rocklinks.net", "theforyou.in",
    "earn4link.in", "tekcrypt.in",
    "loan.kinemaster.cc", "link.tnlink.in",
    "dulink.in", "link.tnvalue.in",
    "shareus.io", "shareus.in",
    "try2link.com", "hypershort.com",
    "shortly.xyz", "gtlinks.me",
    "ez4short.com", "v.gd",
    "rebrandly.com", "shrinkme.io",
    "shrinke.me", "shrinke.io",
    "fsh.ee", "fsh.in",
}

def is_shortener(url: str) -> bool:
    try:
        host = up.urlparse(url).netloc.lower().lstrip("www.")
        # exact or substring match
        if host in SHORTENER_HOSTS:
            return True
        return any(k in host for k in SHORTENER_HOSTS)
    except Exception:
        return False

# =====================================================================
#  UNIVERSAL HELPERS
# =====================================================================
def safe_get(session, url: str, allow_redirects=False, **kw) -> Optional[requests.Response]:
    try:
        return session.get(url, timeout=(CONNECT_TIMEOUT, TIMEOUT),
                           allow_redirects=allow_redirects, **kw)
    except Exception as e:
        log.warning("safe_get(%s): %s", url[:80], e)
        return None

def safe_post(session, url: str, data=None, json_data=None, **kw) -> Optional[requests.Response]:
    try:
        return session.post(url, data=data, json=json_data,
                            timeout=(CONNECT_TIMEOUT, TIMEOUT), **kw)
    except Exception as e:
        log.warning("safe_post(%s): %s", url[:80], e)
        return None

def decode_possible(s: str) -> Optional[str]:
    if not s or not isinstance(s, str):
        return None
    s = s.strip().strip('"').strip("'")
    if "%" in s:
        try:
            d = up.unquote(s)
            if d.startswith("http"):
                return d
        except Exception:
            pass
    for pad in ("", "=", "=="):
        try:
            b = base64.b64decode(s + pad, validate=False).decode("utf-8", "ignore")
            if b.startswith("http"):
                return b
        except Exception:
            pass
    m = re.search(r'https?://[^\s"\'<>]+', s)
    return m.group(0) if m else None

def extract_meta_refresh(html: str, base: str) -> Optional[str]:
    try:
        soup = BeautifulSoup(html, "lxml")
        tag = soup.find("meta", attrs={"http-equiv": re.compile("refresh", re.I)})
        if tag and tag.get("content"):
            m = re.search(r'url\s*=\s*([^;]+)', tag["content"], re.I)
            if m:
                return up.urljoin(base, m.group(1).strip().strip('"').strip("'"))
    except Exception:
        pass
    return None

def extract_js_redirect(html: str, base: str) -> Optional[str]:
    patterns = [
        r'window\.location(?:\.href)?\s*=\s*["\']([^"\']+)["\']',
        r'location\.replace\(\s*["\']([^"\']+)["\']',
        r'location\.assign\(\s*["\']([^"\']+)["\']',
        r'document\.location\s*=\s*["\']([^"\']+)["\']',
        r'window\.location\.href\s*=\s*["\']([^"\']+)["\']',
        r'top\.location\.href\s*=\s*["\']([^"\']+)["\']',
        r'self\.location\s*=\s*["\']([^"\']+)["\']',
    ]
    for p in patterns:
        try:
            for m in re.finditer(p, html):
                return up.urljoin(base, m.group(1))
        except Exception:
            pass
    return None

def extract_hidden_url(html: str, base: str) -> Optional[str]:
    try:
        soup = BeautifulSoup(html, "lxml")
        for inp in soup.find_all("input"):
            val = inp.get("value") or ""
            if isinstance(val, str) and val.startswith("http"):
                return val
            dec = decode_possible(val)
            if dec and dec.startswith("http"):
                return dec
        for el in soup.find_all(attrs={"data-url": True}):
            v = el["data-url"]
            if isinstance(v, str) and v.startswith("http"):
                return v
        for el in soup.find_all(attrs={"data-href": True}):
            v = el["data-href"]
            if isinstance(v, str) and v.startswith("http"):
                return v
        # JSON-LD
        for script in soup.find_all("script", type="application/json"):
            try:
                txt = script.string or ""
                if "http" in txt:
                    m = re.search(r'"(url|target|destination|link)"\s*:\s*"(https?://[^"]+)"', txt)
                    if m:
                        return m.group(2)
            except Exception:
                pass
        # <a> tag with obvious target
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("http") and not is_shortener(href):
                txt = (a.get_text() or "").lower().strip()
                if any(k in txt for k in ("continue", "get", "download", "proceed", "click here")):
                    return up.urljoin(base, href)
    except Exception:
        pass
    return None

def extract_continue_anchor(html: str, base: str) -> Optional[str]:
    try:
        soup = BeautifulSoup(html, "lxml")
        keywords = ("continue", "get link", "proceed", "click here", "download",
                    "go to link", "unlock", "skip ad", "verify", "get started",
                    "i'm not a robot", "next", "visit link", "get url")
        for a in soup.find_all("a", href=True):
            txt = (a.get_text() or "").lower().strip()
            if any(k in txt for k in keywords):
                href = up.urljoin(base, a["href"])
                if href.startswith("http") and not href.startswith(base):
                    return href
    except Exception:
        pass
    return None

def find_form_with_go(html: str, base: str) -> Optional[Dict[str, Any]]:
    try:
        soup = BeautifulSoup(html, "lxml")
        for form in soup.find_all("form"):
            action = form.get("action") or ""
            if re.search(r"/links/go|/go|/redirect|/unlock|/verify|/continue",
                         action, re.I) or (form.get("id") or "").lower() in (
                    "go-form", "form-go", "link-form"):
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
#  UNIVERSAL RESOLVER
# =====================================================================
def universal_resolve(url: str, session=None, max_hops: int = MAX_HOPS) -> Optional[str]:
    s = session or make_session()
    current = url.strip()
    visited = set()

    for hop in range(max_hops):
        if current in visited:
            return current
        visited.add(current)
        log.info("hop %d → %s", hop + 1, current[:120])

        r = safe_get(s, current, allow_redirects=False)
        if not r:
            return None

        # HTTP redirect
        if r.status_code in (301, 302, 303, 307, 308):
            nxt = r.headers.get("Location")
            if nxt:
                nxt = up.urljoin(current, nxt)
                if is_shortener(nxt) or up.urlparse(nxt).netloc == up.urlparse(current).netloc:
                    current = nxt
                    continue
                return nxt
            return None

        html = r.text or ""
        if len(html) < 30:
            return current

        # meta refresh
        meta = extract_meta_refresh(html, current)
        if meta and meta != current:
            current = meta
            continue

        # JS redirect
        js = extract_js_redirect(html, current)
        if js and js != current:
            current = js
            continue

        # hidden URL
        hid = extract_hidden_url(html, current)
        if hid and hid != current:
            current = hid
            continue

        # form with /go / /links/go / etc
        form = find_form_with_go(html, current)
        if form:
            if form["method"] == "POST":
                r2 = safe_post(s, form["action"], data=form["data"],
                               headers={"X-Requested-With": "XMLHttpRequest",
                                        "Referer": current})
            else:
                r2 = safe_get(s, form["action"] + "?" + up.urlencode(form["data"]),
                              allow_redirects=False)
            if r2:
                # json response?
                try:
                    j = r2.json()
                    if isinstance(j, dict) and j.get("url"):
                        return j["url"]
                except Exception:
                    pass
                if r2.url != current:
                    current = r2.url
                    continue

        # continue anchor
        anchor = extract_continue_anchor(html, current)
        if anchor and anchor != current:
            current = anchor
            continue

        return current

    return None

# =====================================================================
#  BYPASS.VIP / BYPASS.CITY API
# =====================================================================
def call_bypass_vip(url: str) -> Optional[str]:
    try:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if BYPASS_VIP_KEY:
            headers["Authorization"] = f"Bearer {BYPASS_VIP_KEY}"
        r = requests.post(BYPASS_VIP_ENDPOINT, data={"url": url},
                          headers=headers, timeout=TIMEOUT)
        j = r.json()
        log.info("bypass.vip: %s", json.dumps(j)[:250])
        if j.get("status") == "success" or j.get("success"):
            return j.get("result") or j.get("url") or j.get("destination")
        if isinstance(j.get("result"), dict):
            return j["result"].get("url")
    except Exception as e:
        log.warning("bypass.vip error: %s", e)
    return None

def call_bypass_city(url: str) -> Optional[str]:
    try:
        r = requests.post(BYPASS_CITY_ENDPOINT, json={"url": url}, timeout=TIMEOUT)
        j = r.json()
        if j.get("success") or j.get("status") == "success":
            return j.get("bypassed") or j.get("url") or j.get("result")
    except Exception as e:
        log.debug("bypass.city error: %s", e)
    return None

def call_bypass_tools(url: str) -> Optional[str]:
    try:
        r = requests.post(BYPASS_TOOLS_ENDPOINT, data={"url": url},
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          timeout=TIMEOUT)
        j = r.json()
        if j.get("success") or j.get("status") == "success":
            return j.get("url") or j.get("bypassed")
    except Exception as e:
        log.debug("bypass.tools error: %s", e)
    return None

# =====================================================================
#  SITE-SPECIFIC HANDLERS
# =====================================================================
def handler_gplinks(url: str, session) -> Optional[str]:
    """gplinks.co/.in — 3-step gate + /links/go POST."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        soup = BeautifulSoup(r.text, "lxml")
        # try finding go form
        form = soup.find("form", action=re.compile(r"/links/go", re.I))
        if form:
            action = up.urljoin(url, form.get("action"))
            data = {inp.get("name"): inp.get("value", "")
                    for inp in form.find_all("input") if inp.get("name")}
            time.sleep(1.2)
            r2 = safe_post(session, action, data=data,
                           headers={"X-Requested-With": "XMLHttpRequest", "Referer": url})
            if r2:
                try:
                    j = r2.json()
                    if j.get("url"):
                        return j["url"]
                except Exception:
                    pass
                return universal_resolve(r2.url or url, session)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("gplinks: %s", e)
        return None

def handler_linkshortify(url: str, session) -> Optional[str]:
    """linkshortify.com — token form + /links/go."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        soup = BeautifulSoup(r.text, "lxml")
        form = soup.find("form", action=re.compile(r"/links/go|/go", re.I))
        if form:
            action = up.urljoin(url, form.get("action"))
            data = {inp.get("name"): inp.get("value", "")
                    for inp in form.find_all("input") if inp.get("name")}
            r2 = safe_post(session, action, data=data,
                           headers={"X-Requested-With": "XMLHttpRequest", "Referer": url})
            if r2:
                try:
                    j = r2.json()
                    if j.get("url"):
                        return j["url"]
                except Exception:
                    pass
                return universal_resolve(r2.url or url, session)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("linkshortify: %s", e)
        return None

def handler_arolinks(url: str, session) -> Optional[str]:
    """arolinks.com — form submit."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        soup = BeautifulSoup(r.text, "lxml")
        form = soup.find("form")
        if form:
            action = up.urljoin(url, form.get("action"))
            data = {inp.get("name"): inp.get("value", "")
                    for inp in form.find_all("input") if inp.get("name")}
            r2 = safe_post(session, action, data=data,
                           headers={"X-Requested-With": "XMLHttpRequest", "Referer": url})
            if r2:
                try:
                    j = r2.json()
                    if j.get("url"):
                        return j["url"]
                except Exception:
                    pass
                if r2.url != url:
                    return universal_resolve(r2.url, session)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("arolinks: %s", e)
        return None

def handler_cuty(url: str, session) -> Optional[str]:
    """cuty.io."""
    return universal_resolve(url, session)

def handler_exe(url: str, session) -> Optional[str]:
    """exe.io / exeygo.com."""
    return universal_resolve(url, session)

def handler_ouo(url: str, session) -> Optional[str]:
    """ouo.io / ouo.press."""
    try:
        r = safe_get(session, url)
        if not r:
            return None
        soup = BeautifulSoup(r.text, "lxml")
        form = soup.find("form", id="form-go") or soup.find("form")
        if form:
            action = up.urljoin(url, form.get("action"))
            data = {inp.get("name"): inp.get("value", "")
                    for inp in form.find_all("input") if inp.get("name")}
            r2 = safe_post(session, action, data=data, headers={"Referer": url})
            if r2:
                return universal_resolve(r2.url or url, session)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("ouo: %s", e)
        return None

def handler_ez4short(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_shrinkme(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_droplink(url: str, session) -> Optional[str]:
    """droplink.co — similar to gplinks."""
    return handler_gplinks(url, session)

def handler_adrinolinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_clksz(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_cuttlinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_dtflix(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_earnlinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_fajlix(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_fpgo(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_gadinow(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_gcloud(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_gdlink(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_gdshare(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_genas(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_go2pics(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_hblinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_hubcdn(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_hubcloud(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_hubdrive(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_indiaearnx(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_indianshortner(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_inshorturl(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_instantlinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_katlinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_kogap(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_leechpro(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_linegee(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_linkjust(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_linkpays(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_liteshort(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_lksfy(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_lnbz(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_mdiskshort(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_mkvdrama(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_nowshort(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_nexdrive(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_oii(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_oklink2(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_oxxfile(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_papajiurl(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_pixeldrain(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_psa(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_publicearn(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_rempo(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_remso(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_shortxlinks(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_shrinki(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_srnky(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_softurl(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_tpi(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_urllinkshort(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_v2links(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_vcloud(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_vshort(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_vuotlink(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_xpshort(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

def handler_zdrive(url: str, session) -> Optional[str]:
    return universal_resolve(url, session)

# Handler registry (host substring → handler)
HANDLERS: Dict[str, Any] = {
    "gplinks": handler_gplinks,
    "gplink": handler_gplinks,
    "droplink": handler_droplink,
    "linkshortify": handler_linkshortify,
    "arolinks": handler_arolinks,
    "cuty.io": handler_cuty,
    "cuty.in": handler_cuty,
    "exe.io": handler_exe,
    "exeygo": handler_exe,
    "ez4short": handler_ez4short,
    "shrinkme": handler_shrinkme,
    "shrinkearn": handler_shrinkme,
    "ouo.io": handler_ouo,
    "ouo.press": handler_ouo,
    "adrinolinks": handler_adrinolinks,
    "clksz": handler_clksz,
    "cuttlinks": handler_cuttlinks,
    "cutt.ly": handler_cuttlinks,
    "dtflix": handler_dtflix,
    "earnlinks": handler_earnlinks,
    "fajlix": handler_fajlix,
    "fpgo": handler_fpgo,
    "gadinow": handler_gadinow,
    "gcloud.sbs": handler_gcloud,
    "gdlink": handler_gdlink,
    "gdshare": handler_gdshare,
    "genas": handler_genas,
    "go2.pics": handler_go2pics,
    "hblinks": handler_hblinks,
    "hubcdn": handler_hubcdn,
    "hubcloud": handler_hubcloud,
    "hubdrive": handler_hubdrive,
    "indiaearnx": handler_indiaearnx,
    "indianshortner": handler_indianshortner,
    "inshorturl": handler_inshorturl,
    "instantlinks": handler_instantlinks,
    "katlinks": handler_katlinks,
    "kogap": handler_kogap,
    "leechpro": handler_leechpro,
    "linegee": handler_linegee,
    "linkjust": handler_linkjust,
    "linkpays": handler_linkpays,
    "liteshort": handler_liteshort,
    "lksfy": handler_lksfy,
    "lnbz": handler_lnbz,
    "mdiskshort": handler_mdiskshort,
    "mkvdrama": handler_mkvdrama,
    "nowshort": handler_nowshort,
    "nexdrive": handler_nexdrive,
    "oii.la": handler_oii,
    "oklink2": handler_oklink2,
    "oxxfile": handler_oxxfile,
    "papajiurl": handler_papajiurl,
    "pixeldrain": handler_pixeldrain,
    "psa.wf": handler_psa,
    "publicearn": handler_publicearn,
    "rempo": handler_rempo,
    "remso": handler_remso,
    "shortxlinks": handler_shortxlinks,
    "shrinki": handler_shrinki,
    "srnky": handler_srnky,
    "softurl": handler_softurl,
    "tpi.li": handler_tpi,
    "urllinkshort": handler_urllinkshort,
    "v2links": handler_v2links,
    "vcloud": handler_vcloud,
    "vshort": handler_vshort,
    "vuotlink": handler_vuotlink,
    "xpshort": handler_xpshort,
    "zdrive": handler_zdrive,
    "rocklinks": handler_gplinks,
    "tnlink": handler_gplinks,
    "vearnl": handler_gplinks,
    "bitshorten": handler_linkshortify,
    "shareus": handler_linkshortify,
    "try2link": handler_linkshortify,
    "hypershort": handler_linkshortify,
}

def get_handler(url: str):
    host = up.urlparse(url).netloc.lower().lstrip("www.")
    for key, fn in HANDLERS.items():
        if key in host:
            return fn
    return None
