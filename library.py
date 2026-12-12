"""Local playlists, session-scoped pools and offline voice discovery."""

import hashlib
import json
import random
import re
import sys
import time
import wave
from array import array
from collections import defaultdict
from io import BytesIO
from pathlib import Path

from astrbot.api import logger

from . import constants
from .config import ConfigConflict


class VoiceLibrary:
    """Store named lists and pool definitions independently of the audio index."""

    def __init__(self, manager):
        self.manager = manager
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
            language = item["language"]
            if language == "auto":
                language = self.manager.choose_language(
                    character, priority, item["voice"]
                )
            if self.manager.get_voice_path(character, item["voice"], language):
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
        merged = {
            title: dict(lines)
            for title, lines in (texts.get("") or {}).items()
            if isinstance(lines, dict)
        }
        base, skin, selector = self.manager._parse_character_reference(reference)
        if skin and selector:
            resource = next(
                iter(self.manager._match_skin_packages(base, selector)), None
            )
            name = (
                self.manager.skin_metadata.get(base, {}).get(resource, {}).get("name")
            )
            for raw_name, titles in texts.items():
                if (
                    raw_name
                    and name
                    and self.manager._skin_name_from_label(f"({raw_name})", raw_name)
                    == name
                ):
                    for title, lines in titles.items():
                        if isinstance(lines, dict):
                            merged.setdefault(title, {}).update(lines)
        return merged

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
        if character:
            character = (
                self.manager.resolve_character_reference(character)[0] or character
            )
        count = 0
        rows = []
        files = self.manager.voice_files
        last_base = None
        for ref in sorted(files):
            parsed = self.manager._parse_character_reference(ref)
            if (
                not parsed
                or (parsed[1] and not parsed[2])
                or (character and character != ref)
            ):
                continue
            base = parsed[0]
            if last_base != base:
                last_base = base
                path = self.manager._voice_text_path(base)
                cached = self.manager._read_json_file(path) if path else None
                texts = (cached or {}).get("texts", {})
            merged = self.lines(ref, texts) if isinstance(texts, dict) else {}
            for code, titles in files[ref].items():
                if language and language != code:
                    continue
                for title in titles:
                    if voice and title != voice:
                        continue
                    line = merged.get(title, {}).get(code, "")
                    if query and query not in f"{ref} {title} {line}".casefold():
                        continue
                    if offset <= count < offset + limit:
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
                key = next(
                    iter(self.manager._match_skin_packages(parsed[0], parsed[2])), None
                )
                name = (
                    self.manager.skin_metadata.get(parsed[0], {})
                    .get(key, {})
                    .get("directory")
                )
                if not name:
                    continue
                root = root / "skin" / name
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
        try:
            stat = path.stat()
            if stat.st_size > constants.MAX_VOICE_BYTES:
                return path
            identity = hashlib.sha256(
                f"{path}/{stat.st_size}/{stat.st_mtime_ns}".encode()
            ).hexdigest()
            cache = self.manager.data_dir / "normalized"
            target = cache / f"{identity}.wav"
            if cache.resolve() != cache.absolute() or target.is_symlink():
                return path
            if target.is_file():
                return target
            with wave.open(str(path), "rb") as original:
                if original.getsampwidth() != 2 or original.getcomptype() != "NONE":
                    return path
                frames = original.readframes(
                    min(original.getnframes(), constants.MAX_VOICE_BYTES // 2)
                )
                params = original.getparams()
            samples = array("h", frames)
            if sys.byteorder != "little":
                samples.byteswap()
            peak = max(map(abs, samples), default=0)
            if not peak:
                return path
            rms = (sum(x * x for x in samples) / len(samples)) ** 0.5
            gain = min(4125 / rms, 32000 / peak, 8)
            out = array("h", (round(x * gain) for x in samples))
            if sys.byteorder != "little":
                out.byteswap()
            buffer = BytesIO()
            with wave.open(buffer, "wb") as output:
                output.setparams(params)
                output.writeframes(out.tobytes())
            self.manager._atomic_write_bytes(target, buffer.getvalue())
            # Do not evict recently queued audio while the adapter may still be reading it.
            for old in sorted(
                (
                    p
                    for p in cache.glob("*.wav")
                    if re.fullmatch(r"[a-f0-9]{64}", p.stem) and not p.is_symlink()
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[100:]:
                if old.stat().st_mtime < time.time() - 600:
                    old.unlink(missing_ok=True)
            return target
        except (wave.Error, EOFError, OSError, ValueError, OverflowError):
            return path
