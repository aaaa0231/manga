import re
import urllib.parse
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response
from fastapi.responses import RedirectResponse
import httpx

# ==========================================
# 1. 基本設定
# ==========================================
SITES = {
    "mangarw": "https://soraraw.com",
    "soraraw": "https://soraraw.com",
}
DEFAULT_SITE = "mangarw"

AD_DOMAINS = [
    "universityshocksooner.com",
    "adexchangerapid.com",
    "platform.pubadx.one",
    "preferencenail.com",
    "gomuraw.js",
    "vntsm.com",
]

_SKIP_HEADERS = {
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "content-security-policy",
    "host",
}

CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "challenge-platform",
    "just a moment",
    "セキュリティ検証",
    "悪意のあるボットから保護",
)

# ==========================================
# 2. 広告・ポップアップ完全抹殺スクリプト
# ==========================================
ANTI_REDIRECT_SCRIPT = """
<style>
[class*="ad-"], [class*="ad_"], [id*="ad-"], [id*="ad_"],
[class*="banner"], [id*="banner"], [class*="pop-"], [class*="popup"],
div[style*="z-index: 2147483647"], div[style*="z-index: 99999"],
iframe[src*="about:blank"], iframe:not([src]) {
    display: none !important;
    visibility: hidden !important;
    opacity: 0 !important;
    pointer-events: none !important;
}
</style>
<script>
(function() {
    'use strict';
    window.open = function() { return null; };
    const originalCreateElement = document.createElement.bind(document);
    document.createElement = function(tagName, options) {
        const el = originalCreateElement(tagName, options);
        if (tagName.toLowerCase() === 'script') {
            const originalSetAttribute = el.setAttribute.bind(el);
            el.setAttribute = function(name, value) {
                if (name.toLowerCase() === 'src' && value.includes('http') && !value.includes(location.host)) return;
                return originalSetAttribute(name, value);
            };
        }
        return el;
    };
    setInterval(() => {
        document.querySelectorAll('a[target="_blank"]').forEach(a => a.removeAttribute('target'));
        document.querySelectorAll('[onclick]').forEach(el => {
            const attr = el.getAttribute('onclick');
            if (attr && (attr.includes('window.open') || attr.includes('location'))) el.removeAttribute('onclick');
        });
    }, 500);
})();
</script>
"""

# ==========================================
# 3. HTTPクライアント起動設定
# ==========================================
client = httpx.AsyncClient(
    limits=httpx.Limits(max_keepalive_connections=50, max_connections=100)
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await client.aclose()


app = FastAPI(lifespan=lifespan)

# ==========================================
# 4. 判定・HTML・URL書き換え処理
# ==========================================
def is_security_challenge(html: str, status_code: int) -> bool:
    lowered = html.lower()
    if status_code in (403, 429, 503) and any(m in lowered for m in CHALLENGE_MARKERS):
        return True
    return "セキュリティ検証の実行" in html and "web サイトに接続できません" in html


def build_challenge_fallback(site_key: str, target_url: str) -> str:
    alt_links = "".join(
        f'<li><a href="/{key}/">{key} 側へ切り替える</a></li>'
        for key in SITES
        if key != site_key
    )
    return f"""<!doctype html>
<html lang="ja">
<meta charset="utf-8">
<title>表示できません</title>
<body style="font-family: sans-serif; padding: 2rem; line-height: 1.6;">
  <h2>{site_key} はプロキシ経由のセキュリティ検証を通過できませんでした</h2>
  <p>サーバー側からのアクセスがブロックされています。以下をお試しください。</p>
  <ul>
    <li><a href="{target_url}" target="_blank" rel="noopener noreferrer">元サイトを直接開く</a></li>
    {alt_links}
  </ul>
</body>
</html>"""


def _to_imgproxy(url: str) -> str:
    if "/imgproxy/" in url:
        return url
    for ad in AD_DOMAINS:
        if ad in url:
            return "about:blank"
    stripped = re.sub(r"^https?://", "", url)
    return f"/imgproxy/{stripped}"


def remove_ads(html: str) -> str:
    html = re.sub(
        r'<meta[^>]*http-equiv=["\']?refresh["\']?[^>]*>',
        "",
        html,
        flags=re.IGNORECASE,
    )
    for domain in AD_DOMAINS:
        escaped = re.escape(domain)
        html = re.sub(
            r"<script[^>]*" + escaped + r"[^>]*>.*?</script>",
            "",
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        html = re.sub(
            r"<iframe[^>]*" + escaped + r"[^>]*>.*?</iframe>",
            "",
            html,
            flags=re.IGNORECASE | re.DOTALL,
        )

    if "<head>" in html.lower():
        html = re.sub(
            r"(<head>)",
            rf"\1\n{ANTI_REDIRECT_SCRIPT}",
            html,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        html = ANTI_REDIRECT_SCRIPT + html
    return html


def rewrite_html(html: str, site_key: str, origin: str) -> str:
    html = re.sub(re.escape(origin), f"/{site_key}", html, flags=re.IGNORECASE)

    def rewrite_href(m):
        quote, path = m.group(1), m.group(2)
        if any(
            path.startswith(p)
            for p in ["//", "http:", "https:", "javascript:", "data:", "#"]
        ):
            return m.group(0)
        if path.startswith(f"/{site_key}/") or path == f"/{site_key}":
            return m.group(0)
        return f"href={quote}/{site_key}{path}{quote}"

    html = re.sub(r'href=(["\'])(/[^"\']*)\1', rewrite_href, html, flags=re.IGNORECASE)

    def rewrite_src(m):
        attr, quote, url = m.group(1), m.group(2), m.group(3)
        if url.startswith("data:") or "/imgproxy/" in url:
            return m.group(0)
        return f"{attr}={quote}{_to_imgproxy(url)}{quote}"

    html = re.sub(
        r'(src|data-src|data-lazy-src)=(["\'])(https?://[^\s"\']+\.(?:webp|jpe?g|png|gif|avif)[^\s"\']*)\2',
        rewrite_src,
        html,
        flags=re.IGNORECASE,
    )
    return html


# ==========================================
# 5. ルーティング
# ==========================================
@app.get("/")
async def root():
    return RedirectResponse(f"/{DEFAULT_SITE}/")


@app.get("/imgproxy/{image_url:path}")
async def imgproxy(image_url: str):
    if any(ad in image_url for ad in AD_DOMAINS):
        return Response("Blocked", status_code=404)

    image_url = image_url.replace("https%3A//", "https://").replace(
        "http%3A//", "http://"
    )
    if not image_url.startswith("http"):
        image_url = "https://" + image_url
    encoded_url = urllib.parse.quote(image_url, safe="")
    google_url = (
        "https://images1-focus-opensocial.googleusercontent.com/gadgets/proxy"
        f"?container=focus&refresh=31536000&url={encoded_url}"
    )
    return RedirectResponse(google_url)


@app.api_route("/{path:path}", methods=["GET", "POST", "HEAD"])
async def site_proxy(request: Request, path: str):
    segments = path.split("/", 1)
    first_seg = segments[0]
    if first_seg in SITES:
        site_key = first_seg
        target_path = "/" + (segments[1] if len(segments) > 1 else "")
    else:
        site_key = DEFAULT_SITE
        target_path = "/" + path

    origin = SITES[site_key]
    query = request.url.query
    target_url = f"{origin}{target_path}" + (f"?{query}" if query else "")

    req_headers = {}
    for k, v in request.headers.items():
        if k.lower() not in _SKIP_HEADERS and k.lower() != "accept-encoding":
            req_headers[k] = v
    req_headers["Host"] = urllib.parse.urlparse(origin).netloc
    req_headers["Referer"] = f"{origin}/"
    req_headers["Accept-Encoding"] = "gzip, deflate"

    body = await request.body() if request.method in ["POST", "PUT"] else None

    try:
        res = await client.request(
            method=request.method,
            url=target_url,
            headers=req_headers,
            content=body,
            follow_redirects=False,
            timeout=20.0,
        )
    except Exception as e:
        return Response(f"Proxy Error: {str(e)}", status_code=502)

    if res.status_code in (301, 302, 303, 307, 308):
        loc = res.headers.get("location", "")
        if any(ad in loc for ad in AD_DOMAINS):
            return RedirectResponse(f"/{site_key}/")
        if loc.startswith("http"):
            loc = loc.replace(origin, f"/{site_key}")
        elif loc.startswith("/") and not loc.startswith(f"/{site_key}/"):
            loc = f"/{site_key}{loc}"
        return RedirectResponse(loc, status_code=res.status_code)

    res_headers = {
        k: v for k, v in res.headers.items() if k.lower() not in _SKIP_HEADERS
    }
    content_type = res.headers.get("content-type", "")

    if "text/html" in content_type.lower():
        html = res.text
        if is_security_challenge(html, res.status_code):
            fallback_html = build_challenge_fallback(site_key, target_url)
            return Response(
                content=fallback_html.encode("utf-8"),
                status_code=502,
                media_type="text/html",
            )
        html = remove_ads(html)
        html = rewrite_html(html, site_key, origin)
        return Response(
            content=html.encode("utf-8"),
            status_code=res.status_code,
            headers=res_headers,
            media_type="text/html",
        )

    return Response(
        content=res.content,
        status_code=res.status_code,
        headers=res_headers,
        media_type=content_type or "application/octet-stream",
    )
