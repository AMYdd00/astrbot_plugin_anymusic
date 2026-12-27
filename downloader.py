"""Multi-source concurrent music search & download engine.

Sources:
1. NetEase CloudmusicApi (optional / auto-probed on :2222, strict anti-trial filter)
2. YouTube via yt-dlp --flat-playlist (fast metadata without JS runtime)
3. Bilibili Web Search API with buvid3 cookie priming (bypasses HTTP 412)
4. SoundCloud via yt-dlp scsearch5 (lazy fallback when primary pool fails)
"""

import asyncio
import html as html_lib
import json
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
from astrbot.api import logger
from rapidfuzz import fuzz as rfuzz

from .config import ConfigHelper

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_EM_TAG_RE = re.compile(r"</?em[^>]*>", re.IGNORECASE)
_FEAT_PAREN_RE = re.compile(
    r"\s*[\(\[（【]\s*(?:feat\.?|ft\.?|with)\b[^\)\]）】]*[\)\]）】]",
    re.IGNORECASE,
)
_FEAT_INLINE_RE = re.compile(r"\s+(?:feat\.?|ft\.?)\s+.+$", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:&|,|/|、|，|\bfeat\.?\b|\bft\.?\b)\s*", re.IGNORECASE)


@dataclass
class Candidate:
    duration: float
    title: str
    source: str
    yt_id: str = ""
    cover_url: str = ""
    artist: str = ""
    uploader: str = ""
    album: str = ""
    release_date: str = ""
    track: str = ""
    url: str = ""
    alternatives: List["Candidate"] = field(default_factory=list, repr=False)


class MusicDownloader:
    # Hard non-original variants (strong penalty unless requested by user)
    _HARD_VARIANT_RE = re.compile(
        r"\b(?:instrumental|karaoke|off\s*vocal|backing\s*track|minus\s*one|"
        r"vocal\s*only|a\s*cappella|acappella|cover|nightcore|daycore|"
        r"slowed|sped\s*up|8d\s*audio|reaction|tutorial|lesson|"
        r"drum\s*cover|bass\s*cover|piano\s*ver|guitar\s*ver)\b"
        r"|伴奏|纯音乐|卡拉\s*ok|消音|翻唱|倍速|慢速|串烧|教学|钢琴版|吉他版",
        re.IGNORECASE,
    )

    # Soft live/remix variants (moderate penalty unless requested by user)
    _SOFT_VARIANT_RE = re.compile(
        r"\b(?:live|concert|unplugged|acoustic|remix|bootleg|mashup)\b"
        r"|dj\s*版|现场|演唱会|音乐节",
        re.IGNORECASE,
    )

    def __init__(self, config: ConfigHelper):
        self.config = config
        self._probed_netease_base: Optional[str] = None
        self._probed_netease_ts: float = 0.0
        self._bili_cookies: dict[str, str] = {}
        self._bili_cookie_ts: float = 0.0

    @staticmethod
    def _format_yt_date(raw: str) -> str:
        raw = str(raw or "").strip()
        if len(raw) == 8 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            return raw[:10]
        return ""

    @staticmethod
    def _clean_uploader(uploader: str) -> str:
        u = (uploader or "").strip()
        if u.endswith(" - Topic"):
            u = u[:-8].strip()
        return u

    @staticmethod
    def _sanitize_query(text: str) -> str:
        return re.sub(r'[<>|"&!$`]', "", text or "").strip()

    @classmethod
    def _build_core_query(cls, title: str, artist: str) -> str:
        """Build a cleaner query by stripping feat. decorations and keeping primary artist."""
        clean_t = _FEAT_PAREN_RE.sub("", title or "")
        clean_t = _FEAT_INLINE_RE.sub("", clean_t).strip()
        clean_t = re.sub(r"\s*\[[^\]]*\]\s*$", "", clean_t).strip()

        clean_a = ""
        if artist:
            primary = _ARTIST_SPLIT_RE.split(artist, maxsplit=1)[0].strip()
            primary = re.sub(r"\[[^\]]*\]", "", primary).strip()
            clean_a = primary

        return cls._sanitize_query(f"{clean_t} {clean_a}")

    @staticmethod
    def _upgrade_https(url: str) -> str:
        url = (url or "").strip()
        if url.startswith("//"):
            return "https:" + url
        if url.startswith("http://"):
            return "https://" + url[7:]
        return url

    @staticmethod
    def _extract_thumbnail(d: dict, yt_id: str = "") -> str:
        thumb = str(d.get("thumbnail") or "").strip()
        if thumb:
            return MusicDownloader._upgrade_https(thumb)
        thumbs = d.get("thumbnails")
        if isinstance(thumbs, list):
            for item in reversed(thumbs):
                if isinstance(item, dict) and item.get("url"):
                    return MusicDownloader._upgrade_https(str(item["url"]))
        if yt_id:
            return f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
        return ""

    # ── Source 1: NetEase CloudmusicApi (auto-detected) ──────────────────

    async def _resolve_netease_api_base(self) -> Optional[str]:
        configured = self.config.netease_api_url()
        if configured:
            return configured

        now = time.time()
        if self._probed_netease_base is not None and now - self._probed_netease_ts < 600:
            return self._probed_netease_base or None

        self._probed_netease_ts = now
        for base in ("http://host.docker.internal:2222", "http://127.0.0.1:2222"):
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=1.5)
                ) as session:
                    async with session.get(
                        f"{base}/cloudsearch",
                        params={"keywords": "test", "limit": 1},
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            if isinstance(data, dict) and data.get("code") == 200:
                                self._probed_netease_base = base
                                logger.info(
                                    f"[MusicShare] 自动检测到 CloudmusicApi: {base}"
                                )
                                return base
            except Exception:
                continue

        self._probed_netease_base = ""
        return None

    async def _search_netease_api(
        self, query: str, core_query: str = ""
    ) -> List[Candidate]:
        base = await self._resolve_netease_api_base()
        if not base:
            return []

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=6)
            ) as session:
                songs: list = []
                for kw in [query, core_query]:
                    kw = (kw or "").strip()
                    if not kw:
                        continue
                    async with session.get(
                        f"{base}/cloudsearch", params={"keywords": kw, "limit": 6}
                    ) as resp:
                        if resp.status != 200:
                            continue
                        payload = await resp.json(content_type=None)
                        songs = (payload.get("result") or {}).get("songs") or []
                        if songs:
                            break
                    if core_query == query:
                        break

                if not songs:
                    return []

                ids = [str(s["id"]) for s in songs if s.get("id")]
                if not ids:
                    return []

                async with session.get(
                    f"{base}/song/url/v1",
                    params={"id": ",".join(ids), "level": "exhigh"},
                ) as uresp:
                    if uresp.status != 200:
                        return []
                    upayload = await uresp.json(content_type=None)
                    url_map = {
                        str(item.get("id")): item
                        for item in (upayload.get("data") or [])
                        if item.get("id")
                    }

                candidates: List[Candidate] = []
                for s in songs:
                    sid = str(s.get("id") or "")
                    uinfo = url_map.get(sid) or {}
                    stream_url = str(uinfo.get("url") or "").strip()
                    # Strict anti-trial check: reject VIP 30s previews & empty streams
                    if not stream_url or uinfo.get("freeTrialInfo"):
                        continue
                    actual_ms = float(uinfo.get("time") or 0)
                    if actual_ms < 40_000:
                        continue

                    song_name = str(s.get("name") or "").strip()
                    artists = [
                        str(a.get("name") or "").strip()
                        for a in (s.get("ar") or [])
                        if a.get("name")
                    ]
                    alb = s.get("al") or {}
                    candidates.append(
                        Candidate(
                            duration=actual_ms / 1000.0,
                            title=song_name,
                            source="netease_api",
                            yt_id=sid,
                            cover_url=self._upgrade_https(str(alb.get("picUrl") or "")),
                            artist=" / ".join(artists),
                            album=str(alb.get("name") or "").strip(),
                            track=song_name,
                            url=self._upgrade_https(stream_url),
                        )
                    )
                return candidates
        except Exception as e:
            logger.warning(f"[MusicShare] CloudmusicApi search error: {e}")
            return []

    # ── Source 2: Bilibili Web Search API (with buvid3 priming) ──────────

    async def _prime_bili_cookies(
        self, session: aiohttp.ClientSession, force: bool = False
    ) -> dict[str, str]:
        now = time.time()
        if not force and self._bili_cookies and now - self._bili_cookie_ts < 1800:
            return self._bili_cookies
        try:
            async with session.get(
                "https://www.bilibili.com/",
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                await resp.read()
                cookies = {k: v.value for k, v in resp.cookies.items()}
                # Also pull any cookies stored on session jar
                for c in session.cookie_jar:
                    cookies.setdefault(c.key, c.value)
                if cookies:
                    self._bili_cookies = cookies
                    self._bili_cookie_ts = now
        except Exception as e:
            logger.debug(f"[MusicShare] Bilibili cookie prime failed: {e}")
        return self._bili_cookies

    async def _search_bilibili_api(
        self, query: str, core_query: str = ""
    ) -> List[Candidate]:
        headers = {
            "User-Agent": _BROWSER_UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
        }
        keywords = [query]
        if core_query and core_query.lower() != query.lower():
            keywords.append(core_query)

        seen_bvids: set[str] = set()
        candidates: List[Candidate] = []

        try:
            async with aiohttp.ClientSession(headers=headers) as session:
                cookies = await self._prime_bili_cookies(session)

                for kw in keywords:
                    kw = (kw or "").strip()
                    if not kw:
                        continue
                    for attempt in range(2):
                        async with session.get(
                            "https://api.bilibili.com/x/web-interface/search/type",
                            params={
                                "search_type": "video",
                                "keyword": kw,
                                "page": 1,
                                "page_size": 8,
                            },
                            cookies=cookies,
                            timeout=aiohttp.ClientTimeout(total=8),
                        ) as resp:
                            if resp.status == 412 and attempt == 0:
                                cookies = await self._prime_bili_cookies(session, force=True)
                                continue
                            if resp.status != 200:
                                break
                            payload = await resp.json(content_type=None)
                            items = (payload.get("data") or {}).get("result") or []
                            for it in items:
                                bvid = str(it.get("bvid") or "").strip()
                                if not bvid or bvid in seen_bvids:
                                    continue
                                raw_title = str(it.get("title") or "")
                                clean_title = html_lib.unescape(
                                    _EM_TAG_RE.sub("", raw_title)
                                ).strip()
                                dur = self._parse_duration(str(it.get("duration") or ""))
                                if dur <= 0:
                                    continue
                                seen_bvids.add(bvid)
                                candidates.append(
                                    Candidate(
                                        duration=dur,
                                        title=clean_title,
                                        source="bilibili",
                                        yt_id=bvid,
                                        cover_url=self._upgrade_https(str(it.get("pic") or "")),
                                        uploader=str(it.get("author") or "").strip(),
                                        url=f"https://www.bilibili.com/video/{bvid}",
                                    )
                                )
                            break
            return candidates
        except Exception as e:
            logger.warning(f"[MusicShare] Bilibili API search error: {e}")
            return []

    # ── Selection & Multi-Source Download ────────────────────────────────

    async def select_candidate(
        self,
        title: str,
        artist: str = "",
        expected_duration: str = "",
        match_threshold: int = 97,
        llm_picker=None,
    ) -> Tuple[Optional[Candidate], str]:
        """Concurrently search NetEase CloudmusicApi, YouTube flat, and Bilibili API."""
        query = self._sanitize_query(f"{title} {artist}")
        if not query:
            return None, "搜索关键词为空"

        core_query = self._build_core_query(title, artist)
        expected_secs = self._parse_duration(expected_duration)

        results = await asyncio.gather(
            self._search_netease_api(query, core_query),
            self._search(query),
            self._search_bilibili_api(query, core_query),
            return_exceptions=True,
        )
        candidates: List[Candidate] = []
        for item in results:
            if isinstance(item, list):
                candidates.extend(item)

        if not candidates:
            logger.info(
                f"[MusicShare] Primary pool empty, trying SoundCloud: {core_query or query}"
            )
            candidates = await self._search_with_prefix(
                "scsearch5", core_query or query, use_proxy=True
            )

        if not candidates:
            return None, f"未搜到匹配结果: {query}"

        scored = self._score_candidates(
            candidates, expected_secs, match_threshold, title, artist
        )
        best = scored[0][2] if scored else None
        selected_by_llm = False

        if llm_picker is not None and best is not None:
            top_score = scored[0][0]
            top_candidates = [
                cand for total, _, cand in scored if total >= top_score - 0.15
            ][:5]
            if len(top_candidates) > 1:
                llm_best = await llm_picker(top_candidates, title, artist)
                if llm_best is not None:
                    llm_total = next(
                        (total for total, _, cand in scored if cand is llm_best),
                        -999.0,
                    )
                    if llm_total >= top_score - 0.12:
                        best = llm_best
                        selected_by_llm = True
                    else:
                        logger.warning(
                            f"[MusicShare] LLM picked a much lower-scored version "
                            f"({llm_best.title!r}, {llm_total:.3f} vs {top_score:.3f}), "
                            f"using algorithm best"
                        )

        if best is None:
            return None, (
                f"未找到匹配的歌曲 (匹配精度 {match_threshold}%, "
                f"预期 {expected_secs}s)"
            )

        best.alternatives = [
            cand for _, tscore, cand in scored if cand is not best and tscore >= 0.42
        ][:6]

        logger.info(
            f"[MusicShare] Selected: {best.title!r} | source={best.source} | "
            f"artist={best.artist or best.uploader!r} "
            f"({best.duration:.1f}s vs expected {expected_secs:.1f}s, "
            f"score={scored[0][0]:.3f}, alts={len(best.alternatives)}, llm={int(selected_by_llm)})"
        )
        return best, ""

    async def download_candidate(
        self,
        cand: Candidate,
        download_dir: Path,
        original_title: str = "",
        original_artist: str = "",
        expected_duration: str = "",
    ) -> Tuple[Optional[Path], str]:
        """Try downloading candidate + ranked alternatives with ffprobe duration verification."""
        download_dir.mkdir(parents=True, exist_ok=True)
        expected_secs = self._parse_duration(expected_duration) or cand.duration
        queue: List[Candidate] = [cand] + list(cand.alternatives or [])
        last_err = ""
        backup_path: Optional[Path] = None
        backup_diff: float = float("inf")

        async def _try_one(item: Candidate) -> Tuple[Optional[Path], str]:
            run_tag = uuid.uuid4().hex[:8]
            if item.source == "netease_api":
                return await self._http_download_audio(
                    item.url, download_dir, run_tag, item.yt_id
                )
            target_url = item.url or (
                f"https://www.youtube.com/watch?v={item.yt_id}" if item.yt_id else ""
            )
            if not target_url:
                return None, "无有效下载链接"
            out_tpl = str(download_dir / f"{run_tag}_%(id)s.%(ext)s")
            return await self._ytdlp_download(
                target_url,
                out_tpl,
                run_tag=run_tag,
                use_proxy=(item.source != "bilibili"),
                is_search=False,
            )

        async def _verify_and_accept(
            fp: Path, item: Candidate, has_more: bool
        ) -> Optional[Path]:
            nonlocal backup_path, backup_diff
            actual_dur = await self._probe_audio_duration(fp)
            if 0 < actual_dur < 15:
                logger.warning(
                    f"[MusicShare] Discarding truncated file ({actual_dur:.1f}s) from {item.source}"
                )
                fp.unlink(missing_ok=True)
                return None
            if expected_secs > 45 and actual_dur > 0:
                diff = abs(actual_dur - expected_secs)
                max_ok = max(10.0, expected_secs * 0.10)
                if diff > max_ok and has_more:
                    logger.info(
                        f"[MusicShare] Duration mismatch on {item.source} "
                        f"({actual_dur:.1f}s vs expected {expected_secs:.1f}s), "
                        f"keeping as backup and trying next candidate"
                    )
                    if diff < backup_diff:
                        if backup_path is not None:
                            backup_path.unlink(missing_ok=True)
                        backup_path = fp
                        backup_diff = diff
                    else:
                        fp.unlink(missing_ok=True)
                    return None
            if backup_path is not None:
                backup_path.unlink(missing_ok=True)
                backup_path = None
            logger.info(
                f"[MusicShare] Downloaded OK via {item.source}: {fp.name} "
                f"(dur={actual_dur:.1f}s)"
            )
            return fp

        skip_youtube = False
        for idx, item in enumerate(queue):
            if skip_youtube and item.source == "yt-dlp":
                continue
            has_more = idx < len(queue) - 1
            if idx > 0:
                logger.info(
                    f"[MusicShare] Trying alternative [{idx}] {item.source}: "
                    f"{item.title!r} ({item.duration:.1f}s)"
                )
            fp, err = await _try_one(item)
            if fp is not None:
                accepted = await _verify_and_accept(fp, item, has_more=True)
                if accepted is not None:
                    return accepted, ""
            else:
                last_err = err or last_err
                if (
                    item.source == "yt-dlp"
                    and not self.config.cookies_file()
                    and err
                    and ("登录验证" in err or "not a bot" in err.lower())
                ):
                    logger.info(
                        "[MusicShare] YouTube requires login/bot check without cookies; "
                        "skipping remaining YouTube candidates"
                    )
                    skip_youtube = True

        # Lazy SoundCloud fallback if primary pool all failed or only had mismatched duration
        if backup_path is None:
            core_q = self._build_core_query(
                original_title or cand.title, original_artist or cand.artist
            )
            raw_q = self._sanitize_query(
                f"{original_title or cand.title} {original_artist or cand.artist}"
            )
            sc_query = core_q or raw_q
            if sc_query and cand.source != "soundcloud":
                logger.info(f"[MusicShare] Searching SoundCloud fallback: {sc_query[:60]}")
                sc_cands = await self._search_with_prefix(
                    "scsearch5", sc_query, use_proxy=True
                )
                if sc_cands:
                    sc_scored = self._score_candidates(
                        sc_cands,
                        expected_secs=expected_secs,
                        threshold_pct=self.config.match_threshold(),
                        title=original_title or cand.title,
                        artist=original_artist or cand.artist,
                    )
                    qualified = [c for _, ts, c in sc_scored if ts >= 0.45 and c.url][:2]
                    for j, sc_item in enumerate(qualified):
                        fp, err = await _try_one(sc_item)
                        if fp is not None:
                            accepted = await _verify_and_accept(
                                fp, sc_item, has_more=(j < len(qualified) - 1)
                            )
                            if accepted is not None:
                                return accepted, ""
                        else:
                            last_err = err or last_err

        if backup_path is not None and backup_path.exists():
            logger.warning(
                f"[MusicShare] Using best available backup file (diff={backup_diff:.1f}s): "
                f"{backup_path.name}"
            )
            return backup_path, ""

        return None, last_err or "所有音源均下载失败"

    async def search_and_download(
        self,
        title: str,
        artist: str,
        expected_duration: str,
        match_threshold: int,
        download_dir: Path,
        llm_picker=None,
    ) -> Tuple[Optional[Path], str]:
        """Backward-compatible wrapper: select best candidate then download it."""
        best, err = await self.select_candidate(
            title,
            artist,
            expected_duration=expected_duration,
            match_threshold=match_threshold,
            llm_picker=llm_picker,
        )
        if best is None:
            return None, err or "未找到匹配的歌曲"
        return await self.download_candidate(
            best,
            download_dir,
            original_title=title,
            original_artist=artist,
            expected_duration=expected_duration,
        )

    # ── YouTube flat search & SoundCloud extractor search ────────────────

    async def _search(self, query: str) -> List[Candidate]:
        """Fast YouTube search using --flat-playlist to preserve durations without JS runtime."""
        python_exe = self._find_python()
        if not python_exe:
            return []

        cmd = [
            python_exe, "-m", "yt_dlp", f"ytsearch5:{query}",
            "--flat-playlist", "--dump-json", "--no-warnings", "--quiet",
        ]
        proxy = self.config.proxy()
        if proxy:
            cmd.extend(["--proxy", proxy])
        cookies = self.config.cookies_file()
        if cookies:
            cmd.extend(["--cookies", cookies])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self.config.search_timeout()
            )
            candidates: List[Candidate] = []
            output = stdout.decode("utf-8", errors="replace").strip()
            for line in output.split("\n"):
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    if d.get("live_status") in ("is_live", "is_upcoming"):
                        continue
                    yt_id = str(d.get("id") or "").strip()
                    url = (
                        f"https://www.youtube.com/watch?v={yt_id}"
                        if yt_id
                        else str(d.get("webpage_url") or d.get("url") or "").strip()
                    )
                    if not yt_id and not url:
                        continue
                    dur = float(d.get("duration") or 0) or self._parse_duration(
                        str(d.get("duration_string") or "")
                    )
                    raw_date = d.get("release_date") or d.get("upload_date") or ""
                    candidates.append(
                        Candidate(
                            duration=dur,
                            title=str(d.get("title") or "").strip(),
                            source="yt-dlp",
                            yt_id=yt_id,
                            cover_url=self._extract_thumbnail(d, yt_id),
                            artist=str(d.get("artist") or d.get("creator") or "").strip(),
                            uploader=str(d.get("uploader") or d.get("channel") or "").strip(),
                            album=str(d.get("album") or "").strip(),
                            release_date=self._format_yt_date(raw_date),
                            track=str(d.get("track") or "").strip(),
                            url=url,
                        )
                    )
                except Exception:
                    continue

            if candidates:
                return candidates

            if proc.returncode != 0:
                err = stderr.decode("utf-8", errors="replace")[:300]
                logger.warning(f"[MusicShare] yt-dlp search error: {err[:120]}")
            else:
                logger.warning(
                    f"[MusicShare] yt-dlp search returned no results: {query[:120]}"
                )
            return []
        except asyncio.TimeoutError:
            logger.warning("[MusicShare] yt-dlp search timeout")
            return []
        except Exception as e:
            logger.warning(f"[MusicShare] yt-dlp search exception: {e}")
            return []

    async def _search_with_prefix(
        self, prefix: str, query: str, use_proxy: bool = True
    ) -> List[Candidate]:
        """Search an alternative yt-dlp extractor (e.g. scsearch5)."""
        python_exe = self._find_python()
        if not python_exe:
            return []

        source_name = "soundcloud" if prefix.startswith("sc") else (
            "bilibili" if prefix.startswith("bili") else prefix
        )
        cmd = [
            python_exe, "-m", "yt_dlp", f"{prefix}:{query}",
            "--dump-json", "--no-warnings", "--no-playlist",
            "--skip-download", "--quiet", "--ignore-no-formats-error",
        ]
        if use_proxy:
            proxy = self.config.proxy()
            if proxy:
                cmd.extend(["--proxy", proxy])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(
                proc.communicate(), timeout=max(self.config.search_timeout(), 20)
            )
            candidates: List[Candidate] = []
            output = stdout.decode("utf-8", errors="replace").strip()
            for line in output.split("\n"):
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    cid = str(d.get("id") or "").strip()
                    raw_url = str(d.get("webpage_url") or d.get("url") or "").strip()
                    if not raw_url:
                        continue
                    dur = float(d.get("duration") or 0) or self._parse_duration(
                        str(d.get("duration_string") or "")
                    )
                    raw_date = d.get("release_date") or d.get("upload_date") or ""
                    candidates.append(
                        Candidate(
                            duration=dur,
                            title=str(d.get("title") or "").strip(),
                            source=source_name,
                            yt_id=cid,
                            cover_url=self._extract_thumbnail(d),
                            artist=str(d.get("artist") or d.get("creator") or "").strip(),
                            uploader=str(d.get("uploader") or d.get("channel") or "").strip(),
                            album=str(d.get("album") or "").strip(),
                            release_date=self._format_yt_date(raw_date),
                            track=str(d.get("track") or "").strip(),
                            url=raw_url,
                        )
                    )
                except Exception:
                    continue
            return candidates
        except asyncio.TimeoutError:
            logger.warning(f"[MusicShare] {source_name} fallback search timeout")
            return []
        except Exception as e:
            logger.warning(f"[MusicShare] {source_name} fallback search error: {e}")
            return []

    # ── Duration probing & HTTP direct download ──────────────────────────

    @staticmethod
    def _parse_duration(dur: str) -> float:
        if not dur:
            return 0.0
        dur = dur.strip()
        try:
            return float(dur)
        except ValueError:
            pass
        parts = dur.split(":")
        try:
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            if len(parts) == 2:
                return int(parts[0]) * 60 + float(parts[1])
        except ValueError:
            return 0.0
        return 0.0

    @staticmethod
    async def _probe_audio_duration(fp: Path) -> float:
        ffprobe = shutil.which("ffprobe")
        if not ffprobe or not fp.exists():
            return 0.0
        try:
            proc = await asyncio.create_subprocess_exec(
                ffprobe, "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(fp),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode == 0:
                val = stdout.decode("utf-8", errors="replace").strip()
                if val:
                    return float(val)
        except Exception:
            pass
        return 0.0

    async def _http_download_audio(
        self, url: str, download_dir: Path, run_tag: str, song_id: str
    ) -> Tuple[Optional[Path], str]:
        """Fast direct streaming download for NetEase CloudmusicApi audio URLs."""
        path_ext = Path(urlparse(url).path).suffix.lower()
        if path_ext not in (".mp3", ".m4a", ".flac", ".aac", ".ogg", ".opus", ".wav"):
            path_ext = ".mp3"
        raw_fp = download_dir / f"{run_tag}_ne_{song_id}{path_ext}"
        try:
            async with aiohttp.ClientSession(
                headers={"User-Agent": _BROWSER_UA},
                timeout=aiohttp.ClientTimeout(total=45),
            ) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return None, f"网易云直链下载失败: HTTP {resp.status}"
                    with open(raw_fp, "wb") as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            f.write(chunk)
            if not raw_fp.exists() or raw_fp.stat().st_size == 0:
                return None, "网易云直链下载为空"

            target_fmt = (self.config.audio_format() or "mp3").lower()
            if target_fmt not in ("mp3", "m4a", "opus"):
                target_fmt = "mp3"
            if path_ext.lstrip(".") == target_fmt:
                return raw_fp, ""

            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                return raw_fp, ""
            out_fp = download_dir / f"{run_tag}_ne_{song_id}.{target_fmt}"
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-y", "-i", str(raw_fp),
                "-vn", "-b:a", f"{self.config.audio_quality()}k",
                str(out_fp),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=60)
            if proc.returncode == 0 and out_fp.exists() and out_fp.stat().st_size > 0:
                raw_fp.unlink(missing_ok=True)
                return out_fp, ""
            return raw_fp, ""
        except Exception as e:
            raw_fp.unlink(missing_ok=True)
            return None, f"网易云直链下载异常: {e}"

    # ── Multi-Signal Scoring ─────────────────────────────────────────────

    @classmethod
    def _title_match_score(cls, title: str, artist: str, cand: Candidate) -> float:
        target = re.sub(r"[^\w\s]", " ", (title or "").lower()).strip()
        cand_title = re.sub(r"[^\w\s]", " ", (cand.title or "").lower()).strip()
        cand_track = re.sub(r"[^\w\s]", " ", (cand.track or "").lower()).strip()
        if not target or (not cand_title and not cand_track):
            return 0.0

        def _sim(a: str, b: str) -> float:
            if not a or not b:
                return 0.0
            return max(rfuzz.token_set_ratio(a, b), rfuzz.partial_ratio(a, b)) / 100.0

        title_score = max(_sim(target, cand_title), _sim(target, cand_track))

        if artist:
            artist_target = re.sub(r"[^\w\s]", " ", artist.lower()).strip()
            cleaned_uploader = cls._clean_uploader(cand.uploader)
            artist_haystack = re.sub(
                r"[^\w\s]",
                " ",
                f"{cand.title} {cand.artist} {cleaned_uploader}".lower(),
            ).strip()
            artist_score = _sim(artist_target, artist_haystack)
            return 0.80 * title_score + 0.20 * artist_score
        return title_score

    @classmethod
    def _score_candidates(
        cls,
        candidates: List[Candidate],
        expected_secs: float,
        threshold_pct: int,
        title: str,
        artist: str = "",
    ):
        """Score candidates across title/artist, strict duration, studio bonus, and variant penalty."""
        max_deviation = max(0.0, (100 - threshold_pct) / 100.0)
        query_ctx = f"{title} {artist}".strip()
        scored = []

        for cand in candidates:
            title_score = cls._title_match_score(title, artist, cand)
            penalty = 0.0

            # Strict duration scoring with minimum ±4s grace tolerance
            if expected_secs > 0 and cand.duration > 0:
                deviation = abs(cand.duration - expected_secs) / expected_secs
                tol = max(max_deviation, 4.0 / expected_secs)
                dur_score = max(0.0, 1.0 - deviation)
                if deviation > tol:
                    dur_score *= 0.25
                if deviation > max(tol * 2.0, 8.0 / expected_secs):
                    penalty += 0.22
            else:
                if 45 <= cand.duration <= 540:
                    dur_score = 0.6
                elif 0 < cand.duration < 35 or cand.duration > 900:
                    dur_score = 0.2
                else:
                    dur_score = 0.45

            # Context-aware group-level variant penalty (English + Chinese)
            if (
                cls._HARD_VARIANT_RE.search(cand.title)
                and not cls._HARD_VARIANT_RE.search(query_ctx)
            ):
                penalty += 0.35
            elif (
                cls._SOFT_VARIANT_RE.search(cand.title)
                and not cls._SOFT_VARIANT_RE.search(query_ctx)
            ):
                penalty += 0.12

            # Official studio signal bonus
            bonus = 0.0
            if cand.source == "netease_api":
                bonus = 0.05
            elif (
                cand.uploader.strip().endswith(" - Topic")
                or bool(cand.track)
                or "official audio" in cand.title.lower()
            ):
                bonus = 0.06

            total = 0.78 * title_score + 0.22 * dur_score + bonus - penalty
            scored.append((total, title_score, cand))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return scored

    @classmethod
    def _pick_best(
        cls,
        candidates: List[Candidate],
        expected_secs: float,
        threshold_pct: int,
        original_title: str,
        original_artist: str = "",
    ):
        scored = cls._score_candidates(
            candidates, expected_secs, threshold_pct,
            original_title, original_artist,
        )
        return scored[0][2] if scored else None

    async def _download(
        self,
        cand: Candidate,
        download_dir: Path,
        original_title: str = "",
        original_artist: str = "",
    ) -> Tuple[Optional[Path], str]:
        return await self.download_candidate(
            cand, download_dir,
            original_title=original_title,
            original_artist=original_artist,
        )

    async def _ytdlp_download(
        self,
        query: str,
        output_template: str,
        run_tag: str = "",
        use_proxy: bool = True,
        is_search: bool = False,
    ) -> Tuple[Optional[Path], str]:
        """Download via yt-dlp and convert to the configured audio format."""
        python_exe = self._find_python()
        if not python_exe:
            return None, "未找到 Python 解释器"

        audio_format = (self.config.audio_format() or "mp3").lower()
        if audio_format not in ("mp3", "m4a", "opus"):
            audio_format = "mp3"

        cmd = [
            python_exe, "-m", "yt_dlp", query,
            "--no-playlist", "--no-warnings",
            "-x",
            "--audio-format", audio_format,
            f"--audio-quality={self.config.audio_quality()}K",
            "--output", output_template, "--no-progress",
            "--socket-timeout", "15",
            "--retries", "3",
            "--fragment-retries", "3",
            "--print", "after_move:filepath",
        ]
        # Only ignore format errors on multi-result searches; on single URLs let real errors surface
        if is_search:
            cmd.append("--ignore-no-formats-error")

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            cmd.extend(["--ffmpeg-location", ffmpeg])

        if use_proxy:
            proxy = self.config.proxy()
            if proxy:
                cmd.extend(["--proxy", proxy])

        is_bilibili = "bilibili.com" in query.lower() or query.lower().startswith("bilisearch")
        if not is_bilibili:
            cookies = self.config.cookies_file()
            if cookies:
                cmd.extend(["--cookies", cookies])

        started_at = time.time()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=max(self.config.search_timeout() * 2, 120),
            )
            if proc.returncode != 0:
                err = stderr.decode("utf-8", errors="replace").strip()
                logger.error(
                    f"[MusicShare] yt-dlp download failed: {query[:120]} | "
                    f"{err[-800:]}"
                )
                low = err.lower()
                if "http error 403" in low or "forbidden" in low:
                    return None, "下载失败: YouTube 返回 403（反爬/签名失效），请升级 yt-dlp 或配置代理/cookies"
                if (
                    "sign in to confirm" in low
                    or "not a bot" in low
                    or "login" in low
                ):
                    return None, "下载失败: YouTube 要求登录验证，请配置代理或 cookies"
                if "ffmpeg" in low or "ffprobe" in low:
                    return None, "下载失败: 容器内 ffmpeg 不可用，无法转换音频"
                last = self._last_error_line(err)
                return None, f"下载失败: {last or 'yt-dlp 退出码非 0'}"

            stdout_text = stdout.decode("utf-8", errors="replace").strip()
            if stdout_text:
                fp = Path(stdout_text.splitlines()[-1].strip())
                if fp.exists() and fp.stat().st_size > 0:
                    return fp, ""

            out_dir = Path(output_template).parent
            audio_exts = (".mp3", ".m4a", ".opus", ".webm", ".aac", ".flac", ".wav")
            if out_dir.exists():
                files = [
                    p for p in out_dir.iterdir()
                    if p.is_file()
                    and p.suffix.lower() in audio_exts
                    and p.stat().st_size > 0
                    and (not run_tag or p.name.startswith(run_tag))
                    and p.stat().st_mtime >= started_at - 5
                ]
                if files:
                    fp = max(files, key=lambda p: p.stat().st_mtime)
                    logger.warning(
                        f"[MusicShare] yt-dlp did not print filepath, "
                        f"using newest file: {fp.name}"
                    )
                    return fp, ""
            return None, "下载完成但未找到文件"
        except asyncio.TimeoutError:
            return None, "下载超时，请检查网络/代理"
        except Exception as e:
            logger.error(f"[MusicShare] yt-dlp download exception: {e}")
            return None, f"下载异常: {e}"

    @staticmethod
    def _last_error_line(text: str) -> str:
        for raw in reversed(text.splitlines()):
            line = raw.strip()
            if not line:
                continue
            if line.upper().startswith("ERROR:"):
                line = line[6:].strip()
            return line[:200]
        return ""

    @staticmethod
    def _find_python() -> Optional[str]:
        import sys
        try:
            return sys.executable
        except Exception:
            return None

    @staticmethod
    def clean_file(fp: Path) -> None:
        try:
            if fp.exists():
                fp.unlink()
        except Exception:
            pass
