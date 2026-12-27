from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
import aiohttp
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, NamedTuple, Optional
from uuid import uuid4

from astrbot.api import logger
from astrbot.api.web import (
    PluginUploadFile,
    error_response,
    file_response,
    json_response,
    request,
)

from PIL import Image as PILImage

from . import constants
from .config import ConfigConflict
from .data_source import wait_for_cleanup
from .library import persist_binding
from .prts import PRTSLookupError, PRTSNotFoundError, resolve_title


PLUGIN_NAME = constants.PLUGIN_NAME
PAGE_PREFIX = f"/{PLUGIN_NAME}/page"


class _ArchiveSnapshot(NamedTuple):
    generation: int
    archives: list[dict]
    total_bytes: int
    wav_files: int


class VoicePageManager:
    """AstrBot Plugin Page backend for safe voice archive management."""

    MAX_PREVIEW_BYTES = constants.MAX_PREVIEW_BYTES
    MAX_UPLOAD_BYTES = constants.MAX_UPLOAD_BYTES
    MAX_IMPORT_BYTES = constants.MAX_IMPORT_BYTES
    MAX_IMPORT_MEMBERS = constants.MAX_IMPORT_MEMBERS
    MAX_AUDIT_ITEMS = constants.MAX_AUDIT_ITEMS
    MAX_TASK_ITEMS = constants.MAX_TASK_ITEMS
    MAX_OPERATION_PREVIEWS = constants.MAX_OPERATION_PREVIEWS
    OPERATION_PREVIEW_TTL = constants.OPERATION_PREVIEW_TTL
    _TRASH_ID_RE = re.compile(r"^[0-9a-f]{32}$")
    _PREVIEW_ID_RE = re.compile(r"^[0-9a-f]{32}$")

    def __init__(
        self,
        *,
        context,
        voice_mgr,
        custom_mappings: Dict[str, dict],
        save_custom_commands: Callable[[], bool],
        scan_callback: Callable[[bool], Awaitable[None]],
        valid_trigger: Callable[[object], bool],
        default_download_langs: str | list[str],
        default_download_skin: bool,
        config_store,
        apply_config: Callable[[Any], None],
        page_style: str = "modern",
    ) -> None:
        self.context = context
        self.voice_mgr = voice_mgr
        self.custom_mappings = custom_mappings
        self.save_custom_commands = save_custom_commands
        self.scan_callback = scan_callback
        self.valid_trigger = valid_trigger
        self.default_download_langs = constants.normalize_languages(default_download_langs)
        self.default_download_skin = bool(default_download_skin)
        self.page_style = "classic" if page_style == "classic" else "modern"
        self.config_store = config_store
        self.apply_config = apply_config
        self._config_lock = asyncio.Lock()

        self.data_dir = Path(self.voice_mgr.data_dir)
        self.voices_dir = Path(self.voice_mgr.voices_dir)
        self.page_dir = self.data_dir / "page_manager"
        self.trash_dir = self.page_dir / "trash"
        self.backup_dir = self.page_dir / "backups"
        self.export_dir = self.page_dir / "exports"
        self.upload_dir = self.page_dir / "uploads"
        self.preview_dir = self.page_dir / "previews"
        self.avatar_thumb_dir = self.page_dir / "avatar_thumbs"
        self.audit_file = self.page_dir / "audit.jsonl"
        self.integrity_file = self.page_dir / "integrity_report.json"

        for directory in (
            self.page_dir,
            self.trash_dir,
            self.backup_dir,
            self.export_dir,
            self.upload_dir,
            self.preview_dir,
            self.avatar_thumb_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self._mutation_lock = self.voice_mgr.mutation_lock
        self._audit_lock = asyncio.Lock()
        self._fetch_semaphore = asyncio.Semaphore(2)
        self._preview_cleanup_lock = threading.Lock()
        self._tasks: Dict[str, dict] = {}
        self._task_handles: Dict[str, asyncio.Task] = {}
        self._cancelling: set[asyncio.Task] = set()
        self._closing = False
        self._task_runners = {}
        self._duplicate_lock = asyncio.Lock()
        self._operation_previews: Dict[str, dict] = {}
        self._latest_integrity: dict = self._load_integrity_report()
        self._archive_cache: Optional[_ArchiveSnapshot] = None
        self._archive_task: Optional[asyncio.Task] = None
        self._audit_lines = self._count_audit_lines()
        self._last_page_cleanup = time.monotonic()
        self._cleanup_operation_previews(remove_orphans=True)
        self._cleanup_orphan_uploads()
        self._cleanup_expired_page_data()
        self._register_routes()

    def _register_routes(self) -> None:
        routes = [
            ("/ui", self.ui, ["GET"], "Voice page UI preferences"),
            ("/appearance", self.appearance, ["GET", "POST"], "Dashboard appearance"),
            ("/config", self.read_config, ["GET"], "Read plugin configuration"),
            ("/config", self.save_config, ["POST"], "Save plugin configuration"),
            ("/overview", self.overview, ["GET"], "Voice archive overview"),
            ("/archives", self.archives, ["GET"], "List voice archives"),
            ("/archive", self.archive_detail, ["GET"], "Voice archive details"),
            ("/audio", self.audio_preview, ["GET"], "Preview a voice file"),
            ("/export", self.export_archive, ["GET"], "Export voice files"),
            (
                "/replace/<token>",
                self.replace_voice,
                ["POST"],
                "Replace one voice file",
            ),
            (
                "/import/preview/<token>",
                self.preview_import,
                ["POST"],
                "Preview a voice ZIP import",
            ),
            (
                "/import/commit",
                self.commit_import,
                ["POST"],
                "Commit a previewed voice ZIP import",
            ),
            ("/remove", self.remove_voice, ["POST"], "Move a voice to trash"),
            (
                "/remove/batch/preview",
                self.preview_batch_remove,
                ["POST"],
                "Preview moving voice files to trash",
            ),
            (
                "/remove/batch",
                self.batch_remove,
                ["POST"],
                "Move previewed voice files to trash",
            ),
            ("/trash", self.trash_items, ["GET"], "List recoverable files"),
            ("/restore", self.restore_voice, ["POST"], "Restore a trashed voice"),
            ("/purge", self.purge_voice, ["POST"], "Permanently delete trash"),
            (
                "/fetch/preview",
                self.preview_fetch,
                ["POST"],
                "Preview a PRTS download task",
            ),
            ("/fetch", self.start_fetch, ["POST"], "Start a PRTS download task"),
            (
                "/preview/discard",
                self.discard_preview,
                ["POST"],
                "Discard a pending operation preview",
            ),
            ("/tasks", self.tasks, ["GET"], "List Page background tasks"),
            (
                "/task/cancel",
                self.cancel_task,
                ["POST"],
                "Cancel a Page background task",
            ),
            ("/rescan", self.rescan, ["POST"], "Rebuild the voice index"),
            (
                "/integrity",
                self.integrity,
                ["GET", "POST"],
                "Run or read an integrity check",
            ),
            ("/search", self.search, ["GET"], "Search installed dialogue"),
            (
                "/library",
                self.library,
                ["GET", "POST"],
                "Read or save playlists and pools",
            ),
            ("/duplicates", self.duplicates, ["GET"], "Find byte-identical recordings"),
            ("/updates", self.updates, ["POST"], "Check or fill missing voice slots"),
            ("/task/retry", self.retry_task, ["POST"], "Retry an interrupted download"),
            ("/bindings", self.bindings, ["GET"], "List custom voice bindings"),
            (
                "/bindings/save",
                self.save_binding,
                ["POST"],
                "Create or update a voice binding",
            ),
            (
                "/bindings/remove",
                self.remove_binding,
                ["POST"],
                "Remove a voice binding",
            ),
            ("/aliases", self.aliases, ["GET"], "List operator aliases"),
            (
                "/aliases/save",
                self.save_alias,
                ["POST"],
                "Create or update an operator alias",
            ),
            (
                "/aliases/remove",
                self.remove_alias,
                ["POST"],
                "Remove an operator alias",
            ),
            ("/audit", self.audit, ["GET"], "Read Page audit records"),
            ("/operators", self.operators, ["GET"], "List PRTS operators"),
            ("/avatars", self.avatars, ["GET"], "Operator avatar thumbnails"),
            ("/voice-text", self.voice_text, ["GET"], "Voice lines from PRTS"),
        ]

        for suffix, handler, methods, description in routes:
            self.context.register_web_api(
                f"{PAGE_PREFIX}{suffix}",
                handler,
                methods,
                description,
            )

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _safe_filename(value: str, fallback: str = "voice") -> str:
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value)).strip(" .")
        return (value[:100] or fallback).strip()

    @staticmethod
    def _encode_token(payload: dict) -> str:
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_token(token: str) -> dict:
        if not isinstance(token, str) or not token or len(token) > 1200:
            raise ValueError("无效的上传目标")

        try:
            padding = "=" * (-len(token) % 4)
            payload = json.loads(
                base64.urlsafe_b64decode(token + padding).decode("utf-8")
            )
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("无效的上传目标") from exc

        if not isinstance(payload, dict):
            raise ValueError("无效的上传目标")

        return payload

    @staticmethod
    def _path_signature(path: Path) -> Optional[tuple[int, int]]:
        try:
            stat = path.stat()
        except OSError:
            return None

        if not path.is_file():
            return None

        return stat.st_size, stat.st_mtime_ns

    @staticmethod
    def _files_equal(first: Path, second: Path) -> bool:
        try:
            if first.stat().st_size != second.stat().st_size:
                return False

            with first.open("rb") as first_file, second.open("rb") as second_file:
                while True:
                    first_chunk = first_file.read(1024 * 1024)
                    second_chunk = second_file.read(1024 * 1024)

                    if first_chunk != second_chunk:
                        return False

                    if not first_chunk:
                        return True

        except OSError:
            return False

    def _cleanup_operation_previews(self, *, remove_orphans: bool = False) -> None:
        with self._preview_cleanup_lock:
            now = time.time()
            expired = [
                preview_id
                for preview_id, record in self._operation_previews.items()
                if float(record.get("expiresEpoch", 0)) <= now
            ]

            for preview_id in expired:
                record = self._operation_previews.pop(preview_id, None)
                self._remove_preview_staging(record)

            excess = len(self._operation_previews) - self.MAX_OPERATION_PREVIEWS
            if excess > 0:
                oldest = sorted(self._operation_previews,
                                key=lambda key: self._operation_previews[key]["createdEpoch"])
                for preview_id in oldest[:excess]:
                    self._remove_preview_staging(self._operation_previews.pop(preview_id))

        if remove_orphans:
            active_staging = {
                Path(record["stagingDir"]).resolve()
                for record in self._operation_previews.values()
                if record.get("stagingDir")
            }

            try:
                paths = list(self.preview_dir.iterdir())
            except OSError:
                paths = []

            for path in paths:
                try:
                    if path.resolve() not in active_staging and not (path / "recovery.json").exists():
                        shutil.rmtree(path)
                except OSError:
                    continue

    def _cleanup_orphan_uploads(self) -> None:
        """清理超过 1 小时的孤儿临时文件，防止进程崩溃导致的泄漏。"""
        cutoff = time.time() - constants.ORPHAN_UPLOAD_TTL
        try:
            for path in self.upload_dir.iterdir():
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    def _cleanup_expired_page_data(self) -> None:
        """删除超过保留期的覆盖备份和回收站条目；导入回滚仍引用的备份保留。"""
        cutoff = time.time() - constants.PAGE_RETENTION_SECONDS
        referenced = set()

        try:
            recoveries = list(self.preview_dir.glob("*/recovery.json"))
        except OSError:
            recoveries = []

        for recovery in recoveries:
            for item in (self.voice_mgr._read_json_file(recovery) or {}).get("files", []):
                backup = item.get("backup") if isinstance(item, dict) else None

                try:
                    referenced.add(Path(str(backup)).relative_to(self.backup_dir).parts[0])
                except (ValueError, IndexError):
                    continue

        for root, keep, pattern in (
            (self.backup_dir, referenced, None),
            (self.trash_dir, set(), self._TRASH_ID_RE),
        ):
            try:
                with os.scandir(root) as entries:
                    children = list(entries)
            except OSError:
                continue

            for entry in children:
                try:
                    if (
                        entry.name in keep
                        or (pattern is not None and not pattern.fullmatch(entry.name))
                        or entry.is_symlink()
                        or not entry.is_dir(follow_symlinks=False)
                        or entry.stat(follow_symlinks=False).st_mtime >= cutoff
                    ):
                        continue

                    shutil.rmtree(entry.path)
                except OSError as exc:
                    logger.debug(f"清理过期管理页数据失败 {entry.path}: {exc}")

    async def _maybe_cleanup_page_data(self) -> None:
        """每小时最多清理一次，由审计写入顺带触发。"""
        now = time.monotonic()

        if now - self._last_page_cleanup < 3600:
            return

        self._last_page_cleanup = now
        await asyncio.to_thread(self._cleanup_expired_page_data)

    def _remove_preview_staging(self, record: Optional[dict]) -> None:
        if not record or not record.get("stagingDir"):
            return

        path = Path(record["stagingDir"])

        try:
            if (self._path_within(path, self.preview_dir) and path != self.preview_dir
                    and not (path / "recovery.json").exists()):
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass

    def _issue_operation_preview(
        self,
        *,
        action: str,
        payload: dict,
        summary: dict,
        staging_dir: Optional[Path] = None,
        preview_id: Optional[str] = None,
    ) -> dict:
        self._cleanup_operation_previews()
        preview_id = preview_id or uuid4().hex

        if not self._PREVIEW_ID_RE.fullmatch(preview_id):
            raise ValueError("无法创建操作预览")

        now = time.time()
        expires_epoch = now + self.OPERATION_PREVIEW_TTL
        record = {
            "id": preview_id,
            "action": action,
            "username": request.username or "dashboard",
            "createdEpoch": now,
            "expiresEpoch": expires_epoch,
            "payload": payload,
            "summary": summary,
            "stagingDir": str(staging_dir) if staging_dir else None,
        }
        self._operation_previews[preview_id] = record
        self._cleanup_operation_previews()

        return {
            **summary,
            "previewToken": preview_id,
            "expiresAt": datetime.fromtimestamp(
                expires_epoch,
                timezone.utc,
            ).isoformat(timespec="seconds"),
        }

    def _take_operation_preview(self, token: Any, action: str) -> dict:
        self._cleanup_operation_previews()
        token = str(token or "")

        if not self._PREVIEW_ID_RE.fullmatch(token):
            raise ValueError("操作预览无效或已过期，请重新预览")

        record = self._operation_previews.pop(token, None)

        if (
            record is None
            or record.get("action") != action
            or record.get("username") != (request.username or "dashboard")
        ):
            self._remove_preview_staging(record)
            raise ValueError("操作预览无效或已过期，请重新预览")

        return record

    async def discard_preview(self):
        payload = await request.json(default={})
        token = payload.get("previewToken") if isinstance(payload, dict) else None
        token = str(token or "")

        if not self._PREVIEW_ID_RE.fullmatch(token):
            return json_response({"discarded": False})

        record = self._operation_previews.get(token)

        if record and record.get("username") == (request.username or "dashboard"):
            self._operation_previews.pop(token, None)
            self._remove_preview_staging(record)
            return json_response({"discarded": True})

        return json_response({"discarded": False})

    def _path_within(self, path: Path, root: Path) -> bool:
        return bool(self.voice_mgr._path_is_within(path, root))

    def _canonical_character(self, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("缺少档案名称")

        resolved, options = self.voice_mgr.resolve_character_reference(value.strip())

        if resolved:
            return resolved

        if options:
            raise ValueError("皮肤名称不明确，请从档案列表重新选择")

        raise ValueError("未找到该语音档案")

    def _skin_package(
        self,
        character: str,
    ) -> tuple[str, str, str, str]:
        parsed = self.voice_mgr._parse_character_reference(character)

        if not parsed or not parsed[1]:
            raise ValueError("目标不是皮肤语音档案")

        base, _, selector = parsed

        package = self.voice_mgr.skin_package(base, selector)
        if package and self.voice_mgr._is_safe_component(
            package.directory, self.voice_mgr.MAX_SKIN_ID_LENGTH,
        ):
            return base, package.resource_id, package.name, package.directory

        raise ValueError("皮肤语音档案已失效，请重新扫描")

    def _own_voice_dir(
        self,
        character: str,
        language: str,
    ) -> Path:
        """档案在某语言下的语音目录，已确认位于语音树内。"""
        if language not in self.voice_mgr.LANGUAGE_MAP:
            raise ValueError("语言代码无效")

        parsed = self.voice_mgr._parse_character_reference(character)

        if not parsed:
            raise ValueError("档案名称无效")

        base, is_skin, _ = parsed
        character_root = self.voice_mgr._safe_path(self.voices_dir, base)

        if character_root is None:
            raise ValueError("档案路径无效")

        if is_skin:
            _, _, _, directory = self._skin_package(character)
            target = self.voice_mgr._safe_path(
                character_root,
                "skin",
                directory,
                language,
            )
        else:
            target = self.voice_mgr._safe_path(character_root, language)

        if target is None or not self._path_within(target, self.voices_dir):
            raise ValueError("档案路径越界")

        return target

    def _own_voice_path(
        self,
        character: str,
        language: str,
        voice: str,
    ) -> Path:
        if voice not in self.voice_mgr.VOICE_DESCRIPTIONS:
            raise ValueError("语音类型无效")

        # 写入、回收都以这个路径为目标，文件本身也要确认没有借符号链接指到树外。
        target = self.voice_mgr._safe_path(
            self._own_voice_dir(character, language),
            f"{voice}.wav",
        )

        if target is None or not self._path_within(target, self.voices_dir):
            raise ValueError("档案路径越界")

        return target

    def _fallback_voice_path(
        self,
        character: str,
        language: str,
        voice: str,
    ) -> Optional[Path]:
        parsed = self.voice_mgr._parse_character_reference(character)

        if not parsed or not parsed[1]:
            return None

        candidate = self.voice_mgr._safe_path(
            self.voices_dir,
            parsed[0],
            language,
            f"{voice}.wav",
        )

        if candidate is None or not self._path_within(candidate, self.voices_dir):
            return None

        return candidate

    @staticmethod
    def _stat_metadata(stat: os.stat_result) -> dict:
        return {
            "bytes": stat.st_size,
            "updatedAt": datetime.fromtimestamp(
                stat.st_mtime,
                timezone.utc,
            ).isoformat(timespec="seconds"),
        }

    def _wav_entries(
        self,
        directory: Optional[Path],
    ) -> dict[str, tuple[Path, os.stat_result, bool]]:
        """目录下名称合法的 WAV：{语音: (路径, stat, 是否有效)}。

        调用方已确认目录位于语音树内；条目来自 scandir 且不跟随符号链接，
        因此不必逐个 resolve()。有效性按 (大小, 修改时间) 复用扫描时的校验结果。
        """
        result = {}

        if directory is None:
            return result

        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name, suffix = os.path.splitext(entry.name)

                    try:
                        if (
                            suffix.lower() == ".wav"
                            and name in self.voice_mgr.VOICE_DESCRIPTIONS
                            and not entry.is_symlink()
                            and entry.is_file(follow_symlinks=False)
                        ):
                            result[name] = (
                                Path(entry.path),
                                entry.stat(follow_symlinks=False),
                                self.voice_mgr._is_valid_wav_entry(entry),
                            )
                    except OSError:
                        continue
        except OSError:
            pass

        return result

    def _voice_statuses(
        self,
        character: str,
        language: str,
    ) -> list[tuple[dict, Optional[Path]]]:
        """档案在某语言下每条语音的状态，附带可读取的文件路径（缺失或损坏时为 None）。"""
        own = self._wav_entries(self._own_voice_dir(character, language))
        fallback = {}
        parsed = self.voice_mgr._parse_character_reference(character)

        if parsed and parsed[1]:
            fallback_dir = self.voice_mgr._safe_path(self.voices_dir, parsed[0], language)

            if fallback_dir is not None and self._path_within(fallback_dir, self.voices_dir):
                fallback = self._wav_entries(fallback_dir)

        result = []

        for voice in self.voice_mgr.VOICE_DESCRIPTIONS:
            item = {"voice": voice, "replaceable": True}

            if voice in own:
                path, stat, valid = own[voice]
                item.update(
                    status="own" if valid else "damaged",
                    source="当前档案" if valid else "当前档案（损坏）",
                    deletable=True,
                    **self._stat_metadata(stat),
                )
                result.append((item, path if valid else None))
            elif voice in fallback and fallback[voice][2]:
                path, stat, _ = fallback[voice]
                item.update(
                    status="fallback",
                    source="基础语音回退",
                    deletable=False,
                    **self._stat_metadata(stat),
                )
                result.append((item, path))
            else:
                item.update(
                    status="missing",
                    source="缺失",
                    deletable=False,
                    bytes=0,
                    updatedAt=None,
                )
                result.append((item, None))

        return result

    def _archive_summary(
        self,
        character: str,
        *,
        resource_id: Optional[str] = None,
        disk_stats: Optional[dict[Path, tuple[int, float]]] = None,
    ) -> dict:
        parsed = self.voice_mgr._parse_character_reference(character)

        if not parsed:
            raise ValueError("档案名称无效")

        base, is_skin, _ = parsed
        skin_name = None
        own_voice_count = 0
        total_bytes = 0
        latest_mtime = 0.0

        if is_skin:
            base, resource_id, skin_name, directory = self._skin_package(character)
            package = self.voice_mgr.skin_voice_index.get(base, {}).get(
                resource_id,
                {},
            )
            archive_root = self.voice_mgr._safe_path(
                self.voices_dir,
                base,
                "skin",
                directory,
            )
        else:
            package = self.voice_mgr.voice_files.get(character, {})
            archive_root = self.voice_mgr._safe_path(self.voices_dir, base)

        for voices in package.values():
            own_voice_count += len(voices)

        if disk_stats is not None:
            total_bytes, latest_mtime = disk_stats.get(archive_root, (0, 0.0))
        elif archive_root is not None and archive_root.is_dir():
            if is_skin:
                roots = [(archive_root, 2)]
            else:
                roots = [
                    (archive_root / language, 0)
                    for language in self.voice_mgr.LANGUAGE_MAP
                ]

            for root, depth in roots:
                for _, _, size, mtime in self._iter_wav_stats(root, depth):
                    total_bytes += size
                    latest_mtime = max(latest_mtime, mtime)

        languages = list(self.voice_mgr.voice_index.get(character, []))
        playable_voice_count = sum(
            len(self.voice_mgr.get_available_voices(character, language))
            for language in languages
        )

        return {
            "id": self._encode_token({"character": character}),
            "character": character,
            "base": base,
            "kind": "skin" if is_skin else "operator",
            "skinName": skin_name,
            "resourceId": resource_id,
            "languages": languages,
            "languageNames": [
                self.voice_mgr.LANGUAGE_MAP[language]["name"]
                for language in languages
                if language in self.voice_mgr.LANGUAGE_MAP
            ],
            "ownVoiceCount": own_voice_count,
            "playableVoiceCount": playable_voice_count,
            "bytes": total_bytes,
            "updatedAt": (
                datetime.fromtimestamp(
                    latest_mtime,
                    timezone.utc,
                ).isoformat(timespec="seconds")
                if latest_mtime
                else None
            ),
        }

    @staticmethod
    def _iter_wav_stats(directory: Path, depth: int, voice_root: Optional[Path] = None):
        """按目录汇总直接包含的 WAV（包括损坏文件），不保留逐文件 stat。

        全库统计到第四层；皮肤包原有的档案统计还覆盖包内第二层（第五层）。
        """
        if voice_root is not None and directory.parent.parent == voice_root:
            if os.path.normcase(directory.name) == "skin":
                depth += 1
        count = size = 0
        latest = 0.0
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth > 0:
                                yield from VoicePageManager._iter_wav_stats(
                                    Path(entry.path),
                                    depth - 1,
                                    voice_root,
                                )
                        elif entry.name.lower().endswith(".wav") and entry.is_file(
                            follow_symlinks=False
                        ):
                            stat = entry.stat(follow_symlinks=False)
                            count += 1
                            size += stat.st_size
                            latest = max(latest, stat.st_mtime)
                    except OSError:
                        continue
        except OSError:
            pass
        if count:
            yield directory, count, size, latest

    def _scan_archive_storage(self):
        """一次遍历同时计算全局总量与档案大小，未知目录仍计入全局。"""
        disk_stats = {}
        total_bytes = wav_files = 0
        for directory, count, size, mtime in self._iter_wav_stats(
            self.voices_dir, 4, self.voices_dir
        ):
            parts = directory.relative_to(self.voices_dir).parts
            if len(parts) <= 4:
                total_bytes += size
                wav_files += count
            if len(parts) == 2 and os.path.normcase(parts[1]) in self.voice_mgr.LANGUAGE_MAP:
                root = directory.parent
            elif len(parts) >= 3 and os.path.normcase(parts[1]) == "skin":
                root = self.voices_dir.joinpath(*parts[:3])
            else:
                continue
            previous, latest = disk_stats.get(root, (0, 0.0))
            disk_stats[root] = (previous + size, max(latest, mtime))
        return disk_stats, total_bytes, wav_files

    def _build_all_archives(self, disk_stats: dict[Path, tuple[int, float]]) -> list[dict]:
        result = []

        for character in sorted(self.voice_mgr.voice_files):
            parsed = self.voice_mgr._parse_character_reference(character)

            if not parsed or parsed[1]:
                continue

            result.append(self._archive_summary(character, disk_stats=disk_stats))

        for base in sorted(self.voice_mgr.skin_voice_index):
            for resource_id in sorted(self.voice_mgr.skin_voice_index[base]):
                reference = self.voice_mgr._skin_reference(base, resource_id)

                if not reference:
                    continue

                result.append(
                    self._archive_summary(
                        reference,
                        resource_id=resource_id,
                        disk_stats=disk_stats,
                    )
                )

        return result

    def _load_archive_snapshot(self) -> _ArchiveSnapshot:
        """只在发布前与索引扫描同步；遍历目录和解析路径不占用文件锁。"""
        while not self._closing:
            generation = self.voice_mgr.scan_generation
            cached = self._archive_cache
            if cached is not None and cached.generation == generation:
                return cached
            disk_stats, total_bytes, wav_files = self._scan_archive_storage()
            if self._closing or generation != self.voice_mgr.scan_generation:
                continue
            try:
                archives = self._build_all_archives(disk_stats)
            except (KeyError, ValueError):
                # 建表期间另一线程可能替换了索引，导致旧皮肤引用失效。
                with self.voice_mgr.file_lock:
                    if generation != self.voice_mgr.scan_generation:
                        continue
                raise
            with self.voice_mgr.file_lock:
                if generation == self.voice_mgr.scan_generation and not self._closing:
                    self._archive_cache = _ArchiveSnapshot(
                        generation, archives, total_bytes, wav_files
                    )
                    return self._archive_cache
        raise asyncio.CancelledError

    def _all_archives(self) -> list[dict]:
        """同步读取；页面请求使用 _archive_snapshot，避免阻塞事件循环。"""
        return self._load_archive_snapshot().archives

    def _archive_done(self, task: asyncio.Task) -> None:
        if self._archive_task is task:
            self._archive_task = None
        if not task.cancelled():
            task.exception()  # 即使所有请求均已断开，也收回工作任务的异常。

    async def _archive_snapshot(self) -> _ArchiveSnapshot:
        while not self._closing:
            cached = self._archive_cache
            if cached is not None and cached.generation == self.voice_mgr.scan_generation:
                return cached
            if self._archive_task is None or self._archive_task.done():
                self._archive_task = asyncio.create_task(
                    asyncio.to_thread(self._load_archive_snapshot)
                )
                self._archive_task.add_done_callback(self._archive_done)
            # 请求取消不影响同代的其他读者；唤醒后重新核对代次。
            await asyncio.shield(self._archive_task)
        raise asyncio.CancelledError

    async def _close_archive_snapshot(self) -> None:
        self._closing = True
        try:
            if self._archive_task is not None:
                await wait_for_cleanup(
                    asyncio.gather(self._archive_task, return_exceptions=True)
                )
        finally:
            self._archive_cache = None

    def _storage_stats(self, snapshot: Optional[_ArchiveSnapshot] = None) -> dict:
        snapshot = snapshot or self._load_archive_snapshot()
        return {
            "bytes": snapshot.total_bytes,
            "wavFiles": snapshot.wav_files,
            "trashItems": self._count_trash_items(),
        }

    async def _audit(
        self,
        action: str,
        target: str,
        *,
        details: Optional[dict] = None,
        username: Optional[str] = None,
    ) -> None:
        entry = {
            "id": uuid4().hex,
            "time": self._utc_now(),
            "username": username or request.username or "dashboard",
            "action": action,
            "target": target,
            "details": details or {},
        }

        async with self._audit_lock:
            try:
                with self.audit_file.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())

                self._audit_lines += 1

                if self._audit_lines > constants.MAX_AUDIT_LINES:
                    self._trim_audit()
            except OSError as exc:
                logger.warning(f"写入语音管理审计日志失败: {exc}")

        await self._maybe_cleanup_page_data()

    def _count_audit_lines(self) -> int:
        try:
            with self.audit_file.open("rb") as handle:
                return sum(1 for _ in handle)
        except OSError:
            return 0

    def _trim_audit(self) -> None:
        """只保留最近 MAX_AUDIT_ITEMS 条审计记录。"""
        with self.audit_file.open("r", encoding="utf-8") as handle:
            lines = deque(handle, maxlen=self.MAX_AUDIT_ITEMS)

        self.voice_mgr._atomic_write_bytes(self.audit_file, "".join(lines).encode("utf-8"))
        self._audit_lines = len(lines)

    def _read_audit(self, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), self.MAX_AUDIT_ITEMS))

        if not self.audit_file.is_file():
            return []

        records = []

        try:
            with self.audit_file.open("r", encoding="utf-8") as handle:
                lines = deque(handle, maxlen=limit)
        except OSError:
            return []

        for line in reversed(lines):
            try:
                item = json.loads(line)

                if isinstance(item, dict):
                    records.append(item)
            except json.JSONDecodeError:
                continue

        return records

    def _load_integrity_report(self) -> dict:
        if not self.integrity_file.is_file():
            return {}

        try:
            with self.integrity_file.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            return payload if isinstance(payload, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    async def overview(self):
        await self.scan_callback(False)
        snapshot = await self._archive_snapshot()
        archives = snapshot.archives
        storage = await asyncio.to_thread(self._storage_stats, snapshot)
        operators = sum(item["kind"] == "operator" for item in archives)
        skins = sum(item["kind"] == "skin" for item in archives)
        languages = sorted(
            {
                language
                for item in archives
                for language in item.get("languages", [])
            }
        )
        return json_response(
            {
                "version": constants.PLUGIN_VERSION,
                "operators": operators,
                "skins": skins,
                "languages": languages,
                "languageCount": len(languages),
                "voiceTypes": len(self.voice_mgr.VOICE_DESCRIPTIONS),
                "bindings": len(self.custom_mappings),
                "storage": storage,
                "runningTasks": sum(
                    item.get("status") in {"queued", "running"}
                    for item in self._tasks.values()
                ),
                "integrity": self._latest_integrity,
                "recentAudit": await asyncio.to_thread(self._read_audit, 8),
            }
        )

    async def appearance(self):
        """Read or save the signed-in user's dashboard color preference.

        Returns:
            The effective mode, or an authentication, input or storage error.
        """
        if not request.username:
            return error_response("请从已登录的管理面板打开。", status_code=403)
        user = hashlib.sha256(request.username.encode("utf-8")).hexdigest()
        path = self.page_dir / f"page-appearance-{user}.txt"
        modes = ("auto", "light", "dark")
        try:
            if path.is_symlink():
                raise OSError("Invalid preference path")
            if request.method == "POST":
                payload = await request.json(default={})
                mode = payload.get("mode") if isinstance(payload, dict) else None
                if mode not in modes:
                    return error_response("外观模式无效。", status_code=400)
                temp = path.with_suffix(f".{uuid4().hex}.tmp")
                try:
                    with temp.open("x", encoding="ascii") as handle:
                        handle.write(mode)
                    temp.replace(path)
                finally:
                    temp.unlink(missing_ok=True)
            else:
                try:
                    with path.open("rb") as handle:
                        mode = handle.read(6).decode("ascii", errors="replace")
                except FileNotFoundError:
                    mode = "auto"
        except OSError:
            return error_response("无法读取或保存外观偏好。", status_code=500)
        return json_response({"mode": mode if mode in modes else "auto"})

    async def ui(self):
        return json_response({"style": self.page_style})

    async def read_config(self):
        return json_response(await asyncio.to_thread(self.config_store.snapshot))

    async def save_config(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式无效", status_code=400)
        async with self._config_lock:
            try:
                # 保存和运行时更新作为一个不可中断的提交，断开请求仍完成生效。
                async def commit():
                    candidate = await asyncio.to_thread(self.config_store.save, payload.get("config"), payload.get("revision"))
                    self.apply_config(candidate)
                    return self.config_store.snapshot()
                worker = asyncio.create_task(commit())
                try:
                    saved = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                    worker.result()
                    raise
            except ConfigConflict as exc:
                return error_response(str(exc), status_code=409)
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
            except OSError as exc:
                logger.warning(f"插件配置保存失败: {exc}")
                return error_response("配置未能保存，请检查配置文件权限后重试", status_code=500)
        return json_response(saved)

    async def archives(self):
        await self.scan_callback(False)
        query = str(request.query.get("q", "")).strip().casefold()
        kind = str(request.query.get("kind", "all")).strip()
        language = str(request.query.get("language", "all")).strip()
        items = (await self._archive_snapshot()).archives

        if query:
            items = [
                item
                for item in items
                if query
                in " ".join(
                    [
                        item["character"],
                        item["base"],
                        item.get("skinName") or "",
                    ]
                ).casefold()
            ]

        if kind in {"operator", "skin"}:
            items = [item for item in items if item["kind"] == kind]

        if language in self.voice_mgr.LANGUAGE_MAP:
            items = [
                item for item in items if language in item.get("languages", [])
            ]

        return json_response(
            {
                "items": items,
                "total": len(items),
                "languages": [
                    {
                        "code": code,
                        "name": info["name"],
                    }
                    for code, info in self.voice_mgr.LANGUAGE_MAP.items()
                ],
            }
        )

    async def archive_detail(self):
        await self.scan_callback(False)

        try:
            character = self._canonical_character(request.query.get("character"))
        except ValueError as exc:
            return error_response(str(exc), status_code=404)

        languages = list(self.voice_mgr.voice_index.get(character, []))
        requested_language = str(request.query.get("language", "")).strip().lower()
        language = (
            requested_language
            if requested_language in self.voice_mgr.LANGUAGE_MAP
            else (languages[0] if languages else "cn")
        )
        summary = self._archive_summary(character)

        try:
            voices = [item for item, _ in self._voice_statuses(character, language)]
        except ValueError as exc:
            return error_response(str(exc), status_code=404)

        for item in voices:
            item["replaceToken"] = self._encode_token(
                {
                    "character": character,
                    "language": language,
                    "voice": item["voice"],
                }
            )

        import_token = (
            self._encode_token(
                {
                    "character": character,
                    "language": language,
                }
            )
            if language
            else None
        )
        return json_response(
            {
                **summary,
                "language": language,
                "availableLanguages": languages,
                "voices": voices,
                "importToken": import_token,
                "voiceTypeCount": len(self.voice_mgr.VOICE_DESCRIPTIONS),
            }
        )

    async def audio_preview(self):
        try:
            character = self._canonical_character(request.query.get("character"))
            language = str(request.query.get("language", "")).strip().lower()
            voice = str(request.query.get("voice", "")).strip()
            path = self.voice_mgr.get_voice_path(character, voice, language)

            if path is None:
                raise ValueError("语音文件不存在")

            size = path.stat().st_size

            if size > self.MAX_PREVIEW_BYTES:
                return error_response(
                    "文件过大，无法在线预览，请直接下载",
                    status_code=413,
                )

            encoded = await asyncio.to_thread(
                lambda: base64.b64encode(path.read_bytes()).decode("ascii")
            )
            return json_response(
                {
                    "mime": "audio/wav",
                    "base64": encoded,
                    "bytes": size,
                    "filename": self._safe_filename(
                        f"{character}-{language}-{voice}.wav"
                    ),
                }
            )
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=404)

    def _build_export(
        self,
        character: str,
        language: str,
    ) -> Path:
        self._cleanup_old_exports()
        safe_base = self._safe_filename(character, "archive")
        output = self.export_dir / f"{safe_base}-{language}-{uuid4().hex[:8]}.zip"
        manifest = {
            "plugin": PLUGIN_NAME,
            "createdAt": self._utc_now(),
            "character": character,
            "language": language,
            "voices": [],
        }

        with zipfile.ZipFile(
            output,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
        ) as archive:
            for status, path in self._voice_statuses(character, language):
                if path is None:
                    continue

                voice = status["voice"]
                folder = "fallback" if status["status"] == "fallback" else "voices"
                archive.write(path, f"{folder}/{voice}.wav")
                manifest["voices"].append(
                    {
                        "voice": voice,
                        "source": status["status"],
                        "path": f"{folder}/{voice}.wav",
                    }
                )

            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )

        return output

    def _cleanup_old_exports(self) -> None:
        cutoff = time.time() - 24 * 60 * 60

        try:
            paths = list(self.export_dir.glob("*.zip"))
        except OSError:
            return

        for path in paths:
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    async def export_archive(self):
        try:
            character = self._canonical_character(request.query.get("character"))
            language = str(request.query.get("language", "")).strip().lower()
            voice = str(request.query.get("voice", "")).strip()

            if language not in self.voice_mgr.LANGUAGE_MAP:
                raise ValueError("语言代码无效")

            if voice:
                if voice not in self.voice_mgr.VOICE_DESCRIPTIONS:
                    raise ValueError("语音类型无效")

                path = self.voice_mgr.get_voice_path(character, voice, language)

                if path is None:
                    raise ValueError("语音文件不存在")

                filename = self._safe_filename(
                    f"{character}-{language}-{voice}.wav"
                )
                await self._audit(
                    "export_voice",
                    f"{character}/{language}/{voice}",
                )
                return file_response(
                    path,
                    filename=filename,
                    content_type="audio/wav",
                )

            output = await asyncio.to_thread(
                self._build_export,
                character,
                language,
            )
            await self._audit(
                "export_archive",
                f"{character}/{language}",
            )
            return file_response(
                output,
                filename=self._safe_filename(f"{character}-{language}.zip"),
                content_type="application/zip",
            )
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            return error_response(str(exc), status_code=400)

    def _backup_existing(self, target: Path, reason: str) -> Optional[Path]:
        if not target.is_file():
            return None

        try:
            relative = target.resolve().relative_to(self.voices_dir.resolve())
            backup_root = self.backup_dir / (
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                + f"-{reason}-{uuid4().hex[:8]}"
            )
            destination = backup_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, destination)
            return destination
        except OSError as exc:
            logger.warning(f"备份文件失败 {target}: {exc}")
            raise

    async def _save_upload(
        self,
        upload: PluginUploadFile,
        *,
        suffix: str,
        max_bytes: int,
    ) -> Path:
        if upload.content_length is not None and upload.content_length > max_bytes:
            raise ValueError("上传文件超过大小限制")

        fd, temp_name = tempfile.mkstemp(
            prefix="upload-",
            suffix=suffix,
            dir=str(self.upload_dir),
        )
        os.close(fd)
        path = Path(temp_name)

        try:
            written = 0
            with path.open("wb") as output:
                while chunk := await upload.read(64 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError("上传文件超过大小限制")
                    output.write(chunk)
            return path
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    async def _run_file_operation(self, operation, *args):
        worker = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # 线程不能被取消；等提交/回滚结束后才释放锁和暂存文件。
            async def finish():
                try:
                    await worker
                except Exception as exc:
                    logger.warning(f"取消期间文件操作失败: {exc}")
                finally:
                    await asyncio.to_thread(self.voice_mgr.scan_voice_files)

            await wait_for_cleanup(finish())
            raise

    def _replace_voice_file(self, source, target, reason):
        with self.voice_mgr.file_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = self._backup_existing(target, reason)
            os.replace(source, target)
            return backup

    async def replace_voice(self, token: str):
        temp_path = None

        try:
            payload = self._decode_token(token)
            character = self._canonical_character(payload.get("character"))
            language = str(payload.get("language", "")).strip().lower()
            voice = str(payload.get("voice", "")).strip()
            target = self._own_voice_path(character, language, voice)
            files = await request.files()
            upload = files.get("file")

            if not isinstance(upload, PluginUploadFile):
                raise ValueError("请选择 WAV 文件")

            if Path(upload.filename or "").suffix.lower() != ".wav":
                raise ValueError("仅支持 WAV 文件")

            temp_path = await self._save_upload(
                upload,
                suffix=".wav",
                max_bytes=self.MAX_UPLOAD_BYTES,
            )

            if not self.voice_mgr._is_valid_wav_file(temp_path):
                raise ValueError("WAV 文件头无效或文件为空")

            async with self._mutation_lock:
                backup = await self._run_file_operation(self._replace_voice_file, temp_path, target, "replace")
                temp_path = None

            await self.scan_callback(True)
            await self._audit(
                "replace_voice",
                f"{character}/{language}/{voice}",
                details={
                    "backup": bool(backup),
                    "bytes": target.stat().st_size,
                },
            )
            return json_response(
                {
                    "saved": True,
                    "character": character,
                    "language": language,
                    "voice": voice,
                    "backupCreated": bool(backup),
                }
            )
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=400)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _stage_import(
        self,
        zip_path: Path,
        staging_dir: Path,
    ) -> dict[str, Path]:
        if not zipfile.is_zipfile(zip_path):
            raise ValueError("上传文件不是有效 ZIP")

        staged: dict[str, Path] = {}

        with zipfile.ZipFile(zip_path) as archive:
            members = [item for item in archive.infolist() if not item.is_dir()]

            if len(members) > self.MAX_IMPORT_MEMBERS:
                raise ValueError("ZIP 文件条目过多")

            total_size = sum(item.file_size for item in members)

            if total_size > self.MAX_IMPORT_BYTES:
                raise ValueError("ZIP 解压后体积超过限制")

            for member in members:
                if member.flag_bits & 0x1:
                    raise ValueError("不支持加密 ZIP")

                source_name = Path(member.filename.replace("\\", "/")).name

                if Path(source_name).suffix.lower() != ".wav":
                    continue

                voice = Path(source_name).stem

                if voice not in self.voice_mgr.VOICE_DESCRIPTIONS:
                    continue

                if voice in staged:
                    raise ValueError(f"ZIP 中存在重复语音：{voice}")

                if member.file_size > self.MAX_UPLOAD_BYTES:
                    raise ValueError(f"单个语音文件过大：{voice}")

                target = staging_dir / f"{voice}.wav"

                # 流式解压，实际检测解压后大小，防止 ZIP 炸弹
                extracted = 0
                with archive.open(member) as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        extracted += len(chunk)
                        if extracted > self.MAX_UPLOAD_BYTES:
                            raise ValueError(f"单个语音文件解压后超过限制：{voice}")
                        output.write(chunk)

                if not self.voice_mgr._is_valid_wav_file(target):
                    raise ValueError(f"WAV 文件无效：{voice}")

                staged[voice] = target

        if not staged:
            raise ValueError("ZIP 中没有可识别的语音 WAV")

        return staged

    async def preview_import(self, token: str):
        zip_path = None
        staging_dir = None

        try:
            payload = self._decode_token(token)
            character = self._canonical_character(payload.get("character"))
            language = str(payload.get("language", "")).strip().lower()

            if language not in self.voice_mgr.LANGUAGE_MAP:
                raise ValueError("语言代码无效")

            files = await request.files()
            upload = files.get("file")

            if not isinstance(upload, PluginUploadFile):
                raise ValueError("请选择 ZIP 文件")

            if Path(upload.filename or "").suffix.lower() != ".zip":
                raise ValueError("仅支持 ZIP 文件")

            zip_path = await self._save_upload(
                upload,
                suffix=".zip",
                max_bytes=self.MAX_IMPORT_BYTES,
            )
            preview_id = uuid4().hex
            staging_dir = self.preview_dir / preview_id
            staging_dir.mkdir(parents=True)
            staged = await self._run_file_operation(
                self._stage_import,
                zip_path,
                staging_dir,
            )
            entries = []
            added = 0
            overwritten = 0
            skipped = 0
            incoming_bytes = 0
            backup_bytes = 0

            for voice, staged_path in staged.items():
                target = self._own_voice_path(character, language, voice)
                staged_bytes = staged_path.stat().st_size
                target_signature = self._path_signature(target)
                incoming_bytes += staged_bytes

                if target_signature is None:
                    action = "add"
                    added += 1
                elif await asyncio.to_thread(
                    self._files_equal,
                    staged_path,
                    target,
                ):
                    action = "skip"
                    skipped += 1
                else:
                    action = "overwrite"
                    overwritten += 1
                    backup_bytes += target_signature[0]

                entries.append(
                    {
                        "voice": voice,
                        "action": action,
                        "targetSignature": target_signature,
                        "incomingBytes": staged_bytes,
                    }
                )

            summary = {
                "action": "import",
                "title": f"导入 {character} / {self.voice_mgr.LANGUAGE_MAP[language]['name']}",
                "character": character,
                "language": language,
                "total": len(entries),
                "added": added,
                "overwritten": overwritten,
                "skipped": skipped,
                "incomingBytes": incoming_bytes,
                "backupBytes": backup_bytes,
                "warnings": (
                    [
                        "同名文件会在覆盖前备份；"
                        "内容完全相同的文件不会重复写入。"
                    ]
                    if overwritten
                    else ["内容完全相同的文件不会重复写入。"]
                ),
                "sample": [
                    {
                        "voice": entry["voice"],
                        "action": entry["action"],
                    }
                    for entry in entries[:12]
                ],
            }
            result = self._issue_operation_preview(
                action="import",
                payload={
                    "character": character,
                    "language": language,
                    "entries": entries,
                },
                summary=summary,
                staging_dir=staging_dir,
                preview_id=preview_id,
            )
            staging_dir = None
            return json_response(result)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            return error_response(str(exc), status_code=400)
        finally:
            if zip_path is not None:
                zip_path.unlink(missing_ok=True)

            if staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)

    def _commit_import_files(self, character, language, staged, entries=None):
        """一次提交：锁内重验、全部备份，再写入；失败保留回滚材料。"""
        with self.voice_mgr.file_lock:
            entries = entries or [{"voice": voice, "action": "overwrite"}
                                  for voice in staged]
            plan = []
            for entry in entries:
                voice = entry["voice"]
                target = self._own_voice_path(character, language, voice)
                source = staged[voice]
                if "targetSignature" in entry:
                    expected = entry["targetSignature"]
                    expected = tuple(expected) if expected is not None else None
                    if self._path_signature(target) != expected:
                        raise ValueError("档案状态在预览后发生变化，请重新预览")
                if not self.voice_mgr._is_valid_wav_file(source):
                    raise ValueError("预览文件已失效，请重新预览")
                skip = entry["action"] == "skip"
                if skip and not self._files_equal(source, target):
                    raise ValueError("档案状态在预览后发生变化，请重新预览")
                target.parent.mkdir(parents=True, exist_ok=True)
                plan.append({"source": source, "target": target, "skip": skip,
                             "backup": None})
            # 所有备份完成前，不改变任何原文件。
            for item in plan:
                if not item["skip"]:
                    item["backup"] = self._backup_existing(item["target"], "import")
            completed = []
            staging = next(iter(staged.values())).parent if staged else None
            recovery = staging / "recovery.json" if staging else None
            if recovery is not None:
                self.voice_mgr._atomic_write_json(recovery, {"files": [
                    {key: str(value) for key, value in item.items()} for item in plan
                ]})
            try:
                for item in plan:
                    if not item["skip"]:
                        os.replace(item["source"], item["target"])
                        completed.append(item)
            except OSError as exc:
                failures = []
                for item in reversed(completed):
                    try:
                        os.replace(item["target"], item["source"])
                        if item["backup"] is not None:
                            fd, temporary = tempfile.mkstemp(dir=item["target"].parent, suffix=".restore")
                            os.close(fd)
                            try:
                                shutil.copy2(item["backup"], temporary)
                                os.replace(temporary, item["target"])
                            finally:
                                Path(temporary).unlink(missing_ok=True)
                    except OSError:
                        failures.append(item)
                if failures:
                    raise OSError(f"导入失败且部分回滚失败，恢复文件已保留在 {staging}") from exc
                if recovery is not None:
                    recovery.unlink(missing_ok=True)
                raise
            if recovery is not None:
                recovery.unlink(missing_ok=True)
            return {
                "imported": len(completed),
                "backups": sum(item["backup"] is not None for item in plan),
                "skipped": sum(item["skip"] for item in plan),
            }

    async def commit_import(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        record = None

        try:
            record = self._take_operation_preview(
                payload.get("previewToken"),
                "import",
            )
            operation = record["payload"]
            character = self._canonical_character(operation.get("character"))
            language = str(operation.get("language", "")).strip().lower()
            staging_dir = Path(record["stagingDir"])
            entries = operation.get("entries", [])

            if (
                language not in self.voice_mgr.LANGUAGE_MAP
                or not self._path_within(staging_dir, self.preview_dir)
                or not isinstance(entries, list)
            ):
                raise ValueError("操作预览内容无效，请重新预览")

            staged = {}

            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("操作预览内容无效，请重新预览")
                voice = str(entry.get("voice", ""))
                action = str(entry.get("action", ""))
                staged_path = staging_dir / f"{voice}.wav"
                self._own_voice_path(character, language, voice)

                if not staged_path.is_file() or action not in {
                    "add",
                    "overwrite",
                    "skip",
                }:
                    raise ValueError("预览文件已失效，请重新预览")

                staged[voice] = staged_path

            async with self._mutation_lock:
                result = await self._run_file_operation(
                    self._commit_import_files, character, language,
                    staged, entries,
                )
            imported, backups, skipped = result["imported"], result["backups"], result["skipped"]

            if imported:
                await self.scan_callback(True)

            await self._audit(
                "import_archive",
                f"{character}/{language}",
                details={
                    "imported": imported,
                    "backups": backups,
                    "skipped": skipped,
                    "previewed": True,
                },
            )
            return json_response(
                {
                    "imported": imported,
                    "backups": backups,
                    "skipped": skipped,
                    "character": character,
                    "language": language,
                }
            )
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            if record is not None:
                await self.scan_callback(True)
                await self._audit("import_failed", str(record.get("payload", {}).get("character", "")),
                                  details={"error": str(exc)})
            return error_response(str(exc), status_code=400)
        finally:
            if record is None or not (Path(record["stagingDir"]) / "recovery.json").exists():
                self._remove_preview_staging(record)

    def _commit_batch_remove(self, plan):
        with self.voice_mgr.file_lock:
            for item in plan:
                if self._path_signature(item["target"]) != item["signature"]:
                    raise ValueError("档案状态在预览后发生变化，请重新预览")
            moved = []
            try:
                for item in plan:
                    item["trashItem"].mkdir(parents=True, exist_ok=True)
                    self.voice_mgr._atomic_write_json(item["trashItem"] / "metadata.json", item["metadata"])
                    item["target"].replace(item["destination"])
                    moved.append(item)
            except OSError:
                for item in reversed(moved):
                    try:
                        item["target"].parent.mkdir(parents=True, exist_ok=True)
                        item["destination"].replace(item["target"])
                    except OSError:
                        logger.exception(f"批量回收回滚失败: {item['target']}")
                for item in plan:
                    if not item["destination"].exists():
                        shutil.rmtree(item["trashItem"], ignore_errors=True)
                raise

    async def remove_voice(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        try:
            character = self._canonical_character(payload.get("character"))
            language = str(payload.get("language", "")).strip().lower()
            voice = str(payload.get("voice", "")).strip()
            target = self._own_voice_path(character, language, voice)

            if not target.is_file():
                fallback = self._fallback_voice_path(
                    character,
                    language,
                    voice,
                )

                if (
                    fallback is not None
                    and fallback.is_file()
                    and self.voice_mgr._is_valid_wav_file(fallback)
                ):
                    raise ValueError("该条目来自基础语音回退，不能在皮肤档案中删除")

                raise ValueError("当前档案中没有这个文件")

            trash_id = uuid4().hex
            trash_item = self.trash_dir / trash_id
            trash_item.mkdir(parents=True)
            destination = trash_item / "file.wav"
            relative = target.resolve().relative_to(self.voices_dir.resolve())
            metadata = {
                "id": trash_id,
                "deletedAt": self._utc_now(),
                "username": request.username or "dashboard",
                "character": character,
                "language": language,
                "voice": voice,
                "relativePath": relative.as_posix(),
                "bytes": target.stat().st_size,
            }

            async with self._mutation_lock:
                await self._run_file_operation(self._commit_batch_remove, [{
                    "target": target, "trashItem": trash_item, "destination": destination,
                    "metadata": metadata, "signature": self._path_signature(target),
                }])

            await self.scan_callback(True)
            await self._audit(
                "trash_voice",
                f"{character}/{language}/{voice}",
                details={"trashId": trash_id},
            )
            return json_response(metadata)
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def preview_batch_remove(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        try:
            character = self._canonical_character(payload.get("character"))
            language = str(payload.get("language", "")).strip().lower()
            requested_voices = payload.get("voices", [])

            if language not in self.voice_mgr.LANGUAGE_MAP:
                raise ValueError("语言代码无效")

            if not isinstance(requested_voices, list):
                raise ValueError("请选择要回收的语音")

            voices = list(
                dict.fromkeys(
                    str(voice).strip()
                    for voice in requested_voices
                    if str(voice).strip() in self.voice_mgr.VOICE_DESCRIPTIONS
                )
            )

            if not voices:
                raise ValueError("请选择要回收的语音")

            entries = []
            unavailable = []
            total_bytes = 0

            for voice in voices:
                target = self._own_voice_path(character, language, voice)
                signature = self._path_signature(target)

                if signature is None:
                    unavailable.append(voice)
                    continue

                entries.append(
                    {
                        "voice": voice,
                        "targetSignature": signature,
                    }
                )
                total_bytes += signature[0]

            if not entries:
                raise ValueError("所选语音已不在当前档案中，请刷新后重试")

            summary = {
                "action": "batch_remove",
                "title": (
                    f"批量回收 {character} / "
                    f"{self.voice_mgr.LANGUAGE_MAP[language]['name']}"
                ),
                "selected": len(voices),
                "affected": len(entries),
                "unavailable": len(unavailable),
                "bytes": total_bytes,
                "warnings": [
                    "文件会移入可恢复回收站，不会立即释放磁盘空间。",
                    *(
                        [f"{len(unavailable)} 个条目已变化，将不会处理。"]
                        if unavailable
                        else []
                    ),
                ],
                "sample": [entry["voice"] for entry in entries[:12]],
            }
            result = self._issue_operation_preview(
                action="batch_remove",
                payload={
                    "character": character,
                    "language": language,
                    "entries": entries,
                },
                summary=summary,
            )
            return json_response(result)
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def batch_remove(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        try:
            record = self._take_operation_preview(
                payload.get("previewToken"),
                "batch_remove",
            )
            operation = record["payload"]
            character = self._canonical_character(operation.get("character"))
            language = str(operation.get("language", "")).strip().lower()
            entries = operation.get("entries", [])

            if (
                language not in self.voice_mgr.LANGUAGE_MAP
                or not isinstance(entries, list)
            ):
                raise ValueError("操作预览内容无效，请重新预览")

            plan = []
            username = request.username or "dashboard"

            for entry in entries:
                voice = str(entry.get("voice", ""))
                target = self._own_voice_path(character, language, voice)
                current_signature = self._path_signature(target)
                expected_signature = entry.get("targetSignature")

                if expected_signature is not None:
                    expected_signature = tuple(expected_signature)

                if current_signature is None or current_signature != expected_signature:
                    raise ValueError("档案状态在预览后发生变化，请重新预览")

                relative = target.resolve().relative_to(self.voices_dir.resolve())
                trash_id = uuid4().hex
                trash_item = self.trash_dir / trash_id
                destination = trash_item / "file.wav"
                metadata = {
                    "id": trash_id,
                    "deletedAt": self._utc_now(),
                    "username": username,
                    "character": character,
                    "language": language,
                    "voice": voice,
                    "relativePath": relative.as_posix(),
                    "bytes": current_signature[0],
                    "batch": record["id"],
                }
                plan.append(
                    {
                        "target": target,
                        "trashItem": trash_item,
                        "destination": destination,
                        "metadata": metadata,
                        "signature": current_signature,
                    }
                )

            async with self._mutation_lock:
                await self._run_file_operation(self._commit_batch_remove, plan)

            await self.scan_callback(True)
            total_bytes = sum(item["metadata"]["bytes"] for item in plan)
            await self._audit(
                "trash_batch",
                f"{character}/{language}",
                details={
                    "batchId": record["id"],
                    "count": len(plan),
                    "bytes": total_bytes,
                    "trashIds": [
                        item["metadata"]["id"] for item in plan
                    ],
                },
            )
            return json_response(
                {
                    "removed": len(plan),
                    "bytes": total_bytes,
                    "batchId": record["id"],
                }
            )
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    def _read_trash_item(self, trash_id: str) -> tuple[Path, dict]:
        if not self._TRASH_ID_RE.fullmatch(str(trash_id)):
            raise ValueError("回收站条目标识无效")

        item_dir = self.trash_dir / trash_id

        if not self._path_within(item_dir, self.trash_dir):
            raise ValueError("回收站路径越界")

        metadata_path = item_dir / "metadata.json"
        file_path = item_dir / "file.wav"

        try:
            with metadata_path.open("r", encoding="utf-8") as handle:
                metadata = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("回收站记录损坏") from exc

        if not isinstance(metadata, dict) or not file_path.is_file():
            raise ValueError("回收站文件不存在")

        return item_dir, metadata

    def _count_trash_items(self) -> int:
        count = 0

        try:
            with os.scandir(self.trash_dir) as entries:
                for entry in entries:
                    try:
                        if (
                            self._TRASH_ID_RE.fullmatch(entry.name)
                            and not entry.is_symlink()
                            and entry.is_dir(follow_symlinks=False)
                            and os.path.isfile(os.path.join(entry.path, "metadata.json"))
                            and os.path.isfile(os.path.join(entry.path, "file.wav"))
                        ):
                            count += 1
                    except OSError:
                        continue
        except OSError:
            pass

        return count

    def _list_trash_items(self) -> list[dict]:
        result = []

        try:
            directories = sorted(
                self.trash_dir.iterdir(),
                key=lambda item: item.name,
                reverse=True,
            )
        except OSError:
            return result

        for item_dir in directories:
            if not item_dir.is_dir():
                continue

            try:
                _, metadata = self._read_trash_item(item_dir.name)
                result.append(metadata)
            except ValueError:
                continue

        return result

    async def trash_items(self):
        return json_response({"items": self._list_trash_items()})

    async def restore_voice(self):
        payload = await request.json(default={})

        try:
            trash_id = payload.get("id") if isinstance(payload, dict) else None
            item_dir, metadata = self._read_trash_item(str(trash_id))
            relative = Path(str(metadata.get("relativePath", "")))
            target = self.voices_dir / relative

            if (
                relative.is_absolute()
                or ".." in relative.parts
                or not self._path_within(target, self.voices_dir)
            ):
                raise ValueError("恢复目标路径无效")

            source = item_dir / "file.wav"

            async with self._mutation_lock:
                backup = await self._run_file_operation(self._replace_voice_file, source, target, "restore")
                shutil.rmtree(item_dir)

            await self.scan_callback(True)
            await self._audit(
                "restore_voice",
                str(metadata.get("relativePath", "")),
                details={
                    "trashId": trash_id,
                    "backupCreated": bool(backup),
                },
            )
            return json_response(
                {
                    "restored": True,
                    "backupCreated": bool(backup),
                }
            )
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    async def purge_voice(self):
        payload = await request.json(default={})

        try:
            trash_id = payload.get("id") if isinstance(payload, dict) else None
            item_dir, metadata = self._read_trash_item(str(trash_id))

            async with self._mutation_lock:
                shutil.rmtree(item_dir)

            await self._audit(
                "purge_voice",
                str(metadata.get("relativePath", "")),
                details={"trashId": trash_id},
            )
            return json_response({"purged": True})
        except (OSError, ValueError) as exc:
            return error_response(str(exc), status_code=400)

    def _trim_tasks(self) -> None:
        finished = [
            item
            for item in sorted(
                self._tasks.values(),
                key=lambda current: current.get("createdAt", ""),
            )
            if item.get("status") not in {"queued", "running"}
            and self._task_handles[item["id"]].done()
        ]

        while len(self._tasks) > self.MAX_TASK_ITEMS and finished:
            item = finished.pop(0)
            self._tasks.pop(item["id"], None)
            self._task_handles.pop(item["id"], None)
            self._task_runners.pop(item["id"], None)

    def _start_task(
        self,
        *,
        kind: str,
        target: str,
        username: str,
        runner: Callable[[dict], Awaitable[dict]],
        options: tuple = (),
    ) -> dict:
        """Queue a bounded, deduplicated operation for the management page.

        Args:
            kind: Operation name.
            target: Canonical archive or library identifier.
            username: Initiator in the management page.
            runner: Operation receiving the mutable progress record.
            options: Parameters that distinguish concurrent requests.

        Returns:
            Initial public task state, or the existing identical task.

        Raises:
            ValueError: Queue is full or the plugin is shutting down.
        """
        if self._closing:
            raise ValueError("插件正在停止，不能添加新任务")
        active = [
            t for t in self._tasks.values() if t["status"] in ("queued", "running")
        ]
        for task in active:
            if (task["kind"], task["target"], self._task_runners[task["id"]][1]) == (
                kind,
                target,
                options,
            ):
                return dict(task)
        if len(active) >= 20:
            raise ValueError("后台队列已满，请等待其他任务完成")
        task_id = uuid4().hex
        record = {
            "id": task_id,
            "kind": kind,
            "target": target,
            "status": "queued",
            "retryable": False,
            "createdAt": self._utc_now(),
            "startedAt": None,
            "finishedAt": None,
            "message": "等待执行",
            "progress": None,
            "result": None,
        }
        self._tasks[task_id] = record
        self._task_runners[task_id] = (runner, options)

        async def wrapped() -> None:
            record["status"] = "running"
            record["startedAt"] = self._utc_now()
            record["message"] = "正在执行"

            try:
                result = await runner(record)
                record["result"] = result
                record["status"] = "partial" if result.get("failed") else "completed"
                record["message"] = str(result.get("message", "已完成"))
            except asyncio.CancelledError:
                record["status"] = "cancelled"
                record["message"] = "已取消"
                raise
            except Exception as exc:
                logger.exception(f"语音管理后台任务失败: {exc}")
                record["status"] = "failed"
                record["message"] = str(exc)
            finally:
                record["finishedAt"] = self._utc_now()
                record["retryable"] = (
                    kind in ("fetch", "updates") and record["status"] != "completed"
                )
                await self._audit(
                    f"task_{record['status']}",
                    target,
                    details={
                        "taskId": task_id,
                        "kind": kind,
                        "message": record["message"],
                    },
                    username=username,
                )

        handle = asyncio.create_task(wrapped())
        self._task_handles[task_id] = handle
        handle.add_done_callback(lambda _: self._trim_tasks())
        self._trim_tasks()
        return dict(record)

    def _normalize_fetch_payload(self, payload: dict) -> dict:
        character = str(payload.get("character", "")).strip()

        if not self.voice_mgr.validate_character(character):
            raise ValueError("角色名称不合法")

        languages = constants.normalize_languages(payload.get("languages", self.default_download_langs))

        if not languages:
            raise ValueError("请选择至少一种下载语言")

        return {
            "character": character,
            "languages": languages,
            "languageCodes": languages,
            "includeSkin": bool(
                payload.get("includeSkin", self.default_download_skin)
            ),
        }

    async def preview_fetch(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        try:
            operation = self._normalize_fetch_payload(payload)
            character = operation["character"]
            language_codes = operation["languageCodes"]
            try:
                record = await self.voice_mgr._get_voice_record(character)
            except PRTSNotFoundError:
                async with aiohttp.ClientSession(headers=self.voice_mgr.DEFAULT_HEADERS,
                                                timeout=aiohttp.ClientTimeout(total=30, connect=10)) as session:
                    canonical = await resolve_title(session, character)
                    if not canonical or not self.voice_mgr.validate_character(canonical):
                        raise
                    record = await self.voice_mgr._get_voice_record(canonical, session=session)
                character = canonical
            character = record.get("character", self.voice_mgr.resolve_operator_alias(character))
            if not self.voice_mgr.validate_character(character):
                raise ValueError("PRTS 返回的角色名称不合法")
            operation["character"] = character
            plan = self.voice_mgr.build_download_plan(
                character, record, operation["includeSkin"], operation["languages"],
            )

            existing = 0
            overwritten = 0
            missing = 0
            damaged = 0

            # 计划按 (皮肤目录, 语言) 分组，每个目录只校验并列出一次。
            directories: Dict[tuple, dict] = {}

            for item in plan:
                parts = (character,)
                if item["skin_directory"]:
                    parts += ("skin", item["skin_directory"])
                parts += (item["language"],)
                if parts not in directories:
                    directory = self.voice_mgr._safe_path(self.voices_dir, *parts)
                    if directory is None or not self._path_within(directory, self.voices_dir):
                        raise ValueError("语音目标路径无效")
                    directories[parts] = self._wav_entries(directory)
                local = directories[parts].get(item["voice"])
                if local and local[2]:
                    if item["force_redownload"]:
                        overwritten += 1
                    else:
                        existing += 1
                elif local:
                    damaged += 1
                else:
                    missing += 1

            language_names = [
                self.voice_mgr.LANGUAGE_MAP[language]["name"]
                for language in language_codes
            ]
            summary = {
                "action": "fetch",
                "title": f"获取 {character} 的语音资源",
                "character": character,
                "languageCodes": language_codes,
                "languageNames": language_names,
                "includeSkin": operation["includeSkin"],
                "knownArchives": len({item["skin_directory"] for item in plan}),
                "knownSlots": len(plan),
                "existing": existing,
                "overwritten": overwritten,
                "missing": missing,
                "damaged": damaged,
                "warnings": [
                    (
                        "有效本地文件会跳过；损坏、缺失或"
                        "待编号修复的条目会重新请求。"
                    ),
                ],
            }
            result = self._issue_operation_preview(
                action="fetch",
                payload=operation,
                summary=summary,
            )
            return json_response(result)
        except (OSError, ValueError, PRTSLookupError) as exc:
            return error_response(str(exc), status_code=400)

    async def start_fetch(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        try:
            if payload.get("previewToken"):
                preview = self._take_operation_preview(
                    payload.get("previewToken"),
                    "fetch",
                )
                operation = self._normalize_fetch_payload(preview["payload"])
            else:
                operation = self._normalize_fetch_payload(payload)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

        character = operation["character"]
        languages = operation["languages"]
        include_skin = operation["includeSkin"]
        username = request.username or "dashboard"

        async def runner(record: dict) -> dict:
            def report(done: int, total: int, label: str) -> None:
                record["progress"] = {"done": done, "total": total}
                record["message"] = f"正在下载 {label}"

            record["message"] = "正在读取 PRTS 语音记录"

            stats = {}
            async with self._fetch_semaphore:
                generation = self.voice_mgr.scan_generation
                try:
                    success, message = await self.voice_mgr.fetch_character_voices(
                        character,
                        include_skin,
                        languages,
                        progress=report,
                        stats=stats,
                    )
                except asyncio.CancelledError:
                    if generation == self.voice_mgr.scan_generation:
                        # 正常下载在角色锁内完成重扫；仅为进入下载前的中断兜底。
                        base = self.voice_mgr._base_character(character)
                        await self.voice_mgr.rescan(self.voice_mgr.resolve_operator_alias(base))
                    record["result"] = {"character": character, **stats}
                    raise
            if not success:
                record["result"] = {"character": character, **stats}
                raise RuntimeError(message)
            return {"message": message, "character": character, **stats}

        try:
            record = self._start_task(
                kind="fetch",
                target=character,
                username=username,
                runner=runner,
                options=(tuple(sorted(languages)), include_skin),
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=429)
        return json_response(record, status_code=202)

    async def retry_task(self):
        payload = await request.json(default={})
        task_id = str(payload.get("id", "")) if isinstance(payload, dict) else ""
        old = self._tasks.get(task_id)
        if not old or not old.get("retryable"):
            return error_response("该任务不可重试", status_code=400)
        runner, options = self._task_runners[task_id]
        try:
            record = self._start_task(
                kind=old["kind"],
                target=old["target"],
                username=request.username or "dashboard",
                runner=runner,
                options=options,
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=429)
        return json_response(record, status_code=202)

    async def updates(self):
        payload = await request.json(default={})
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("character", ""), str)
            or type(payload.get("apply", False)) is not bool
        ):
            return error_response("请求格式无效", status_code=400)
        character = payload.get("character", "").strip()
        if character and not self.voice_mgr.validate_character(character):
            return error_response("角色名称不合法", status_code=400)
        apply = payload.get("apply", False)

        async def runner(record: dict) -> dict:
            def report(done, total, label):
                record["progress"] = {"done": done, "total": total}
                record["message"] = f"已处理 {label}"

            await self.scan_callback(False)
            async with self._fetch_semaphore:
                return await self.voice_mgr.incremental_update(character, apply, report)

        try:
            record = self._start_task(
                kind="updates",
                target=character or "全部",
                username=request.username or "dashboard",
                runner=runner,
                options=(character, apply),
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=429)
        return json_response(record, status_code=202)

    async def library(self):
        library = self.voice_mgr.library
        if request.method == "POST":
            payload = await request.json(default={})
            try:
                async with self._mutation_lock:
                    library.save(payload)
                await self._audit(
                    "library_save",
                    "voice_library",
                    details={k: len(v) for k, v in library.data.items()},
                )
            except ConfigConflict as exc:
                return error_response(str(exc), status_code=409)
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
            except OSError:
                return error_response("写入失败，原有数据已保留", status_code=500)
        if library.read_error:
            return error_response(
                "无法读取 voice_library.json，请检查文件后重载", status_code=500
            )
        return json_response({"revision": library.revision, **library.data})

    async def search(self):
        try:
            offset = max(0, int(request.query.get("offset", 0)))
            limit = max(1, min(200, int(request.query.get("limit", 50))))
        except (TypeError, ValueError):
            return error_response("分页参数无效", status_code=400)
        await self.scan_callback(False)
        args = [
            str(request.query.get(key, "")).strip()
            for key in ("q", "character", "language", "voice")
        ]
        result = await asyncio.to_thread(
            self.voice_mgr.library.search, *args, offset, limit
        )
        return json_response(result)

    async def duplicates(self):
        await self.scan_callback(False)
        async with self._duplicate_lock:
            return json_response(
                await asyncio.to_thread(self.voice_mgr.library.duplicates)
            )

    async def tasks(self):
        items = sorted(
            (dict(item) for item in self._tasks.values()),
            key=lambda item: item.get("createdAt", ""),
            reverse=True,
        )
        return json_response({"items": items})

    def _cancel_once(self, handle: asyncio.Task, record: dict) -> None:
        """Don't interrupt the same task's session close, rescan or audit twice."""
        if handle in self._cancelling or handle.done():
            return
        if record["status"] == "queued":
            # An unstarted coroutine never enters wrapped()'s finally block.
            record.update(
                status="cancelled",
                message="已取消",
                finishedAt=self._utc_now(),
                retryable=record["kind"] in ("fetch", "updates"),
            )
        elif record["status"] == "running":
            record["message"] = "正在取消，等待任务收尾"
        else:
            return
        self._cancelling.add(handle)
        handle.add_done_callback(self._cancelling.discard)
        handle.cancel()

    async def cancel_task(self):
        payload = await request.json(default={})
        task_id = payload.get("id") if isinstance(payload, dict) else None
        handle = self._task_handles.get(str(task_id))
        record = self._tasks.get(str(task_id))

        if handle is None or record is None:
            return error_response("任务不存在", status_code=404)

        if record.get("status") != "cancelled":
            if handle.done() or record["status"] not in {"queued", "running"}:
                return error_response("任务已经结束")
            self._cancel_once(handle, record)
        return json_response({"cancelled": True, "id": task_id})

    async def rescan(self):
        await self.scan_callback(True)
        await self._audit("rescan", "voice_index")
        snapshot = await self._archive_snapshot()
        return json_response(
            {
                "rescanned": True,
                "archives": len(snapshot.archives),
                "storage": await asyncio.to_thread(self._storage_stats, snapshot),
            }
        )

    def _walk_wav_entries(self, directory: Path):
        """递归产出 (所在目录是否在语音树内, DirEntry)，包含 WAV 符号链接本身，但不进入符号链接目录。

        每个目录只 resolve 一次：树内目录里的非符号链接条目必然也在树内。
        """
        inside = self._path_within(directory, self.voices_dir)
        subdirs = []

        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            if entry.name.lower().endswith(".wav"):
                                yield inside, entry
                        elif entry.is_dir(follow_symlinks=False):
                            subdirs.append(Path(entry.path))
                        elif entry.name.lower().endswith(".wav") and entry.is_file(
                            follow_symlinks=False
                        ):
                            yield inside, entry
                    except OSError:
                        continue
        except OSError:
            return

        for subdir in sorted(subdirs):
            yield from self._walk_wav_entries(subdir)

    def _run_integrity(self, quarantine: bool) -> dict:
        """逐个读取 WAV 文件头核对。

        核对期间不持有 file_lock，避免事件循环上需要这把锁的下载被卡住；
        隔离搬移前在锁内确认文件没有变化。
        """
        checked = 0
        valid = 0
        issues = []
        isolated = 0
        quarantine_root = (
            self.data_dir
            / "quarantine"
            / "page-integrity"
            / (
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                + f"-{uuid4().hex[:8]}"
            )
        )

        for inside, entry in self._walk_wav_entries(self.voices_dir):
            checked += 1
            path = Path(entry.path)
            issue = None
            signature = None

            try:
                if entry.is_symlink():
                    issue = "符号链接"
                elif not inside:
                    issue = "路径越界"
                else:
                    stat = entry.stat(follow_symlinks=False)
                    signature = (stat.st_size, stat.st_mtime_ns)

                    if os.path.splitext(entry.name)[0] not in self.voice_mgr.VOICE_DESCRIPTIONS:
                        issue = "未知语音名称"
                    elif not self.voice_mgr._is_valid_wav_file(path):
                        issue = "WAV 文件损坏"
            except OSError:
                issue = "文件不可读"

            if issue is None:
                valid += 1
                continue

            try:
                relative = path.relative_to(self.voices_dir)
            except ValueError:
                relative = Path(path.name)

            item = {
                "path": relative.as_posix(),
                "issue": issue,
                "isolated": False,
            }

            if quarantine and inside and signature is not None:
                with self.voice_mgr.file_lock:
                    try:
                        current = path.stat()
                        unchanged = (current.st_size, current.st_mtime_ns) == signature
                    except OSError:
                        unchanged = False

                    # 核对后被下载或替换过的文件不再隔离，交给下一次检查。
                    if unchanged:
                        destination = quarantine_root / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        path.replace(destination)
                        isolated += 1
                        item["isolated"] = True

            issues.append(item)

        report = {
            "checkedAt": self._utc_now(),
            "checked": checked,
            "valid": valid,
            "issues": issues,
            "issueCount": len(issues),
            "isolated": isolated,
            "quarantineMode": quarantine,
        }
        self.voice_mgr._atomic_write_json(self.integrity_file, report)
        return report

    async def integrity(self):
        if request.method == "GET":
            return json_response(self._latest_integrity)

        payload = await request.json(default={})
        quarantine = bool(
            payload.get("quarantine", False)
            if isinstance(payload, dict)
            else False
        )
        username = request.username or "dashboard"

        async def runner(record: dict) -> dict:
            record["message"] = "正在检查本地 WAV"
            async with self._mutation_lock:
                report = await self._run_file_operation(self._run_integrity, quarantine)
            self._latest_integrity = report

            if report["isolated"]:
                await self.scan_callback(True)

            return {
                **report,
                "message": (
                    f"检查 {report['checked']} 个文件，"
                    f"发现 {report['issueCount']} 个问题，"
                    f"隔离 {report['isolated']} 个"
                ),
            }

        try:
            record = self._start_task(
                kind="integrity",
                target="voice_library",
                username=username,
                runner=runner,
                options=(quarantine,),
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=429)
        return json_response(record, status_code=202)

    async def bindings(self):
        # 启动扫描完成前索引为空，等它结束再判断绑定是否可播放。
        await self.scan_callback(False)
        items = []

        priority = (
            self.config_store.current.language_priority
            if hasattr(self, "config_store")
            else []
        )
        for trigger, info in sorted(self.custom_mappings.items()):
            if not isinstance(info, dict):
                continue

            character = str(info.get("character", ""))
            voice = str(info.get("voice", ""))
            language = info.get("lang")
            resolved_language = self.voice_mgr.playable_language(
                character, voice, language, priority
            )
            items.append(
                {
                    "trigger": trigger,
                    "character": character,
                    "voice": voice,
                    "language": language,
                    "languageName": (
                        self.voice_mgr.LANGUAGE_MAP.get(language, {}).get("name")
                        if language
                        else "自动"
                    ),
                    "available": bool(resolved_language),
                    "resolvedLanguage": resolved_language,
                }
            )

        return json_response({"items": items})

    async def save_binding(self):
        payload = await request.json(default={})

        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        trigger = str(payload.get("trigger", "")).strip()
        voice = str(payload.get("voice", "")).strip()
        language_value = payload.get("language")
        language = (
            str(language_value).strip().lower()
            if language_value not in (None, "", "auto")
            else None
        )

        try:
            if not self.valid_trigger(trigger):
                raise ValueError(
                    f"触发词不能为空且最长 {constants.MAX_TRIGGER_LENGTH} 个字符"
                )

            character = self._canonical_character(payload.get("character"))

            if voice not in self.voice_mgr.VOICE_DESCRIPTIONS:
                raise ValueError("语音类型无效")

            if language is not None and language not in self.voice_mgr.LANGUAGE_MAP:
                raise ValueError("语言代码无效")

            if not self.voice_mgr.playable_language(character, voice, language, []):
                raise ValueError("所选语言下没有该语音" if language else "当前档案没有该语音")

            new_value = {
                "character": character,
                "voice": voice,
                "lang": language,
            }

            async with self._mutation_lock:
                if payload.get("createOnly") is True and (
                    trigger in self.custom_mappings or ("", trigger) in self.voice_mgr.library.pools
                ):
                    raise ValueError("触发词已存在，请改用其他名称或前往快捷绑定编辑")
                if not persist_binding(
                    self.custom_mappings, self.save_custom_commands, trigger, new_value
                ):
                    raise ValueError("保存快捷绑定失败")

            await self._audit(
                "save_binding",
                trigger,
                details=new_value,
            )
            return json_response(
                {
                    "saved": True,
                    "trigger": trigger,
                    **new_value,
                }
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

    async def remove_binding(self):
        payload = await request.json(default={})
        trigger = (
            str(payload.get("trigger", "")).strip()
            if isinstance(payload, dict)
            else ""
        )

        async with self._mutation_lock:
            if trigger not in self.custom_mappings:
                return error_response("快捷绑定不存在", status_code=404)
            if not persist_binding(
                self.custom_mappings, self.save_custom_commands, trigger, None
            ):
                return error_response("保存快捷绑定失败", status_code=500)

        await self._audit("remove_binding", trigger)
        return json_response({"removed": True, "trigger": trigger})

    async def aliases(self):
        """返回内置及自定义干员别称。"""
        builtin = constants.OPERATOR_ALIAS
        items = [
            {
                "alias": alias,
                "character": character,
                "builtin": alias in builtin,
            }
            for alias, character in sorted(
                self.voice_mgr.operator_aliases.items(),
                key=lambda item: (
                    0 if item[0] == "白咕咕" else 1,
                    item[1].casefold(),
                    item[0].casefold(),
                ),
            )
        ]
        return json_response({"items": items})

    async def save_alias(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式无效")

        alias = str(payload.get("alias", "")).strip()
        character = str(payload.get("character", "")).strip()
        try:
            async with self._mutation_lock:
                success, message = self.voice_mgr.add_operator_alias(alias, character)
            if not success:
                raise ValueError(message)
            await self._audit(
                "save_alias",
                alias,
                details={"alias": alias, "character": self.voice_mgr.operator_aliases[alias]},
            )
            return json_response(
                {
                    "saved": True,
                    "alias": alias,
                    "character": self.voice_mgr.operator_aliases[alias],
                    "builtin": alias in constants.OPERATOR_ALIAS,
                }
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

    async def remove_alias(self):
        payload = await request.json(default={})
        alias = str(payload.get("alias", "")).strip() if isinstance(payload, dict) else ""
        try:
            async with self._mutation_lock:
                success, message = self.voice_mgr.remove_operator_alias(alias)
            if not success:
                raise ValueError(message)
            await self._audit("remove_alias", alias)
            return json_response({"removed": True, "alias": alias, "message": message})
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

    async def operators(self):
        """PRTS 干员列表，并标出本地已有基础语音的干员。"""
        refresh = str(request.query.get("refresh", "")).strip() in {"1", "true"}
        await self.scan_callback(False)
        catalog = await self.voice_mgr.get_operator_catalog(force_refresh=refresh)
        local = {
            character
            for character in self.voice_mgr.voice_files
            if (parsed := self.voice_mgr._parse_character_reference(character))
            and not parsed[1]
        }
        items = [
            {
                "name": item["name"],
                "addedAt": item.get("addedAt") or None,
                "local": item["name"] in local,
            }
            for item in catalog.get("items", [])
        ]
        fetched_at = catalog.get("fetchedAt")
        return json_response(
            {
                "items": items,
                "fetchedAt": (
                    datetime.fromtimestamp(fetched_at, timezone.utc).isoformat(
                        timespec="seconds"
                    )
                    if fetched_at
                    else None
                ),
                "stale": bool(catalog.get("stale")),
                "error": catalog.get("error"),
            }
        )

    def _avatar_thumbnail(self, character: str) -> Optional[str]:
        """返回头像缩略图的 data URL；源头像不存在时返回 None。"""
        if not self.voice_mgr._is_safe_component(
            character,
            self.voice_mgr.MAX_CHARACTER_LENGTH,
        ):
            return None

        source = self.voice_mgr.assets_dir / f"{character}.png"
        thumb = self.avatar_thumb_dir / f"{character}.webp"

        try:
            source_stat = source.stat()
        except OSError:
            return None

        try:
            stale = thumb.stat().st_mtime < source_stat.st_mtime
        except OSError:
            stale = True

        if stale:
            try:
                with PILImage.open(source) as image:
                    image = image.convert("RGBA")
                    image.thumbnail(
                        (constants.AVATAR_THUMB_SIZE, constants.AVATAR_THUMB_SIZE),
                        PILImage.Resampling.LANCZOS,
                    )
                    temp = thumb.with_suffix(".tmp")
                    # WebP 保留透明通道，体积约为 PNG 的四分之一。
                    image.save(temp, format="WEBP", quality=80, method=4)
                    os.replace(temp, thumb)
            except (OSError, ValueError) as exc:
                logger.debug(f"生成 {character} 头像缩略图失败: {exc}")
                return None

        try:
            data = thumb.read_bytes()
        except OSError:
            return None

        return "data:image/webp;base64," + base64.b64encode(data).decode("ascii")

    async def avatars(self):
        names = [
            name.strip()
            for name in str(request.query.get("names", "")).split(",")
            if name.strip()
        ][: constants.MAX_AVATAR_BATCH]

        def build() -> dict:
            return {name: self._avatar_thumbnail(name) for name in dict.fromkeys(names)}

        return json_response({"avatars": await asyncio.to_thread(build)})

    async def voice_text(self):
        """当前档案每条语音的台词：{语音: {语言代码: 台词}}，皮肤档案优先用皮肤台词。"""
        await self.scan_callback(False)

        try:
            character = self._canonical_character(request.query.get("character"))
        except ValueError as exc:
            return error_response(str(exc), status_code=404)

        parsed = self.voice_mgr._parse_character_reference(character)
        base = parsed[0]
        texts = await self.voice_mgr.get_voice_texts(base)
        merged = self.voice_mgr.library.lines(character, texts)
        return json_response({"character": character, "texts": merged})

    async def audit(self):
        limit = request.query.get("limit", 100, type=int)
        return json_response({"items": self._read_audit(limit)})

    async def terminate(self) -> None:
        self._closing = True
        handles = []
        for task_id, handle in self._task_handles.items():
            if not handle.done():
                self._cancel_once(handle, self._tasks[task_id])
                handles.append(handle)
        try:
            if handles:
                await wait_for_cleanup(asyncio.gather(*handles, return_exceptions=True))
        finally:
            await self._close_archive_snapshot()
