"""Deterministic cancellation barriers; all PRTS and dashboard inputs are local."""

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_voice_library import main
from test_voice_safety import REPO, VM, data, page, write_wav


class DownloadShutdownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mrfz-drain-")
        self.addCleanup(temp.cleanup)
        self.mgr = VM(Path(temp.name), REPO)
        self.title = next(iter(VM.VOICE_RESOURCE_IDS))
        self.target = self.mgr.voices_dir / "Probe" / "cn" / f"{self.title}.wav"
        self.pm = page.VoicePageManager(
            context=Mock(),
            voice_mgr=self.mgr,
            custom_mappings={},
            save_custom_commands=Mock(),
            scan_callback=AsyncMock(),
            valid_trigger=Mock(),
            default_download_langs=["cn"],
            default_download_skin=False,
            config_store=Mock(),
            apply_config=Mock(),
        )
        self.pm._audit = AsyncMock()
        self.req = SimpleNamespace(
            username="offline", json=AsyncMock(return_value={"character": "Probe"})
        )
        self.addAsyncCleanup(self.pm.terminate)
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def block_scan(self):
        """Expose the interval between submitting the thread and publishing the index."""
        loop = asyncio.get_running_loop()
        self.scanning = asyncio.Event()
        scan = self.mgr.scan_voice_files

        def pause(character=None):
            loop.call_soon_threadsafe(self.scanning.set)
            if not self.release.wait(5):
                raise TimeoutError("test did not unblock scan")
            scan(character)

        return patch.object(self.mgr, "scan_voice_files", side_effect=pause)

    async def exercise_cancel(self, during_download):
        started = asyncio.Event()
        record = {
            "paths": {"中文": "voice_cn/probe"},
            "files": {self.title: "cn_001.wav"},
        }

        async def download(*args, **kwargs):
            write_wav(self.target)
            started.set()
            if during_download:
                await asyncio.Event().wait()
            return "downloaded", "ok"

        with (
            patch.object(page, "request", self.req),
            patch.object(data.aiohttp, "ClientSession") as session,
            patch.object(self.mgr, "_get_voice_record", return_value=record),
            patch.object(self.mgr, "_download_with_retries", side_effect=download),
            patch.object(self.mgr, "fetch_character_image", return_value=(True, "")),
            self.block_scan() as scan,
        ):
            job = await self.pm.start_fetch()
            key = job["id"]
            handle = self.pm._task_handles[key]
            self.req.json.return_value = {"id": key}
            await asyncio.wait_for(started.wait(), 3)
            if not during_download:
                await asyncio.wait_for(self.scanning.wait(), 3)
            first = await self.pm.cancel_task()
            await asyncio.wait_for(self.scanning.wait(), 3)
            self.assertTrue(first["cancelled"])
            self.assertEqual(first, await self.pm.cancel_task())
            shutdown = asyncio.create_task(self.pm.terminate())
            try:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(shutdown.done())
                self.assertFalse(handle.done())
                self.assertTrue(self.mgr._lock_for("Probe").locked())
                self.assertEqual(self.pm._tasks[key]["status"], "running")
                self.assertFalse(self.pm._tasks[key]["retryable"])
                self.assertNotIn("Probe", self.mgr.voice_index)
                session.return_value.__aexit__.assert_awaited_once()
            finally:
                self.release.set()
                await asyncio.wait_for(shutdown, 3)
            scan.assert_called_once_with("Probe")
            self.assertTrue(handle.cancelled())
            self.assertFalse(self.pm._cancelling)
            self.assertEqual(self.pm._tasks[key]["status"], "cancelled")
            self.assertTrue(self.pm._tasks[key]["retryable"])
            self.assertEqual(first, await self.pm.cancel_task())
            self.assertEqual(
                self.mgr.get_voice_path("Probe", self.title, "cn"), self.target
            )
            self.pm._audit.assert_awaited_once()

    async def test_double_cancel_and_terminate_during_partial_fetch(self):
        await self.exercise_cancel(during_download=True)

    async def test_cancel_after_success_while_index_thread_still_running(self):
        await self.exercise_cancel(during_download=False)

    async def test_queued_cancel_is_idempotent_and_shutdown_rejects_new_work(self):
        with (
            patch.object(page, "request", self.req),
            patch.object(self.mgr, "fetch_character_voices") as fetch,
        ):
            job = await self.pm.start_fetch()
            self.req.json.return_value = {"id": job["id"]}
            first = await self.pm.cancel_task()
            self.assertEqual(first, await self.pm.cancel_task())
            await self.pm.terminate()
            self.assertEqual(self.pm._tasks[job["id"]]["status"], "cancelled")
            self.assertIn("error", await self.pm.retry_task())
            fetch.assert_not_awaited()

    async def test_direct_cancellations_hold_full_scan_lock_until_publication(self):
        plugin = main.MyPlugin.__new__(main.MyPlugin)
        plugin.voice_mgr = self.mgr
        plugin._scan_lock = asyncio.Lock()
        plugin._last_scan_time = 0
        write_wav(self.target)
        with self.block_scan() as scan:
            reader = asyncio.create_task(plugin._scan_if_needed(True))
            await asyncio.wait_for(self.scanning.wait(), 3)
            try:
                for _ in range(3):
                    reader.cancel()
                    await asyncio.sleep(0)
                self.assertTrue(plugin._scan_lock.locked())
                self.assertFalse(reader.done())
            finally:
                self.release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await reader
            self.assertFalse(plugin._scan_lock.locked())
            await plugin._scan_if_needed()
            scan.assert_called_once()
            self.assertIn("Probe", self.mgr.voice_index)

    async def test_unload_does_not_interrupt_audit_or_drop_its_handle(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def audit(*args, **kwargs):
            entered.set()
            await release.wait()

        self.pm._audit = AsyncMock(side_effect=audit)
        self.pm.MAX_TASK_ITEMS = 0
        job = self.pm._start_task(
            kind="updates",
            target="Probe",
            username="offline",
            runner=AsyncMock(return_value={}),
        )
        await asyncio.wait_for(entered.wait(), 3)
        handle = self.pm._task_handles[job["id"]]
        self.pm._trim_tasks()
        shutdown = asyncio.create_task(self.pm.terminate())
        try:
            await asyncio.sleep(0)
            self.assertFalse(shutdown.done())
            self.assertIn(job["id"], self.pm._task_handles)
        finally:
            release.set()
            await asyncio.wait_for(shutdown, 3)
        self.assertFalse(handle.cancelled())
        self.assertFalse(self.pm._task_handles)
