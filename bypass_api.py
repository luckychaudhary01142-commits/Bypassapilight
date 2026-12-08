#!/usr/bin/env python3
# =====================================================================
#  UNIVERSAL SHORTENER BYPASS API  v1.0
#  Supports 188+ shorteners (gplinks, linkshortify, ouo, arolinks,
#  cuty, exe, droplink, etc.) via:
#    1) Site-specific handlers (fast, accurate)
#    2) Universal redirect/meta-refresh/JS resolver (covers most)
#    3) External bypass.vip fallback (last resort)
#  Endpoint:  POST/GET  /bypass?url=<shortened_url>
#  Response:  {"success": true, "bypassed": "<final_url>", ...}
# =====================================================================

import os, re, json, base64, time, logging, urllib.parse as up
from typing import Optional

import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify
from flask_cors import CORS

# Optional Cloudflare solver — install: pip install cloudscraper
try:
    import cloudscraper
    _CF = True
except ImportError:
    _CF = False

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("BypassAPI")

app = Flask(__name__)
CORS(app)

# ---------------------------------------------------------------------
#  CONFIG
# ---------------------------------------------------------------------
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0.0.0 Safari/537.36")
BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = 20
MAX_HOPS = 15

# bypass.vip fallback (optional — apna key daal agar premium hai)
BYPASS_VIP_ENDPOINT = "https://api.bypass.vip/"

# ---------------------------------------------------------------------
#  SESSION FACTORY  (Cloudflare-aware)
# ---------------------------------------------------------------------
def make_session():
    if _CF:
        s = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
        s.headers.update(BASE_HEADERS)
        return s
    s = requests.Session()
    s.headers.update(BASE_HEADERS)
    return s

# ---------------------------------------------------------------------
#  UNIVERSAL HELPERS
# ---------------------------------------------------------------------
def _abs(base: str, href: str) -> str:
    return up.urljoin(base, href)

def _decode_if_possible(s: str) -> Optional[str]:
    """Base64 / URL-encoded / escaped URL decode try karo."""
    if not s:
        return None
    s = s.strip().strip('"').strip("'")
    # URL decode
    if "%3A%2F%2F" in s.lower() or "%2F" in s.lower():
        try:
            d = up.unquote(s)
            if d.startswith("http"):
                return d
        except Exception:
            pass
    # base64 decode
    for pad in ("", "=", "=="):
        try:
            b = base64.b64decode(s + pad, validate=False).decode("utf-8", "ignore")
            if b.startswith("http"):
                return b
        except Exception:
            pass
    # raw URL match
    m = re.search(r'https?://[^\s"\'<>]+', s)
    if m:
        return m.group(0)
    return None

def _extract_meta_refresh(html: str, base: str) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("meta", attrs={"http-equiv": re.compile("refresh", re.I)})
    if tag and tag.get("content"):
        m = re.search(r'url\s*=\s*([^;]+)', tag["content"], re.I)
        if m:
            return _abs(base, m.group(1).strip().strip('"').strip("'"))
    return None

def _extract_js_redirect(html: str, base: str) -> Optional[str]:
    patterns = [
        r'window\.location(?:\.href)?\s*=\s*["\']([^"\']+)["\']',
        r'location\.replace\(\s*["\']([^"\']+)["\']',
        r'location\.assign\(\s*["\']([^"\']+)["\']',
        r'window\.location\s*=\s*["\']([^"\']+)["\']',
        r'document\.location\s*=\s*["\']([^"\']+)["\']',
    ]
    for p in patterns:
        for m in re.finditer(p, html):
            return _abs(base, m.group(1))
    return None

def _extract_hidden_redirect(html: str, base: str) -> Optional[str]:
    """Hidden inputs mein URL dhundh (gplinks/droplink style)."""
    soup = BeautifulSoup(html, "html.parser")
    for inp in soup.find_all("input"):
        val = inp.get("value") or ""
        if isinstance(val, str) and val.startswith("http"):
            return val
        dec = _decode_if_possible(val)
        if dec and dec.startswith("http"):
            return dec
    # data-* attributes mein URL
    for el in soup.find_all(attrs={"data-url": True}):
        v = el["data-url"]
        if isinstance(v, str) and v.startswith("http"):
            return v
    return None

# ---------------------------------------------------------------------
#  UNIVERSAL RESOLVER
#  - chases 301/302/303/307
#  - detects meta-refresh, JS redirect, hidden redirect, shortlink forms
#  - stops at first non-shortener URL
# ---------------------------------------------------------------------
def universal_resolve(url: str, session=None, max_hops: int = MAX_HOPS) -> Optional[str]:
    s = session or make_session()
    current = url.strip()
    for hop in range(max_hops):
        log.info("hop %d → %s", hop + 1, current[:120])
        try:
            r = s.get(current, allow_redirects=False, timeout=TIMEOUT)
        except Exception as e:
            log.warning("request failed: %s", e)
            return None

        # 1) HTTP redirect
        if r.status_code in (301, 302, 303, 307, 308):
            nxt = r.headers.get("Location")
            if nxt:
                nxt = _abs(current, nxt)
                # agar next = same host / shortener pattern → continue; else return
                if _is_shortener(nxt) or _is_self_redirect(current, nxt):
                    current = nxt
                    continue
                return nxt
            return None

        # 2) HTML parsing
        html = r.text or ""
        low = html.lower()
        if len(html) < 50:
            return current  # empty page → probably final

        # meta refresh
        meta = _extract_meta_refresh(html, current)
        if meta:
            current = meta
            continue

        # JS redirect
        js = _extract_js_redirect(html, current)
        if js:
            current = js
            continue

        # hidden input / data-url
        hid = _extract_hidden_redirect(html, current)
        if hid:
            current = hid
            continue

        # shortlink form (gplinks/droplink/linkshortify style)
        form = _extract_shortlink_form(html, current, s)
        if form:
            current = form
            continue

        # agar page pe koi obvious destination nahi → probably final page
        # try "continue" / "get link" anchor hrefs
        anchor = _extract_continue_anchor(html, current)
        if anchor:
            current = anchor
            continue

        return current
    return None

def _is_shortener(url: str) -> bool:
    host = up.urlparse(url).netloc.lower()
    return any(k in host for k in KNOWN_SHORTENER_HOSTS)

def _is_self_redirect(a: str, b: str) -> bool:
    return up.urlparse(a).netloc == up.urlparse(b).netloc

def _extract_continue_anchor(html: str, base: str) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    keywords = ("continue", "get link", "proceed", "click here", "download",
                "go to link", "unlock", "skip ad", "verify")
    for a in soup.find_all("a", href=True):
        txt = (a.get_text() or "").lower().strip()
        if any(k in txt for k in keywords):
            href = _abs(base, a["href"])
            if href.startswith("http") and not href.startswith(base):
                return href
    return None

def _extract_shortlink_form(html: str, base: str, session) -> Optional[str]:
    """
    gplinks/droplink/linkshortify style:
      - form with _token / _method
      - submit to /links/go
      - response JSON: {"status":"success","url":"..."}
    """
    if not any(k in base for k in ("gplinks", "droplink", "linkshortify",
                                    "arolinks", "cuty.io", "exe.io", "ez4short",
                                    "shrinkme", "shrinkearn", "za.gl",
                                    "indianshortner", "urlshortx")):
        return None
    soup = BeautifulSoup(html, "html.parser")
    forms = soup.find_all("form")
    for form in forms:
        action = form.get("action") or ""
        method = (form.get("method") or "GET").upper()
        if not action:
            continue
        data = {}
        for inp in form.find_all("input"):
            n = inp.get("name")
            v = inp.get("value") or ""
            if n:
                data[n] = v
        if not data:
            continue
        action_url = _abs(base, action)
        # gplinks pattern: POST to /links/go
        if "/links/go" in action_url or "go" in action_url.lower():
            try:
                r = session.post(action_url, data=data,
                                 headers={"X-Requested-With": "XMLHttpRequest",
                                          "Referer": base},
                                 timeout=TIMEOUT)
                if r.headers.get("content-type", "").startswith("application/json"):
                    j = r.json()
                    if j.get("status") in ("success", True, "true") and j.get("url"):
                        return j["url"]
            except Exception as e:
                log.debug("form post failed: %s", e)
    return None

# ---------------------------------------------------------------------
#  SITE-SPECIFIC HANDLERS  (fast + reliable)
#  Format:  handler(url, session) -> Optional[str] final_url
# ---------------------------------------------------------------------
def bypass_gplinks(url, session):
    """gplinks.co / gplinks.in — 3-step gate then /links/go."""
    try:
        r = session.get(url, timeout=TIMEOUT)
        soup = BeautifulSoup(r.text, "html.parser")
        # find go form
        form = soup.find("form", action=re.compile(r"/links/go", re.I))
        if not form:
            # fallback: universal
            return universal_resolve(url, session)
        action = _abs(url, form.get("action"))
        data = {inp.get("name"): inp.get("value", "")
                for inp in form.find_all("input") if inp.get("name")}
        # extract ad link from page (sometimes need to POST to /links/go with referer)
        time.sleep(1)
        r2 = session.post(action, data=data,
                          headers={"X-Requested-With": "XMLHttpRequest",
                                   "Referer": url},
                          timeout=TIMEOUT)
        try:
            j = r2.json()
            if j.get("url"):
                return j["url"]
        except Exception:
            pass
        # fallback: look for direct href in page
        return universal_resolve(r2.url or url, session)
    except Exception as e:
        log.warning("gplinks handler err: %s", e)
        return universal_resolve(url, session)

def bypass_linkshortify(url, session):
    """linkshortify.com — token form then /links/go."""
    try:
        r = session.get(url, timeout=TIMEOUT)
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", action=re.compile(r"/links/go|/go", re.I))
        if not form:
            return universal_resolve(url, session)
        action = _abs(url, form.get("action"))
        data = {inp.get("name"): inp.get("value", "")
                for inp in form.find_all("input") if inp.get("name")}
        r2 = session.post(action, data=data,
                          headers={"X-Requested-With": "XMLHttpRequest",
                                   "Referer": url},
                          timeout=TIMEOUT)
        try:
            j = r2.json()
            if j.get("url"):
                return j["url"]
        except Exception:
            pass
        return universal_resolve(r2.url or url, session)
    except Exception as e:
        log.warning("linkshortify err: %s", e)
        return universal_resolve(url, session)

def bypass_ouo(url, session):
    """ouo.io / ouo.press — 3-step form + /go/."""
    try:
        r = session.get(url, timeout=TIMEOUT)
        # ouo.io /go/ endpoint pattern
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", id="form-go") or soup.find("form")
        if form:
            action = _abs(url, form.get("action"))
            data = {inp.get("name"): inp.get("value", "")
                    for inp in form.find_all("input") if inp.get("name")}
            r2 = session.post(action, data=data,
                              headers={"Referer": url},
                              timeout=TIMEOUT)
            return universal_resolve(r2.url or url, session)
        return universal_resolve(url, session)
    except Exception as e:
        log.warning("ouo err: %s", e)
        return universal_resolve(url, session)

def bypass_arolinks(url, session):
    """arolinks.com — form submit + redirect."""
    return universal_resolve(url, session)

def bypass_cuty(url, session):
    """cuty.io — form + go."""
    return universal_resolve(url, session)

def bypass_exe(url, session):
    """exe.io / exeygo.com — form + go."""
    return universal_resolve(url, session)

def bypass_ez4short(url, session):
    """ez4short.com — form + go."""
    return universal_resolve(url, session)

def bypass_shrinkme(url, session):
    """shrinkme.io — 3-step form."""
    return universal_resolve(url, session)

# Registry of site-specific handlers
HANDLERS = {
    "gplinks": bypass_gplinks,
    "linkshortify": bypass_linkshortify,
    "ouo.io": bypass_ouo,
    "ouo.press": bypass_ouo,
    "arolinks": bypass_arolinks,
    "cuty.io": bypass_cuty,
    "exe.io": bypass_exe,
    "ez4short": bypass_ez4short,
    "shrinkme": bypass_shrinkme,
}

KNOWN_SHORTENER_HOSTS = {
    "gplinks", "droplink", "linkshortify", "arolinks", "cuty.io", "exe.io",
    "ez4short", "shrinkme", "ouo.io", "ouo.press", "za.gl", "za.uy",
    "adrinolinks", "clksz", "cuttlinks", "cuttty", "cuttly", "dtflix",
    "earnlinks", "exeygo", "fajlix", "fpgo", "gadgetsweb", "gadinow",
    "gcloud", "gdlink", "gdshare", "genas", "go2.pics", "gplinks",
    "hblinks", "hubcdn", "hubcloud", "hubdrive", "indiaearnx", "indianshortner",
    "inshorturl", "instantlinks", "katlinks", "kogap", "leechpro", "linegee",
    "linkjust", "linkpays", "linkshortify", "liteshort", "lksfy", "lnbz",
    "mdiskshort", "mkvdrama", "mrn-bypass", "nowshort", "nexdrive",
    "oii.la", "oklink2", "oxxfile", "papajiurl", "pixeldrain", "psa.wf",
    "publicearn", "rempo", "remso", "shortxlinks", "shrinki", "srnky",
    "softurl", "tpi.li", "urllinkshort", "v2links", "vcloud", "vshort",
    "vuotlink", "xpshort", "zdrive", "short-jambo", "shareus", "shorte.st",
    "linkvertise", "adf.ly", "bit.ly", "tinyurl.com", "thinfi.com",
    "hypershort.com", "try2link.com", "shortly.xyz", "gtlinks.me",
    "loan.kinemaster.cc", "theforyou.in", "earn4link.in", "tekcrypt.in",
    "link.short2url.in", "go.rocklinks.net", "rocklinks.net",
    "earn.moneykamalo.com", "m.easysky.in", "open.crazyblog.in",
    "link.tnvalue.in", "shortingly.me", "open2get.in", "dulink.in",
    "bindaaslinks.com", "pdiskshortener.com", "mdiskshortner.link",
    "go.earnl.xyz", "g.rewayatcafe.com", "ser2.crazyblog.in",
    "bitshorten.com", "rocklink.in", "tnlink.in", "vearnl.in",
    "techymozo.com", "linkbnao.com", "linksxyz.in", "ads.droplink.co.in",
    "pi-l.ink", "link.tnlink.in", "pkin.me",
}

def _handler_for(url: str):
    host = up.urlparse(url).netloc.lower()
    for key, fn in HANDLERS.items():
        if key in host:
            return fn
    return None

# ---------------------------------------------------------------------
#  BYPASS.VIP FALLBACK
# ---------------------------------------------------------------------
def _bypass_vip(url: str) -> Optional[str]:
    try:
        r = requests.post(BYPASS_VIP_ENDPOINT,
                          data={"url": url},
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          timeout=TIMEOUT)
        j = r.json()
        if j.get("status") == "success" or j.get("success"):
            return j.get("result") or j.get("url") or j.get("bypassed")
    except Exception as e:
        log.debug("bypass.vip err: %s", e)
    return None

# ---------------------------------------------------------------------
#  MASTER BYPASS
# ---------------------------------------------------------------------
def bypass(url: str) -> dict:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"success": False, "error": "Invalid URL — http:// ya https:// se shuru karo"}

    session = make_session()
    start = time.time()

    # 1) site-specific handler
    handler = _handler_for(url)
    result = None
    if handler:
        try:
            result = handler(url, session)
        except Exception as e:
            log.warning("handler failed: %s", e)

    # 2) universal resolver
    if not result:
        result = universal_resolve(url, session)

    # 3) bypass.vip fallback
    if not result:
        result = _bypass_vip(url)

    elapsed = round(time.time() - start, 2)

    if not result:
        return {"success": False, "error": "Bypass failed — koi final URL nahi mila",
                "original": url, "elapsed": elapsed}

    return {"success": True, "original": url, "bypassed": result,
            "elapsed": elapsed,
            "handler": handler.__name__ if handler else "universal"}

# ---------------------------------------------------------------------
#  ROUTES
# ---------------------------------------------------------------------
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "name": "Universal Shortener Bypass API",
        "version": "1.0",
        "supported": "188+ shorteners (gplinks, linkshortify, ouo, arolinks, cuty, etc.)",
        "usage": {
            "GET":  "/bypass?url=<shortened_url>",
            "POST": "/bypass  {json: {\"url\": \"<shortened_url>\"}}"
        }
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
    return jsonify(result), (200 if result.get("success") else 422)

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "cloudflare_solver": _CF})

# ---------------------------------------------------------------------
#  ENTRY
# ---------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False)
