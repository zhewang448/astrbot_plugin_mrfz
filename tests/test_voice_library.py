"""Offline regressions for v4 using synthetic WAVs and mocked PRTS endpoints."""

import asyncio
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_voice_safety import REPO, VM, Response, api, data, page, wav_bytes, write_wav

config = importlib.import_module("safety_plugin.config")


def load_main():
    """Import the real command handlers with an in-memory platform adapter.

    Returns:
        The isolated command module.
    """
    event = types.ModuleType("astrbot.api.event")
    components = types.ModuleType("astrbot.api.message_components")
    star = types.ModuleType("astrbot.api.star")

    def decorator(*args, **kwargs):
        return lambda fn: fn

    event.filter = SimpleNamespace(
        command=decorator,
        permission_type=decorator,
        event_message_type=decorator,
        EventMessageType=SimpleNamespace(ALL=1),
        PermissionType=SimpleNamespace(ADMIN=1),
    )
    event.AstrMessageEvent = object
    event.MessageChain = list
    components.Image = components.Record = SimpleNamespace(fromFileSystem=Path)
    components.Plain = str
    star.register = decorator
    star.Context = star.Star = star.StarTools = object
    with (
        patch.dict(sys.modules, {x.__name__: x for x in (event, components, star)}),
        patch.object(api, "AstrBotConfig", dict, create=True),
    ):
        return importlib.import_module("safety_plugin.main")


main = load_main()


class VoiceLibraryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mrfz-library-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.manager = VM(self.root, REPO)
        self.lib = self.manager.library
        self.one, self.two = list(VM.VOICE_RESOURCE_IDS)[:2]
        self.operator = self.manager.voices_dir / "Operator"
        self.cn = write_wav(self.operator / "cn" / f"{self.one}.wav")
        self.jp = write_wav(self.operator / "jp" / f"{self.two}.wav")
        self.manager.scan_voice_files()
        self.sid = "mock:GroupMessage:1"
        self.item = {"character": "Operator", "voice": self.two, "language": "auto"}
        self.pm = page.VoicePageManager(
            context=Mock(),
            voice_mgr=self.manager,
            custom_mappings={},
            save_custom_commands=lambda: True,
            scan_callback=AsyncMock(),
            valid_trigger=lambda x: True,
            default_download_langs=["cn"],
            default_download_skin=True,
            config_store=SimpleNamespace(current=config.PluginConfig()),
            apply_config=Mock(),
        )
        self.pm._audit = AsyncMock()
        self.addAsyncCleanup(self.pm.terminate)
        self.plugin = main.MyPlugin.__new__(main.MyPlugin)
        self.plugin.voice_mgr = self.manager
        self.plugin.voice_page = self.pm
        self.plugin.custom_mappings = self.pm.custom_mappings
        self.plugin.plugin_config = self.pm.config_store.current
        self.plugin._last_search = {}
        self.plugin._quizzes = {}
        self.plugin._cooldowns = {}
        self.plugin._scan_if_needed = AsyncMock()
        self.event = SimpleNamespace(
            message_str="go",
            unified_msg_origin=self.sid,
            get_sender_id=lambda: "user",
            send=AsyncMock(),
            plain_result=str,
            chain_result=list,
        )
        self.record = {
            "paths": {"中文": "voice_cn/operator"},
            "files": {self.one: "cn_001.wav", self.two: "cn_002.wav"},
            "texts": {},
        }

    async def test_appearance_is_per_user_and_shared_by_both_styles(self):
        routes = self.pm.context.register_web_api.call_args_list
        self.assertIn(
            (f"{page.PAGE_PREFIX}/appearance", ["GET", "POST"]),
            [(call.args[0], call.args[2]) for call in routes],
        )
        request = SimpleNamespace(username=None, method="GET", json=AsyncMock())
        with patch.object(page, "request", request):
            self.assertEqual((await self.pm.appearance())["status_code"], 403)
            request.username = "admin"
            self.assertEqual(await self.pm.appearance(), {"mode": "auto"})
            request.method = "POST"
            request.username = None
            self.assertEqual((await self.pm.appearance())["status_code"], 403)
            request.json.assert_not_called()
            request.username = "admin"
            for mode in ("light", "auto", "dark"):
                request.json.return_value = {"mode": mode}
                self.assertEqual(await self.pm.appearance(), {"mode": mode})
            for payload in ({"mode": "system"}, {"mode": []}, None, []):
                request.json.return_value = payload
                self.assertEqual((await self.pm.appearance())["status_code"], 400)
            request.method = "GET"
            self.pm.page_style = "classic"
            self.assertEqual(await self.pm.appearance(), {"mode": "dark"})
            request.username = "../other"
            self.assertEqual(await self.pm.appearance(), {"mode": "auto"})
            self.pm.apply_config.assert_not_called()

    async def test_legacy_migration_only_deduplicates_identical_recordings(self):
        legacy = self.operator / "skin" / "cn"
        modern = self.operator / "skin" / "Winter" / "cn"
        first = write_wav(legacy / f"{self.one}.wav")
        second = write_wav(legacy / f"{self.two}.wav", b"21")
        write_wav(modern / first.name)
        write_wav(modern / second.name, b"12")
        notes = legacy / "my-notes.txt"
        notes.write_text("preserve")
        with patch.object(
            self.manager, "fetch_character_voices", AsyncMock(return_value=(True, "ok"))
        ):
            await self.manager.migrate_legacy_skin_directories(["cn"])
        self.assertEqual(notes.read_text(), "preserve")
        self.assertFalse(first.exists())
        self.assertEqual(len(list((self.root / "migration_backups").rglob("*.wav"))), 2)
        conflicts = list((self.root / "migration_conflicts").rglob("*.wav"))
        self.assertEqual([p.read_bytes() for p in conflicts], [wav_bytes(b"21")])
        self.assertEqual((modern / second.name).read_bytes(), wav_bytes(b"12"))

    async def test_failed_migration_backup_keeps_original(self):
        old = write_wav(self.operator / "skin" / "cn" / f"{self.one}.wav")
        with (
            patch.object(
                self.manager, "fetch_character_voices", AsyncMock()
            ) as download,
            patch.object(
                self.manager, "_atomic_write_bytes", side_effect=OSError("simulated")
            ),
        ):
            await self.manager.migrate_legacy_skin_directories(["cn"])
        download.assert_not_called()
        self.assertEqual(old.read_bytes(), wav_bytes())

    async def test_auto_language_selects_available_title_across_page_and_chat(self):
        req = SimpleNamespace(
            json=AsyncMock(return_value={"trigger": "go", **self.item})
        )
        with patch.object(page, "request", req):
            self.assertTrue((await self.pm.save_binding())["saved"])
        self.assertEqual(
            (await self.pm.bindings())["items"][0]["resolvedLanguage"], "jp"
        )
        await self.plugin.on_message(self.event)
        self.event.send.assert_awaited_once_with([self.jp])
        self.jp.unlink()
        self.assertFalse((await self.pm.bindings())["items"][0]["available"])

    def test_unreadable_aliases_and_commands_are_never_replaced(self):
        alias = self.manager.operator_alias_file
        alias.write_text('{"old":"Operator"}')
        self.plugin.custom_cmd_file = self.root / "custom_commands.json"
        self.plugin.custom_cmd_file.write_text('{"original": {}}')
        with patch.object(Path, "read_text", side_effect=PermissionError("busy")):
            self.manager._load_operator_aliases()
            self.plugin.custom_mappings = self.plugin._load_custom_commands()
        self.assertFalse(self.manager.add_operator_alias("new", "Operator")[0])
        self.assertFalse(self.plugin._save_custom_commands())
        self.assertEqual(json.loads(alias.read_text()), {"old": "Operator"})
        self.assertIn("original", json.loads(self.plugin.custom_cmd_file.read_text()))

    def test_alias_save_keeps_last_known_good_copy(self):
        self.assertTrue(self.manager.add_operator_alias("old", "Operator")[0])
        self.assertTrue(self.manager.add_operator_alias("new", "Operator")[0])
        backup = self.manager.operator_alias_file.with_suffix(".json.bak")
        self.assertEqual(json.loads(backup.read_text()), {"old": "Operator"})

    async def test_cancellation_reindexes_partial_audio(self):
        wait = asyncio.Event()

        async def download(session, character, url, language, voice, **kwargs):
            if voice == self.one:
                write_wav(
                    self.manager.voices_dir / character / language / f"{voice}.wav"
                )
                wait.set()
                return "downloaded", "ok"
            await asyncio.Event().wait()

        with (
            patch.object(
                self.manager, "_get_voice_record", AsyncMock(return_value=self.record)
            ),
            patch.object(self.manager, "_download_with_retries", side_effect=download),
        ):
            task = asyncio.create_task(
                self.manager.fetch_character_voices("New", False, ["cn"])
            )
            await asyncio.wait_for(wait.wait(), 3)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertIsNotNone(self.manager.get_voice_path("New", self.one, "cn"))
        self.assertEqual(
            self.manager.get_voice_path("Operator", self.two, "jp"), self.jp
        )

    async def test_multiple_downloads_share_one_global_concurrency_limit(self):
        active = peak = 0

        async def download(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.005)
            active -= 1
            return "downloaded", "ok"

        with (
            patch.object(
                self.manager, "_get_voice_record", AsyncMock(return_value=self.record)
            ),
            patch.object(self.manager, "_download_with_retries", side_effect=download),
            patch.object(
                self.manager,
                "fetch_character_image",
                AsyncMock(return_value=(True, "ok")),
            ),
        ):
            await asyncio.gather(
                *(
                    self.manager.fetch_character_voices(str(i), False, ["cn"])
                    for i in range(5)
                )
            )
        self.assertEqual(peak, self.manager.DOWNLOAD_CONCURRENCY)

    async def test_incremental_does_not_replace_user_files_or_clear_pending_remap(self):
        self.manager._voice_remap_pending.add(("Operator", "cn"))
        write_wav(self.cn, b"34")
        with (
            patch.object(
                self.manager, "_get_voice_record", AsyncMock(return_value=self.record)
            ),
            patch.object(
                self.manager,
                "fetch_character_image",
                AsyncMock(return_value=(True, "ok")),
            ),
            patch.object(data.aiohttp, "ClientSession") as session,
        ):
            get = session.return_value.__aenter__.return_value.get = Mock(
                return_value=Response()
            )
            preview = await self.manager.incremental_update("", False)
            self.assertEqual(preview["items"][0]["missing"], 1)
            get.assert_not_called()
            result = await self.manager.incremental_update("Operator", True)
            self.assertEqual(result["items"][0]["downloaded"], 1)
            self.assertEqual(get.call_count, 1)
        self.assertEqual(self.cn.read_bytes(), wav_bytes(b"34"))
        self.assertTrue(self.manager.needs_voice_resource_remap("Operator", "cn"))

    async def test_partial_task_deduplicates_and_retries(self):
        async def fetch(*args, stats, **kwargs):
            stats["failed"] = 1
            return True, "partial"

        req = SimpleNamespace(
            username="admin", json=AsyncMock(return_value={"character": "Operator"})
        )
        with (
            patch.object(page, "request", req),
            patch.object(self.manager, "fetch_character_voices", side_effect=fetch),
        ):
            first = await self.pm.start_fetch()
            other = await self.pm.start_fetch()
            self.assertEqual(first["id"], other["id"])
            await self.pm._task_handles[first["id"]]
            record = self.pm._tasks[first["id"]]
            self.assertEqual(record["status"], "partial")
            self.assertTrue(record["retryable"])
            req.json = AsyncMock(return_value={"id": first["id"]})
            retry = await self.pm.retry_task()
            self.assertNotEqual(first["id"], retry["id"])
            req.json = AsyncMock(return_value={"id": retry["id"]})
            await self.pm.cancel_task()
            self.assertEqual(self.pm._tasks[retry["id"]]["status"], "cancelled")

    async def test_create_only_binding_preserves_existing_trigger(self):
        req = SimpleNamespace(
            json=AsyncMock(
                return_value={
                    **self.item,
                    "trigger": "hello",
                    "language": "jp",
                    "createOnly": True,
                }
            )
        )
        with patch.object(page, "request", req):
            self.assertTrue((await self.pm.save_binding())["saved"])
            self.pm.custom_mappings["hello"]["voice"] = self.one
            self.assertEqual((await self.pm.save_binding())["status_code"], 400)
            self.assertEqual(self.pm.custom_mappings["hello"]["voice"], self.one)

    async def test_page_search_duplicates_and_update_report(self):
        req = SimpleNamespace(
            query={"language": "jp", "voice": self.two},
            username="admin",
            json=AsyncMock(return_value={"character": "Operator", "apply": False}),
        )
        with (
            patch.object(page, "request", req),
            patch.object(
                self.manager, "_get_voice_record", AsyncMock(return_value=self.record)
            ),
        ):
            match = await self.pm.search()
            self.assertEqual(match["total"], 1)
            self.assertEqual(match["items"][0]["voice"], self.two)
            req.query = {"offset": "bad"}
            self.assertEqual((await self.pm.search())["status_code"], 400)
            duplicates = await self.pm.duplicates()
            self.assertEqual(duplicates["reclaimableBytes"], self.cn.stat().st_size)
            self.assertTrue(self.jp.is_file())
            queued = await self.pm.updates()
            await self.pm._task_handles[queued["id"]]
            report = self.pm._tasks[queued["id"]]
            self.assertEqual(report["status"], "completed")
            self.assertEqual(report["result"]["items"][0]["missing"], 1)
            req.json = AsyncMock(return_value={"apply": "false"})
            self.assertEqual((await self.pm.updates())["status_code"], 400)

    async def test_page_cancellation_registers_interrupted_downloads(self):
        started = asyncio.Event()

        async def interrupted(character, *args, **kwargs):
            write_wav(self.manager.voices_dir / character / "cn" / f"{self.one}.wav")
            started.set()
            await asyncio.Event().wait()

        req = SimpleNamespace(
            username="admin", json=AsyncMock(return_value={"character": "New"})
        )
        with (
            patch.object(page, "request", req),
            patch.object(
                self.manager, "fetch_character_voices", side_effect=interrupted
            ),
        ):
            queued = await self.pm.start_fetch()
            await asyncio.wait_for(started.wait(), 3)
            req.json = AsyncMock(return_value={"id": queued["id"]})
            await self.pm.cancel_task()
            await asyncio.gather(
                self.pm._task_handles[queued["id"]], return_exceptions=True
            )
        self.assertEqual(self.pm._tasks[queued["id"]]["status"], "cancelled")
        self.assertIsNotNone(self.manager.get_voice_path("New", self.one, "cn"))

    async def test_pool_choices_sessions_and_cooldown(self):
        cn = {**self.item, "voice": self.one}
        pool = {"trigger": "go", "scope": "", "mode": "cycle", "items": [cn, self.item]}
        local = {**pool, "scope": self.sid, "items": [self.item]}
        self.lib.save(
            {"revision": self.lib.revision, "pools": [local, pool], "playlists": []}
        )
        await self.plugin.on_message(self.event)
        await self.plugin.on_message(self.event)
        self.event.send.assert_awaited_once_with([self.jp])
        self.event.unified_msg_origin = "mock:GroupMessage:2"
        await self.plugin.on_message(self.event)
        self.assertEqual(self.event.send.await_args.args[0], [self.cn])
        self.plugin.plugin_config.trigger_cooldown = 0
        await self.plugin.on_message(self.event)
        self.assertEqual(self.event.send.await_args.args[0], [self.jp])
        self.plugin.plugin_config.disabled_trigger_sessions = [
            self.event.unified_msg_origin
        ]
        await self.plugin.on_message(self.event)
        self.assertEqual(self.event.send.await_count, 3)
        pool = {**self.lib.pools[("", "go")], "mode": "random"}
        self.assertNotEqual(
            self.lib.select(pool, "x", []), self.lib.select(pool, "x", [])
        )

    async def test_library_optimistic_concurrency_and_reload(self):
        snapshot = {
            "revision": self.lib.revision,
            "playlists": [{"name": "Favorites", "items": [self.item]}],
            "pools": [],
        }
        req = SimpleNamespace(method="POST", json=AsyncMock(return_value=snapshot))
        with patch.object(page, "request", req):
            saved = await self.pm.library()
            conflict = await self.pm.library()
        self.assertNotEqual(snapshot["revision"], saved["revision"])
        self.assertEqual(conflict["status_code"], 409)
        restored = VM(self.root, REPO).library
        self.assertEqual(restored.data["playlists"], snapshot["playlists"])
        with self.assertRaises(ValueError):
            restored.save(
                {
                    "revision": restored.revision,
                    "pools": [{"trigger": "x", "items": [{**self.item, "weight": 0}]}],
                    "playlists": [],
                }
            )
        self.assertEqual(restored.data["playlists"], snapshot["playlists"])

    async def test_search_playlists_subtitles_and_quiz_are_isolated(self):
        self.manager._store_voice_texts(
            "Operator", {"": {self.two: {"jp": "博士你好"}}}
        )
        self.plugin.plugin_config.show_voice_text = True
        self.event.message_str = "方舟台词搜索 博士"
        rows = [x async for x in self.plugin.search_lines(self.event)]
        self.assertIn("匹配 1 条", rows[0])
        self.assertEqual(
            [x async for x in self.plugin.play_search(self.event)],
            ["博士你好", [self.jp]],
        )
        self.event.unified_msg_origin = "mock:GroupMessage:2"
        self.assertIn("过期", [x async for x in self.plugin.play_search(self.event)][0])
        await self.plugin._edit_library(
            name="收藏", character="Operator", voice=self.two
        )
        self.assertEqual(
            [x async for x in self.plugin.play_favorite(self.event)],
            ["博士你好", [self.jp]],
        )
        start = [x async for x in self.plugin.quiz(self.event)]
        self.assertEqual(len(start), 2)
        self.event.unified_msg_origin = self.sid
        self.assertIn(
            "开始",
            [x async for x in self.plugin.quiz_answer(self.event, "Operator")][0],
        )
        self.event.unified_msg_origin = "mock:GroupMessage:2"
        self.assertIn(
            "猜对",
            [x async for x in self.plugin.quiz_answer(self.event, "Operator")][0],
        )

    def test_search_skin_text_fallback_duplicates_and_normalized_copy(self):
        write_wav(self.operator / "skin" / "Winter" / "cn" / f"{self.two}.wav")
        self.manager.scan_voice_files()
        self.manager._store_voice_texts(
            "Operator",
            {"": {self.one: {"cn": "base"}}, "Winter": {self.two: {"cn": "skin"}}},
        )
        self.assertEqual(self.lib.search("skin")["total"], 1)
        self.assertEqual(self.lib.search("base")["total"], 2)
        self.assertEqual(
            self.lib.duplicates()["reclaimableBytes"], self.cn.stat().st_size * 2
        )
        original = self.cn.read_bytes()
        output = self.lib.normalize(self.cn)
        self.assertNotEqual(output, self.cn)
        self.assertNotEqual(output.read_bytes(), original)
        self.assertEqual(self.cn.read_bytes(), original)
        self.assertTrue(self.manager._is_valid_wav_file(output))

    def test_exact_search_uses_one_archive_and_paging_skips_unneeded_texts(self):
        for i in range(12):
            name = f"Unit{i:02d}"
            write_wav(self.manager.voices_dir / name / "fr" / f"{self.one}.wav")
            self.manager._store_voice_texts(
                name, {"": {self.one: {"fr": f"Bonjour {i}"}}}
            )
        self.manager.scan_voice_files()
        self.assertTrue(self.manager.add_operator_alias("Last", "Unit11")[0])
        with (
            patch.object(
                self.manager, "_read_json_file", wraps=self.manager._read_json_file
            ) as read,
            patch.object(
                self.manager,
                "_parse_character_reference",
                wraps=self.manager._parse_character_reference,
            ) as parse,
        ):
            hit = self.lib.search("BONJOUR", "last", "fr", self.one, 0, 1)
            self.assertEqual(hit["total"], 1)
            self.assertEqual(hit["items"][0]["text"], "Bonjour 11")
            self.assertLessEqual(parse.call_count, 3)
            self.assertEqual(read.call_count, 1)
            read.reset_mock()
            result = self.lib.search(language="fr", offset=5, limit=2)
            self.assertEqual(result["total"], 12)
            self.assertEqual(
                [row["text"] for row in result["items"]], ["Bonjour 5", "Bonjour 6"]
            )
            self.assertEqual(read.call_count, 2)
            read.reset_mock()
            self.assertEqual(self.lib.search(offset=14), {"items": [], "total": 14})
            self.assertEqual(self.lib.search(character="Missing")["total"], 0)
            self.assertEqual(self.lib.search(language="us")["total"], 0)
            read.assert_not_called()
            result = self.lib.search("bonjour", offset=11, limit=1)
            self.assertEqual(result["total"], 12)
            self.assertEqual(result["items"][0]["character"], "Unit11")

    def test_partial_text_corruption_preserves_valid_base_and_skin_lines(self):
        write_wav(self.operator / "skin" / "Winter" / "cn" / f"{self.two}.wav")
        self.manager.scan_voice_files()
        ref = "Operator皮肤[Winter]"
        self.manager._store_voice_texts(
            "Operator",
            {
                "": {self.one: {"cn": "base"}, self.two: {"cn": None}},
                "Winter": {self.one: {"cn": []}, self.two: {"cn": "skin"}},
            },
        )
        rows = self.lib.search(character=ref)["items"]
        self.assertEqual([r["text"] for r in rows], ["base", "skin"])
        self.manager._store_voice_texts("Operator", {"": [], "Winter": "broken"})
        rows = self.lib.search(character=ref)["items"]
        self.assertEqual([r["text"] for r in rows], ["", ""])

    def test_page_and_playback_keep_skin_snapshot_until_partial_rescan(self):
        path = write_wav(self.operator / "skin" / "Winter" / "fr" / f"{self.one}.wav")
        self.manager.scan_voice_files()
        ref = "Operator皮肤[Winter]"
        old_id = self.pm._skin_package(ref)[1]
        new_id, _, _ = self.manager._register_skin_metadata(
            "Operator", "中文(Winter)", "voice_cn/id_123", "cn"
        )
        self.assertNotEqual(old_id, new_id)
        self.assertNotIn(old_id, self.manager.skin_metadata["Operator"])
        self.assertEqual(self.pm._all_archives()[-1]["resourceId"], old_id)
        self.assertEqual(self.manager.get_voice_path(ref, self.one, "fr"), path)
        self.manager.scan_voice_files("Operator")
        self.assertEqual(self.pm._all_archives()[-1]["resourceId"], new_id)
        self.assertEqual(self.manager.get_skin_name_matches(old_id), [])
        self.assertEqual(self.manager.get_skin_name_matches(new_id), [ref])

    async def test_pool_and_binding_only_validate_selected_language_once(self):
        self.pm.custom_mappings["go"] = {
            "character": "Operator",
            "voice": self.two,
            "lang": None,
        }
        pool = {"trigger": "go", "items": [self.item], "mode": "cycle"}
        with patch.object(
            self.manager, "get_voice_path", wraps=self.manager.get_voice_path
        ) as check:
            self.assertEqual(self.lib.select(pool, self.sid, ["jp"])["language"], "jp")
            check.assert_called_once_with("Operator", self.two, "jp")
            check.reset_mock()
            self.pm.config_store.current.language_priority = ["jp"]
            self.assertTrue((await self.pm.bindings())["items"][0]["available"])
            check.assert_called_once_with("Operator", self.two, "jp")
            self.jp.unlink()
            self.assertIsNone(self.lib.select(pool, self.sid, ["jp"]))
            self.assertFalse((await self.pm.bindings())["items"][0]["available"])

    async def test_binding_save_failure_restores_chat_and_page_state(self):
        mappings = self.plugin.custom_mappings
        old = {"character": "Operator", "voice": self.one, "lang": "cn"}
        mappings["go"] = old
        self.plugin._save_custom_commands = self.pm.save_custom_commands = Mock(
            return_value=False
        )
        request = SimpleNamespace(
            json=AsyncMock(return_value={"trigger": "go", **self.item})
        )
        with patch.object(page, "request", request):
            self.assertEqual((await self.pm.save_binding())["status_code"], 400)
            self.assertIs(mappings["go"], old)
            self.assertEqual((await self.pm.remove_binding())["status_code"], 500)
            self.assertIs(mappings["go"], old)
            self.pm._audit.assert_not_called()
        command = self.plugin.mrfz_bind(self.event, "new", "Operator", self.two)
        self.assertIn("绑定失败", [x async for x in command][0])
        self.assertNotIn("new", mappings)
        command = self.plugin.mrfz_unbind(self.event, "go")
        self.assertIn("解绑失败", [x async for x in command][0])
        self.assertIs(mappings["go"], old)
        with self.assertRaises(OSError):
            main.persist_binding(mappings, Mock(side_effect=OSError()), "go", None)
        self.assertIs(mappings["go"], old)

    def test_release_versions(self):
        self.assertEqual(data.constants.PLUGIN_VERSION, "4.0.1")
        self.assertIn("version: v4.0.1", (REPO / "metadata.yaml").read_text("utf-8"))
