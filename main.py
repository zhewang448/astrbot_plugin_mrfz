import asyncio
import copy
import difflib
import json
import random
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain, Record
from astrbot.api.star import Context, Star, StarTools, register

# 引入拆分后的模块
from . import constants
from .config import ConfigStore
from .data_source import VoiceManager
from .renderer import VoiceRenderer
from .voice_page import VoicePageManager


@register(
    constants.PLUGIN_NAME,
    "bushikq",
    "明日方舟角色语音插件",
    constants.PLUGIN_VERSION,
)
class MyPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)

        # 1. 初始化路径
        self.data_dir = StarTools.get_data_dir("astrbot_plugin_mrfz")
        self.plugin_dir = Path(__file__).parent
        self.custom_cmd_file = self.data_dir / "custom_commands.json"

        # 2. 加载配置
        self.config_store = ConfigStore(config, self.data_dir / "config_backups")
        self.plugin_config = self.config_store.current
        if self.config_store.migration_error:
            logger.warning(self.config_store.migration_error)

        # 3. 初始化核心模块
        self.voice_mgr = VoiceManager(self.data_dir, self.plugin_dir)
        self.renderer = VoiceRenderer(
            font_path=self.plugin_dir / "SourceHanSerifCN-Medium-6.otf",
            output_dir=self.data_dir / "render_cache",
        )

        # 4. 加载自定义指令
        self.custom_mappings = self._load_custom_commands()

        # 5. 文件扫描缓存
        self._last_scan_time = 0
        self._scan_lock = asyncio.Lock()
        self._last_search = {}
        self._quizzes = {}
        self._cooldowns: Dict[Tuple[str, str], float] = {}

        # 6. 启动后台迁移与资源检查
        self._startup_task = asyncio.create_task(self._initialize_resources())
        # 预热 PRTS 干员列表，供下载失败时给出拼写提示。单独成任务，
        # 避免网络慢时拖住依赖启动任务的首次扫描；失败只记日志。
        self._catalog_task = asyncio.create_task(self.voice_mgr.get_operator_catalog())
        # 修正旧版本放错语言目录的语音；不阻塞首次扫描，失败时下次启动重试。
        self._routing_task = asyncio.create_task(self._migrate_language_routing())

        # 7. 注册 AstrBot Plugin Page 管理端
        self.voice_page = VoicePageManager(
            context=context,
            voice_mgr=self.voice_mgr,
            custom_mappings=self.custom_mappings,
            save_custom_commands=self._save_custom_commands,
            scan_callback=self._scan_if_needed,
            valid_trigger=self._valid_trigger,
            default_download_langs=self.plugin_config.download_languages,
            default_download_skin=self.plugin_config.auto_download_skin,
            page_style=self.plugin_config.page_style,
            config_store=self.config_store,
            apply_config=self._apply_config,
        )

    def _apply_config(self, config) -> None:
        self.plugin_config = config
        self.voice_page.default_download_langs = list(config.download_languages)
        self.voice_page.default_download_skin = config.auto_download_skin
        self.voice_page.page_style = config.page_style

    # ================== 持久化存储逻辑 ==================

    def _load_custom_commands(self) -> Dict[str, dict]:
        """从 JSON 加载自定义指令。"""
        self._commands_readable = True
        try:
            data = json.loads(self.custom_cmd_file.read_text("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected an object")
            result = {}
            for trigger, info in data.items():
                if not (
                    self._valid_trigger(trigger)
                    and isinstance(info, dict)
                    and self._valid_binding(info)
                ):
                    self._commands_readable = False
                    logger.warning(
                        f"Cannot overwrite invalid custom command: {trigger!r}"
                    )
                    continue
                result[trigger.strip()] = {
                    "character": info["character"].strip(),
                    "voice": info["voice"],
                    "lang": info.get("lang"),
                }
            return result
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError) as exc:
            self._commands_readable = False
            logger.error(f"Custom commands are read-only until next reload: {exc}")
            return {}

    def _save_custom_commands(self) -> bool:
        """Save only if all previous bindings were readable.

        Returns:
            Whether storage was successfully updated.
        """
        if not self._commands_readable:
            return False
        try:
            self.voice_mgr.save_user_json(self.custom_cmd_file, self.custom_mappings)
            return True
        except (OSError, ValueError) as exc:
            logger.error(f"Cannot save custom commands: {exc}")
            return False

    async def _initialize_resources(self) -> None:
        try:
            # 首次扫描要读每个 WAV 的文件头，放到线程里，不在插件加载时阻塞事件循环。
            await asyncio.to_thread(self.voice_mgr.scan_voice_files)
            await self.voice_mgr.migrate_legacy_skin_directories(
                self.plugin_config.download_languages,
            )
            await self.voice_mgr.refresh_local_skin_metadata()
            await self.voice_mgr.ensure_assets()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"启动资源迁移或检查失败，将在下次启动重试: {exc}")

    async def _migrate_language_routing(self) -> None:
        # 等旧版皮肤目录迁移和皮肤索引补齐完成，修正时要用到皮肤目录。
        await self._startup_task

        try:
            moved = await self.voice_mgr.migrate_language_routing()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"语音语言目录修正失败，将在下次启动重试: {exc}")
            return

        if moved and self._retarget_bindings(moved) and not self.voice_mgr._routing_refills:
            with self.voice_mgr.file_lock:
                self.voice_mgr._routing_moves = {}
                try:
                    self.voice_mgr.save_voice_index()
                except OSError as exc:
                    self.voice_mgr._routing_moves = moved
                    logger.warning(f"语言绑定修正状态保存失败，下次启动重试: {exc}")

    def _retarget_bindings(self, moved: Dict[str, Dict[str, str]]) -> bool:
        """语音挪到正确语言目录后，把指向旧语言的快捷绑定一并改过去。"""
        changed = False
        previous = []
        routes = {}
        for reference, languages in moved.items():
            parsed = self.voice_mgr._parse_character_reference(reference)
            if not parsed:
                continue
            canonical = self.voice_mgr.resolve_operator_alias(parsed[0])
            if parsed[1]:
                canonical, _ = self.voice_mgr.resolve_character_reference(reference)
            if canonical:
                for old, new in languages.items():
                    routes.setdefault((canonical, old), set()).add(new)

        for info in self.custom_mappings.values():
            character = str(info.get("character", ""))
            voice = str(info.get("voice", ""))
            language = info.get("lang")
            parsed = self.voice_mgr._parse_character_reference(character)

            if not parsed or not language:
                continue

            canonical = self.voice_mgr.resolve_operator_alias(parsed[0])
            if parsed[1]:
                canonical, _ = self.voice_mgr.resolve_character_reference(character)
            candidates = routes.get((canonical, language), set())
            target = next(iter(candidates)) if len(candidates) == 1 else None

            if (
                target
                and self.voice_mgr.get_voice_path(character, voice, language) is None
                and self.voice_mgr.get_voice_path(character, voice, target)
            ):
                previous.append((info, language))
                info["lang"] = target
                changed = True

        if changed and not self._save_custom_commands():
            for info, language in previous:
                info["lang"] = language
            logger.warning("快捷绑定的语言修正未能保存，请检查数据目录权限")
            return False
        return True

    async def _scan_if_needed(
        self,
        force: bool = False,
    ) -> None:
        """缓存过期或强制刷新时扫描语音文件。"""
        startup_task = getattr(self, "_startup_task", None)

        if (
            startup_task is not None
            and startup_task is not asyncio.current_task()
            and not startup_task.done()
        ):
            await startup_task

        async with self._scan_lock:
            current_time = time.monotonic()

            last_scan = max(self._last_scan_time, self.voice_mgr.last_scan_time)
            if force or current_time - last_scan > constants.SCAN_CACHE_DURATION:
                await asyncio.to_thread(self.voice_mgr.scan_voice_files)
                self._last_scan_time = current_time

                logger.debug(f"执行文件扫描，下次扫描时间: {constants.SCAN_CACHE_DURATION}秒后")

    async def _repair_voice_mapping_if_needed(
        self,
        character: str,
        language: str,
    ) -> Tuple[bool, str]:
        if not self.voice_mgr.needs_voice_resource_remap(character, language):
            return True, ""

        language_info = self.voice_mgr.LANGUAGE_MAP.get(language)

        if not language_info:
            return False, "语言代码无效"

        logger.info(f"正在校正 {character}/{language} 的旧版语音资源编号")
        success, message = await self.voice_mgr.fetch_character_voices(
            character,
            True,
            [language],
            require_no_failures=True,
        )

        repaired = success and not self.voice_mgr.needs_voice_resource_remap(
            character,
            language,
        )
        return repaired, message

    def _operator_hint(self, character: str) -> str:
        """名称不在 PRTS 干员列表里时，给出最接近的几个干员名。"""
        names = self.voice_mgr.cached_operator_names()
        name = character.strip()

        if not names or name in names:
            return ""

        matches = [candidate for candidate in names if name and name in candidate]
        matches += [
            candidate
            for candidate in difflib.get_close_matches(
                name,
                names,
                n=3,
                cutoff=constants.FUZZY_MATCH_THRESHOLD,
            )
            if candidate not in matches
        ]

        if not matches:
            return ""

        return f"\n你是不是想找：{'、'.join(matches[:3])}"

    @staticmethod
    def _skin_choice_message(
        character: str,
        options: list[str],
    ) -> str:
        base = VoiceManager._base_character(character) or character
        option_lines = "\n".join(f"- {option}" for option in options)
        parsed = VoiceManager._parse_character_reference(character)

        if parsed and not parsed[1]:
            reason = f"皮肤名称「{character}」对应多个可播放皮肤，请指定具体项"
        else:
            reason = (
                f"检测到 {base} 有多套皮肤语音，请指定具体皮肤"
                if len(options) > 1
                else f"未找到指定的 {base} 皮肤，当前可用项如下"
            )

        return f"{reason}：\n{option_lines}\n例如：/mrfz {options[0]} 问候 中文"

    def _resolve_or_prompt(self, character: str) -> Tuple[str, Optional[str]]:
        """规范化角色引用，返回 (角色, 提示)；皮肤不明确时提示非空，应直接回复给用户。"""
        resolved, options = self.voice_mgr.resolve_character_reference(character)

        if options and not resolved:
            return character, self._skin_choice_message(character, options)

        return resolved or character, None

    def _valid_binding(self, info: dict) -> bool:
        """检查快捷绑定的角色、语音、语言字段。"""
        lang = info.get("lang")
        return (
            self.voice_mgr.validate_character(info.get("character"))
            and info.get("voice") in self.voice_mgr.VOICE_DESCRIPTIONS
            and (lang is None or lang in self.voice_mgr.LANGUAGE_MAP)
        )

    @staticmethod
    def _valid_trigger(trigger: object) -> bool:
        """检查自定义触发词是否合法。"""
        return (
            isinstance(trigger, str)
            and bool(trigger.strip())
            and len(trigger.strip()) <= constants.MAX_TRIGGER_LENGTH
            and "\x00" not in trigger
        )

    def _cooldown_remaining(
        self,
        event: AstrMessageEvent,
        action: str,
        seconds: float,
    ) -> float:
        """获取用户操作剩余冷却时间。"""
        try:
            sender_id = str(event.get_sender_id())
        except Exception:
            sender_id = "unknown"

        key = (sender_id, action)
        now = time.monotonic()
        remaining = self._cooldowns.get(key, 0.0) - now

        if remaining <= 0:
            # 冷却到期的键没有用了，字典变大时顺手清掉，避免按发送者无限增长。
            if len(self._cooldowns) >= 256:
                self._cooldowns = {
                    current: until
                    for current, until in self._cooldowns.items()
                    if until > now
                }

            self._cooldowns[key] = now + seconds
            return 0.0

        return remaining

    def _avatar_path(self, base_character: str) -> str:
        """取得基础角色头像的缓存路径。"""
        return str(self.voice_mgr.assets_dir / f"{base_character}.png")

    def _language_items(self, languages: Iterable[str]) -> List[dict]:
        """把语言代码列表转成渲染用的标签数据。"""
        items = []

        for lang_code in languages:
            lang_conf = self.voice_mgr.LANGUAGE_MAP.get(
                lang_code,
                {
                    "name": lang_code,
                    "color": constants.UNKNOWN_LANGUAGE_COLOR,
                },
            )

            items.append(
                {
                    "code": lang_code,
                    "display": lang_conf["name"],
                    "color": lang_conf["color"],
                }
            )

        return items

    def _binding_language_display(
        self,
        display_character: str,
        lang_code: Optional[str],
        voice: str,
    ) -> str:
        """生成自定义绑定卡片上的语言文案。"""
        if lang_code:
            lang_conf = self.voice_mgr.LANGUAGE_MAP.get(lang_code)
            return lang_conf["name"] if lang_conf else lang_code

        auto_code = self.voice_mgr.choose_language(
            display_character,
            self.plugin_config.language_priority,
            voice,
        )

        if auto_code == "nodownload":
            return "Auto(无)"

        name = self.voice_mgr.LANGUAGE_MAP.get(
            auto_code,
            {},
        ).get("name", auto_code)
        return f"Auto({name})"

    def _collect_custom_commands(self) -> List[dict]:
        """收集自定义指令卡片数据。"""
        cards = []

        for trigger, info in self.custom_mappings.items():
            if not isinstance(info, dict):
                logger.warning(f"自定义指令格式错误: {trigger} -> {info}")
                continue

            if "character" not in info or "voice" not in info:
                logger.warning(f"自定义指令缺少必要字段: {trigger} -> {info}")
                continue

            resolved_character, _ = self.voice_mgr.resolve_character_reference(
                info["character"]
            )
            display_character = resolved_character or info["character"]
            base = self.voice_mgr._base_character(display_character)

            cards.append(
                {
                    "trigger": trigger,
                    "target": (f"{display_character} · {info['voice']}"),
                    "lang_display": self._binding_language_display(
                        display_character,
                        info.get("lang"),
                        info["voice"],
                    ),
                    "avatar_path": self._avatar_path(base),
                }
            )

        return cards

    def _collect_operator_cards(self) -> Tuple[List[dict], List[dict]]:
        """收集干员与皮肤卡片数据，返回 (干员, 皮肤)。"""
        operators: List[dict] = []
        skin_operators: List[dict] = []

        for character, languages in self.voice_mgr.voice_index.items():
            parsed = self.voice_mgr._parse_character_reference(character)

            if not parsed:
                logger.warning(f"忽略无法解析的语音索引项: {character!r}")
                continue

            base, is_skin, skin_id = parsed

            # 聚合索引只用于识别“角色皮肤”输入，列表仅展示具体皮肤。
            if is_skin and skin_id is None:
                continue

            item = {
                "name": (
                    f"{base}皮肤 · {skin_id}" if is_skin and skin_id else character
                ),
                "avatar_path": self._avatar_path(base),
                "languages": self._language_items(languages),
            }

            if is_skin:
                skin_operators.append(item)
            else:
                operators.append(item)

        return operators, skin_operators

    async def _get_list_render_data(self) -> dict:
        """构建列表图片所需的数据。"""
        await self._scan_if_needed()

        operators, skin_operators = self._collect_operator_cards()

        return {
            "custom_commands": self._collect_custom_commands(),
            "operators": operators,
            "skin_operators": skin_operators,
            "voice_types": self.voice_mgr.VOICE_DESCRIPTIONS,
        }

    # ================== 事件监听 ==================

    async def _playback(self, item: dict, *, reveal: bool = True):
        """Prepare dialogue and a local recording for all chat entry points.

        Args:
            item: Library entry with character, voice and language.
            reveal: Include optional subtitles except during a quiz.

        Returns:
            Pair containing the recording and optional subtitle.
        """
        mgr = self.voice_mgr
        character = mgr.resolve_character_reference(item["character"])[0]
        voice = item["voice"]
        lang = item["language"]
        if not character:
            return None, ""
        if lang == "auto":
            lang = mgr.choose_language(
                character, self.plugin_config.language_priority, voice
            )
        if lang not in mgr.LANGUAGE_MAP:
            return None, ""
        repaired, _ = await self._repair_voice_mapping_if_needed(character, lang)
        if not repaired:
            return None, ""
        path = mgr.get_voice_path(character, voice, lang)
        if not path:
            return None, ""
        subtitle = ""
        if reveal and self.plugin_config.show_voice_text:
            hits = await asyncio.to_thread(
                mgr.library.search, "", character, lang, voice, 0, 1
            )
            if hits["items"]:
                subtitle = str(hits["items"][0]["text"])
        if self.plugin_config.normalize_volume:
            path = await asyncio.to_thread(mgr.library.normalize, path)
        return Record.fromFileSystem(str(path)), subtitle

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """Play a matching scoped pool, global pool or legacy binding.

        Args:
            event: Incoming message with its full session ID.
        """
        msg = event.message_str.strip()
        sid = event.unified_msg_origin
        if sid in self.plugin_config.disabled_trigger_sessions:
            return
        library = self.voice_mgr.library
        pool = library.pools.get((sid, msg)) or library.pools.get(("", msg))
        cfg = self.custom_mappings.get(msg)
        if not pool and not cfg:
            return
        if self.plugin_config.trigger_cooldown and self._cooldown_remaining(
            event,
            f"trigger:{sid}",
            self.plugin_config.trigger_cooldown,
        ):
            return
        await self._scan_if_needed()
        if pool:
            item = library.select(pool, sid, self.plugin_config.language_priority)
        elif isinstance(cfg, dict) and self._valid_binding(cfg):
            item = {**cfg, "language": cfg.get("lang") or "auto"}
        else:
            return
        if item:
            record, text = await self._playback(item)
            if record:
                if text:
                    await event.send(MessageChain([Plain(text)]))
                await event.send(MessageChain([record]))

    @filter.command("方舟台词搜索", alias={"mrfz_search"})
    async def search_lines(
        self, event: AstrMessageEvent, first: str = "", second: str = ""
    ):
        await self._scan_if_needed()
        args = event.message_str.strip().split(maxsplit=1)
        query = args[1].strip() if len(args) > 1 else " ".join((first, second)).strip()
        if not query:
            yield event.plain_result("用法：/方舟台词搜索 [干员] 关键词")
            return
        key = (event.unified_msg_origin, str(event.get_sender_id()))
        self._last_search.pop(key, None)
        character = ""
        parts = query.split(maxsplit=1)
        if len(parts) == 2:
            character = self.voice_mgr.resolve_character_reference(parts[0])[0] or ""
            if character:
                query = parts[1]
                await self.voice_mgr.get_voice_texts(
                    self.voice_mgr._base_character(character)
                )
        result = await asyncio.to_thread(
            self.voice_mgr.library.search, query, character, "", "", 0, 12
        )
        if not result["items"]:
            yield event.plain_result(
                "本地台词中没有匹配项。可指定已下载的干员补充台词缓存。"
            )
            return
        if len(self._last_search) >= 256:
            self._last_search.pop(next(iter(self._last_search)))
        self._last_search[key] = (time.monotonic(), result["items"])
        lines = [f"匹配 {result['total']} 条，本次显示 {len(result['items'])} 条"]
        for i, item in enumerate(result["items"], 1):
            lines.append(
                f"{i}. {item['character']} · {item['voice']} · {item['language']} {item['text'][:45]}"
            )
        yield event.plain_result("\n".join([*lines, "10 分钟内使用 /播放台词 序号"]))

    @filter.command("播放台词", alias={"mrfz_play"})
    async def play_search(self, event: AstrMessageEvent, index: int = 1):
        key = (event.unified_msg_origin, str(event.get_sender_id()))
        stamp, items = self._last_search.get(key, (0, []))
        if time.monotonic() - stamp > 600 or not 1 <= index <= len(items):
            yield event.plain_result("序号无效或结果已过期，请重新搜索。")
            return
        record, text = await self._playback(items[index - 1])
        if text:
            yield event.plain_result(text)
        yield (
            event.chain_result([record])
            if record
            else event.plain_result("本地语音已不可用。")
        )

    @filter.command("方舟收藏夹", alias={"mrfz_lists"})
    async def list_favorites(
        self, event: AstrMessageEvent, name: str = "", page: int = 1
    ):
        lists = self.voice_mgr.library.data["playlists"]
        if not name:
            lines = [f"{p['name']} · {len(p['items'])} 条" for p in lists]
        else:
            items = next((p["items"] for p in lists if p["name"] == name), [])
            lines = [
                f"{n}. {x['character']} · {x['voice']} · {x['language']}"
                for n, x in enumerate(items, 1)
            ]
        if not lines:
            yield event.plain_result("没有可展示的收藏。")
            return
        pages = (len(lines) + 19) // 20
        page = max(1, min(page, pages))
        yield event.plain_result(
            f"收藏夹 · {page}/{pages}\n" + "\n".join(lines[20 * (page - 1) : 20 * page])
        )

    @filter.command("播放收藏", alias={"mrfz_favorite"})
    async def play_favorite(
        self, event: AstrMessageEvent, name: str = "收藏", index: int = 0
    ):
        await self._scan_if_needed()
        lists = self.voice_mgr.library.data["playlists"]
        items = next((p["items"] for p in lists if p["name"] == name), [])
        if not items or not 0 <= index <= len(items):
            yield event.plain_result("没有这条收藏，请查看 /方舟收藏夹")
            return
        item = items[index - 1] if index else random.choice(items)
        record, text = await self._playback(item)
        if text:
            yield event.plain_result(text)
        yield (
            event.chain_result([record])
            if record
            else event.plain_result("该收藏暂时没有本地录音。")
        )

    async def _edit_library(
        self,
        *,
        name="",
        scope="",
        trigger="",
        character="",
        voice="",
        lang="auto",
        index=None,
    ):
        """Apply validated edits from administrator commands without mutating saved lists in place.

        Args:
            name: Playlist name.
            scope: Session ID for a local pool.
            trigger: Pool trigger phrase.
            character: Archive for the new item, or empty for a deletion.
            voice: Line title for an addition.
            lang: Language alias or auto.
            index: One-based index to remove from a playlist.

        Returns:
            A short confirmation suitable for the current chat.
        """
        await self._scan_if_needed()
        library = self.voice_mgr.library
        payload = {"revision": library.revision, **copy.deepcopy(library.data)}
        if character:
            character, _ = self.voice_mgr.resolve_character_reference(character)
            code = (
                "auto"
                if lang in ("auto", "自动", "")
                else self.voice_mgr.LANG_ALIAS.get(lang.lower())
            )
            if not character or not code:
                return "档案或语言无效。"
            resolved = (
                self.voice_mgr.choose_language(
                    character, self.plugin_config.language_priority, voice
                )
                if code == "auto"
                else code
            )
            if not self.voice_mgr.get_voice_path(character, voice, resolved):
                return "所选台词没有可用的本地录音。"
            item = {"character": character, "voice": voice, "language": code}
        if scope:
            pools = payload["pools"]
            match = next(
                (p for p in pools if p["scope"] == scope and p["trigger"] == trigger),
                None,
            )
            if character:
                if match:
                    return "该会话已有同名语音池，请从控制台编辑或先解绑。"
                pools.append(
                    {
                        "trigger": trigger,
                        "scope": scope,
                        "mode": "random",
                        "items": [item],
                    }
                )
            elif match:
                pools.remove(match)
            else:
                return "未找到当前会话的绑定。"
        else:
            playlists = payload["playlists"]
            target = next((p for p in playlists if p["name"] == name), None)
            if character:
                if not target:
                    target = {"name": name, "items": []}
                    playlists.append(target)
                if item in target["items"]:
                    return "该语音已收藏。"
                target["items"].append(item)
            elif target and index and 1 <= index <= len(target["items"]):
                target["items"].pop(index - 1)
            else:
                return "收藏序号无效。"
        try:
            library.save(payload)
        except ValueError as exc:
            return str(exc)
        except OSError:
            return "写入失败，请检查存储权限。"
        return f"已更新{('当前会话绑定「' + trigger) if scope else ('收藏夹「' + name)}」。"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("方舟收藏")
    async def add_favorite(
        self,
        event: AstrMessageEvent,
        character: str,
        voice: str,
        lang: str = "auto",
        name: str = "收藏",
    ):
        yield event.plain_result(
            await self._edit_library(
                name=name, character=character, voice=voice, lang=lang
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("取消方舟收藏")
    async def remove_favorite(self, event: AstrMessageEvent, name: str, index: int):
        yield event.plain_result(await self._edit_library(name=name, index=index))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("本群绑定语音")
    async def bind_here(
        self,
        event: AstrMessageEvent,
        trigger: str,
        character: str,
        voice: str,
        lang: str = "auto",
    ):
        yield event.plain_result(
            await self._edit_library(
                scope=event.unified_msg_origin,
                trigger=trigger,
                character=character,
                voice=voice,
                lang=lang,
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("本群解绑语音")
    async def unbind_here(self, event: AstrMessageEvent, trigger: str):
        yield event.plain_result(
            await self._edit_library(scope=event.unified_msg_origin, trigger=trigger)
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("本群语音开关")
    async def toggle_triggers(self, event: AstrMessageEvent, switch: str):
        if switch not in {"开", "关"}:
            yield event.plain_result("用法：/本群语音开关 开 或 关")
            return
        sid = event.unified_msg_origin
        async with self.voice_page._config_lock:
            snapshot = self.config_store.snapshot()
            disabled = snapshot["config"]["disabled_trigger_sessions"]
            if switch == "关" and sid not in disabled:
                disabled.append(sid)
            elif switch == "开" and sid in disabled:
                disabled.remove(sid)
            try:
                self._apply_config(
                    self.config_store.save(snapshot["config"], snapshot["revision"])
                )
                message = f"本会话快捷语音已{switch}。"
            except (ValueError, OSError):
                message = "无法保存开关，请检查会话 SID 和配置权限。"
        yield event.plain_result(message)

    @filter.command("猜干员语音", alias={"mrfz_quiz"})
    async def quiz(self, event: AstrMessageEvent):
        sid = event.unified_msg_origin
        await self._scan_if_needed()
        start = time.monotonic()
        if sid in self._quizzes and start - self._quizzes[sid][0] < 90:
            yield event.plain_result("本轮仍在进行，使用 /猜干员 名称 作答。")
            return
        if self._cooldown_remaining(event, "quiz", 10):
            yield event.plain_result("请稍候再开一轮。")
            return
        archives = [
            name for name in self.voice_mgr.voice_index if not name.endswith("皮肤")
        ]
        if not archives:
            yield event.plain_result("没有可供竞猜的本地语音。")
            return
        character = random.choice(archives)
        language = self.voice_mgr.choose_language(
            character, self.plugin_config.language_priority
        )
        voices = self.voice_mgr.get_available_voices(character, language)
        if not voices:
            yield event.plain_result("该档案没有可用的录音，请稍后重试。")
            return
        voice = random.choice(voices)
        item = {"character": character, "language": language, "voice": voice}
        record, _ = await self._playback(item, reveal=False)
        if not record:
            yield event.plain_result("录音不可用，请稍后重试。")
            return
        self._quizzes = {s: v for s, v in self._quizzes.items() if start - v[0] < 90}
        if sid in self._quizzes:
            yield event.plain_result("本轮仍在进行。")
            return
        self._quizzes[sid] = (
            time.monotonic(),
            self.voice_mgr._base_character(character),
        )
        yield event.plain_result(
            "听声音猜干员！90 秒内发送 /猜干员 名称，或 /揭晓干员。"
        )
        yield event.chain_result([record])

    @filter.command("猜干员")
    async def quiz_answer(self, event: AstrMessageEvent, answer: str):
        sid = event.unified_msg_origin
        game = self._quizzes.get(sid)
        if not game:
            yield event.plain_result("发送 /猜干员语音 开始一轮。")
            return
        stamp, correct = game
        if time.monotonic() - stamp >= 90:
            self._quizzes.pop(sid)
            yield event.plain_result(f"时间到！答案是 {correct}。")
        elif (
            self.voice_mgr.resolve_operator_alias(answer).casefold()
            == correct.casefold()
        ):
            self._quizzes.pop(sid)
            yield event.plain_result(f"猜对了！答案是 {correct}。")
        else:
            yield event.plain_result("还没猜中，继续试试。")

    @filter.command("揭晓干员")
    async def quiz_reveal(self, event: AstrMessageEvent):
        game = self._quizzes.pop(event.unified_msg_origin, None)
        yield event.plain_result(
            f"答案是 {game[1]}。" if game else "本会话没有进行中的竞猜。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("检查方舟语音更新")
    async def check_updates(self, event: AstrMessageEvent, character: str = ""):
        await self._scan_if_needed()
        yield event.plain_result("正在核对 PRTS 资源清单…")
        try:
            result = await self.voice_mgr.incremental_update(
                "" if character == "全部" else character, False
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        lines = [
            f"{r['character']} · 缺少 {r['missing']}，失败 {r['failed']}"
            for r in result["items"]
            if r["missing"] or r["failed"]
        ]
        yield event.plain_result("\n".join([result["message"], *lines[:30]]))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("补全方舟语音", alias={"更新方舟语音"})
    async def fill_updates(self, event: AstrMessageEvent, character: str):
        await self._scan_if_needed()
        yield event.plain_result("正在补全缺失语音，已有文件将保留…")
        try:
            result = await self.voice_mgr.incremental_update(
                "" if character == "全部" else character, True
            )
            yield event.plain_result(result["message"])
        except ValueError as exc:
            yield event.plain_result(str(exc))

    # ================== 指令处理 ==================

    @filter.command(
        "mrfz",
        alias={
            "播放明日方舟语音",
            "播放方舟语音",
        },
    )
    async def mrfz_handler(
        self,
        event: AstrMessageEvent,
        character: Optional[str] = None,
        voice: Optional[str] = None,
        lang: Optional[str] = None,
    ):
        """播放明日方舟角色语音。"""
        await self._scan_if_needed()

        # 未指定角色时随机选择
        if not character:
            playable_characters = []

            for name in self.voice_mgr.voice_index:
                parsed = self.voice_mgr._parse_character_reference(name)

                if parsed and not (parsed[1] and parsed[2] is None):
                    playable_characters.append(name)

            if not playable_characters:
                yield event.plain_result("本地暂无语音，请先使用 /mrfz_fetch 下载")
                return

            character = random.choice(playable_characters)

        character = character.strip()

        if not self.voice_mgr.validate_character(character):
            yield event.plain_result("角色名称不合法")
            return

        character, prompt = self._resolve_or_prompt(character)

        if prompt:
            yield event.plain_result(prompt)
            return

        # 检查角色是否存在
        if character not in self.voice_mgr.voice_index:
            all_names = list(self.voice_mgr.voice_index.keys())

            matches = difflib.get_close_matches(
                character,
                all_names,
                n=5,
                cutoff=constants.FUZZY_MATCH_THRESHOLD,
            )

            guessed_character = None

            if (
                len(matches) > 1
                and character not in self.voice_mgr.cached_operator_names()
            ):
                yield event.plain_result(
                    "本地有多个相近档案，请指定完整名称：" + "、".join(matches)
                )
                return
            if matches and character not in self.voice_mgr.cached_operator_names():
                guessed_character = matches[0]

                yield event.plain_result(
                    f"本地未找到「{character}」，"
                    f"猜测您是指「{guessed_character}」"
                    "...已自动切换。"
                )

                character, prompt = self._resolve_or_prompt(guessed_character)

                if prompt:
                    yield event.plain_result(prompt)
                    return

            if not guessed_character:
                if not self.plugin_config.auto_download:
                    yield event.plain_result(f"未找到角色 {character} (自动下载已关闭)")
                    return

                if not self.plugin_config.allow_public_auto_download and not event.is_admin():
                    yield event.plain_result(
                        f"未找到角色 {character} "
                        "（普通用户自动下载已关闭，请联系管理员下载）"
                    )
                    return

                yield event.plain_result(f"未找到 {character}，正在尝试从 PRTS 获取...")

                success, message = await self.voice_mgr.fetch_character_voices(
                    character,
                    self.plugin_config.auto_download_skin,
                    self.plugin_config.download_languages,
                )

                if not success:
                    yield event.plain_result(
                        f"获取失败: {message}{self._operator_hint(character)}"
                    )
                    return

                await self._scan_if_needed()

                character, prompt = self._resolve_or_prompt(character)

                if prompt:
                    yield event.plain_result(prompt)
                    return

                if character not in self.voice_mgr.voice_index:
                    yield event.plain_result("下载完成，但没有发现可播放的语音文件。")
                    return

        # 处理语言参数
        if lang:
            target_lang = self.voice_mgr.LANG_ALIAS.get(lang.strip().lower())

            if not target_lang:
                yield event.plain_result(f"不支持的语言参数: {lang}")
                return
        else:
            target_lang = self.voice_mgr.choose_language(
                character,
                self.plugin_config.language_priority,
                voice.strip() if voice else None,
            )

        if target_lang == "nodownload":
            yield event.plain_result("该角色没有符合当前语言配置的语音文件。")
            return

        if self.voice_mgr.needs_voice_resource_remap(character, target_lang):
            yield event.plain_result(
                f"检测到 {character} 的旧版语音缓存，正在校正资源编号..."
            )
            repaired, message = await self._repair_voice_mapping_if_needed(
                character,
                target_lang,
            )

            if not repaired:
                yield event.plain_result(f"旧版语音缓存校正失败: {message}")
                return

        # 根据实际文件列表选择语音
        if voice:
            voice = voice.strip()

        available_voices = self.voice_mgr.get_available_voices(
            character,
            target_lang,
        )

        if not available_voices:
            yield event.plain_result("该角色在所选语言下没有可播放的语音文件。")
            return

        if not voice:
            voice = random.choice(available_voices)
        elif voice not in (self.voice_mgr.VOICE_DESCRIPTIONS):
            yield event.plain_result(f"不支持的语音名称: {voice}")
            return

        record, text = await self._playback(
            {"character": character, "voice": voice, "language": target_lang}
        )
        if record:
            yield event.plain_result(
                f"播放 {character} · {voice}" + (f"\n{text}" if text else "")
            )
            yield event.chain_result([record])
        else:
            yield event.plain_result(f"文件未找到: {voice}")

    @filter.command(
        "mrfz_list",
        alias={"明日方舟语音列表"},
    )
    async def mrfz_list_handler(
        self,
        event: AstrMessageEvent,
    ):
        """生成并发送本地语音列表图片。"""
        yield event.plain_result("正在读取 PRTS 终端数据...")

        render_data = await self._get_list_render_data()

        try:
            img_path = await asyncio.to_thread(
                self.renderer.render_image,
                render_data,
                self.voice_mgr.VOICE_DESCRIPTIONS,
            )

            yield event.image_result(str(img_path))

        except Exception as exc:
            logger.error(
                f"渲染错误: {exc}",
                exc_info=True,
            )
            yield event.plain_result(f"终端渲染模块故障: {exc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "mrfz_alias",
        alias={"添加干员别称", "干员别称"},
    )
    async def mrfz_alias(
        self,
        event: AstrMessageEvent,
        alias: str,
        character: str,
    ):
        """添加干员别称，例如：/mrfz_alias 水陈 假日威龙陈。"""
        alias = alias.strip()
        character = character.strip()
        success, message = self.voice_mgr.add_operator_alias(alias, character)
        yield event.plain_result(message)

    @filter.command(
        "mrfz_alias_list",
        alias={"干员别称列表"},
    )
    async def mrfz_alias_list(
        self,
        event: AstrMessageEvent,
    ):
        """查看当前已加载的干员别称。"""
        aliases = self.voice_mgr.operator_aliases
        if not aliases:
            yield event.plain_result("当前没有配置干员别称")
            return
        lines = [f"{alias} -> {character}" for alias, character in sorted(aliases.items())]
        yield event.plain_result("干员别称列表：\n" + "\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "mrfz_bind",
        alias={
            "绑定语音",
            "语音绑定",
        },
    )
    async def mrfz_bind(
        self,
        event: AstrMessageEvent,
        trigger: str,
        character: str,
        voice: str,
        lang: Optional[str] = None,
    ):
        """将语音绑定到自定义触发词。"""
        remaining = self._cooldown_remaining(
            event,
            "bind",
            2.0,
        )

        if remaining > 0:
            yield event.plain_result(f"操作过于频繁，请 {remaining:.1f} 秒后重试")
            return

        trigger = trigger.strip()
        character = character.strip()

        if not self._valid_trigger(trigger):
            yield event.plain_result(
                f"触发词不能为空且不能超过 {constants.MAX_TRIGGER_LENGTH} 个字符"
            )
            return

        if not self.voice_mgr.validate_character(character):
            yield event.plain_result("角色名称不合法")
            return

        await self._scan_if_needed()

        character, prompt = self._resolve_or_prompt(character)

        if prompt:
            yield event.plain_result(prompt.replace("/mrfz ", "/mrfz_bind 触发词 ", 1))
            return

        if character not in self.voice_mgr.voice_index:
            yield event.plain_result("角色语音尚未下载，无法绑定")
            return

        lang_code = None

        if lang:
            lang_code = self.voice_mgr.LANG_ALIAS.get(lang.strip().lower())

            if not lang_code:
                yield event.plain_result("语言代码错误")
                return

        if voice not in (self.voice_mgr.VOICE_DESCRIPTIONS):
            yield event.plain_result("语音名称错误")
            return

        resolved_lang = lang_code or self.voice_mgr.choose_language(
            character,
            self.plugin_config.language_priority,
            voice,
        )

        if resolved_lang != "nodownload":
            repaired, message = await self._repair_voice_mapping_if_needed(
                character,
                resolved_lang,
            )

            if not repaired:
                yield event.plain_result(f"旧版语音缓存校正失败: {message}")
                return

        if resolved_lang == "nodownload" or not self.voice_mgr.get_voice_path(
            character,
            voice,
            resolved_lang,
        ):
            yield event.plain_result("对应的角色、语言或语音文件不存在，无法绑定")
            return

        marker = object()
        previous = self.custom_mappings.get(
            trigger,
            marker,
        )

        self.custom_mappings[trigger] = {
            "character": character,
            "voice": voice,
            "lang": lang_code,
        }

        if not self._save_custom_commands():
            if previous is marker:
                self.custom_mappings.pop(
                    trigger,
                    None,
                )
            else:
                self.custom_mappings[trigger] = previous

            yield event.plain_result("绑定失败：无法保存配置，请检查权限")
            return

        yield event.plain_result(f"绑定成功: 「{trigger}」 -> {character} {voice}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "mrfz_unbind",
        alias={
            "解绑语音",
            "语音解绑",
        },
    )
    async def mrfz_unbind(
        self,
        event: AstrMessageEvent,
        trigger: str,
    ):
        """解除自定义触发词绑定。"""
        remaining = self._cooldown_remaining(
            event,
            "unbind",
            2.0,
        )

        if remaining > 0:
            yield event.plain_result(f"操作过于频繁，请 {remaining:.1f} 秒后重试")
            return

        trigger = trigger.strip()

        if trigger not in self.custom_mappings:
            yield event.plain_result("未找到该触发词")
            return

        previous = self.custom_mappings.pop(trigger)

        if not self._save_custom_commands():
            self.custom_mappings[trigger] = previous

            yield event.plain_result("解绑失败：无法保存配置，请检查权限")
            return

        yield event.plain_result(f"已解绑: {trigger}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "mrfz_fetch",
        alias={
            "下载语音",
            "获取语音",
        },
    )
    async def mrfz_fetch(
        self,
        event: AstrMessageEvent,
        character: str,
    ):
        """从 PRTS Wiki 下载指定角色的语音。"""
        remaining = self._cooldown_remaining(
            event,
            "fetch",
            30.0,
        )

        if remaining > 0:
            yield event.plain_result(f"操作过于频繁，请 {remaining:.0f} 秒后重试")
            return

        character = character.strip()

        if not self.voice_mgr.validate_character(character):
            yield event.plain_result("角色名称不合法")
            return

        yield event.plain_result(f"开始获取 {character} 的语音文件...")

        success, message = await self.voice_mgr.fetch_character_voices(
            character,
            True,
            list(self.voice_mgr.LANGUAGE_MAP),
        )

        if success:
            await self._scan_if_needed()
        else:
            message += self._operator_hint(character)

        yield event.plain_result(message)

    @filter.command(
        "mrfz_help",
        alias={"明日方舟语音帮助"},
    )
    async def mrfz_help(
        self,
        event: AstrMessageEvent,
    ):
        """生成并发送帮助图片和语音索引图片。"""
        try:
            render_data = await self._get_list_render_data()

            # render_help 是异步函数，必须直接 await。
            # render_image 是同步函数，在线程中运行。
            help_img_path, list_img_path = await asyncio.gather(
                self.renderer.render_help(),
                asyncio.to_thread(
                    self.renderer.render_image,
                    render_data,
                    self.voice_mgr.VOICE_DESCRIPTIONS,
                ),
            )

            chain = [
                Plain(
                    "本地语音 · /方舟台词搜索 关键词、/播放台词 序号、/方舟收藏夹、/播放收藏、/猜干员语音\n"
                    "管理员 · /检查方舟语音更新、/补全方舟语音 干员、/本群语音开关 开或关\n"
                ),
                Image.fromFileSystem(str(help_img_path)),
                Image.fromFileSystem(str(list_img_path)),
            ]

            yield event.chain_result(chain)

        except FileNotFoundError as exc:
            logger.error(f"帮助图片文件未找到: {exc}")
            yield event.plain_result("帮助生成失败: 图片文件未找到")

        except PermissionError as exc:
            logger.error(f"无权限访问图片文件: {exc}")
            yield event.plain_result("帮助生成失败: 权限不足")

        except Exception as exc:
            logger.error(
                f"帮助图片生成失败: {exc}",
                exc_info=True,
            )
            yield event.plain_result(f"帮助生成失败: {exc}")

    async def terminate(self) -> None:
        """插件停用或重载时停止后台迁移与资源检查任务。"""
        voice_page = getattr(self, "voice_page", None)

        if voice_page is not None:
            await voice_page.terminate()

        for name in ("_routing_task", "_catalog_task", "_startup_task"):
            task = getattr(self, name, None)

            if task is None or task.done():
                continue

            task.cancel()

            try:
                await task
            except asyncio.CancelledError:
                pass
