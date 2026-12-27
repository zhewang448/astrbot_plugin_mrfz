"""Offline checks for shared startup tasks and PRTS cache freshness."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_voice_library import main
from test_voice_safety import REPO, VM, data


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = main.MyPlugin.__new__(main.MyPlugin)
        self.plugin.voice_mgr = Mock(last_scan_time=time.monotonic())
        self.plugin._last_scan_time = 0
        self.plugin._scan_lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.plugin._startup_task = asyncio.create_task(self.ready.wait())
        self.addAsyncCleanup(self.plugin.terminate)

    async def test_cancelled_reader_does_not_cancel_shared_startup(self):
        reader = asyncio.create_task(self.plugin._scan_if_needed())
        other = asyncio.create_task(self.plugin._scan_if_needed())
        await asyncio.sleep(0)  # Both readers are now waiting for the same task.
        self.assertFalse(reader.done())
        self.assertFalse(other.done())
        reader.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await reader
        self.assertFalse(self.plugin._startup_task.done())
        self.ready.set()
        await other
        self.plugin.voice_mgr.scan_voice_files.assert_not_called()

    async def test_terminate_still_cancels_startup_and_releases_waiter(self):
        reader = asyncio.create_task(self.plugin._scan_if_needed())
        await asyncio.sleep(0)
        await self.plugin.terminate()
        self.assertTrue(self.plugin._startup_task.cancelled())
        with self.assertRaises(asyncio.CancelledError):
            await reader


class CacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mrfz-cache-")
        self.addCleanup(temp.cleanup)
        self.mgr = VM(Path(temp.name), REPO)
        self.items = [{"name": "Operator"}]
        self.texts = {"": {"Title": {"fr": "Bonjour"}}}

    def seed(self, stamp):
        self.mgr._operator_catalog = {"items": self.items, "fetchedAt": stamp}
        payload = {"version": data.constants.VOICE_RECORD_VERSION, "fetchedAt": stamp}
        self.mgr._atomic_write_json(
            self.mgr._voice_text_path("Operator"), {**payload, "texts": self.texts}
        )
        self.mgr._voice_records["Operator"] = {
            **payload,
            "record": {
                "paths": {"中文": "voice_cn/operator"},
                "files": {"Title": "cn_001.wav"},
            },
        }

    async def test_fresh_caches_avoid_requests(self):
        self.seed(time.time())
        with (
            patch.object(data.aiohttp, "ClientSession") as session,
            patch.object(self.mgr, "_get_voice_record") as lookup,
        ):
            catalog = await self.mgr.get_operator_catalog()
            self.assertFalse(catalog["stale"])
            self.assertEqual(catalog["items"], self.items)
            self.assertEqual(await self.mgr.get_voice_texts("Operator"), self.texts)
            self.assertIsNotNone(self.mgr._cached_voice_record("Operator"))
            session.assert_not_called()
            lookup.assert_not_awaited()

    async def test_chat_and_page_share_one_read_of_valid_catalog_entries(self):
        self.mgr._atomic_write_json(
            self.mgr.operator_catalog_file,
            {
                "items": [None, {}, {"name": "../invalid"}, *self.items],
                "fetchedAt": str(time.time()),
            },
        )
        with (
            patch.object(data.aiohttp, "ClientSession") as session,
            patch.object(
                self.mgr, "_read_json_file", wraps=self.mgr._read_json_file
            ) as read,
        ):
            self.assertEqual(self.mgr.cached_operator_names(), ["Operator"])
            catalog = await self.mgr.get_operator_catalog()
            self.assertEqual(catalog["items"], self.items)
            self.assertIsInstance(catalog["fetchedAt"], float)
            read.assert_called_once_with(self.mgr.operator_catalog_file)
            session.assert_not_called()

    async def test_avatar_verification_once_per_operator_including_skin_only(self):
        self.mgr.voice_index = {
            "Operator": ["cn", "jp"],
            "Operator皮肤": ["jp"],
            "Operator皮肤[One]": ["jp"],
            "Operator皮肤[Two]": ["jp"],
            "Other皮肤": ["fr"],
            "Other皮肤[One]": ["fr"],
        }
        with (
            patch.object(self.mgr, "_is_valid_png_file", return_value=True) as verify,
            patch.object(data.aiohttp, "ClientSession") as session,
        ):
            await self.mgr.ensure_assets()
            session.assert_not_called()
            self.assertCountEqual(
                [call.args[0].name for call in verify.call_args_list],
                ["Operator.png", "Other.png"],
            )

    async def test_progress_error_drains_downloads_before_session_close_and_rescan(
        self,
    ):
        one, two = list(VM.VOICE_RESOURCE_IDS)[:2]
        record = {
            "paths": {"中文": "voice_cn/operator"},
            "files": {one: "cn_001.wav", two: "cn_002.wav"},
        }
        started = asyncio.Event()
        pending = None
        order = []

        async def download(session, character, url, language, voice, **kwargs):
            nonlocal pending
            if voice == one:
                await started.wait()
                return "downloaded", "ok"
            pending = asyncio.current_task()
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)  # Cancellation alone is not a completed cleanup.
                order.append("drained")

        with (
            patch.object(data.aiohttp, "ClientSession") as session,
            patch.object(self.mgr, "_get_voice_record", return_value=record),
            patch.object(self.mgr, "_download_with_retries", side_effect=download),
            patch.object(
                self.mgr, "scan_voice_files", side_effect=lambda _: order.append("scan")
            ),
        ):
            session.return_value.__aexit__.side_effect = lambda *_: order.append(
                "close"
            )
            try:
                ok, message = await asyncio.wait_for(
                    self.mgr.fetch_character_voices(
                        "Operator",
                        False,
                        ["cn"],
                        progress=Mock(side_effect=RuntimeError("progress failed")),
                    ),
                    timeout=3,
                )
                self.assertFalse(ok)
                self.assertIn("progress failed", message)
                self.assertEqual(order, ["drained", "close", "scan"])
                self.assertTrue(pending.cancelled())
            finally:
                if pending and not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def test_invalid_timestamps_refresh_and_keep_stale_data_when_offline(self):
        for stamp in (None, "bad timestamp", time.time() + 3600, 0):
            with (
                self.subTest(stamp=stamp),
                patch.object(data.aiohttp, "ClientSession") as session,
                patch.object(
                    data.prts,
                    "fetch_operator_catalog",
                    side_effect=data.PRTSLookupError("offline"),
                ) as fetch,
                patch.object(
                    self.mgr,
                    "_get_voice_record",
                    side_effect=data.PRTSLookupError("offline"),
                ) as lookup,
            ):
                self.seed(stamp)
                self.assertIsNone(self.mgr._cached_voice_record("Operator"))
                catalog = await self.mgr.get_operator_catalog()
                self.assertTrue(catalog["stale"])
                self.assertEqual(catalog["error"], "offline")
                self.assertEqual(catalog["items"], self.items)
                if stamp != 0:
                    self.assertIsNone(catalog["fetchedAt"])
                self.assertEqual(await self.mgr.get_voice_texts("Operator"), self.texts)
                fetch.assert_awaited_once()
                session.return_value.__aexit__.assert_awaited_once()
                lookup.assert_awaited_once_with("Operator")
