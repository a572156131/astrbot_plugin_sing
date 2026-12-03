"""点歌翻唱：按歌名下载音频，交给本机 RVC 服务完成分离、换声与混音。

支持带伴奏翻唱（唱一首）和纯人声翻唱（唱原音），命令前缀可省略。
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from pathlib import Path

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File, Plain, Record
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

PLUGIN_NAME = "astrbot_plugin_sing"

DEFAULT_FORM_VALUES = {
    "index_rate": 0.75,
    "rms_mix_rate": 0.25,
    "protect": 0.25,
    "vocal_gain": 1.0,
    "instrumental_gain": 1.0,
    "speed": 1.0,
}

DEFAULT_TEXTS = {
    "msg_searching": "正在搜索「{keyword}」…",
    "msg_found": "找到：{artist} - {title}（{album}）｜{platform}",
    "msg_done": "翻唱完成：{model}｜{title}",
    "msg_done_shift": "翻唱完成：{model}｜{title}｜人声变调 {transpose}",
    "msg_vocal_done": "干声版完成：{model}｜{title}",
    "msg_vocal_done_shift": "干声版完成：{model}｜{title}｜人声变调 {transpose}",
    "msg_usage": (
        "用法（前面的斜杠可以不加）：\n"
        "唱一首 / 唱首 / 唱个 歌手-歌名 [音色] [人声变调] [平台]   带伴奏翻唱\n"
        "唱原音 歌手-歌名 [音色] [人声变调] [平台]                  只要人声，不要伴奏\n"
        "平台可写 qq 或 网易云，不写就按配置自动找\n"
        "例：唱一首 不是花火呀-年轮\n"
        "     唱个 年轮 听一下\n"
        "     唱首 年轮 guanguanV1 0 网易云\n"
        "     唱原音 年轮 2 qq"
    ),
    "msg_no_key": "插件还没配置音乐接口密钥，请先在配置页填写。",
    "msg_bad_transpose": "人声变调必须在 -24 到 24 之间。",
    "msg_error_search": "搜索失败：{error}",
    "msg_error_download": "下载失败：{error}",
    "msg_error_cover": "翻唱失败：{error}",
    "msg_timeout": "翻唱超时（{seconds} 秒），可以稍后再试或换一首短一点的歌。",
}

PLAIN_PATTERN = re.compile(
    r"^(?P<cmd>唱一首|唱原音|唱首|唱个)\s*(?P<rest>.+?)\s*(?:听一下|听听|听下|来听)?$"
)

PLATFORM_ALIASES = {
    "qq": "qq",
    "qq音乐": "qq",
    "qqmusic": "qq",
    "q音": "qq",
    "企鹅": "qq",
    "wy": "wy",
    "wyy": "wy",
    "网易": "wy",
    "网易云": "wy",
    "网抑云": "wy",
    "netease": "wy",
}

PLATFORM_NAMES = {"qq": "QQ音乐", "wy": "网易云"}


class _SafeDict(dict):
    """缺失的占位符原样保留，避免模板写错导致消息发送失败。"""

    def __missing__(self, key):  # noqa: D401 - dict protocol
        return "{" + key + "}"


class OriginalFormatRecord(Record):
    """保留 MP3 原始格式的语音消息，避免被转成 WAV。"""

    @staticmethod
    def fromFileSystem(path: str | Path, **kwargs) -> "OriginalFormatRecord":
        file_path = Path(path).resolve(strict=False)
        return OriginalFormatRecord(
            file=file_path.as_uri(),
            path=str(file_path),
            **kwargs,
        )

    async def convert_to_base64(self) -> str:
        if not self.path:
            return await super().convert_to_base64()

        def encode_file() -> str:
            return base64.b64encode(Path(self.path).read_bytes()).decode("ascii")

        return await asyncio.to_thread(encode_file)


@register(
    PLUGIN_NAME,
    "lead",
    "按歌名点歌：带伴奏翻唱、纯人声翻唱，命令可不加斜杠",
    "2.0.0",
)
class SingPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.service_url = str(
            config.get("service_url", "http://127.0.0.1:18888")
        ).rstrip("/")
        self.api_token = str(config.get("api_token", ""))
        self.music_api_url = str(
            config.get("music_api_url", "https://jkapi.com/api/music")
        )
        self.music_api_key = str(config.get("music_api_key", ""))
        self.music_platform = str(config.get("music_platform", "qq")).strip() or "qq"
        self.timeout_seconds = max(120, int(config.get("timeout_seconds", 1800)))
        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.download_dir = self.data_dir / "downloads"
        self.output_dir = self.data_dir / "outputs"
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        # 去重：同一条消息被平台/框架重复派发时不再跑第二遍
        self._recent_runs: dict[str, float] = {}
        self.dedupe_window = max(30, int(config.get("dedupe_seconds", 300)))

    # ---------- 文本模板 ----------

    def text(self, key: str, **values) -> str:
        """取配置里的文案模板并填充占位符。"""
        template = str(self.config.get(key, "") or DEFAULT_TEXTS.get(key, ""))
        try:
            return template.format_map(_SafeDict(values))
        except Exception:  # noqa: BLE001 - 模板异常时退回原文
            return template

    # ---------- 基础设施 ----------

    def _headers(self) -> dict[str, str]:
        return {"X-AI-Cover-Token": self.api_token} if self.api_token else {}

    def _configured_model(self) -> str:
        model = str(self.config.get("default_model", "")).strip()
        return model or "guanguanV1"

    async def _cleanup_old_files(self, directory: Path, keep: int = 12) -> None:
        try:
            files = sorted(
                (p for p in directory.glob("*") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in files[keep:]:
                stale.unlink(missing_ok=True)
        except Exception as error:  # noqa: BLE001 - 清理失败不影响主流程
            logger.debug(f"[点歌翻唱] 清理旧文件失败: {error}")

    # ---------- 音乐接口 ----------

    async def _query_platform(self, platform: str, keyword: str) -> dict:
        """按指定音源查询一首歌。"""
        params = {
            "type": "json",
            "apiKey": self.music_api_key,
            "name": keyword,
            "plat": platform,
        }
        timeout = aiohttp.ClientTimeout(total=40, connect=15)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(self.music_api_url, params=params) as response:
                text = await response.text()
                if response.status != 200:
                    raise RuntimeError(f"音乐接口返回 HTTP {response.status}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"音乐接口返回了无法解析的内容: {text[:80]}") from error
        if int(payload.get("code", 0)) != 1:
            raise RuntimeError(str(payload.get("msg") or "没有找到这首歌"))
        url = str(payload.get("music_url") or "")
        if not url.startswith("http"):
            raise RuntimeError("音乐接口没有返回可用的下载地址")
        payload["_platform"] = platform
        return payload

    def _platform_order(self) -> list[str]:
        """根据配置决定音源尝试顺序。"""
        configured = (self.music_platform or "qq").strip().lower()
        if configured in ("both", "all", "auto", "qq+wy", "wy+qq"):
            if configured == "wy+qq":
                return ["wy", "qq"]
            return ["qq", "wy"]
        return [configured]

    async def _search_song(self, keyword: str, platform: str = "") -> dict:
        order = [platform] if platform else self._platform_order()
        errors: list[str] = []
        for platform_code in order:
            try:
                payload = await self._query_platform(platform_code, keyword)
                logger.info(f"[点歌翻唱] {platform_code} 命中「{keyword}」")
                return payload
            except Exception as error:  # noqa: BLE001 - 逐个音源重试
                errors.append(f"{platform_code}: {error}")
                logger.info(f"[点歌翻唱] {platform_code} 未命中「{keyword}」：{error}")
        raise RuntimeError("；".join(errors) or "没有找到这首歌")

    async def _download_song(self, url: str, destination: Path) -> int:
        timeout = aiohttp.ClientTimeout(total=300, connect=30)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://y.qq.com/",
        }
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    raise RuntimeError(f"下载失败，HTTP {response.status}")
                size = 0
                with destination.open("wb") as handle:
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        handle.write(chunk)
                        size += len(chunk)
        if size < 200 * 1024:
            raise RuntimeError("下载到的音频过小，可能链接已失效")
        return size

    async def _prepare_song(
        self, event: AstrMessageEvent, keyword: str, platform: str = ""
    ) -> tuple[dict, Path, int] | None:
        """搜索并下载歌曲，失败时直接回消息并返回 None。"""
        await event.send(event.plain_result(self.text("msg_searching", keyword=keyword)))
        try:
            song_info = await self._search_song(keyword, platform)
        except Exception as error:  # noqa: BLE001
            await event.send(
                event.plain_result(self.text("msg_error_search", error=error))
            )
            return None

        artist = str(song_info.get("artist") or "").strip()
        title = str(song_info.get("name") or "").strip()
        album = str(song_info.get("album") or "").strip()
        hit_platform = str(song_info.get("_platform") or "")
        logger.info(
            f"[点歌翻唱] 命中 {artist} - {title}（{album}）｜{hit_platform}，关键词：{keyword}"
        )
        await event.send(
            event.plain_result(
                self.text(
                    "msg_found",
                    artist=artist,
                    title=title,
                    album=album,
                    keyword=keyword,
                    platform=PLATFORM_NAMES.get(hit_platform, hit_platform),
                )
            )
        )

        source = self.download_dir / f"src_{uuid.uuid4().hex}.mp3"
        try:
            size = await self._download_song(str(song_info["music_url"]), source)
        except Exception as error:  # noqa: BLE001
            await event.send(
                event.plain_result(self.text("msg_error_download", error=error))
            )
            return None
        return song_info, source, size

    # ---------- 翻唱服务 ----------

    async def _fetch_service_json(self, path: str) -> dict:
        timeout = aiohttp.ClientTimeout(total=20, connect=10)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(
                f"{self.service_url}{path}", headers=self._headers()
            ) as response:
                if response.status != 200:
                    raise RuntimeError(f"翻唱服务返回 HTTP {response.status}")
                return await response.json()

    async def _request_cover(
        self,
        audio_path: Path,
        model: str,
        transpose: int,
        instrumental_gain: float | None = None,
    ) -> tuple[Path, str]:
        timeout = aiohttp.ClientTimeout(
            total=self.timeout_seconds, connect=30, sock_read=self.timeout_seconds
        )
        form = aiohttp.FormData()
        handle = await asyncio.to_thread(audio_path.open, "rb")
        form.add_field(
            "audio", handle, filename=audio_path.name, content_type="audio/mpeg"
        )
        form.add_field("model", model)
        form.add_field("transpose", str(transpose))
        for key, default in DEFAULT_FORM_VALUES.items():
            if key == "instrumental_gain" and instrumental_gain is not None:
                value = instrumental_gain
            else:
                value = self.config.get(key, default)
            form.add_field(key, str(value))

        output = self.output_dir / f"sing_{uuid.uuid4().hex}.mp3"
        try:
            async with (
                aiohttp.ClientSession(timeout=timeout, trust_env=True) as session,
                session.post(
                    f"{self.service_url}/cover", data=form, headers=self._headers()
                ) as response,
            ):
                if response.status != 200:
                    detail = (await response.text())[:200]
                    raise RuntimeError(f"翻唱服务错误 {response.status}: {detail}")
                actual_model = response.headers.get("X-AI-Cover-Model", model)
                with output.open("wb") as sink:
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        sink.write(chunk)
        finally:
            await asyncio.to_thread(handle.close)
        return output, actual_model

    # ---------- 参数解析 ----------

    def _parse_args(self, rest: str) -> tuple[str, str, int, str]:
        """从命令参数里解析出 歌名、音色、变调、指定平台。"""
        tokens = rest.split()
        if not tokens:
            return "", "", 0, ""
        keyword = tokens[0]
        model = ""
        transpose = 0
        platform = ""
        for token in tokens[1:]:
            lowered = token.strip().lower()
            if re.fullmatch(r"[+-]?\d{1,3}", token):
                transpose = int(token)
            elif lowered in PLATFORM_ALIASES:
                platform = PLATFORM_ALIASES[lowered]
            else:
                model = token
        return keyword, model, transpose, platform

    # ---------- 业务实现 ----------

    async def _do_cover(
        self,
        event: AstrMessageEvent,
        keyword: str,
        model: str,
        transpose: int,
        vocal_only: bool,
        platform: str = "",
    ):
        if not keyword:
            yield event.plain_result(self.text("msg_usage"))
            return
        if self._is_duplicate(event):
            return
        if not self.music_api_key:
            yield event.plain_result(self.text("msg_no_key"))
            return
        chosen_model = (model or "").strip() or self._configured_model()
        if not -24 <= int(transpose) <= 24:
            yield event.plain_result(self.text("msg_bad_transpose"))
            return

        prepared = await self._prepare_song(event, keyword, platform)
        if prepared is None:
            return
        song_info, source, size = prepared
        title = str(song_info.get("name") or "").strip()
        logger.info(
            f"[点歌翻唱] 已下载 {title}（{size / 1024 / 1024:.1f} MB），开始换声：{chosen_model}，人声{'干声' if vocal_only else '混音'}"
        )

        try:
            await self._cleanup_old_files(self.download_dir)
            await self._cleanup_old_files(self.output_dir)
            output, actual_model = await self._request_cover(
                source,
                chosen_model,
                int(transpose),
                instrumental_gain=0.0 if vocal_only else None,
            )
        except asyncio.TimeoutError:
            yield event.plain_result(
                self.text("msg_timeout", seconds=self.timeout_seconds)
            )
            return
        except Exception as error:  # noqa: BLE001 - 单次失败不打断插件
            yield event.plain_result(self.text("msg_error_cover", error=error))
            return
        finally:
            source.unlink(missing_ok=True)

        if vocal_only:
            key = "msg_vocal_done_shift" if transpose else "msg_vocal_done"
        else:
            key = "msg_done_shift" if transpose else "msg_done"
        summary = self.text(
            key, model=actual_model, title=title, transpose=transpose
        )
        suffix = "干声" if vocal_only else "翻唱"
        if bool(self.config.get("send_as_record", True)):
            chain = [Plain(summary), OriginalFormatRecord.fromFileSystem(output)]
        else:
            chain = [
                Plain(summary),
                File(name=f"{title or suffix}-{actual_model}.mp3", file=str(output)),
            ]
        yield event.chain_result(chain)

    # ---------- 带前缀指令 ----------

    @filter.command("唱状态")
    async def sing_status(self, event: AstrMessageEvent):
        """查看点歌翻唱服务状态。"""
        try:
            health = await self._fetch_service_json("/health")
            models = await self._fetch_service_json("/models")
        except Exception as error:  # noqa: BLE001 - 指令边界统一报错
            yield event.plain_result(f"翻唱服务不可用：{error}")
            return
        names = [m.get("name") for m in models.get("models", []) if m.get("name")]
        busy = "正在处理任务" if health.get("busy") else "空闲"
        yield event.plain_result(
            f"翻唱服务：{busy}\n"
            f"可用音色：{len(names)} 个\n"
            f"默认音色：{self._configured_model()}\n"
            f"音乐接口：{self.music_platform}"
        )

    @filter.command("唱模型")
    async def sing_models(self, event: AstrMessageEvent):
        """列出可用的音色模型。"""
        try:
            models = await self._fetch_service_json("/models")
        except Exception as error:  # noqa: BLE001
            yield event.plain_result(f"获取模型失败：{error}")
            return
        names = [str(m.get("name")) for m in models.get("models", []) if m.get("name")]
        if not names:
            yield event.plain_result("翻唱服务里没有可用模型。")
            return
        preview = "、".join(names[:30])
        yield event.plain_result(f"可用音色（{len(names)} 个）：\n{preview}")

    def _message_identity(self, event: AstrMessageEvent) -> tuple[str, str, str]:
        session = str(getattr(event, "unified_msg_origin", "") or "")
        text = str(event.get_message_str() or "").strip()
        message_obj = getattr(event, "message_obj", None)
        msg_id = str(getattr(message_obj, "message_id", "") or "")
        return session, text, msg_id

    def _is_duplicate(self, event: AstrMessageEvent) -> bool:
        """同一条消息在去重窗口内只处理一次。"""
        now = time.time()
        for key, stamp in list(self._recent_runs.items()):
            if now - stamp > self.dedupe_window * 2:
                self._recent_runs.pop(key, None)

        session, text, msg_id = self._message_identity(event)
        keys = [f"{session}|{text}"]
        if msg_id:
            keys.append(f"{session}|id:{msg_id}")

        for key in keys:
            stamp = self._recent_runs.get(key)
            if stamp and now - stamp < self.dedupe_window:
                logger.info(
                    f"[点歌翻唱] 跳过重复请求（{now - stamp:.1f}s 前已处理）msg_id={msg_id}"
                )
                return True
        for key in keys:
            self._recent_runs[key] = now
        logger.info(
            f"[点歌翻唱] 收到请求 msg_id={msg_id} session={session} text={text[:40]}"
        )
        return False

    def _normalize_platform(self, value: str) -> str:
        """把用户写的平台名转成内部代码，空值表示按配置来。"""
        return PLATFORM_ALIASES.get((value or "").strip().lower(), "")

    def _parse_command_args(self, *parts: str) -> tuple[str, str, int, str]:
        """把命令参数拼起来统一解析，顺序和写法都更宽容。"""
        rest = " ".join(str(p) for p in parts if str(p).strip())
        return self._parse_args(rest)

    @filter.command("唱一首")
    async def sing_cover(
        self,
        event: AstrMessageEvent,
        song: str = "",
        model: str = "",
        transpose: str = "",
        platform: str = "",
    ):
        """带伴奏翻唱。/唱一首 歌手-歌名 [音色] [人声变调] [平台]"""
        keyword, m, t, p = self._parse_command_args(song, model, transpose, platform)
        async for result in self._do_cover(event, keyword, m, t, False, p):
            yield result

    @filter.command("唱首")
    async def sing_cover_short(
        self,
        event: AstrMessageEvent,
        song: str = "",
        model: str = "",
        transpose: str = "",
        platform: str = "",
    ):
        """带伴奏翻唱的简写。/唱首 歌手-歌名"""
        keyword, m, t, p = self._parse_command_args(song, model, transpose, platform)
        async for result in self._do_cover(event, keyword, m, t, False, p):
            yield result

    @filter.command("唱个")
    async def sing_cover_ge(
        self,
        event: AstrMessageEvent,
        song: str = "",
        model: str = "",
        transpose: str = "",
        platform: str = "",
    ):
        """带伴奏翻唱的口语写法。/唱个 歌手-歌名"""
        keyword, m, t, p = self._parse_command_args(song, model, transpose, platform)
        async for result in self._do_cover(event, keyword, m, t, False, p):
            yield result

    @filter.command("唱原音")
    async def sing_vocal(
        self,
        event: AstrMessageEvent,
        song: str = "",
        model: str = "",
        transpose: str = "",
        platform: str = "",
    ):
        """只发人声的翻唱（无伴奏）。/唱原音 歌手-歌名 [音色] [人声变调] [平台]"""
        keyword, m, t, p = self._parse_command_args(song, model, transpose, platform)
        async for result in self._do_cover(event, keyword, m, t, True, p):
            yield result

    # ---------- 无前缀触发 ----------

    @filter.regex(PLAIN_PATTERN)
    async def sing_plain(self, event: AstrMessageEvent, match: re.Match | None = None):
        """不带斜杠也能用：唱一首 xxx / 唱原音 xxx"""
        text = event.get_message_str().strip()
        matched = match if match is not None else PLAIN_PATTERN.match(text)
        if not matched:
            return
        cmd = matched.group("cmd")
        keyword, model, transpose, platform = self._parse_args(matched.group("rest"))
        async for result in self._do_cover(
            event, keyword, model, transpose, cmd == "唱原音", platform
        ):
            yield result
        event.stop_event()
