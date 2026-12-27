"""Local playlists, session-scoped pools and offline voice discovery."""

import hashlib
import json
import random
from collections import OrderedDict, defaultdict
from collections.abc import Callable
from pathlib import Path
from sys import getsizeof
from threading import Lock
from typing import NamedTuple
from weakref import WeakValueDictionary

from astrbot.api import logger

from . import constants
from .config import ConfigConflict
from .normalized_cache import NormalizedCache


class _CachedMatches(NamedTuple):
    signature: tuple
    archives: list
    hits: dict
    size: int


def persist_binding(
    mappings: dict,
    save: Callable[[], bool],
    trigger: str,
    value: dict | None,
) -> bool:
    """写入或删除一条快捷绑定。保存失败或抛错时恢复共享字典中的原值。"""
    missing = object()
    previous = mappings.get(trigger, missing)
    if value is None:
        mappings.pop(trigger, None)
    else:
        mappings[trigger] = value
    saved = False
    try:
        saved = save()
        return saved
    finally:
        if not saved:
            if previous is missing:
                mappings.pop(trigger, None)
            else:
                mappings[trigger] = previous


class VoiceLibrary:
    """Store named lists and pool definitions independently of the audio index."""

    _MAX_SEARCH_ENTRIES = 4096
    _MAX_SEARCH_BYTES = 32 * 1024 * 1024

    def __init__(self, manager):
        self.manager = manager
        self._normalized = NormalizedCache(self.manager)
        self._search_lock = Lock()
        self._search_readers = WeakValueDictionary()
        self._search_cache = OrderedDict()
        self._search_bytes = 0
        self.path = manager.data_dir / "voice_library.json"
        self.last_choices = {}
        self.read_error = False
        try:
            self.data = self.validate(json.loads(self.path.read_text("utf-8")))
        except FileNotFoundError:
            self.data = {"playlists": [], "pools": []}
        except (OSError, ValueError, TypeError) as exc:
            self.data = {"playlists": [], "pools": []}
            self.read_error = True
            logger.error(f"Cannot load the voice library. Writes disabled: {exc}")
        self._update_revision()

    def validate(self, payload: dict) -> dict:
        """Validate imported items without requiring audio to be installed.

        Args:
            payload: A full library snapshot.

        Returns:
            Normalized lists and pools without client-only properties.

        Raises:
            ValueError: A record is invalid or ambiguous.
        """
        if not isinstance(payload, dict):
            raise ValueError("请提供完整的收藏与语音池")
        result = {"playlists": [], "pools": []}
        total = 0
        for section in result:
            records = payload.get(section)
            if not isinstance(records, list) or len(records) > 500:
                raise ValueError("每类最多保存 500 个列表")
            seen = set()
            for record in records:
                if not isinstance(record, dict) or not isinstance(
                    record.get("items"), list
                ):
                    raise ValueError("列表缺少 items 数组")
                is_pool = section == "pools"
                key = "trigger" if is_pool else "name"
                title = record.get(key)
                if (
                    not isinstance(title, str)
                    or not title.strip()
                    or len(title.strip()) > constants.MAX_TRIGGER_LENGTH
                    or not title.strip().replace("　", " ").isprintable()
                ):
                    raise ValueError(
                        f"名称必须为 1 到 {constants.MAX_TRIGGER_LENGTH} 个可见字符"
                    )
                title = title.strip()
                entry = {key: title, "items": []}
                scope = ""
                if is_pool:
                    scope = record.get("scope", "")
                    mode = record.get("mode", "random")
                    if (
                        not isinstance(scope, str)
                        or len(scope) > 512
                        or (
                            scope
                            and (
                                len(scope.split(":", 2)) != 3
                                or not all(s.strip() for s in scope.split(":", 2))
                                or not scope.isprintable()
                            )
                        )
                    ):
                        raise ValueError("语音池请使用完整 SID 或留空")
                    scope = scope.strip()
                    if mode not in ("random", "cycle") or not record["items"]:
                        raise ValueError("语音池需要有效的播放模式和至少一条语音")
                    entry.update(scope=scope, mode=mode)
                if (scope, title) in seen:
                    raise ValueError("列表名或同会话触发词重复")
                seen.add((scope, title))
                total += len(record["items"])
                if total > 10000 or len(record["items"]) > 1000:
                    raise ValueError("一个列表最多 1000 条，所有列表合计最多 10000 条")
                for item in record["items"]:
                    if not isinstance(item, dict):
                        raise ValueError("语音条目无效")
                    character = item.get("character")
                    language = item.get("language", "auto")
                    voice = item.get("voice")
                    if (
                        not self.manager.validate_character(character)
                        or not isinstance(voice, str)
                        or voice not in constants.VOICE_DESCRIPTIONS
                        or not isinstance(language, str)
                        or (
                            language != "auto"
                            and language not in constants.LANGUAGE_MAP
                        )
                    ):
                        raise ValueError("语音的干员、台词或语言无效")
                    audio = {
                        "character": character.strip(),
                        "voice": voice,
                        "language": language,
                    }
                    if is_pool:
                        weight = item.get("weight", 1)
                        if type(weight) is not int or not 1 <= weight <= 100:
                            raise ValueError("权重应为 1 至 100 的整数")
                        audio["weight"] = weight
                    entry["items"].append(audio)
                result[section].append(entry)
        return result

    def _update_revision(self):
        self.revision = hashlib.sha256(
            json.dumps(self.data, sort_keys=True).encode()
        ).hexdigest()
        self.pools = {(p["scope"], p["trigger"]): p for p in self.data["pools"]}
        self.last_choices.clear()

    def save(self, payload: dict) -> None:
        """Replace the library atomically after an optimistic concurrency check.

        Args:
            payload: Full snapshot with the revision seen by the caller.

        Raises:
            ValueError: The library is unreadable or the replacement is invalid.
            ConfigConflict: Another writer has already changed this revision.
            OSError: The new data or backup could not be written.
        """
        if self.read_error:
            raise ValueError(
                "语音库读取异常，已阻止覆盖。请检查 voice_library.json 并重载"
            )
        if not isinstance(payload, dict) or payload.get("revision") != self.revision:
            raise ConfigConflict("收藏已变更，请重新加载后再保存")
        data = self.validate(payload)
        self.manager.save_user_json(self.path, data)
        self.data = data
        self._update_revision()

    def select(self, pool: dict, session: str, priority: list[str]) -> dict | None:
        """Pick a playable pool item, tracking the last choice per session.

        Args:
            pool: Validated pool definition.
            session: Full AstrBot session ID.
            priority: Order for automatic language selection.

        Returns:
            A resolved line or None when every item is unavailable.
        """
        key = (session, pool["trigger"])
        last = self.last_choices.get(key)
        choices = []
        for item in pool["items"]:
            character, _ = self.manager.resolve_character_reference(item["character"])
            if not character:
                continue
            language = self.manager.playable_language(
                character, item["voice"], item["language"], priority
            )
            if language:
                choices.append({**item, "character": character, "language": language})
        if not choices:
            return None
        if pool["mode"] == "cycle":
            index = choices.index(last) + 1 if last in choices else 0
            selected = choices[index % len(choices)]
        else:
            eligible = [
                x
                for x in choices
                if not last
                or any(x[k] != last[k] for k in ("character", "voice", "language"))
            ] or choices
            selected = random.choices(
                eligible, weights=[x["weight"] for x in eligible]
            )[0]
        if len(self.last_choices) >= 4096:
            self.last_choices.pop(next(iter(self.last_choices)))
        self.last_choices[key] = selected
        return selected

    def lines(self, reference: str, texts: dict) -> dict:
        """Merge base and skin translations for one archive.

        Args:
            reference: Canonical operator or skin reference.
            texts: Parsed PRTS text map.

        Returns:
            Localized voice lines by title.
        """
        parsed = self.manager._parse_character_reference(reference)
        return self._merge_lines(texts, self._skin_name(parsed))

    def _skin_name(self, parsed):
        base, skin, selector = parsed
        package = (
            self.manager.skin_package(base, selector) if skin and selector else None
        )
        return package.name if package else None

    def _merge_lines(self, texts, name):
        merged = {}
        if not isinstance(texts, dict):
            return merged

        def overlay(titles):
            if not isinstance(titles, dict):
                return
            for title, lines in titles.items():
                if isinstance(lines, dict):
                    merged.setdefault(title, {}).update(
                        (code, text)
                        for code, text in lines.items()
                        if isinstance(text, str)
                    )

        overlay(texts.get(""))
        if name:
            for raw_name, titles in texts.items():
                if (
                    raw_name
                    and self.manager._skin_name_from_label(f"({raw_name})", raw_name)
                    == name
                ):
                    overlay(titles)
        return merged

    @staticmethod
    def _text_signature(path):
        if path is None:
            return None
        try:
            stat = path.stat()
        except FileNotFoundError:
            return ()
        except OSError:
            return None
        return (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )

    def _matches(self, key, archives):
        """Cache immutable hits, never the mutable rows handed to callers."""
        base, query, *_ = key
        path = self.manager._voice_text_path(base)
        # Serialize one operator, not an entire search or a scan. Parallel requests
        # for the same page share the first read even on a cold cache.
        with self._search_lock:
            reader = self._search_readers.setdefault(base, Lock())
        with reader:
            signature = self._text_signature(path)
            with self._search_lock:
                old = self._search_cache.pop(key, None)
                if old is not None:
                    if signature == old.signature and archives == old.archives:
                        self._search_cache[key] = old
                        return old.hits
                    self._search_bytes -= old.size

            payload = (
                self.manager._read_json_file(path) if path and signature != () else {}
            )
            texts = (payload or {}).get("texts", {})
            hits = {}
            # Include index tuples, matches, query and retained dialogue in the
            # budget. Reserve fixed overhead for the signature and LRU node.
            size = 1024 + sum(map(getsizeof, key))
            for ref, name, groups in archives:
                merged = self._merge_lines(texts, name)
                rows = []
                size += 256 + getsizeof(ref) + getsizeof(name)
                for code, titles in groups:
                    size += 128 + getsizeof(titles)
                    for title in titles:
                        line = merged.get(title, {}).get(code, "")
                        if query in f"{ref} {title} {line}".casefold():
                            rows.append((code, title, line))
                            size += 96 + getsizeof(line)
                hits[ref] = tuple(rows)

            # Do not pin transient read failures or a file replaced during I/O.
            if (
                signature is not None
                and payload is not None
                and size <= self._MAX_SEARCH_BYTES
                and signature == self._text_signature(path)
            ):
                with self._search_lock:
                    self._search_cache[key] = _CachedMatches(
                        signature, archives, hits, size
                    )
                    self._search_bytes += size
                    while (
                        len(self._search_cache) > self._MAX_SEARCH_ENTRIES
                        or self._search_bytes > self._MAX_SEARCH_BYTES
                    ):
                        _, removed = self._search_cache.popitem(last=False)
                        self._search_bytes -= removed.size
            return hits

    def _search_archives(self, character, language, voice):
        files = self.manager.voice_files
        if character:
            ref = self.manager.resolve_character_reference(character)[0] or character
            references = (ref,) if ref in files else ()
        else:
            references = sorted(files)
        for ref in references:
            parsed = self.manager._parse_character_reference(ref)
            if not parsed or (parsed[1] and not parsed[2]):
                continue
            groups = tuple(
                (code, (voice,) if voice else titles)
                for code, titles in files[ref].items()
                if (not language or language == code) and (not voice or voice in titles)
            )
            if groups:
                yield ref, parsed, groups

    def _keyword_search(self, query, character, language, voice, offset, limit):
        # Snapshot only relevant titles and skin names. Unrelated partial scans
        # leave an operator's key valid; never hold the scan lock during disk I/O.
        by_base = defaultdict(list)
        order = {}
        with self.manager.file_lock:
            for ref, parsed, groups in self._search_archives(
                character, language, voice
            ):
                order[ref] = parsed[0]
                snapshot = tuple((code, tuple(titles)) for code, titles in groups)
                by_base[parsed[0]].append((ref, self._skin_name(parsed), snapshot))

        # Other names may sort between an operator and its skins. Read each
        # operator once while emitting pages in the original reference order.
        count = 0
        rows = []
        pending = {}
        for ref, base in order.items():
            if ref not in pending:
                key = (base, query, ref if character else "", language, voice)
                pending.update(self._matches(key, by_base[base]))
            matches = pending.pop(ref)
            start = max(0, offset - count)
            stop = max(0, offset + limit - count)
            rows.extend(
                {"character": ref, "language": code, "voice": title, "text": line}
                for code, title, line in matches[start:stop]
            )
            count += len(matches)
        return {"items": rows, "total": count}

    def search(self, query="", character="", language="", voice="", offset=0, limit=50):
        """Search installed voices using locally cached PRTS translations.

        Args:
            query: Case-insensitive substring of character, title or dialogue.
            character: Optional exact archive.
            language: Optional exact language.
            voice: Optional exact title.
            offset: Number of matches to skip.
            limit: Maximum number of rows.

        Returns:
            A page of matches and the total number of matching lines.
        """
        query = query.strip().casefold()
        if query:
            return self._keyword_search(
                query, character, language, voice, offset, limit
            )
        count = 0
        rows = []
        end = offset + limit
        last_base = None
        texts = {}
        for ref, parsed, groups in self._search_archives(character, language, voice):
            base = parsed[0]
            merged = None
            for code, titles in groups:
                # 无关键词时总数由索引确定，页外分组无需读台词文件。
                if count + len(titles) <= offset or count >= end:
                    count += len(titles)
                    continue
                if merged is None:
                    if last_base != base:
                        path = self.manager._voice_text_path(base)
                        cached = self.manager._read_json_file(path) if path else None
                        texts = (cached or {}).get("texts", {})
                        last_base = base
                    merged = self._merge_lines(texts, self._skin_name(parsed))
                for title in titles:
                    line = merged.get(title, {}).get(code, "")
                    if offset <= count < end:
                        rows.append(
                            {
                                "character": ref,
                                "language": code,
                                "voice": title,
                                "text": line,
                            }
                        )
                    count += 1
        return {"items": rows, "total": count}

    def duplicates(self):
        """Group identical installed WAV files by size and digest, excluding skin fallback aliases.

        Returns:
            Distinct duplicate groups and estimated duplicate bytes.
        """
        sizes = defaultdict(list)
        files = self.manager.voice_files
        for ref, languages in files.items():
            parsed = self.manager._parse_character_reference(ref)
            if not parsed or (parsed[1] and not parsed[2]):
                continue
            root = self.manager.voices_dir / parsed[0]
            if parsed[1]:
                package = self.manager.skin_package(parsed[0], parsed[2])
                if not package:
                    continue
                root = root / "skin" / package.directory
            for lang, titles in languages.items():
                directory = root / lang
                if not self.manager._path_is_within(directory, self.manager.voices_dir):
                    continue
                for title, (path, size) in self.manager._local_voice_files(
                    directory
                ).items():
                    if title in titles:
                        sizes[size].append(
                            (path, {"character": ref, "voice": title, "language": lang})
                        )
        groups = []
        saved = 0
        for size, candidates in sizes.items():
            if len(candidates) < 2:
                continue
            hashes = defaultdict(list)
            for path, row in candidates:
                try:
                    hashes[self.manager._local_digest(path)].append(row)
                except OSError:
                    continue
            for items in hashes.values():
                if len(items) > 1:
                    groups.append({"bytes": size, "items": items})
                    saved += size * (len(items) - 1)
        return {"groups": groups, "reclaimableBytes": saved}

    def normalize(self, path: Path) -> Path:
        """Create a bounded playback copy targeting -18 dBFS RMS for 16-bit PCM.

        Args:
            path: Existing validated local WAV.

        Returns:
            Path to the normalized copy, or the original on unsupported audio.
        """
        return self._normalized.normalize(path)
