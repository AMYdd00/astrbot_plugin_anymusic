"""Generate an Apple Music-inspired atmospheric frosted-glass info card.

Key design highlights:
- Full-bleed blurred album backdrop + floating refracted glass card (opaque RGB output,
  eliminating white corner artifacts in mobile QQ chat previews).
- True pixel-exact ink bounding-box centering for the platform capsule badge (dot + text)
  and all typography rows — works equally well for uppercase Latin and CJK labels.
- 1:1 center-cropping (`ImageOps.fit`) with smart symmetric letterbox trimming so 16:9
  YouTube thumbnails are never squashed and white album covers are never destructively cropped.
- Dynamic vertical centering across 0–3 metadata rows, plus a vinyl-inspired fallback cover.
"""

import asyncio
import io
import logging
import math
from pathlib import Path
from typing import Optional

import aiohttp
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

logger = logging.getLogger(__name__)


# ── Layout ───────────────────────────────────────────────────────────
CARD_W = 1120
CARD_H = 520

GLASS_MARGIN = 24
GLASS_RECT = (GLASS_MARGIN, GLASS_MARGIN, CARD_W - GLASS_MARGIN, CARD_H - GLASS_MARGIN)
GLASS_R = 36

COVER_SIZE = 408
COVER_X = 56
COVER_Y = (CARD_H - COVER_SIZE) // 2  # 56
COVER_R = 28

PANEL_LEFT = COVER_X + COVER_SIZE + 40  # 504
PANEL_RIGHT = CARD_W - 60               # 1060
PANEL_W = PANEL_RIGHT - PANEL_LEFT      # 556
PANEL_CX = PANEL_LEFT + PANEL_W / 2.0   # 782.0

CONTENT_TOP = 56
CONTENT_BOTTOM = 428
FOOTER_BAR_Y = 446
FOOTER_TEXT_Y = 468

# ── Colours & Platform Styles ────────────────────────────────────────
TITLE_COLOR = (250, 251, 255, 255)
ARTIST_COLOR = (212, 219, 235, 240)
VALUE_COLOR = (234, 238, 248, 238)
CHIP_TEXT_COLOR = (218, 224, 238, 225)
FOOTER_COLOR = (255, 255, 255, 112)

_PLATFORM_STYLES: dict[str, tuple[str, tuple[int, int, int]]] = {
    "apple_music": ("APPLE MUSIC", (250, 45, 72)),
    "spotify": ("SPOTIFY", (30, 215, 96)),
    "netease": ("网易云音乐", (230, 32, 42)),
    "qq_music": ("QQ 音乐", (49, 194, 124)),
    "youtube_music": ("YOUTUBE MUSIC", (255, 0, 51)),
    "youtube": ("YOUTUBE", (255, 45, 45)),
    "bilibili_audio": ("BILIBILI 音频", (251, 114, 153)),
    "soundcloud": ("SOUNDCLOUD", (255, 85, 0)),
    "kugou": ("酷狗音乐", (0, 160, 255)),
    "kuwo": ("酷我音乐", (255, 195, 0)),
    "migu": ("咪咕音乐", (226, 35, 118)),
    "qishui": ("汽水音乐", (0, 214, 174)),
    "llm_search": ("SMART SEARCH", (125, 168, 255)),
    "acrcloud": ("AUDIO MATCH", (167, 139, 250)),
}

_DEFAULT_PLATFORM_STYLE = ("ANYMUSIC", (150, 175, 255))


# ── Font loader (concurrency-safe) ───────────────────────────────────
_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}
_PLUGIN_DIR = Path(__file__).parent
_FONT_LOCK = asyncio.Lock()
_FONTS_READY = False

_NOTOSANS_FONTS: list[tuple[str, str]] = [
    (
        "NotoSansSC-Regular.otf",
        "https://raw.githubusercontent.com/notofonts/noto-cjk/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf",
    ),
    (
        "NotoSansSC-Bold.otf",
        "https://raw.githubusercontent.com/notofonts/noto-cjk/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Bold.otf",
    ),
]


async def _ensure_bundled_font(proxy: str = "") -> bool:
    """Ensure Noto Sans SC static weights exist; safe under concurrent calls."""
    global _FONTS_READY
    if _FONTS_READY:
        return True

    async with _FONT_LOCK:
        if _FONTS_READY:
            return True

        fonts_dir = _PLUGIN_DIR / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)

        missing = [
            (fn, url) for fn, url in _NOTOSANS_FONTS
            if not (fonts_dir / fn).exists() or (fonts_dir / fn).stat().st_size == 0
        ]
        if not missing:
            _FONTS_READY = True
            return True

        all_ok = True
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        async with aiohttp.ClientSession() as session:
            for filename, url in missing:
                dest = fonts_dir / filename
                tmp = fonts_dir / f"{filename}.tmp"
                logger.info(f"[AnyMusic] Downloading font {filename} ...")
                try:
                    kwargs = {"headers": headers, "timeout": aiohttp.ClientTimeout(total=45)}
                    if proxy:
                        kwargs["proxy"] = proxy
                    async with session.get(url, **kwargs) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            if len(data) > 100_000:
                                tmp.write_bytes(data)
                                tmp.replace(dest)
                                logger.info(
                                    f"[AnyMusic] Font downloaded: {dest} ({len(data)} bytes)"
                                )
                            else:
                                logger.warning(
                                    f"[AnyMusic] Font {filename} looks truncated ({len(data)} bytes)"
                                )
                                all_ok = False
                        else:
                            logger.warning(
                                f"[AnyMusic] Font {filename} download failed (HTTP {resp.status})"
                            )
                            all_ok = False
                except Exception as e:
                    logger.warning(f"[AnyMusic] Font {filename} download error: {e}")
                    all_ok = False
                finally:
                    if tmp.exists():
                        try:
                            tmp.unlink(missing_ok=True)
                        except Exception:
                            pass

        if all_ok:
            _FONTS_READY = True
        return all_ok


def _find_system_fonts(bold: bool = False) -> list[str]:
    import platform

    system = platform.system()
    if system == "Windows":
        windir = Path("C:/Windows/Fonts")
        if windir.exists():
            if bold:
                return [
                    str(windir / "msyhbd.ttc"),
                    str(windir / "msyh.ttc"),
                    str(windir / "segoeuib.ttf"),
                    str(windir / "arialbd.ttf"),
                ]
            return [
                str(windir / "msyh.ttc"),
                str(windir / "segoeui.ttf"),
                str(windir / "simsun.ttc"),
                str(windir / "arial.ttf"),
            ]
    elif system == "Darwin":
        return [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc" if bold else "/System/Library/Fonts/STHeiti Light.ttc",
            "/System/Library/Fonts/Helvetica.ttc",
            str(Path.home() / "Library/Fonts/NotoSansCJKsc-Regular.otf"),
        ]
    return [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    cache_key = (size, bold)
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]

    bundled_dir = _PLUGIN_DIR / "fonts"
    if bundled_dir.is_dir():
        preferred_name = "NotoSansSC-Bold.otf" if bold else "NotoSansSC-Regular.otf"
        preferred = bundled_dir / preferred_name
        if preferred.exists():
            try:
                font = ImageFont.truetype(str(preferred), size)
                _FONT_CACHE[cache_key] = font
                return font
            except Exception:
                pass
        for fp in bundled_dir.iterdir():
            if fp.suffix.lower() in (".ttf", ".otf", ".ttc"):
                try:
                    font = ImageFont.truetype(str(fp), size)
                    _FONT_CACHE[cache_key] = font
                    return font
                except Exception:
                    pass

    for fp in _find_system_fonts(bold=bold):
        if Path(fp).exists():
            try:
                font = ImageFont.truetype(fp, size)
                _FONT_CACHE[cache_key] = font
                return font
            except Exception:
                pass

    font = ImageFont.load_default()
    _FONT_CACHE[cache_key] = font
    return font


# ── Cover art preparation & fallback ─────────────────────────────────

def _trim_black_letterbox(im: Image.Image) -> Image.Image:
    """Trim symmetric near-black letterbox bars from wide thumbnails (e.g. YouTube 16:9).

    Never crops bright/white album covers and preserves at least 55% of each dimension.
    """
    gray = im.convert("L")
    w, h = gray.size
    if w < 10 or h < 10:
        return im

    px = gray.load()
    thresh = 18

    # Top & bottom scan (sampling up to 60 columns evenly for speed)
    xs = [int(i * (w - 1) / min(w - 1, 59)) for i in range(min(w, 60))]

    def _row_is_dark(y: int) -> bool:
        return all(px[x, y] <= thresh for x in xs)

    top = 0
    while top < h // 4 and _row_is_dark(top):
        top += 1
    bottom = h - 1
    while bottom > h - h // 4 - 1 and _row_is_dark(bottom):
        bottom -= 1

    # Left & right scan
    ys = [int(i * (h - 1) / min(h - 1, 59)) for i in range(min(h, 60))]

    def _col_is_dark(x: int) -> bool:
        return all(px[x, y] <= thresh for y in ys)

    left = 0
    while left < w // 4 and _col_is_dark(left):
        left += 1
    right = w - 1
    while right > w - w // 4 - 1 and _col_is_dark(right):
        right -= 1

    # Apply only if bars are roughly symmetric and leave >= 55% area
    new_w = right - left + 1
    new_h = bottom - top + 1
    if new_w >= int(w * 0.55) and new_h >= int(h * 0.55):
        v_sym = abs(top - (h - 1 - bottom)) <= max(10, int(h * 0.06))
        h_sym = abs(left - (w - 1 - right)) <= max(10, int(w * 0.06))
        crop_top, crop_bottom = (top, bottom + 1) if (top > 4 and v_sym) else (0, h)
        crop_left, crop_right = (left, right + 1) if (left > 4 and h_sym) else (0, w)
        if (crop_top, crop_bottom, crop_left, crop_right) != (0, h, 0, w):
            return im.crop((crop_left, crop_top, crop_right, crop_bottom))

    return im


def _prepare_cover(im: Image.Image, size: int) -> Image.Image:
    """Cleanly center-crop any aspect ratio cover to a square without distortion."""
    rgb = im.convert("RGB")
    trimmed = _trim_black_letterbox(rgb)
    return ImageOps.fit(trimmed, (size, size), method=Image.LANCZOS, centering=(0.5, 0.5)).convert("RGBA")


def _make_fallback_cover(size: int, accent_rgb: tuple[int, int, int]) -> Image.Image:
    """Generate a refined vinyl-inspired fallback cover when no artwork is available."""
    base = Image.new("RGBA", (size, size), (22, 24, 34, 255))
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)

    r, g, b = accent_rgb
    gd.ellipse(
        (-size * 0.15, -size * 0.2, size * 0.85, size * 0.8),
        fill=(r, g, b, 95),
    )
    gd.ellipse(
        (size * 0.35, size * 0.35, size * 1.15, size * 1.15),
        fill=(max(20, r // 2), max(20, g // 2), min(255, b + 50), 75),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(size * 0.18))
    base = Image.alpha_composite(base, glow)

    # Subtle vinyl disc & grooves (2x supersampled for silky anti-aliasing)
    sc_disc = 2
    dsize = size * sc_disc
    disc = Image.new("RGBA", (dsize, dsize), (0, 0, 0, 0))
    dd = ImageDraw.Draw(disc)
    cx, cy = dsize / 2.0, dsize / 2.0
    outer_r = dsize * 0.38
    dd.ellipse(
        (cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r),
        fill=(14, 15, 22, 185),
        outline=(255, 255, 255, 38),
        width=2 * sc_disc,
    )
    for ratio in (0.34, 0.30, 0.26, 0.22):
        rr = dsize * ratio
        dd.ellipse(
            (cx - rr, cy - rr, cx + rr, cy + rr),
            outline=(255, 255, 255, 18),
            width=sc_disc,
        )

    # Center glowing label
    lbl_r = dsize * 0.135
    dd.ellipse(
        (cx - lbl_r, cy - lbl_r, cx + lbl_r, cy + lbl_r),
        fill=(r, g, b, 220),
        outline=(255, 255, 255, 72),
        width=2 * sc_disc,
    )
    disc = disc.resize((size, size), Image.LANCZOS)

    # Clean vector beamed eighth note in center
    note = Image.new("RGBA", (size * 2, size * 2), (0, 0, 0, 0))
    nd = ImageDraw.Draw(note)
    sc = size / 408.0 * 2.0
    ncx, ncy = size, size
    # Left & right noteheads
    nd.ellipse((ncx - 24 * sc, ncy + 10 * sc, ncx - 4 * sc, ncy + 26 * sc), fill=(255, 255, 255, 240))
    nd.ellipse((ncx + 12 * sc, ncy + 4 * sc, ncx + 32 * sc, ncy + 20 * sc), fill=(255, 255, 255, 240))
    # Stems
    nd.rectangle((ncx - 8 * sc, ncy - 26 * sc, ncx - 3 * sc, ncy + 16 * sc), fill=(255, 255, 255, 240))
    nd.rectangle((ncx + 28 * sc, ncy - 32 * sc, ncx + 33 * sc, ncy + 10 * sc), fill=(255, 255, 255, 240))
    # Top slanted beam
    nd.polygon(
        [
            (ncx - 8 * sc, ncy - 26 * sc),
            (ncx + 33 * sc, ncy - 34 * sc),
            (ncx + 33 * sc, ncy - 24 * sc),
            (ncx - 8 * sc, ncy - 16 * sc),
        ],
        fill=(255, 255, 255, 240),
    )
    note = note.resize((size, size), Image.LANCZOS)

    base = Image.alpha_composite(base, disc)
    base = Image.alpha_composite(base, note)
    return base


async def download_cover(cover_url: str, proxy: str = "") -> Optional[Image.Image]:
    if not cover_url:
        return None
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    kwargs = {"headers": headers, "timeout": aiohttp.ClientTimeout(total=15)}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(cover_url, **kwargs) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        if not data:
            return None
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception as e:
        logger.warning(f"[AnyMusic] Cover download failed ({cover_url[:80]}): {e}")
        return None


# ── Anti-aliased geometry helpers ────────────────────────────────────

def _rounded_mask(size: tuple[int, int], radius: int, scale: int = 2) -> Image.Image:
    w, h = size
    mask = Image.new("L", (w * scale, h * scale), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius * scale, fill=255)
    return mask.resize((w, h), Image.LANCZOS)


def _round_corners(im: Image.Image, radius: int) -> Image.Image:
    mask = _rounded_mask(im.size, radius, scale=2)
    result = Image.new("RGBA", im.size, (0, 0, 0, 0))
    result.paste(im, mask=mask)
    return result


def _make_vignette(size: tuple[int, int], strength: float = 0.52) -> Image.Image:
    """Create a smooth radial edge-darkening vignette overlay."""
    w, h = size
    # Draw on 1/8 scale for silky-smooth gradient and minimal CPU cost
    sw, sh = max(1, w // 8), max(1, h // 8)
    vig = Image.new("L", (sw, sh), 0)
    px = vig.load()
    cx, cy = (sw - 1) / 2.0, (sh - 1) / 2.0
    max_d = math.hypot(cx, cy) or 1.0
    for y in range(sh):
        dy = (y - cy) / cy if cy else 0
        for x in range(sw):
            dx = (x - cx) / cx if cx else 0
            dist = math.sqrt(dx * dx * 0.85 + dy * dy * 1.15)
            t = max(0.0, min(1.0, (dist - 0.35) / 1.05))
            px[x, y] = int(255 * strength * (t * t))
    vig = vig.resize((w, h), Image.BICUBIC)
    overlay = Image.new("RGBA", (w, h), (6, 8, 14, 0))
    overlay.putalpha(vig)
    return overlay


def _make_glass_border(
    size: tuple[int, int], radius: int, width_px: float = 1.5
) -> Image.Image:
    """Create a 2x-supersampled diagonal specular glass rim border."""
    w, h = size
    scale = 2
    bw, bh = w * scale, h * scale

    stroke_mask = Image.new("L", (bw, bh), 0)
    sd = ImageDraw.Draw(stroke_mask)
    sd.rounded_rectangle(
        (1, 1, bw - 2, bh - 2),
        radius=radius * scale,
        outline=255,
        width=max(2, int(round(width_px * scale))),
    )
    stroke_mask = stroke_mask.resize((w, h), Image.LANCZOS)

    # Diagonal alpha ramp: bright top-left specular (72) -> soft bottom-right (18)
    sw, sh = max(1, w // 8), max(1, h // 8)
    grad = Image.new("L", (sw, sh), 0)
    px = grad.load()
    denom = float((sw - 1) + (sh - 1)) or 1.0
    for y in range(sh):
        for x in range(sw):
            t = (x + y) / denom
            px[x, y] = int(72 * (1.0 - t) + 18 * t)
    grad = grad.resize((w, h), Image.BICUBIC)

    combined = Image.new("L", (w, h), 0)
    spx = stroke_mask.load()
    gpx = grad.load()
    cpx = combined.load()
    for y in range(h):
        for x in range(w):
            sv = spx[x, y]
            if sv:
                cpx[x, y] = (sv * gpx[x, y]) // 255

    border = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    border.putalpha(combined)
    return border


def _make_diagonal_sheen(size: tuple[int, int]) -> Image.Image:
    """Subtle top-left radial frosted sheen inside the floating glass panel."""
    w, h = size
    sheen = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sheen)
    sd.ellipse((-w * 0.25, -h * 0.55, w * 0.65, h * 0.65), fill=(255, 255, 255, 22))
    sheen = sheen.filter(ImageFilter.GaussianBlur(70))
    return sheen


# ── Ink-exact typography helpers ─────────────────────────────────────

def _ink_metrics(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont
) -> tuple[int, int, tuple[float, float, float, float]]:
    """Return (ink_width, ink_height, bbox) immune to ImageDraw monkey-patches."""
    try:
        bbox = font.getbbox(text)
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
    b0, b1, b2, b3 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    return int(math.ceil(b2 - b0)), int(math.ceil(b3 - b1)), (b0, b1, b2, b3)


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int, int],
) -> None:
    """Draw text dead-centered on (cx, cy) using its actual rendered ink bounds."""
    if not text:
        return
    try:
        tb = font.getbbox(text)
    except Exception:
        tb = draw.textbbox((0, 0), text, font=font)
    tx = int(round(cx - (float(tb[0]) + float(tb[2])) / 2.0))
    ty = int(round(cy - (float(tb[1]) + float(tb[3])) / 2.0))
    draw.text((tx, ty), text, font=font, fill=fill)


def _wrap_text(
    text: str, font: ImageFont.FreeTypeFont, max_w: int
) -> list[str]:
    """Wrap text cleanly; breaks on spaces when possible, falls back to character wrap."""
    if not text:
        return []
    lines: list[str] = []
    current = ""
    for ch in text:
        test = current + ch
        bbox = font.getbbox(test)
        if (bbox[2] - bbox[0]) > max_w and current:
            # Prefer breaking at the last space in Latin phrases if near the end
            sp = current.rfind(" ")
            if sp > len(current) // 2 and not ("\u4e00" <= ch <= "\u9fff"):
                lines.append(current[:sp].rstrip())
                current = (current[sp + 1:] + ch).lstrip()
            else:
                lines.append(current.rstrip())
                current = ch.lstrip() if ch == " " else ch
        else:
            current = test
    if current:
        lines.append(current.rstrip())
    return lines


def _truncate(text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    if not text:
        return ""
    bbox = font.getbbox(text)
    if (bbox[2] - bbox[0]) <= max_w:
        return text
    ell = "…"
    trimmed = text
    while trimmed:
        tb = font.getbbox(trimmed + ell)
        if (tb[2] - tb[0]) <= max_w:
            return trimmed.rstrip() + ell
        trimmed = trimmed[:-1]
    return ell


def _fit_lines(
    text: str,
    max_size: int,
    min_size: int,
    max_w: int,
    max_lines: int = 2,
    bold: bool = True,
) -> tuple[list[str], ImageFont.FreeTypeFont]:
    """Auto-scale font down to fit text into max_lines; truncate last line if needed."""
    text = (text or "").strip()
    if not text:
        return [], _load_font(min_size, bold=bold)

    size = max_size
    while size >= min_size:
        font = _load_font(size, bold=bold)
        lines = _wrap_text(text, font, max_w)
        if len(lines) <= max_lines:
            return lines, font
        size -= 2

    font = _load_font(min_size, bold=bold)
    lines = _wrap_text(text, font, max_w)
    if len(lines) > max_lines:
        visible = lines[: max_lines - 1]
        remainder = " ".join(lines[max_lines - 1:])
        visible.append(_truncate(remainder, font, max_w))
        return visible, font
    return lines, font


def _resolve_platform_style(source: str) -> tuple[str, tuple[int, int, int]]:
    key = (source or "").strip().lower().replace(" ", "_")
    if key in _PLATFORM_STYLES:
        return _PLATFORM_STYLES[key]
    if key:
        label = key.replace("_", " ").upper()
        return label, _DEFAULT_PLATFORM_STYLE[1]
    return _DEFAULT_PLATFORM_STYLE


def _render_platform_badge(
    label: str,
    accent_rgb: tuple[int, int, int],
    font_size: int = 17,
    pill_h: int = 36,
) -> Image.Image:
    """Render a 2x-supersampled frosted capsule pill with mathematically dead-center dot + text."""
    scale = 2
    font_2x = _load_font(font_size * scale, bold=True)
    probe = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    pd = ImageDraw.Draw(probe)
    ink_w_2x, _, tb_2x = _ink_metrics(pd, label, font_2x)

    dot_d_2x = 8 * scale
    dot_gap_2x = 9 * scale
    pad_x_2x = 18 * scale
    pill_h_2x = pill_h * scale

    content_w_2x = int(dot_d_2x + dot_gap_2x + ink_w_2x)
    pill_w_2x = int(math.ceil(max(124 * scale, content_w_2x + pad_x_2x * 2)))
    if pill_w_2x % 2:
        pill_w_2x += 1

    # Extra margin around pill for soft outer glow around the brand dot
    margin_2x = int(6 * scale)
    img = Image.new(
        "RGBA",
        (int(pill_w_2x + margin_2x * 2), int(pill_h_2x + margin_2x * 2)),
        (0, 0, 0, 0),
    )
    draw = ImageDraw.Draw(img)

    x0 = margin_2x
    y0 = margin_2x
    x1 = x0 + pill_w_2x
    y1 = y0 + pill_h_2x
    r_2x = pill_h_2x // 2

    ar, ag, ab = accent_rgb
    # Frosted dark glass base + subtle brand-tinted overlay
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r_2x, fill=(255, 255, 255, 16))
    tint_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    td = ImageDraw.Draw(tint_layer)
    td.rounded_rectangle((x0, y0, x1, y1), radius=r_2x, fill=(ar, ag, ab, 38))
    img = Image.alpha_composite(img, tint_layer)

    # Crisp translucent rim border (brand tint blended with soft white)
    border_col = (
        int(ar * 0.55 + 255 * 0.45),
        int(ag * 0.55 + 255 * 0.45),
        int(ab * 0.55 + 255 * 0.45),
        125,
    )
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r_2x, outline=border_col, width=scale)

    # Horizontal & vertical center of pill inner box
    pill_cx = (x0 + x1) / 2.0
    pill_cy = (y0 + y1) / 2.0
    content_left = pill_cx - content_w_2x / 2.0

    # Glowing brand dot
    dot_cx = content_left + dot_d_2x / 2.0
    dot_cy = pill_cy
    halo = Image.new("RGBA", img.size, (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo)
    halo_r = dot_d_2x * 0.95
    hd.ellipse(
        (dot_cx - halo_r, dot_cy - halo_r, dot_cx + halo_r, dot_cy + halo_r),
        fill=(ar, ag, ab, 115),
    )
    halo = halo.filter(ImageFilter.GaussianBlur(3.2 * scale))
    img = Image.alpha_composite(img, halo)

    draw = ImageDraw.Draw(img)
    dot_r = dot_d_2x / 2.0
    draw.ellipse(
        (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
        fill=(ar, ag, ab, 255),
    )

    # Dead-center text using exact ink bounds (eliminates Noto Sans SC baseline drop)
    text_left = content_left + dot_d_2x + dot_gap_2x
    tx = int(round(text_left - tb_2x[0]))
    ty = int(round(pill_cy - (tb_2x[1] + tb_2x[3]) / 2.0))
    draw.text((tx, ty), label, font=font_2x, fill=(248, 250, 255, 245))

    return img.resize((int(img.width // scale), int(img.height // scale)), Image.LANCZOS)


def _draw_faded_divider(
    canvas: Image.Image, x0: int, x1: int, y: int, alpha_peak: int = 44
) -> None:
    """Draw a 1px horizontal divider that softly fades out toward both ends."""
    w = max(1, x1 - x0)
    line = Image.new("RGBA", (w, 1), (255, 255, 255, 0))
    px = line.load()
    mid = (w - 1) / 2.0 or 1.0
    for i in range(w):
        dist = abs(i - mid) / mid
        a = int(alpha_peak * (1.0 - dist * dist))
        px[i, 0] = (255, 255, 255, max(0, a))
    canvas.alpha_composite(line, (x0, y))


def _render_chip(text: str, font_size: int = 17, w: int = 58, h: int = 28) -> Image.Image:
    """Render a 2x-supersampled mini frosted metadata label chip with dead-center text."""
    scale = 2
    img = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1),
        radius=8 * scale,
        fill=(255, 255, 255, 24),
        outline=(255, 255, 255, 38),
        width=scale,
    )
    font_2x = _load_font(font_size * scale, bold=False)
    _draw_centered_text(draw, w * scale / 2.0, h * scale / 2.0, text, font_2x, CHIP_TEXT_COLOR)
    return img.resize((w, h), Image.LANCZOS)


# ── Card builder ─────────────────────────────────────────────────────

async def make_info_card(
    cover_url: str,
    title: str,
    artist: str,
    album: str = "",
    source: str = "",
    proxy: str = "",
    duration: str = "",
    release_date: str = "",
) -> Image.Image:
    """Create an opaque Apple Music-inspired atmospheric glassmorphism music card."""
    await _ensure_bundled_font(proxy)

    badge_label, accent_rgb = _resolve_platform_style(source)

    # 1. Fetch & prepare album cover (never crashes; luxury vinyl fallback if missing)
    raw_cover = await download_cover(cover_url, proxy)
    if raw_cover is not None:
        cover_sq = _prepare_cover(raw_cover, COVER_SIZE)
        backdrop_src = _trim_black_letterbox(raw_cover.convert("RGB"))
    else:
        cover_sq = _make_fallback_cover(COVER_SIZE, accent_rgb)
        backdrop_src = cover_sq.convert("RGB")

    # 2. Layer 1 — Full-bleed ambient blurred backdrop (100% opaque canvas)
    backdrop = ImageOps.fit(backdrop_src, (CARD_W, CARD_H), method=Image.LANCZOS, centering=(0.5, 0.5))
    backdrop = ImageEnhance.Color(backdrop).enhance(1.45)
    backdrop = ImageEnhance.Brightness(backdrop).enhance(0.24)
    backdrop = backdrop.filter(ImageFilter.GaussianBlur(68))
    canvas = backdrop.convert("RGBA")
    canvas = Image.alpha_composite(canvas, _make_vignette((CARD_W, CARD_H), strength=0.55))

    # 3. Layer 2 — Floating frosted-glass inner panel with refracted cover blur
    gx0, gy0, gx1, gy1 = GLASS_RECT
    gw, gh = gx1 - gx0, gy1 - gy0

    # Soft outer shadow under glass card
    g_shadow = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    gsd = ImageDraw.Draw(g_shadow)
    gsd.rounded_rectangle((gx0, gy0 + 8, gx1, gy1 + 8), radius=GLASS_R, fill=(0, 0, 0, 145))
    g_shadow = g_shadow.filter(ImageFilter.GaussianBlur(18))
    canvas = Image.alpha_composite(canvas, g_shadow)

    # Refracted brighter blur clipped to inner card
    refract = ImageOps.fit(backdrop_src, (CARD_W, CARD_H), method=Image.LANCZOS, centering=(0.5, 0.5))
    refract = ImageEnhance.Color(refract).enhance(1.55)
    refract = ImageEnhance.Brightness(refract).enhance(0.38)
    refract = refract.filter(ImageFilter.GaussianBlur(42))
    panel_crop = refract.crop((gx0, gy0, gx1, gy1)).convert("RGBA")

    # Dark frosted glass tint + subtle diagonal sheen
    glass_tint = Image.new("RGBA", (gw, gh), (18, 20, 28, 152))
    panel_crop = Image.alpha_composite(panel_crop, glass_tint)
    panel_crop = Image.alpha_composite(panel_crop, _make_diagonal_sheen((gw, gh)))

    # Subtle ambient accent glow behind cover/right panel edge
    accent_glow = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    agd = ImageDraw.Draw(accent_glow)
    agd.ellipse((gw * 0.58, -gh * 0.35, gw * 1.15, gh * 0.55), fill=(*accent_rgb, 26))
    accent_glow = accent_glow.filter(ImageFilter.GaussianBlur(65))
    panel_crop = Image.alpha_composite(panel_crop, accent_glow)

    panel_mask = _rounded_mask((gw, gh), GLASS_R, scale=2)
    canvas.paste(panel_crop, (gx0, gy0), mask=panel_mask)

    # Crisp specular rim border on floating glass card
    glass_border = _make_glass_border((gw, gh), GLASS_R, width_px=1.5)
    canvas.alpha_composite(glass_border, (gx0, gy0))

    # 4. Layer 3 — Elevated album cover art with soft drop shadow & inner rim highlight
    c_shadow = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    csd = ImageDraw.Draw(c_shadow)
    csd.rounded_rectangle(
        (COVER_X, COVER_Y + 10, COVER_X + COVER_SIZE, COVER_Y + COVER_SIZE + 10),
        radius=COVER_R,
        fill=(0, 0, 0, 155),
    )
    c_shadow = c_shadow.filter(ImageFilter.GaussianBlur(20))
    canvas = Image.alpha_composite(canvas, c_shadow)

    rounded_cover = _round_corners(cover_sq, COVER_R)
    canvas.alpha_composite(rounded_cover, (COVER_X, COVER_Y))

    cover_border = _make_glass_border((COVER_SIZE, COVER_SIZE), COVER_R, width_px=1.2)
    canvas.alpha_composite(cover_border, (COVER_X, COVER_Y))

    # 5. Layer 4 — Typography stack with dynamic vertical centering
    draw = ImageDraw.Draw(canvas)

    badge_img = _render_platform_badge(badge_label, accent_rgb, font_size=17, pill_h=36)
    badge_h = 36

    title_lines, title_font = _fit_lines(
        title or "未知曲目", max_size=42, min_size=28, max_w=PANEL_W - 12, max_lines=2, bold=True
    )
    artist_lines, artist_font = _fit_lines(
        artist or "", max_size=25, min_size=18, max_w=PANEL_W - 16, max_lines=2, bold=True
    )

    meta_rows: list[tuple[str, str]] = []
    if album:
        meta_rows.append(("专辑", album.strip()))
    if duration:
        meta_rows.append(("时长", duration.strip()))
    if release_date:
        meta_rows.append(("发行", release_date.strip()))

    # Measure total block height dynamically for optical vertical balance
    title_lh = int(round(title_font.size * 1.24))
    artist_lh = int(round(artist_font.size * 1.32))
    gap_badge_title = 24
    gap_title_artist = 14 if artist_lines else 0
    gap_before_divider = 26
    gap_after_divider = 22
    meta_row_h = 38

    block_h = badge_h + gap_badge_title + len(title_lines) * title_lh
    if artist_lines:
        block_h += gap_title_artist + len(artist_lines) * artist_lh
    if meta_rows:
        block_h += gap_before_divider + 1 + gap_after_divider + len(meta_rows) * meta_row_h - 10

    available_h = CONTENT_BOTTOM - CONTENT_TOP
    y = CONTENT_TOP + max(0.0, (available_h - block_h) / 2.0)

    # Platform capsule badge (centered over right panel)
    bx = int(round(PANEL_CX - badge_img.width / 2.0))
    by = int(round(y - 6))  # offset 6px glow margin inside badge_img
    canvas.alpha_composite(badge_img, (bx, by))
    y += badge_h + gap_badge_title

    draw = ImageDraw.Draw(canvas)

    # Title lines (dead-centered per line)
    for line in title_lines:
        _draw_centered_text(draw, PANEL_CX, y + title_lh / 2.0, line, title_font, TITLE_COLOR)
        y += title_lh

    # Artist lines (clean, no "艺术家" prefix)
    if artist_lines:
        y += gap_title_artist
        for line in artist_lines:
            _draw_centered_text(draw, PANEL_CX, y + artist_lh / 2.0, line, artist_font, ARTIST_COLOR)
            y += artist_lh

    # Optional faded divider + refined metadata chip rows
    if meta_rows:
        y += gap_before_divider
        _draw_faded_divider(canvas, PANEL_LEFT + 36, PANEL_RIGHT - 36, int(round(y)), alpha_peak=48)
        y += 1 + gap_after_divider

        font_val = _load_font(21, bold=False)
        chip_w = 58
        chip_h = 28
        chip_gap = 16
        max_val_w = PANEL_W - 64 - chip_w - chip_gap

        # Compute widest rendered row so the metadata block sits optically centered as a unit
        draw = ImageDraw.Draw(canvas)
        rendered_rows: list[tuple[str, str, float]] = []
        max_row_w = 0.0
        for label, value in meta_rows:
            vt = _truncate(value, font_val, max_val_w)
            vw, _, _ = _ink_metrics(draw, vt, font_val)
            rw = chip_w + chip_gap + vw
            max_row_w = max(max_row_w, rw)
            rendered_rows.append((label, vt, rw))

        # Keep left edge consistent across rows, centered horizontally in panel
        col_x = int(round(PANEL_CX - max_row_w / 2.0))
        col_x = max(PANEL_LEFT + 28, min(col_x, PANEL_LEFT + 68))

        for label, vt, _ in rendered_rows:
            row_cy = y + chip_h / 2.0
            chip_img = _render_chip(label, font_size=16, w=chip_w, h=chip_h)
            canvas.alpha_composite(chip_img, (col_x, int(round(y))))

            draw = ImageDraw.Draw(canvas)
            vb = font_val.getbbox(vt)
            vx = int(round(col_x + chip_w + chip_gap - float(vb[0])))
            vy = int(round(row_cy - (float(vb[1]) + float(vb[3])) / 2.0))
            draw.text((vx, vy), vt, font=font_val, fill=VALUE_COLOR)
            y += meta_row_h

    # 6. Subtle decorative footer (alpha-composited glass progress bar + brand signature)
    bar_w = 196
    bar_h = 4
    bar_x = int(round(PANEL_CX - bar_w / 2.0))
    bar_y = FOOTER_BAR_Y
    bar_layer = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bar_layer)
    bd.rounded_rectangle(
        (bar_x, bar_y, bar_x + bar_w, bar_y + bar_h),
        radius=2,
        fill=(255, 255, 255, 42),
    )
    fill_w = int(round(bar_w * 0.38))
    bd.rounded_rectangle(
        (bar_x, bar_y, bar_x + fill_w, bar_y + bar_h),
        radius=2,
        fill=(*accent_rgb, 230),
    )
    canvas = Image.alpha_composite(canvas, bar_layer)

    draw = ImageDraw.Draw(canvas)
    font_footer = _load_font(14, bold=True)
    _draw_centered_text(
        draw, PANEL_CX, FOOTER_TEXT_Y, "ANYMUSIC  ·  ASTRBOT", font_footer, FOOTER_COLOR
    )

    # Convert to opaque RGB PNG so QQ/mobile clients never show white corner artifacts
    return canvas.convert("RGB")
