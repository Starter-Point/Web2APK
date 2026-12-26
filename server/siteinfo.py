"""Name and icon of a website, for the generated app.

Reads the page's <head> and its web app manifest. Name: application-name,
apple-mobile-web-app-title, manifest short_name/name, og:site_name, <title>.
Icon: the largest PNG/ICO/JPEG/WebP among manifest icons, apple-touch-icon,
<link rel=icon> and /favicon.ico. SVG icons are skipped: rendering them
could fetch further URLs from inside the server.

Only public addresses are fetched, so a submitted URL cannot make the server
reach localhost, the Docker network or the LAN.
"""

import asyncio
import io
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image

Image.MAX_IMAGE_PIXELS = 16_000_000  # refuse decompression bombs

# An honest bot UA gets the full site (a mobile browser UA gets m.youtube.com
# with just a favicon) and passes Wikipedia's bot policy; sites that refuse it
# are retried as a desktop browser.
USER_AGENTS = (
    "web2apk/1.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/129.0.0.0 Safari/537.36",
)
PAGE_LIMIT = 2 << 20
ICON_LIMIT = 5 << 20
MAX_NAME = 40
# Title parts that name the page, not the site ("Головна - Мій Магазин").
GENERIC_TITLES = {"головна", "главная", "home", "home page", "homepage", "main", "main page", "welcome", "вітаємо", "index"}


@dataclass
class SiteInfo:
    name: str | None = None
    icon: Image.Image | None = None  # square RGBA
    maskable: bool = False  # icon is full-bleed, made for adaptive icons


@dataclass
class IconCandidate:
    url: str
    size: int  # declared size, best guess when not declared
    maskable: bool = False


async def fetch_site_info(url: str, timeout: float = 25) -> SiteInfo:
    """Best effort: any failure just leaves the field empty."""
    try:
        return await asyncio.wait_for(_fetch_site_info(url), timeout)
    except Exception as e:
        print(f"site info for {url}: {type(e).__name__}: {e}", flush=True)
        return SiteInfo()


async def _fetch_site_info(url: str) -> SiteInfo:
    for user_agent in USER_AGENTS:
        try:
            return await _read_site(url, user_agent)
        except httpx.HTTPStatusError as e:
            if e.response.status_code not in (403, 429, 503):
                raise
    raise ValueError(f"{url}: refused for every user agent")


async def _read_site(url: str, user_agent: str) -> SiteInfo:
    info = SiteInfo()
    async with httpx.AsyncClient(timeout=10, headers={"User-Agent": user_agent}) as client:
        page_url, body, headers = await fetch(client, url, PAGE_LIMIT)
        head = HeadParser()
        head.feed(decode_html(body, headers.get("content-type", "")))

        manifest = {}
        if head.manifest:
            manifest_url = urljoin(page_url, head.manifest)
            try:
                _, raw, _ = await fetch(client, manifest_url, 1 << 20)
                manifest = json.loads(raw)
                if not isinstance(manifest, dict):
                    manifest = {}
            except Exception:
                manifest = {}

        info.name = pick_name(head, manifest)
        info.icon, info.maskable = await pick_icon(client, icon_candidates(page_url, head, manifest))
    return info


# --- fetching -------------------------------------------------------------


async def check_public(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not a web URL: {url}")
    infos = await asyncio.get_running_loop().getaddrinfo(
        parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM
    )
    for *_, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%")[0])
        if not ip.is_global:
            raise ValueError(f"{parts.hostname} is not a public address ({ip})")


async def fetch(client: httpx.AsyncClient, url: str, limit: int) -> tuple[str, bytes, httpx.Headers]:
    """GET with redirects followed by hand, so every hop is checked; returns (final url, body, headers)."""
    for _ in range(6):
        await check_public(url)
        async with client.stream("GET", url) as resp:
            if resp.is_redirect and "location" in resp.headers:
                url = urljoin(url, resp.headers["location"])
                continue
            resp.raise_for_status()
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise ValueError(f"{url} is larger than {limit} bytes")
            return url, bytes(body), resp.headers
    raise ValueError("too many redirects")


def decode_html(body: bytes, content_type: str) -> str:
    charset = re.search(r"charset=([\w-]+)", content_type, re.I) or re.search(
        rb"""<meta[^>]+charset=["']?([\w-]+)""", body[:4096], re.I
    )
    encoding = charset.group(1) if charset else "utf-8"
    if isinstance(encoding, bytes):
        encoding = encoding.decode("ascii")
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


# --- page head ------------------------------------------------------------


class HeadParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title: str | None = None
        self.meta: dict[str, str] = {}
        self.manifest: str | None = None
        self.icons: list[dict[str, str]] = []
        self._title_parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "title" and self.title is None:
            self._title_parts = []
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag == "link" and a.get("href"):
            rel = a.get("rel", "").lower().split()
            if "manifest" in rel and self.manifest is None:
                self.manifest = a["href"]
            if {"icon", "apple-touch-icon", "apple-touch-icon-precomposed"} & set(rel):
                self.icons.append({**a, "rel": " ".join(rel)})

    def handle_data(self, data: str) -> None:
        if self._title_parts is not None:
            self._title_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._title_parts is not None:
            self.title = "".join(self._title_parts)
            self._title_parts = None


def clean_name(value) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join("".join(ch for ch in value if ch.isprintable()).split())
    return name[:MAX_NAME].strip() or None


def pick_name(head: HeadParser, manifest: dict) -> str | None:
    for value in (
        head.meta.get("application-name"),
        head.meta.get("apple-mobile-web-app-title"),
        manifest.get("short_name"),
        manifest.get("name"),
        head.meta.get("og:site_name"),
    ):
        if name := clean_name(value):
            return name
    if not head.title:
        return None
    # "Page | Site", "Site — tagline": the site name is usually the shortest part.
    parts = [clean_name(p) for p in re.split(r"\s+[|·—–-]\s+|:\s", head.title)]
    parts = [p for p in parts if p and len(p) >= 2 and p.lower() not in GENERIC_TITLES]
    title = min(parts, key=len, default=None)
    return title if title and len(title) <= 30 else None  # a sentence, not a name


# --- icon -----------------------------------------------------------------


def declared_size(sizes: str) -> int:
    found = [max(int(w), int(h)) for w, h in re.findall(r"(\d+)x(\d+)", sizes or "", re.I)]
    return max(found, default=0)


def is_svg(href: str, mime: str) -> bool:
    return "svg" in (mime or "").lower() or urlsplit(href).path.lower().endswith(".svg")


def icon_candidates(page_url: str, head: HeadParser, manifest: dict) -> list[IconCandidate]:
    cands: list[IconCandidate] = []
    icons = manifest.get("icons")
    if isinstance(icons, list) and head.manifest:
        manifest_url = urljoin(page_url, head.manifest)
        for icon in icons:
            if not isinstance(icon, dict) or not isinstance(icon.get("src"), str):
                continue
            if is_svg(icon["src"], icon.get("type", "")):
                continue
            src = urljoin(manifest_url, icon["src"])
            size = declared_size(icon.get("sizes", "")) or 192
            purposes = str(icon.get("purpose", "any")).lower().split()
            if "maskable" in purposes:
                cands.append(IconCandidate(src, size, maskable=True))
            if "any" in purposes or not purposes:
                cands.append(IconCandidate(src, size))
    for link in head.icons:
        if is_svg(link["href"], link.get("type", "")):
            continue
        default = 180 if "apple-touch-icon" in link["rel"] else 32
        cands.append(IconCandidate(urljoin(page_url, link["href"]), declared_size(link.get("sizes", "")) or default))
    cands.append(IconCandidate(urljoin(page_url, "/favicon.ico"), 16))
    return cands


def decode_icon(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))  # ICO: Pillow picks the largest frame
    img.load()
    img = img.convert("RGBA")
    side = max(img.size)
    if img.width != img.height:
        square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        square.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
        img = square
    return img


async def pick_icon(client: httpx.AsyncClient, cands: list[IconCandidate]) -> tuple[Image.Image | None, bool]:
    seen: set[str] = set()

    async def load(c: IconCandidate) -> Image.Image | None:
        if c.url in seen:
            return None
        seen.add(c.url)
        try:
            _, data, _ = await fetch(client, c.url, ICON_LIMIT)
            return decode_icon(data)
        except Exception:
            return None

    # A maskable icon is made for Android's adaptive icons: use it if it is big enough.
    for c in sorted((c for c in cands if c.maskable), key=lambda c: -c.size)[:2]:
        img = await load(c)
        if img and img.width >= 96:
            return img, True

    seen.clear()
    best = None
    for c in sorted((c for c in cands if not c.maskable), key=lambda c: -c.size)[:6]:
        img = await load(c)
        if img and (best is None or img.width > best.width):
            best = img
        if best and best.width >= 192:
            break
    if best and best.width >= 16:
        return best, False
    return None, False


def render_icon(img: Image.Image, maskable: bool) -> tuple[bytes, bytes, str]:
    """Return (legacy 192px PNG, adaptive foreground 432px PNG, background #RRGGBB)."""

    def png(im: Image.Image) -> bytes:
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
        return buf.getvalue()

    legacy = img.resize((192, 192), Image.LANCZOS)
    transparent = img.getchannel("A").getextrema()[0] < 250
    if transparent:
        background = (255, 255, 255)
    else:
        # Continue the icon's own edge colour around it.
        small = img.convert("RGB").resize((16, 16), Image.BILINEAR)
        edge = [small.getpixel((x, y)) for x in range(16) for y in range(16) if x in (0, 15) or y in (0, 15)]
        background = tuple(sum(p[i] for p in edge) // len(edge) for i in range(3))

    # Adaptive icon: 108dp canvas, launchers show the middle ~72dp and keep 66dp safe.
    if maskable:
        foreground = img.resize((432, 432), Image.LANCZOS)
    else:
        side = round(432 * (0.6 if transparent else 0.68))
        foreground = Image.new("RGBA", (432, 432), (0, 0, 0, 0))
        offset = (432 - side) // 2
        foreground.paste(img.resize((side, side), Image.LANCZOS), (offset, offset))
    return png(legacy), png(foreground), "#%02X%02X%02X" % background
