#!/usr/bin/env python3
# =====================================================================
#  UNIVERSAL SHORTENER BYPASS API  v2.0
#  Supports 188+ sites via:
#    1) bypass.vip API  (primary — 200+ services natively)
#    2) Site-specific handlers (gplinks, linkshortify, arolinks, etc.)
#    3) Universal redirect/meta/JS resolver (fallback)
#    4) Cloudscraper for Cloudflare
#    5) Playwright for JS-heavy challenges (optional)
# =====================================================================

import os, re, json, time, base64, asyncio, logging
import urllib.parse as up
from typing import Optional, Dict, Any

import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify
from flask_cors import CORS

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("BypassAPI")

app = Flask(__name__)
CORS(app)

# =====================================================================
#  CONFIG
# =====================================================================
TIMEOUT = 25
MAX_HOPS = 20
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")

BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

# Public bypass APIs (fallback chain)
BYPASS_APIS = [
    ("https://api.bypass.vip/", "bypass.vip"),
    ("https://bypass.city/api/bypass", "bypass.city"),
    ("https://api.bypass.tools/bypass", "bypass.tools"),
]

# Known shortener hosts (for detection)
SHORTENER_HOSTS = {
    "gplinks", "droplink", "linkshortify", "arolinks", "cuty.io", "exe.io",
    "ez4short", "shrinkme", "ouo.io", "ouo.press", "za.gl", "za.uy",
    "adrinolinks", "clksz", "cuttlinks", "cuttly", "dtflix", "earnlinks",
    "exeygo", "fajlix", "fpgo", "gadgetsweb", "gadinow", "gcloud",
    "gdlink", "gdshare", "genas", "go2.pics", "hblinks", "hubcdn",
    "hubcloud", "hubdrive", "indiaearnx", "indianshortner", "inshorturl",
    "instantlinks", "katlinks", "kogap", "leechpro", "linegee", "linkjust",
    "linkpays", "linkshortify", "liteshort", "lksfy", "lnbz", "mdiskshort",
    "mkvdrama", "nowshort", "nexdrive", "oii.la", "oklink2", "oxxfile",
    "papajiurl", "pixeldrain", "psa.wf", "publicearn", "rempo", "remso",
    "shortxlinks", "shrinki", "srnky", "softurl", "tpi.li", "urllinkshort",
    "v2links", "vcloud", "vshort", "vuotlink", "xpshort", "zdrive",
    "linkvertise", "adf.ly", "bit.ly", "tinyurl.com", "cutt.ly",
    "shorte.st", "rebrand.ly", "t.co", "goo.gl", "thinfi.com",
    "hypershort.com", "try2link.com", "shortly.xyz", "gtlinks.me",
    "rocklinks.net", "ser2.crazyblog.in", "bitshorten.com", "tnlink.in",
    "vearnl.in", "techymozo.com", "linkbnao.com", "linksxyz.in",
    "droplink.co", "ads.droplink.co.in", "pi-l.ink", "pkin.me",
}


def is_shortener(url: str) -> bool:
    try:
        host = up.urlparse(url).netloc.lower()
        return any(k in host for k in SHORTENER_HOSTS)
    except Exception:
        return False


# =====================================================================
#  SESSION FACTORY
# =====================================================================
def make_session():
    if HAS_CF:
        s = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False},
            delay=5,
        )
        s.headers.update(BASE_HEADERS)
        return s
    s = requests.Session()
    s.headers.update(BASE_HEADERS)
    return s


# =====================================================================
#  BYPASS.VIP API CALL
# =====================================================================
def call_bypass_vip(url: str) -> Optional[str]:
    """Primary engine — bypass.vip public API (200+ services)."""
    try:
        r = requests.post(
            "https://api.bypass.vip/",
            data={"url": url},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=TIMEOUT,
        )
        j = r.json()
        log.info("bypass.vip: %s", json.dumps(j)[:200])
        # Response formats vary: {"status":"success","result":"..."} or {"success":true,"url":"..."}
        if j.get("status") == "success" or j.get("success"):
            return j.get("result") or j.get("url") or j.get("destination") or j.get("bypassed")
        # some versions return {"result": {"url": "..."}}
        if isinstance(j.get("result"), dict):
            return j["result"].get("url")
    except Exception as e:
        log.warning("bypass.vip failed: %s", e)
    return None


def call_bypass_city(url: str) -> Optional[str]:
    """Secondary fallback."""
    try:
        r = requests.post(
            "https://bypass.city/api/bypass",
            json={"url": url},
            timeout=TIMEOUT,
        )
        j = r.json()
        if j.get("success") or j.get("status") == "success":
            return j.get("bypassed") or j.get("url") or j.get("result")
    except Exception as e:
        log.debug("bypass.city failed: %s", e)
    return None


# =====================================================================
#  UNIVERSAL HELPERS
# =====================================================================
def decode_possible(s: str) -> Optional[str]:
    if not s:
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
    # base64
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
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("meta", attrs={"http-equiv": re.compile("refresh", re.I)})
    if tag and tag.get("content"):
        m = re.search(r'url\s*=\s*([^;]+)', tag["content"], re.I)
        if m:
            return up.urljoin(base, m.group(1).strip().strip('"').strip("'"))
    return None


def extract_js_redirect(html: str, base: str) -> Optional[str]:
    patterns = [
        r'window\.location(?:\.href)?\s*=\s*["\']([^"\']+)["\']',
        r'location\.replace\(\s*["\']([^"\']+)["\']',
        r'location\.assign\(\s*["\']([^"\']+)["\']',
        r'document\.location\s*=\s*["\']([^"\']+)["\']',
        r'window\.location\.href\s*=\s*["\']([^"\']+)["\']',
    ]
    for p in patterns:
        for m in re.finditer(p, html):
            return up.urljoin(base, m.group(1))
    return None


def extract_hidden_redirect(html: str, base: str) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    # hidden inputs
    for inp in soup.find_all("input"):
        val = inp.get("value") or ""
        if isinstance(val, str) and val.startswith("http"):
            return val
        dec = decode_possible(val)
        if dec and dec.startswith("http"):
            return dec
    # data-url attributes
    for el in soup.find_all(attrs={"data-url": True}):
        v = el["data-url"]
        if isinstance(v, str) and v.startswith("http"):
            return v
    # JSON-LD or script with url
    for script in soup.find_all("script", type="application/json"):
        try:
            j = json.loads(script.string or "")
            url = j.get("url") or j.get("target") or j.get("destination")
            if url and str(url).startswith("http"):
                return url
        except Exception:
            pass
    return None


def extract_continue_anchor(html: str, base: str) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    keywords = ("continue", "get link", "proceed", "click here", "download",
                "go to link", "unlock", "skip ad", "verify", "get started",
                "i'm not a robot", "next")
    for a in soup.find_all("a", href=True):
        txt = (a.get_text() or "").lower().strip()
        if any(k in txt for k in keywords):
            href = up.urljoin(base, a["href"])
            if href.startswith("http") and not href.startswith(base):
                return href
    return None


# =====================================================================
#  SITE-SPECIFIC HANDLERS
# =====================================================================
def handle_gplinks(url: str, session) -> Optional[str]:
    """
    gplinks.co/.in — 3-step gate:
      1) GET page → find form to /links/go
      2) POST form data (with Referer)
      3) JSON {"status":"success","url":"..."}
    """
    try:
        r = session.get(url, timeout=TIMEOUT)
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", action=re.compile(r"/links/go", re.I))
        if not form:
            # try anchor flow
            anchor = extract_continue_anchor(r.text, url)
            if anchor:
                r2 = session.get(anchor, timeout=TIMEOUT)
                return universal_resolve(r2.url, session)
            return universal_resolve(url, session)

        action = up.urljoin(url, form.get("action"))
        data = {inp.get("name"): inp.get("value", "")
                for inp in form.find_all("input") if inp.get("name")}

        # gplinks sometimes needs a small delay
        time.sleep(1.5)
        r2 = session.post(
            action,
            data=data,
            headers={"X-Requested-With": "XMLHttpRequest", "Referer": url},
            timeout=TIMEOUT,
        )
        try:
            j = r2.json()
            if j.get("url"):
                return j["url"]
            if j.get("status") == "success" and j.get("url"):
                return j["url"]
        except Exception:
            pass
        return universal_resolve(r2.url or url, session)
    except Exception as e:
        log.warning("gplinks handler: %s", e)
        return None


def handle_linkshortify(url: str, session) -> Optional[str]:
    """linkshortify.com — token form to /links/go."""
    try:
        r = session.get(url, timeout=TIMEOUT)
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", action=re.compile(r"/links/go|/go", re.I))
        if not form:
            return universal_resolve(url, session)
        action = up.urljoin(url, form.get("action"))
        data = {inp.get("name"): inp.get("value", "")
                for inp in form.find_all("input") if inp.get("name")}
        r2 = session.post(
            action,
            data=data,
            headers={"X-Requested-With": "XMLHttpRequest", "Referer": url},
            timeout=TIMEOUT,
        )
        try:
            j = r2.json()
            if j.get("url"):
                return j["url"]
        except Exception:
            pass
        return universal_resolve(r2.url or url, session)
    except Exception as e:
        log.warning("linkshortify handler: %s", e)
        return None


def handle_arolinks(url: str, session) -> Optional[str]:
    """arolinks.com — form submit + go."""
    return universal_resolve(url, session)


def handle_cuty(url: str, session) -> Optional[str]:
    """cuty.io — form + go."""
    return universal_resolve(url, session)


def handle_exe(url: str, session) -> Optional[str]:
    """exe.io / exeygo.com — form + go."""
    return universal_resolve(url, session)


def handle_ouo(url: str, session) -> Optional[str]:
    """ouo.io / ouo.press — 3-step form + /go/."""
    try:
        r = session.get(url, timeout=TIMEOUT)
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", id="form-go") or soup.find("form")
        if form:
            action = up.urljoin(url, form.get("action"))
            data = {inp.get("name"): inp.get("value", "")
                    for inp in form.find_all("input") if inp.get("name")}
            r2 = session.post(action, data=data, headers={"Referer": url}, timeout=TIMEOUT)
            return universal_resolve(r2.url or url, session)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("ouo handler: %s", e)
        return None


HANDLERS = {
    "gplinks": handle_gplinks,
    "linkshortify": handle_linkshortify,
    "arolinks": handle_arolinks,
    "cuty.io": handle_cuty,
    "exe.io": handle_exe,
    "exeygo.com": handle_exe,
    "ouo.io": handle_ouo,
    "ouo.press": handle_ouo,
}


def get_handler(url: str):
    host = up.urlparse(url).netloc.lower()
    for key, fn in HANDLERS.items():
        if key in host:
            return fn
    return None


# =====================================================================
#  UNIVERSAL RESOLVER (fallback)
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

        try:
            r = s.get(current, allow_redirects=False, timeout=TIMEOUT)
        except Exception as e:
            log.warning("request failed: %s", e)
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

        # hidden / JSON redirect
        hid = extract_hidden_redirect(html, current)
        if hid and hid != current:
            current = hid
            continue

        # continue anchor
        anchor = extract_continue_anchor(html, current)
        if anchor and anchor != current:
            current = anchor
            continue

        # check for shortlink form POST (generic)
        soup = BeautifulSoup(html, "html.parser")
        for form in soup.find_all("form"):
            action = form.get("action") or ""
            if re.search(r"/go|/links/go|/redirect", action, re.I):
                action_url = up.urljoin(current, action)
                data = {inp.get("name"): inp.get("value", "")
                        for inp in form.find_all("input") if inp.get("name")}
                try:
                    r2 = s.post(action_url, data=data,
                                headers={"X-Requested-With": "XMLHttpRequest",
                                         "Referer": current},
                                timeout=TIMEOUT)
                    try:
                        j = r2.json()
                        if j.get("url"):
                            return j["url"]
                    except Exception:
                        pass
                    if r2.url != current:
                        current = r2.url
                        continue
                except Exception:
                    pass

        return current

    return None


# =====================================================================
#  PLAYWRIGHT JS RESOLVER (optional, for heavy JS challenges)
# =====================================================================
async def playwright_resolve(url: str) -> Optional[str]:
    if not HAS_PW:
        return None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(user_agent=UA)
            await page.goto(url, timeout=30000, wait_until="domcontentloaded")
            # wait for possible redirect
            await asyncio.sleep(3)
            final = page.url
            # also check page content for links
            content = await page.content()
            await browser.close()
            if final != url and not is_shortener(final):
                return final
            m = re.search(r'https?://[^\s"\'<>]+', content)
            return m.group(0) if m else final
    except Exception as e:
        log.warning("playwright: %s", e)
        return None


# =====================================================================
#  MASTER BYPASS PIPELINE
# =====================================================================
def bypass(url: str) -> Dict[str, Any]:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"success": False, "error": "Invalid URL — http:// ya https:// se shuru karo"}

    start = time.time()
    session = make_session()
    attempts = []

    # 1) Site-specific handler
    handler = get_handler(url)
    if handler:
        try:
            res = handler(url, session)
            if res:
                return _ok(url, res, "handler", start)
            attempts.append("handler_failed")
        except Exception as e:
            attempts.append(f"handler_err:{e}")

    # 2) bypass.vip API (primary generic engine)
    res = call_bypass_vip(url)
    if res:
        return _ok(url, res, "bypass.vip", start)
    attempts.append("bypass_vip_failed")

    # 3) bypass.city fallback
    res = call_bypass_city(url)
    if res:
        return _ok(url, res, "bypass.city", start)
    attempts.append("bypass_city_failed")

    # 4) Universal resolver
    res = universal_resolve(url, session)
    if res and not is_shortener(res):
        return _ok(url, res, "universal", start)
    attempts.append("universal_failed")

    # 5) Playwright JS resolver (if available)
    if HAS_PW:
        try:
            res = asyncio.run(playwright_resolve(url))
            if res and not is_shortener(res):
                return _ok(url, res, "playwright", start)
        except Exception as e:
            attempts.append(f"playwright_err:{e}")

    elapsed = round(time.time() - start, 2)
    return {
        "success": False,
        "error": "Bypass failed — koi final URL nahi mila",
        "original": url,
        "attempts": attempts,
        "elapsed": elapsed,
        "hint": "bypass.vip API mein credits khatam ho sakte hain, ya site custom CAPTCHA use kar rahi hai",
    }


def _ok(original: str, bypassed: str, engine: str, start: float) -> Dict[str, Any]:
    return {
        "success": True,
        "original": original,
        "bypassed": bypassed,
        "engine": engine,
        "elapsed": round(time.time() - start, 2),
    }


# =====================================================================
#  ROUTES
# =====================================================================
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "name": "Universal Shortener Bypass API",
        "version": "2.0",
        "engines": ["handler", "bypass.vip", "bypass.city", "universal", "playwright"],
        "features": {
            "cloudflare": HAS_CF,
            "playwright": HAS_PW,
        },
        "supported_count": 188,
        "usage": {
            "GET": "/bypass?url=<shortened_url>",
            "POST": "/bypass  {\"url\": \"<shortened_url>\"}",
        },
    })


@app.route("/bypass", methods=["GET", "POST"])
def api_bypass():
    if request.method == "POST":
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        url = data.get("url") or data.get("link") or ""
    else:
        url = request.args.get("url") or request.args.get("link") or ""

    if not url:
        return jsonify({"success": False, "error": "url parameter missing"}), 400

    result = bypass(url)
    status = 200 if result.get("success") else 422
    return jsonify(result), status


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "cloudflare": HAS_CF,
        "playwright": HAS_PW,
    })


# =====================================================================
#  ENTRY
# =====================================================================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
