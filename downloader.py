"""Music search & download wrapper (yt-dlp with flat YouTube search & SoundCloud/Bilibili fallback)."""

import asyncio
import json
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from astrbot.api import logger
from rapidfuzz import fuzz as rfuzz

from .config import ConfigHelper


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

    @staticmethod
    def _extract_thumbnail(d: dict, yt_id: str = "") -> str:
        thumb = str(d.get("thumbnail") or "").strip()
        if thumb:
            return thumb
        thumbs = d.get("thumbnails")
        if isinstance(thumbs, list):
            for item in reversed(thumbs):
                if isinstance(item, dict) and item.get("url"):
                    return str(item["url"]).strip()
        if yt_id:
            return f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
        return ""

    async def select_candidate(
        self,
        title: str,
        artist: str = "",
        expected_duration: str = "",
        match_threshold: int = 97,
        llm_picker=None,
    ) -> Tuple[Optional[Candidate], str]:
        """Search YouTube (fast flat search) with SoundCloud/Bilibili fallback."""
        query = self._sanitize_query(f"{title} {artist}")
        if not query:
            return None, "搜索关键词为空"

        expected_secs = self._parse_duration(expected_duration)
        candidates = await self._search(query)

        if not candidates:
            logger.info(
                f"[MusicShare] YouTube search empty, trying SoundCloud/Bilibili: {query[:80]}"
            )
            candidates = await self._search_fallback_sources(query)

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

        logger.info(
            f"[MusicShare] Selected: {best.title!r} | source={best.source} | "
            f"artist={best.artist or best.uploader!r} "
            f"({best.duration}s vs expected {expected_secs}s, "
            f"score={scored[0][0]:.3f}, llm={int(selected_by_llm)})"
        )
        return best, ""

    async def download_candidate(
        self,
        cand: Candidate,
        download_dir: Path,
        original_title: str = "",
        original_artist: str = "",
    ) -> Tuple[Optional[Path], str]:
        """Download audio for a pre-selected Candidate with automatic multi-source fallback."""
        download_dir.mkdir(parents=True, exist_ok=True)
        run_tag = uuid.uuid4().hex[:8]
        output_template = str(download_dir / f"{run_tag}_%(id)s.%(ext)s")

        # 1. Try direct candidate URL (or YouTube watch URL) first
        target_url = cand.url or (
            f"https://www.youtube.com/watch?v={cand.yt_id}" if cand.yt_id else ""
        )
        last_err = ""
        if target_url:
            filepath, err = await self._ytdlp_download(
                target_url,
                output_template,
                run_tag=run_tag,
                use_proxy=(cand.source != "bilibili"),
            )
            if filepath:
                return filepath, ""
            last_err = err
            logger.info(
                f"[MusicShare] Direct download failed ({cand.source}: {err[:90]}), "
                f"trying fallback sources"
            )

        fallback_query = self._sanitize_query(f"{original_title} {original_artist}")
        if not fallback_query:
            fallback_query = self._sanitize_query(cand.title)
        if not fallback_query:
            return None, last_err or "下载失败且无有效回退关键词"

        # 2. If YouTube failed (e.g. bot check / 403), search SoundCloud & Bilibili
        if cand.source == "yt-dlp":
            fb_candidates = await self._search_fallback_sources(fallback_query)
            if fb_candidates:
                fb_scored = self._score_candidates(
                    fb_candidates,
                    expected_secs=cand.duration,
                    threshold_pct=self.config.match_threshold(),
                    title=original_title or cand.title,
                    artist=original_artist or cand.artist,
                )
                qualified = [
                    item for item in fb_scored if item[1] >= 0.45 and item[2].url
                ][:2]
                for total, title_score, fb in qualified:
                    logger.info(
                        f"[MusicShare] YouTube blocked/failed, falling back to {fb.source}: "
                        f"{fb.title!r} ({fb.duration}s, score={total:.3f}, title={title_score:.2f})"
                    )
                    fb_tag = uuid.uuid4().hex[:8]
                    fb_template = str(download_dir / f"{fb_tag}_%(id)s.%(ext)s")
                    filepath, err = await self._ytdlp_download(
                        fb.url,
                        fb_template,
                        run_tag=fb_tag,
                        use_proxy=(fb.source != "bilibili"),
                    )
                    if filepath:
                        return filepath, ""
                    last_err = err or last_err

            # 3. Last resort: try ytsearch5 if cookies exist or non-bot failure
            logger.info(f"[MusicShare] Retrying with ytsearch5: {fallback_query[:60]}")
            yt_tag = uuid.uuid4().hex[:8]
            yt_template = str(download_dir / f"{yt_tag}_%(id)s.%(ext)s")
            filepath, err = await self._ytdlp_download(
                f"ytsearch5:{fallback_query}",
                yt_template,
                run_tag=yt_tag,
                use_proxy=True,
            )
            if filepath:
                return filepath, ""
            return None, err or last_err or "下载失败"

        return None, last_err or "下载失败"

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
        )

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
        """Search an alternative yt-dlp extractor (e.g. scsearch5, bilisearch5)."""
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
                    if not raw_url and source_name == "bilibili" and cid:
                        raw_url = f"https://www.bilibili.com/video/{cid}"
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

    async def _search_fallback_sources(self, query: str) -> List[Candidate]:
        """Search SoundCloud and Bilibili concurrently as cookie-free fallback sources."""
        results = await asyncio.gather(
            self._search_with_prefix("scsearch5", query, use_proxy=True),
            self._search_with_prefix("bilisearch5", query, use_proxy=False),
            return_exceptions=True,
        )
        merged: List[Candidate] = []
        for item in results:
            if isinstance(item, list):
                merged.extend(item)
        return merged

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

    @classmethod
    def _title_match_score(cls, title: str, artist: str, cand: Candidate) -> float:
        """Compare target song/artist against candidate title, track, artist, and uploader."""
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
        """Score candidates with title/artist matching, duration, studio bonus, and variant penalty."""
        max_deviation = max(0.0, (100 - threshold_pct) / 100.0)
        query_ctx = f"{title} {artist}".strip()
        scored = []

        for cand in candidates:
            title_score = cls._title_match_score(title, artist, cand)

            # Duration score
            if expected_secs > 0 and cand.duration > 0:
                deviation = abs(cand.duration - expected_secs) / expected_secs
                dur_score = max(0.0, 1.0 - deviation)
                if deviation > max_deviation:
                    dur_score *= 0.4
            else:
                if 45 <= cand.duration <= 540:
                    dur_score = 0.6
                elif 0 < cand.duration < 35 or cand.duration > 900:
                    dur_score = 0.2
                else:
                    dur_score = 0.45

            # Context-aware group-level variant penalty (English + Chinese)
            penalty = 0.0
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
            if (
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
            "--ignore-no-formats-error",
            "--socket-timeout", "15",
            "--retries", "3",
            "--fragment-retries", "3",
            "--print", "after_move:filepath",
        ]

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

            # Fallback: scan output directory scoped by run_tag to prevent collisions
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
        """Return the most relevant (last non-empty) yt-dlp error line."""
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
