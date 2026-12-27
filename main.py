"""
astrbot_plugin_anymusic - AnyMusic 音乐插件

自动识别群聊中的主流音乐分享链接与 QQ 分享卡片，
解析元数据并基于多维评分/LLM 智能选歌下载高质量音频。
"""

import asyncio
import json
import os
import re as _re
import shutil
import time
import uuid
import wave
from io import BytesIO
from pathlib import Path
from typing import Optional

import aiohttp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.message_components import (
    ComponentType,
    File,
    Image,
    Record,
)
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.utils.io import file_to_base64

from .config import ConfigHelper
from .cover_card import make_info_card
from .downloader import Candidate, MusicDownloader
from .parsers.apple_music import AppleMusicParser, SongInfo
from .parsers.spotify import SpotifyParser
from .utils import (
    Platform,
    ResultCache,
    extract_music_url_from_event,
    is_group_event,
    parse_html_title,
    parse_netease_song,
)


@register("astrbot_plugin_anymusic", "AMYdd00", "AnyMusic", "1.1.3")
class MusicSharePlugin(Star):
    """Auto-detect music links & LLM song search / voice recognition tool."""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config
        self.config_helper = ConfigHelper(config)

        self.apple_parser = AppleMusicParser()
        self.spotify_parser = SpotifyParser()
        self.downloader = MusicDownloader(self.config_helper)
        self._cache = ResultCache(ttl_seconds=600, max_size=256)
        # Voice cache per group: {"url": str, "path": str, "ts": float}
        self._voice_cache: dict[str, dict] = {}
        self._voice_cache_ttl = 120

    # ── Helpers: metadata formatting ─────────────────────────────────────

    @staticmethod
    def _clean_uploader(uploader: str) -> str:
        u = (uploader or "").strip()
        if u.endswith(" - Topic"):
            u = u[:-8].strip()
        return u

    @staticmethod
    def _format_yt_date(raw: str) -> str:
        raw = str(raw or "").strip()
        if len(raw) == 8 and raw.isdigit():
            return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            return raw[:10]
        return ""

    @staticmethod
    def _sanitize_filename(name: str, max_len: int = 80) -> str:
        cleaned = _re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "").strip()
        cleaned = _re.sub(r"\s+", " ", cleaned).strip(" .")
        return cleaned[:max_len] if cleaned else "audio"

    def _build_display_filename(self, title: str, artist: str, suffix: str) -> str:
        base = f"{title} - {artist}" if artist else title
        return f"{self._sanitize_filename(base)}{suffix}"

    def _candidate_to_song_info(
        self,
        cand: Candidate,
        source: str,
        fallback_title: str = "",
        fallback_artist: str = "",
    ) -> SongInfo:
        display_title = cand.track or cand.title or fallback_title
        display_artist = (
            cand.artist
            or fallback_artist
            or self._clean_uploader(cand.uploader)
        )
        dur_str = self._format_duration(cand.duration) if cand.duration else ""
        return SongInfo(
            title=display_title,
            artist=display_artist,
            album=cand.album or "",
            cover_url=cand.cover_url or "",
            source=source,
            duration=dur_str,
            release_date=cand.release_date or "",
        )

    def _prune_voice_cache(self) -> None:
        now = time.time()
        expired = [
            gid for gid, entry in self._voice_cache.items()
            if now - entry.get("ts", 0) >= self._voice_cache_ttl
        ]
        for gid in expired:
            self._voice_cache.pop(gid, None)

    # ── LLM Tool: search_song ────────────────────────────────────────────

    @filter.llm_tool(name="search_song")
    async def search_song(self, event: AstrMessageEvent, song_name: str):
        '''在 YouTube 上搜索指定歌曲，下载音频并发送语音消息和文件到当前群聊。
        当用户说我想听XXX、放一首XXX、点歌XXX、搜一下XXX时使用此工具。

        Args:
            song_name(string): 歌曲名称，最好包含艺术家名以提高搜索准确性，如 周杰伦 晴天
        '''
        logger.info(f"[MusicShare] LLM 点歌: '{song_name}'")

        mode = self.config_helper.llm_tool_mode()
        parsed_title, parsed_artist = self._parse_title_artist_from_text(song_name)

        llm_picker = None
        if self.config_helper.llm_search_enabled():
            llm_picker = self._create_llm_picker(event)

        cand, err_msg = await self.downloader.select_candidate(
            parsed_title,
            parsed_artist,
            expected_duration="",
            match_threshold=self.config_helper.match_threshold(),
            llm_picker=llm_picker,
        )
        if cand is None:
            async for r in self._send_text(
                event, err_msg or f"未找到匹配的歌曲: {song_name}"
            ):
                yield r
            return

        info = self._candidate_to_song_info(
            cand,
            source="llm_search",
            fallback_title=parsed_title,
            fallback_artist=parsed_artist,
        )

        if "图片" in mode:
            async for result in self._send_cover_card(event, info):
                yield result

        async for result in self._download_candidate_then_send(
            event,
            cand,
            display_title=info.title,
            display_artist=info.artist,
            original_title=parsed_title,
            original_artist=parsed_artist,
            expected_duration=info.duration,
            force_mode=(mode if mode == "都发送" else None),
        ):
            yield result

    # ── LLM Tool: recognize_song ─────────────────────────────────────────

    @filter.llm_tool(name="recognize_song")
    async def recognize_song(self, event: AstrMessageEvent):
        '''听歌识曲工具。当用户发送语音消息并想识别其中的歌曲时使用此工具。
        适用场景：用户说"这是什么歌"、"帮我识歌"、"听歌识曲"、"识别一下这首歌"，或发送语音并询问歌曲信息。
        调用后会自动从消息上下文中的语音消息提取音频，通过 ACRCloud 识别歌曲，展示封面卡片并下载发送。
        '''
        logger.info("[MusicShare] LLM 语音识歌")
        if not self.config_helper.voice_recognition_enabled():
            async for r in self._send_text(
                event,
                "语音识歌未启用（ACRCloud 账号停用）。"
                "请直接发送音乐链接，或说「我想听XXX」点歌。",
            ):
                yield r
            return
        async for result in self._handle_voice_recognition(event):
            yield result

    # ── Auto-detect music links & QQ share cards ─────────────────────────

    @filter.event_message_type(EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """Check every message for music share links or QQ JSON/XML music cards."""
        if is_group_event(event):
            try:
                group_id = str(event.get_group_id())
            except Exception:
                group_id = ""
            if group_id and not self.config_helper.is_group_enabled(group_id):
                return

        raw = event.get_message_outline() or ""

        # ── Cache voice data per group whenever a voice message is sent ──
        gid = None
        if is_group_event(event):
            try:
                gid = str(event.get_group_id())
            except Exception:
                pass

        if gid and self.config_helper.voice_recognition_enabled():
            if "[CQ:record" in raw:
                url = self._parse_record_url_from_raw(raw)
                if url:
                    self._prune_voice_cache()
                    self._voice_cache[gid] = {"url": url, "ts": time.time()}
                    logger.info(f"[MusicShare] 缓存语音 URL (CQ) for group {gid}")
            else:
                record_comp = self._extract_record_from_chain(event)
                if record_comp:
                    try:
                        path = await record_comp.convert_to_file_path()
                        self._prune_voice_cache()
                        self._voice_cache[gid] = {"path": path, "ts": time.time()}
                        logger.info(
                            f"[MusicShare] 缓存语音路径 (chain) for group {gid}: {path}"
                        )
                    except Exception as e:
                        logger.warning(f"[MusicShare] 缓存语音路径失败: {e}")

        # ── Extract link from plain text or QQ JSON/XML share card ──
        result = extract_music_url_from_event(event)
        if result is None:
            return
        url, platform = result

        logger.info(f"[MusicShare] 检测到 {platform.name} 链接: {url}")

        song_info = self._cache.get(url)
        if song_info is None:
            song_info = await self._resolve_song_info(url, platform)
            if song_info is None:
                yield event.plain_result("无法识别该音乐链接")
                return
            self._cache.set(url, song_info)

        logger.info(
            f"[MusicShare] 解析成功 [{platform.name}]: "
            f"{song_info.title} - {song_info.artist}"
        )

        # Always send the info card (cover_card renders a luxury fallback cover if missing)
        async for result in self._send_cover_card(event, song_info):
            yield result

        async for result in self._download_then_send(
            event,
            song_info.title,
            song_info.artist,
            expected_duration=song_info.duration,
        ):
            yield result

    # ── Song info resolution ─────────────────────────────────────────────

    async def _resolve_song_info(self, url: str, platform: Platform) -> Optional[SongInfo]:
        """Resolve song metadata based on the platform type."""
        proxy = self.config_helper.proxy() or ""

        if platform == Platform.SPOTIFY:
            return await self.spotify_parser.parse(url, proxy=proxy)
        if platform == Platform.APPLE_MUSIC:
            return await self.apple_parser.parse(url, proxy=proxy)

        if platform in (
            Platform.YOUTUBE_MUSIC,
            Platform.YOUTUBE,
            Platform.SOUNDCLOUD,
            Platform.BILIBILI_AUDIO,
        ):
            return await self._resolve_via_ytdlp(url, platform)

        if platform == Platform.NETEASE:
            data = await parse_netease_song(url, proxy)
            if data and data.get("title"):
                return SongInfo(
                    title=data["title"],
                    artist=data.get("artist", ""),
                    album=data.get("album", ""),
                    cover_url=data.get("cover_url", ""),
                    duration=data.get("duration", ""),
                    release_date=data.get("release_date", ""),
                    source=platform.name.lower(),
                )
            return None

        if platform in (
            Platform.QQ_MUSIC,
            Platform.KUGOU,
            Platform.KUWO,
            Platform.MIGU,
            Platform.QISHUI,
        ):
            data = await parse_html_title(url, proxy)
            if data:
                cover_url = data.get("cover_url", "")
                if not cover_url and data["title"]:
                    try:
                        thumb_info = await self._resolve_llm_song_info(
                            f"{data['title']} {data.get('artist', '')}"
                        )
                        if thumb_info and thumb_info.cover_url:
                            cover_url = thumb_info.cover_url
                            logger.info(
                                f"[MusicShare] 用 yt-dlp 获取缩略图: {cover_url[:80]}"
                            )
                    except Exception:
                        pass
                return SongInfo(
                    title=data["title"],
                    artist=data.get("artist", ""),
                    cover_url=cover_url,
                    source=platform.name.lower(),
                )
            return None

        return None

    async def _resolve_via_ytdlp(
        self, url: str, platform: Platform = Platform.YOUTUBE
    ) -> Optional[SongInfo]:
        """Extract song metadata from a URL via yt-dlp --dump-json."""
        try:
            python_exe = self._find_python()
            if not python_exe:
                return None
            cmd = [
                python_exe, "-m", "yt_dlp", url,
                "--dump-json", "--no-warnings", "--skip-download",
                "--quiet", "--no-playlist",
            ]
            proxy = self.config_helper.proxy()
            if proxy:
                cmd.extend(["--proxy", proxy])

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.config_helper.search_timeout(),
            )
            if proc.returncode != 0:
                return None
            data = json.loads(stdout.decode("utf-8", errors="replace"))
            dur = data.get("duration", 0) or 0
            dur_str = (
                self._format_duration(dur)
                if dur
                else str(data.get("duration_string") or "").strip()
            )
            raw_artist = (
                data.get("artist")
                or data.get("creator")
                or self._clean_uploader(data.get("uploader") or data.get("channel") or "")
            )
            raw_date = data.get("release_date") or data.get("upload_date") or ""
            return SongInfo(
                title=str(data.get("track") or data.get("title") or "").strip(),
                artist=str(raw_artist or "").strip(),
                album=str(data.get("album") or "").strip(),
                duration=dur_str,
                release_date=self._format_yt_date(raw_date),
                cover_url=str(data.get("thumbnail") or "").strip(),
                source=platform.name.lower(),
            )
        except Exception as e:
            logger.warning(f"[MusicShare] yt-dlp metadata extract failed: {e}")
            return None

    @staticmethod
    def _format_duration(seconds: float) -> str:
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        if h:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"

    @staticmethod
    def _find_python() -> Optional[str]:
        import sys
        try:
            return sys.executable
        except Exception:
            return None

    async def _resolve_llm_song_info(self, song_name: str) -> Optional[SongInfo]:
        """Quick metadata lookup via yt-dlp to get cover thumbnail fallback."""
        try:
            python_exe = self._find_python()
            if not python_exe:
                return None
            cmd = [
                python_exe, "-m", "yt_dlp",
                f"ytsearch1:{song_name}",
                "--dump-json", "--skip-download",
                "--quiet", "--no-playlist", "--no-warnings",
            ]
            proxy = self.config_helper.proxy()
            if proxy:
                cmd.extend(["--proxy", proxy])
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.config_helper.search_timeout(),
            )
            if proc.returncode != 0:
                return None
            data = json.loads(stdout.decode("utf-8", errors="replace"))
            dur = data.get("duration", 0) or 0
            return SongInfo(
                title=str(data.get("track") or data.get("title") or song_name).strip(),
                artist=str(
                    data.get("artist")
                    or data.get("creator")
                    or self._clean_uploader(data.get("uploader") or "")
                ).strip(),
                album=str(data.get("album") or "").strip(),
                duration=self._format_duration(dur) if dur else "",
                release_date=self._format_yt_date(
                    data.get("release_date") or data.get("upload_date") or ""
                ),
                cover_url=str(data.get("thumbnail") or "").strip(),
                source="llm_search",
            )
        except Exception:
            return None

    # ── LLM Smart Picker ──────────────────────────────────────────────────

    def _create_llm_picker(self, event: AstrMessageEvent):
        """Create a closure that uses LLM to pick the best candidate from search results."""

        async def llm_pick(candidates: list, title: str, artist: str):
            if not candidates:
                return None
            if len(candidates) == 1:
                return candidates[0]

            try:
                provider_id = self.config_helper.llm_search_provider()
                if not provider_id:
                    try:
                        umo = event.unified_msg_origin
                        provider_id = await self.context.get_current_chat_provider_id(umo)
                    except AttributeError:
                        provider_id = ""

                cand_lines = []
                for i, c in enumerate(candidates):
                    dur_str = self._format_duration(c.duration) if c.duration else "?"
                    who = c.artist or c.uploader or "未知"
                    cand_lines.append(
                        f"  [{i}] {c.title} | 歌手/频道: {who} | 时长: {dur_str}"
                    )
                cand_text = "\n".join(cand_lines)

                prompt = f"""从以下候选歌曲中选出最匹配的原曲/官方音源（优先选 - Topic 官方音频，避免翻唱、伴奏、纯音乐、慢速/倍速版）。

目标歌曲: {title} {artist}

候选列表:
{cand_text}

请只返回最匹配的候选编号（如 0, 1, 2...），不要返回其他内容。"""

                resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                )
                answer = resp.completion_text.strip()
                m = _re.search(r"\d+", answer)
                if m:
                    idx = int(m.group())
                    if 0 <= idx < len(candidates):
                        logger.info(
                            f"[MusicShare] LLM picked candidate [{idx}]: "
                            f"{candidates[idx].title!r}"
                        )
                        return candidates[idx]

                logger.warning(
                    f"[MusicShare] LLM returned unparseable response, falling back to scoring: {answer[:100]}"
                )
                return None
            except Exception as e:
                logger.warning(f"[MusicShare] LLM picker failed, falling back to scoring: {e}")
                return None

        return llm_pick

    # ── Voice Recognition ─────────────────────────────────────────────────

    def _extract_record_from_chain(self, event: AstrMessageEvent):
        try:
            message_chain = event.get_message_chain()
            for comp in message_chain:
                if comp.type == ComponentType.Record:
                    return comp
        except Exception:
            pass
        return None

    def _extract_record_from_reply(self, message_obj):
        if not message_obj:
            return None
        try:
            for comp in message_obj.message:
                if comp.type == ComponentType.Reply:
                    reply_chain = getattr(comp, "chain", None) or []
                    for rc in reply_chain:
                        if rc.type == ComponentType.Record:
                            return rc
        except Exception:
            pass
        return None

    def _parse_record_url_from_raw(self, raw_msg: str) -> Optional[str]:
        m = _re.search(r"\[CQ:record,[^\]]*url=([^,\]]+)", raw_msg)
        if m:
            return m.group(1).strip()
        m = _re.search(r"\[CQ:record,[^\]]*file=([^,\]]+)", raw_msg)
        if m:
            return m.group(1).strip()
        return None

    def _extract_reply_caption(self, message_obj) -> str:
        if not message_obj:
            return ""
        try:
            for comp in message_obj.message:
                if comp.type == ComponentType.Reply:
                    reply_text = getattr(comp, "message_str", "") or ""
                    if reply_text:
                        return reply_text.strip()
        except Exception:
            pass
        return ""

    def _extract_song_meta_from_event(self, event: AstrMessageEvent) -> tuple:
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            if raw and isinstance(raw, dict):
                src = raw.get("source", "") or ""
                char = raw.get("character", "") or ""
                if src:
                    logger.info(
                        f"[MusicShare] 从 raw_message 元数据提取: source={src}, character={char}"
                    )
                    return src.strip(), char.strip()
        except Exception:
            pass
        return "", ""

    @staticmethod
    def _parse_title_artist_from_text(text: str) -> tuple:
        text = (text or "").strip()
        for sep in (" - ", " – ", " — ", " by ", " / "):
            if sep in text:
                parts = text.rsplit(sep, 1)
                return parts[0].strip(), parts[1].strip()
        return text, ""

    def _get_cached_voice(self, event: AstrMessageEvent) -> Optional[str]:
        try:
            gid = str(event.get_group_id())
        except Exception:
            return None
        entry = self._voice_cache.get(gid)
        if entry and time.time() - entry["ts"] < self._voice_cache_ttl:
            return entry.get("url") or entry.get("path")
        return None

    async def _download_voice_url(self, url: str) -> Optional[str]:
        temp_dir = Path(StarTools.get_data_dir("music_share")) / "voice_temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        local_path = str(temp_dir / f"voice_{uuid.uuid4().hex}.amr")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        with open(local_path, "wb") as f:
                            f.write(await resp.read())
                        return local_path
                    logger.warning(f"[MusicShare] 语音下载失败 HTTP {resp.status}")
                    return None
        except Exception as e:
            logger.warning(f"[MusicShare] 语音下载异常: {e}")
            return None

    async def _handle_voice_recognition(self, event: AstrMessageEvent):
        if not self.config_helper.voice_recognition_enabled():
            return

        host = self.config_helper.acrcloud_host()
        access_key = self.config_helper.acrcloud_access_key()
        access_secret = self.config_helper.acrcloud_access_secret()

        if not host or not access_key or not access_secret:
            async for r in self._send_text(
                event, "语音识歌未配置 ACRCloud 密钥，请在插件设置中填写。免费注册见 README。"
            ):
                yield r
            return

        raw = event.get_message_outline() or ""
        audio_path = None
        should_clean = False

        try:
            record = self._extract_record_from_chain(event)
            if record:
                audio_path = await record.convert_to_file_path()
                logger.info(f"[MusicShare] 语音文件已下载 (chain): {audio_path}")

            if not audio_path and "[CQ:record" in raw:
                url = self._parse_record_url_from_raw(raw)
                if url:
                    logger.info(f"[MusicShare] 下载语音 URL (raw): {url}")
                    audio_path = await self._download_voice_url(url)
                    should_clean = True

            reply_caption = ""
            if not audio_path:
                record = self._extract_record_from_reply(event.message_obj)
                if record:
                    audio_path = await record.convert_to_file_path()
                    logger.info(f"[MusicShare] 语音文件已下载 (reply.chain): {audio_path}")
                reply_caption = self._extract_reply_caption(event.message_obj)
                if reply_caption:
                    logger.info(f"[MusicShare] 从引用中提取到 caption: {reply_caption[:100]}")
                if not audio_path:
                    cached = self._get_cached_voice(event)
                    if cached:
                        if os.path.exists(cached):
                            audio_path = cached
                            logger.info(f"[MusicShare] 使用缓存语音路径: {audio_path}")
                        else:
                            logger.info(f"[MusicShare] 下载语音 URL (cached): {cached}")
                            audio_path = await self._download_voice_url(cached)
                            should_clean = True

            if not audio_path:
                async for r in self._send_text(
                    event, "未在消息中找到语音。请直接发送语音消息并附上「识歌」「什么歌」等文字。"
                ):
                    yield r
                return

            title, artist = await self._acr_recognize(
                audio_path, host, access_key, access_secret
            )

            if not title and reply_caption:
                title, artist = self._parse_title_artist_from_text(reply_caption)
                if title:
                    logger.info(
                        f"[MusicShare] ACRCloud 失败，使用 caption 文本匹配: "
                        f"title={title}, artist={artist}"
                    )
                    async for r in self._send_text(
                        event, f"音频指纹未匹配，尝试根据描述搜索: {title} {artist}".strip()
                    ):
                        yield r

            if not title:
                title, artist = self._extract_song_meta_from_event(event)
                if title:
                    logger.info(
                        f"[MusicShare] ACRCloud 失败，使用 QQ 元数据: "
                        f"title={title}, artist={artist}"
                    )
                    async for r in self._send_text(
                        event, f"根据消息元数据搜索: {title} {artist}".strip()
                    ):
                        yield r

            if not title:
                async for r in self._send_text(
                    event, "未识别到歌曲，请确认语音中包含清晰的原曲片段，而非哼唱。"
                ):
                    yield r
                return

            logger.info(f"[MusicShare] ACRCloud 识别成功: {title} - {artist}")
            async for r in self._send_text(event, f"识别到歌曲: {title} - {artist}"):
                yield r

            # Single-pass search & select
            llm_picker = None
            if self.config_helper.llm_search_enabled():
                llm_picker = self._create_llm_picker(event)

            cand, err_msg = await self.downloader.select_candidate(
                title,
                artist,
                expected_duration="",
                match_threshold=self.config_helper.match_threshold(),
                llm_picker=llm_picker,
            )
            if cand is None:
                async for r in self._send_text(
                    event, err_msg or f"未找到匹配的歌曲: {title} {artist}".strip()
                ):
                    yield r
                return

            info = self._candidate_to_song_info(
                cand,
                source="acrcloud",
                fallback_title=title,
                fallback_artist=artist,
            )
            async for result in self._send_cover_card(event, info):
                yield result

            async for result in self._download_candidate_then_send(
                event,
                cand,
                display_title=info.title,
                display_artist=info.artist,
                original_title=title,
                original_artist=artist,
            ):
                yield result

        except Exception as e:
            logger.error(f"[MusicShare] 语音识歌失败: {e}")
            async for r in self._send_text(
                event, f"语音识歌失败: {e}。该平台可能不支持语音消息接收。"
            ):
                yield r
        finally:
            if audio_path and should_clean:
                try:
                    Path(audio_path).unlink(missing_ok=True)
                except Exception:
                    pass

    async def _acr_recognize(
        self, audio_path: str, host: str, access_key: str, access_secret: str
    ):
        try:
            from acrcloud.recognizer import ACRCloudRecognizeType, ACRCloudRecognizer

            file_size = os.path.getsize(audio_path)
            logger.info(
                f"[MusicShare] 准备 ACRCloud 识别: file={Path(audio_path).name}, "
                f"size={file_size} bytes"
            )

            config = {
                "host": host,
                "access_key": access_key,
                "access_secret": access_secret,
                "timeout": 10,
                "recognize_type": ACRCloudRecognizeType.ACR_OPT_REC_BOTH,
            }

            def _recognize():
                recognizer = ACRCloudRecognizer(config)
                return recognizer.recognize_by_file(audio_path, 0, rec_length=12)

            result_str = await asyncio.to_thread(_recognize)
            result = json.loads(result_str)

            status_code = result.get("status", {}).get("code")
            status_msg = result.get("status", {}).get("msg", "")
            logger.info(
                f"[MusicShare] ACRCloud 识别结果: status={status_code}, msg={status_msg}"
            )

            if status_code == 0:
                music_list = result.get("metadata", {}).get("music", [])
                if music_list:
                    music = music_list[0]
                    title = music.get("title", "")
                    artists = music.get("artists", [])
                    artist = artists[0].get("name", "") if artists else ""
                    score = music.get("score", 0)
                    logger.info(
                        f"[MusicShare] ACRCloud 命中: {title} - {artist} (score={score})"
                    )
                    return title, artist
                logger.warning("[MusicShare] ACRCloud status=0 但无 music 结果")
            elif status_code == 1001:
                logger.warning("[MusicShare] ACRCloud 无匹配结果 (1001: No result)")
            elif status_code == 3003:
                logger.warning("[MusicShare] ACRCloud 配额用完 (3003)")
            else:
                logger.warning(
                    f"[MusicShare] ACRCloud 返回非预期状态: code={status_code}, msg={status_msg}"
                )
            return None, None
        except ImportError:
            logger.error("[MusicShare] pyacrcloud not installed. Run: pip install pyacrcloud")
            return None, None
        except Exception as e:
            logger.error(f"[MusicShare] ACRCloud recognition error: {e}")
            return None, None

    # ── Helpers: SILK encoding & direct sending ──────────────────────────

    @staticmethod
    def _is_aiocqhttp(event) -> bool:
        return hasattr(event, "bot") and hasattr(event, "_dispatch_send")

    @staticmethod
    def _pcm_wav_to_silk_sync(wav_path: str, silk_path: str) -> float:
        """Encode a 24kHz mono 16-bit PCM WAV file to Tencent SILK v3."""
        try:
            import pysilk

            with wave.open(wav_path, "rb") as wav:
                rate = wav.getframerate()
                pcm_data = wav.readframes(wav.getnframes())
            input_io = BytesIO(pcm_data)
            output_io = BytesIO()
            pysilk.encode(input_io, output_io, rate, rate, tencent=True)
            data = output_io.getvalue()
            if not data:
                return 0.0
            with open(silk_path, "wb") as f:
                f.write(data)
            return len(pcm_data) / (2 * rate) if rate else 0.0
        except ImportError:
            import pilk

            dur_ms = pilk.encode(wav_path, silk_path, pcm_rate=24000, tencent=True)
            return (dur_ms or 0) / 1000.0

    async def _encode_to_tencent_silk(self, audio_file: Path) -> Optional[Path]:
        """Transcode audio to 24kHz mono PCM WAV via ffmpeg, then encode to Tencent SILK v3."""
        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        wav_path = audio_file.with_name(f"{audio_file.stem}_silk_tmp.wav")
        silk_path = audio_file.with_name(f"{audio_file.stem}.silk")
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin, "-y", "-i", str(audio_file),
                "-f", "wav", "-acodec", "pcm_s16le",
                "-ar", "24000", "-ac", "1", "-vn",
                str(wav_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
            if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size == 0:
                err_tail = stderr.decode("utf-8", errors="replace")[-300:]
                logger.warning(f"[MusicShare] ffmpeg WAV 转码失败: {err_tail}")
                return None

            dur = await asyncio.to_thread(
                self._pcm_wav_to_silk_sync, str(wav_path), str(silk_path)
            )
            if silk_path.exists() and silk_path.stat().st_size > 10:
                logger.info(
                    f"[MusicShare] 已预编码 SILK v3: {silk_path.name} "
                    f"({silk_path.stat().st_size / 1024:.1f}KB, {dur:.1f}s)"
                )
                return silk_path
            logger.warning("[MusicShare] SILK v3 编码输出为空")
            return None
        except Exception as e:
            logger.warning(f"[MusicShare] SILK v3 编码失败: {e}")
            silk_path.unlink(missing_ok=True)
            return None
        finally:
            try:
                wav_path.unlink(missing_ok=True)
            except Exception:
                pass

    async def _send_aiocqhttp_raw(self, event, segments: list[dict]) -> None:
        raw_event = getattr(getattr(event, "message_obj", None), "raw_message", None)
        gid = ""
        try:
            gid = str(event.get_group_id() or "")
        except Exception:
            gid = ""
        is_group = bool(gid)
        session_id = gid if is_group else str(event.get_sender_id() or "")
        await event._dispatch_send(event.bot, raw_event, is_group, session_id, segments)

    async def _send_voice_direct(self, event, audio_file: Path) -> None:
        # 1) Primary: send standard audio file via Record so protocol-side FFmpeg
        #    reads exact duration via ffprobe and sets accurate QQ voice bubble length.
        try:
            await event.send(
                event.chain_result([Record.fromFileSystem(str(audio_file))])
            )
            return
        except Exception as first_err:
            if not self._is_aiocqhttp(event):
                raise
            logger.warning(
                f"[MusicShare] 标准 Record 发送失败 ({first_err})，"
                f"尝试容器内置 SILK v3 编码直发"
            )
            silk_file = await self._encode_to_tencent_silk(audio_file)
            if silk_file is None:
                raise first_err
            try:
                payload = file_to_base64(str(silk_file))
                await self._send_aiocqhttp_raw(
                    event, [{"type": "record", "data": {"file": payload}}]
                )
            finally:
                try:
                    silk_file.unlink(missing_ok=True)
                except Exception:
                    pass

    async def _send_file_direct(
        self, event, audio_file: Path, display_name: str
    ) -> None:
        if self._is_aiocqhttp(event):
            file_b64 = file_to_base64(str(audio_file))
            try:
                await self._send_aiocqhttp_raw(
                    event,
                    [{"type": "file", "data": {"name": display_name, "file": file_b64}}],
                )
                return
            except Exception as seg_err:
                logger.warning(
                    f"[MusicShare] file 消息段发送失败，尝试 upload_*_file API: {seg_err}"
                )
                gid = ""
                try:
                    gid = str(event.get_group_id() or "")
                except Exception:
                    gid = ""
                if gid:
                    target = int(gid) if gid.isdigit() else gid
                    await event.bot.call_action(
                        "upload_group_file",
                        group_id=target,
                        file=file_b64,
                        name=display_name,
                    )
                else:
                    uid_raw = str(event.get_sender_id() or "")
                    target = int(uid_raw) if uid_raw.isdigit() else uid_raw
                    await event.bot.call_action(
                        "upload_private_file",
                        user_id=target,
                        file=file_b64,
                        name=display_name,
                    )
                return
        await event.send(event.chain_result([File(name=display_name, file=str(audio_file))]))

    async def _send_text(self, event, text: str):
        try:
            yield event.plain_result(text)
        except AttributeError:
            yield text

    async def _send_chain(self, event, chain: list):
        try:
            yield event.set_result(event.chain_result(chain))
        except AttributeError:
            yield "[已发送语音/文件]"

    async def _send_cover_card(self, event, song_info: SongInfo):
        card_path = None
        try:
            proxy = self.config_helper.proxy() or ""
            card = await make_info_card(
                song_info.cover_url,
                song_info.title,
                song_info.artist,
                song_info.album,
                song_info.source,
                proxy,
                duration=song_info.duration,
                release_date=song_info.release_date,
            )
            cards_dir = Path(StarTools.get_data_dir("music_share")) / "cards"
            cards_dir.mkdir(parents=True, exist_ok=True)
            card_path = cards_dir / f"card_{uuid.uuid4().hex[:10]}.png"
            card.save(str(card_path), "PNG", optimize=True)
            if hasattr(event, "send"):
                await event.send(event.chain_result([Image.fromFileSystem(str(card_path))]))
            else:
                yield "[已发送封面卡片]"
        except Exception as e:
            logger.error(f"[MusicShare] 封面卡片生成失败: {e}")
            fallback = (
                f"歌名: {song_info.title}\n"
                f"艺术家: {song_info.artist}\n"
                f"来源: {song_info.source}"
            )
            try:
                yield event.plain_result(fallback)
            except AttributeError:
                yield fallback
        finally:
            if card_path is not None:
                try:
                    card_path.unlink(missing_ok=True)
                except Exception:
                    pass

    async def _send_audio_file(
        self,
        event: AstrMessageEvent,
        audio_file: Path,
        display_name: str,
        force_mode: Optional[str] = None,
    ):
        file_size_mb = audio_file.stat().st_size / (1024 * 1024)
        if file_size_mb > self.config_helper.max_file_size_mb():
            self.downloader.clean_file(audio_file)
            async for r in self._send_text(event, f"音频文件过大 ({file_size_mb:.1f}MB)"):
                yield r
            return

        if not hasattr(event, "send"):
            self.downloader.clean_file(audio_file)
            yield f"[已发送音频: {display_name}]"
            return

        try:
            mode = force_mode or self.config_helper.send_mode()
            sent_any = False

            if mode in ("仅语音", "都发送"):
                try:
                    await self._send_voice_direct(event, audio_file)
                    sent_any = True
                except Exception as e:
                    logger.warning(f"[MusicShare] 语音发送失败: {e}")
                    if mode == "仅语音":
                        logger.info("[MusicShare] 自动回退为发送音频文件")
                        try:
                            await self._send_file_direct(event, audio_file, display_name)
                            sent_any = True
                        except Exception as fe:
                            logger.error(f"[MusicShare] 文件回退发送也失败: {fe}")
                            async for r in self._send_text(event, f"音频发送失败: {fe}"):
                                yield r
                    else:
                        logger.info("[MusicShare] 语音发送失败，继续尝试发送文件")

            if mode in ("仅文件", "都发送"):
                try:
                    await self._send_file_direct(event, audio_file, display_name)
                    sent_any = True
                except Exception as e:
                    logger.error(f"[MusicShare] File 发送失败: {e}")
                    if not sent_any:
                        async for r in self._send_text(event, f"音频发送失败: {e}"):
                            yield r

            if sent_any:
                logger.info(f"[MusicShare] 已发送: {display_name} (mode={mode})")
        except Exception as e:
            logger.error(f"[MusicShare] 发送失败: {e}")
            async for r in self._send_text(event, f"发送失败: {e}"):
                yield r
        finally:
            self.downloader.clean_file(audio_file)

    async def _download_candidate_then_send(
        self,
        event: AstrMessageEvent,
        cand: Candidate,
        display_title: str,
        display_artist: str = "",
        original_title: str = "",
        original_artist: str = "",
        expected_duration: str = "",
        force_mode: Optional[str] = None,
    ):
        download_dir = Path(StarTools.get_data_dir("music_share")) / "downloads"
        download_dir.mkdir(parents=True, exist_ok=True)

        audio_file, error_msg = await self.downloader.download_candidate(
            cand,
            download_dir,
            original_title=original_title or display_title,
            original_artist=original_artist or display_artist,
            expected_duration=expected_duration,
        )
        if not audio_file:
            async for r in self._send_text(
                event, error_msg or f"未找到匹配的歌曲: {display_title} {display_artist}".strip()
            ):
                yield r
            return

        display_name = self._build_display_filename(
            display_title, display_artist, audio_file.suffix
        )
        async for r in self._send_audio_file(
            event, audio_file, display_name, force_mode=force_mode
        ):
            yield r

    async def _download_then_send(
        self,
        event: AstrMessageEvent,
        title: str,
        artist: str,
        expected_duration: str = "",
        force_mode: Optional[str] = None,
    ):
        download_dir = Path(StarTools.get_data_dir("music_share")) / "downloads"
        download_dir.mkdir(parents=True, exist_ok=True)

        llm_picker = None
        if self.config_helper.llm_search_enabled():
            llm_picker = self._create_llm_picker(event)

        audio_file, error_msg = await self.downloader.search_and_download(
            title,
            artist,
            expected_duration=expected_duration,
            match_threshold=self.config_helper.match_threshold(),
            download_dir=download_dir,
            llm_picker=llm_picker,
        )
        if not audio_file:
            async for r in self._send_text(
                event, error_msg or f"未找到匹配的歌曲: {title} {artist}".strip()
            ):
                yield r
            return

        display_name = self._build_display_filename(title, artist, audio_file.suffix)
        async for r in self._send_audio_file(
            event, audio_file, display_name, force_mode=force_mode
        ):
            yield r
