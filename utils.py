"""Utility functions for astrbot_plugin_anymusic.

Unified music-link routing table, QQ JSON/XML card extraction,
NetEase song detail API parser, HTML title fallback parser, and ResultCache.
"""

from datetime import datetime, timezone
import hashlib
import html as html_lib
import re
import time
from enum import Enum, auto
from typing import Optional, Tuple

import aiohttp
from bs4 import BeautifulSoup


class Platform(Enum):
    SPOTIFY = auto()
    APPLE_MUSIC = auto()
    YOUTUBE_MUSIC = auto()
    YOUTUBE = auto()
    SOUNDCLOUD = auto()
    BILIBILI_AUDIO = auto()
    NETEASE = auto()
    QQ_MUSIC = auto()
    KUGOU = auto()
    KUWO = auto()
    MIGU = auto()
    QISHUI = auto()


# ── Unified routing table ────────────────────────────────────────────
# Each entry: (regex, platform)
# Order matters: more specific patterns first to avoid over-matching.
_ROUTES: list[tuple[re.Pattern, Platform]] = [
    # Spotify (with optional intl- prefix + short share links)
    (
        re.compile(
            r"https?://(?:www\.)?open\.spotify\.com/(?:intl-[a-z]{2,5}/)?"
            r"(?:track|album|playlist)/[a-zA-Z0-9]+"
            r"|https?://(?:spotify\.link|spoti\.fi)/[a-zA-Z0-9]+",
            re.IGNORECASE,
        ),
        Platform.SPOTIFY,
    ),
    # Apple Music (supports regional codes like zh-cn and slug-less URLs)
    (
        re.compile(
            r"https?://music\.apple\.com/[a-z]{2,3}(?:-[a-z]{2,3})?/"
            r"(?:album|song|playlist)/(?:[^/?]+/)?\d+(?:\?i=\d+)?",
            re.IGNORECASE,
        ),
        Platform.APPLE_MUSIC,
    ),
    # Bilibili audio ONLY (au\d+), NOT normal /video/ links
    (
        re.compile(
            r"https?://(?:www\.)?bilibili\.com/audio/au\d+"
            r"|https?://b23\.tv/au\d+",
            re.IGNORECASE,
        ),
        Platform.BILIBILI_AUDIO,
    ),
    # YouTube Music (must come before generic YouTube)
    (
        re.compile(
            r"https?://music\.youtube\.com/(?:watch\?v=|playlist\?list=)[a-zA-Z0-9_-]+",
            re.IGNORECASE,
        ),
        Platform.YOUTUBE_MUSIC,
    ),
    # YouTube (including youtu.be)
    (
        re.compile(
            r"https?://(?:www\.|m\.)?youtube\.com/(?:watch\?v=|v/|embed/)"
            r"[a-zA-Z0-9_-]+"
            r"|https?://youtu\.be/[a-zA-Z0-9_-]+",
            re.IGNORECASE,
        ),
        Platform.YOUTUBE,
    ),
    # SoundCloud
    (
        re.compile(
            r"https?://(?:www\.|on\.)?soundcloud\.com/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)?",
            re.IGNORECASE,
        ),
        Platform.SOUNDCLOUD,
    ),
    # 网易云音乐 (包括 y.music.163.com, /m/song, 路径 ID 和 163cn.tv 短链接)
    (
        re.compile(
            r"https?://(?:y\.)?music\.163\.com/(?:#/)?(?:m/)?"
            r"(?:song|album|playlist)(?:\?id=|/)\d+"
            r"|https?://(?:www\.)?163cn\.tv/[a-zA-Z0-9]+",
            re.IGNORECASE,
        ),
        Platform.NETEASE,
    ),
    # QQ 音乐 (包括 c/c6.y.qq.com 短链接和旧版 n/yqq/song)
    (
        re.compile(
            r"https?://(?:[a-zA-Z0-9]+\.)?y\.qq\.com/"
            r"(?:n/ryqq/(?:songDetail|playlist|album)|n/yqq/song|base/fcgi-bin/u)"
            r"|https?://i\.y\.qq\.com/",
            re.IGNORECASE,
        ),
        Platform.QQ_MUSIC,
    ),
    # 酷狗音乐
    (
        re.compile(
            r"https?://(?:[a-zA-Z0-9]+\.)?kugou\.com/",
            re.IGNORECASE,
        ),
        Platform.KUGOU,
    ),
    # 酷我音乐
    (
        re.compile(
            r"https?://(?:[a-zA-Z0-9]+\.)?kuwo\.cn/",
            re.IGNORECASE,
        ),
        Platform.KUWO,
    ),
    # 咪咕音乐
    (
        re.compile(
            r"https?://(?:[a-zA-Z0-9]+\.)?migu\.cn/",
            re.IGNORECASE,
        ),
        Platform.MIGU,
    ),
    # 汽水音乐 (抖音旗下)
    (
        re.compile(
            r"https?://(?:[a-zA-Z0-9]+\.)?qishui\.douyin\.com/.*"
            r"|https?://(?:www\.)?qishuiyinyue\.com/.*",
            re.IGNORECASE,
        ),
        Platform.QISHUI,
    ),
]


# ── Generic URL extraction ─────────────────────────────────────────
# Matches any http/https URL until whitespace or common delimiters
_URL_RE = re.compile(r"https?://[^\s<>\"'{}|\\^`\[\]]+", re.IGNORECASE)


def _unescape_card_text(raw: str) -> str:
    """Unescape JSON-escaped slashes, HTML entities, and common encoded quotes."""
    if not raw:
        return ""
    text = raw.replace("\\/", "/").replace('\\"', '"')
    text = html_lib.unescape(text)
    text = text.replace("%22", '"').replace("%27", "'")
    return text


def extract_music_url(text: str) -> Optional[Tuple[str, Platform]]:
    """Extract the first music share URL from a message text.

    Strategy: first extract all URLs from the text with a generic regex,
    then match each URL against the platform routing table.
    This handles complex share formats like
    「绫华分享童可可的单曲《补妆》https://m.kugou.com/share/song.html?... (@酷狗音乐)」

    Returns (url, platform) if found, None otherwise.
    """
    if not text:
        return None
    normalized = _unescape_card_text(text)
    for url_match in _URL_RE.finditer(normalized):
        url = url_match.group(0).rstrip(".,;:!?）)】』\"'\\")
        for regex, platform in _ROUTES:
            if regex.search(url):
                return url, platform
    return None


def extract_music_url_from_event(event) -> Optional[Tuple[str, Platform]]:
    """Extract a music share URL from plain message text OR QQ/OneBot JSON/XML cards."""
    message_text = getattr(event, "message_str", "") or ""
    result = extract_music_url(message_text)
    if result is not None:
        return result

    # Inspect structured message chain components (e.g. Json / Xml share cards)
    try:
        chain = event.get_message_chain() or []
    except Exception:
        chain = []

    for comp in chain:
        comp_type = str(getattr(comp, "type", "") or "").lower()
        if "json" in comp_type or "xml" in comp_type:
            for attr in ("data", "raw", "text", "content"):
                val = getattr(comp, attr, None)
                if val:
                    result = extract_music_url(str(val))
                    if result is not None:
                        return result
            result = extract_music_url(str(comp))
            if result is not None:
                return result

    # Fallback: check raw outline string (some adapters embed CQ/JSON here)
    try:
        outline = event.get_message_outline() or ""
    except Exception:
        outline = ""
    if outline and outline != message_text:
        return extract_music_url(outline)

    return None


def is_group_event(event) -> bool:
    """Check if an event is from a group chat."""
    try:
        gid = event.get_group_id()
        return bool(gid)
    except (AttributeError, NotImplementedError):
        return False


def _format_duration_ms(ms: int) -> str:
    if not ms or ms <= 0:
        return ""
    total_secs = int(round(ms / 1000))
    m, s = divmod(total_secs, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _upgrade_https(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[7:]
    return url


def _normalize_netease_url(url: str) -> str:
    """Remove hash fragment '/#/' so HTTP requests actually hit the song page."""
    return url.replace("/#/", "/")


_NETEASE_SONG_ID_RE = re.compile(r"(?:[?&]id=|/song/)(\d+)", re.IGNORECASE)


async def parse_netease_song(url: str, proxy: str = "") -> Optional[dict]:
    """Parse NetEase Cloud Music song details via public detail API with HTML fallback.

    Fixes the '/#/song?id=...' fragment bug and extracts rich metadata:
    title, artist, album, cover_url, duration, release_date.
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://music.163.com/",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    normalized = _normalize_netease_url(url)

    # Resolve 163cn.tv short link redirects first
    if "163cn.tv" in normalized.lower():
        try:
            kwargs = {
                "headers": headers,
                "timeout": aiohttp.ClientTimeout(total=12),
                "allow_redirects": True,
            }
            if proxy:
                kwargs["proxy"] = proxy
            async with aiohttp.ClientSession() as session:
                async with session.get(normalized, **kwargs) as resp:
                    resolved = str(resp.url)
                    if resolved:
                        normalized = _normalize_netease_url(resolved)
        except Exception:
            pass

    lower = normalized.lower()
    is_collection = ("/album" in lower) or ("/playlist" in lower)
    sid_match = _NETEASE_SONG_ID_RE.search(normalized) if not is_collection else None

    if sid_match:
        sid = sid_match.group(1)
        api_url = f"https://music.163.com/api/song/detail/?id={sid}&ids=[{sid}]"
        try:
            kwargs = {
                "headers": headers,
                "timeout": aiohttp.ClientTimeout(total=12),
            }
            if proxy:
                kwargs["proxy"] = proxy
            async with aiohttp.ClientSession() as session:
                async with session.get(api_url, **kwargs) as resp:
                    if resp.status == 200:
                        payload = await resp.json(content_type=None)
                        songs = payload.get("songs") or []
                        if songs:
                            song = songs[0]
                            title = str(song.get("name") or "").strip()
                            artists = [
                                str(a.get("name") or "").strip()
                                for a in (song.get("artists") or [])
                                if a.get("name")
                            ]
                            artist = " / ".join(artists)
                            alb_obj = song.get("album") or {}
                            album = str(alb_obj.get("name") or "").strip()
                            cover_url = _upgrade_https(str(alb_obj.get("picUrl") or ""))
                            duration = _format_duration_ms(int(song.get("duration") or 0))
                            pub_ms = int(alb_obj.get("publishTime") or 0)
                            release_date = ""
                            if pub_ms > 0:
                                try:
                                    dt = datetime.fromtimestamp(pub_ms / 1000.0, tz=timezone.utc)
                                    release_date = dt.strftime("%Y-%m-%d")
                                except Exception:
                                    release_date = ""
                            if title:
                                return {
                                    "title": title,
                                    "artist": artist,
                                    "album": album,
                                    "cover_url": cover_url,
                                    "duration": duration,
                                    "release_date": release_date,
                                }
        except Exception:
            pass

    return await parse_html_title(normalized, proxy)


# ── Generic HTML title parser for domestic platforms ─────────────────
# These platforms don't have structured JSON-LD; we parse <title> and
# clean away platform suffixes.

_TITLE_CLEANERS: list[tuple[re.Pattern, str]] = [
    # Order matters: remove longer/more-specific first
    (re.compile(r"\s*[-_—–]\s*高清在线试听\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*单曲\s*[-_—–]\s*网易云音乐\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*网易云音乐\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*QQ音乐\s*[-_—–]\s*.*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*QQ音乐\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*酷狗音乐\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*酷我音乐\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*咪咕音乐\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*[-_—–]\s*音乐\s*[-_—–]\s*.*$", re.IGNORECASE), ""),
    (re.compile(r"\s*在线试听\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*免费在线试听\s*$", re.IGNORECASE), ""),
    (re.compile(r"\s*MV\s*[-_—–]\s*.*$", re.IGNORECASE), ""),
]

_KUGOU_TITLE_RE = re.compile(r"^([^_]+)_(.+?)(?:高品质MV首发.*)?$", re.IGNORECASE)


async def parse_html_title(url: str, proxy: str = "") -> Optional[dict]:
    """Fetch a music platform page and extract title/artist/cover from HTML.

    Returns dict with keys: title, artist, cover_url, or None on failure.
    """
    fetch_url = _normalize_netease_url(url)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        kwargs = {"headers": headers, "timeout": aiohttp.ClientTimeout(total=15)}
        if proxy:
            kwargs["proxy"] = proxy
        async with aiohttp.ClientSession() as session:
            async with session.get(fetch_url, **kwargs) as resp:
                if resp.status != 200:
                    return None
                html = await resp.text()
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")

    # 1. Structured meta
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        raw = str(og_title["content"]).strip()
    else:
        title_tag = soup.find("title")
        raw = title_tag.string.strip() if title_tag and title_tag.string else ""
    if not raw:
        return None

    # 1b. Extract cover image from og:image (fallback twitter:image)
    cover_url = ""
    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        cover_url = str(og_image["content"]).strip()
    if not cover_url:
        tw_image = soup.find("meta", attrs={"name": "twitter:image"})
        if tw_image and tw_image.get("content"):
            cover_url = str(tw_image["content"]).strip()
    cover_url = _upgrade_https(cover_url)

    # 2. Clean platform suffixes (Kugou underscore handling scoped to Kugou only)
    is_kugou = "酷狗" in raw or "kugou.com" in fetch_url.lower()
    clean = raw
    for regex, replacement in _TITLE_CLEANERS:
        clean = regex.sub(replacement, clean).strip()
    if is_kugou:
        clean = re.sub(r"高品质MV首发\|.*$", "", clean, flags=re.IGNORECASE).strip()
        m_kg = _KUGOU_TITLE_RE.match(clean)
        if m_kg:
            artist_kg = m_kg.group(1).strip()
            song_kg = m_kg.group(2).strip()
            if artist_kg and song_kg.startswith(artist_kg):
                song_kg = song_kg[len(artist_kg):].strip()
            if song_kg:
                return {
                    "title": song_kg,
                    "artist": artist_kg,
                    "cover_url": cover_url,
                }
            clean = f"{artist_kg} - {m_kg.group(2).strip()}"
    if not clean:
        clean = raw

    # 3. Split into song / artist
    song_name, artist = _split_title(clean)
    return {
        "title": song_name or clean,
        "artist": artist or "",
        "cover_url": cover_url,
    }


def _split_title(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Try to split a cleaned title into (song, artist)."""
    for sep in (" - ", " – ", " — ", " | ", " / "):
        if sep in raw:
            parts = raw.split(sep, 1)
            return parts[0].strip(), parts[1].strip()
    return raw.strip(), None


class ResultCache:
    """Simple bounded in-memory cache with TTL (time-to-live)."""

    def __init__(self, ttl_seconds: int = 600, max_size: int = 256):
        self._cache: dict[str, tuple[object, float]] = {}
        self._ttl = ttl_seconds
        self._max_size = max_size

    def _key(self, url: str) -> str:
        return hashlib.md5(url.encode()).hexdigest()

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, ts) in self._cache.items() if now - ts > self._ttl]
        for k in expired:
            del self._cache[k]
        while len(self._cache) >= self._max_size and self._cache:
            oldest_key = min(self._cache, key=lambda k: self._cache[k][1])
            del self._cache[oldest_key]

    def get(self, url: str) -> Optional[object]:
        key = self._key(url)
        entry = self._cache.get(key)
        if entry is None:
            return None
        value, timestamp = entry
        if time.time() - timestamp > self._ttl:
            del self._cache[key]
            return None
        return value

    def set(self, url: str, value: object) -> None:
        now = time.time()
        self._prune(now)
        self._cache[self._key(url)] = (value, now)
