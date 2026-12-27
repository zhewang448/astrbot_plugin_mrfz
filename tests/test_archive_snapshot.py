"""Offline management-page statistics with synthetic operators and skins."""

import asyncio
import os
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_voice_safety import REPO, VM, page, write_wav


class ArchiveSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mrfz-archives-")
        self.addCleanup(temp.cleanup)
        self.mgr = VM(Path(temp.name), REPO)
        self.pm = page.VoicePageManager(
            context=Mock(),
            voice_mgr=self.mgr,
            custom_mappings={},
            save_custom_commands=lambda: True,
            scan_callback=AsyncMock(),
            valid_trigger=lambda _: True,
            default_download_langs=["cn"],
            default_download_skin=True,
            config_store=Mock(),
            apply_config=Mock(),
        )
        self.pm._audit = AsyncMock()
        self.addAsyncCleanup(self.pm.terminate)
        request_patch = patch.object(page, "request", SimpleNamespace(query={}))
        request_patch.start()
        self.addCleanup(request_patch.stop)
        self.root = self.mgr.voices_dir
        self.base = self.root / "Operator"
        self.skin = self.base / "skin" / "Winter"
        self.one, self.two = list(self.mgr.VOICE_RESOURCE_IDS)[:2]
        self.first = write_wav(self.base / "cn" / f"{self.one}.wav")
        self.second = write_wav(self.skin / "cn" / f"{self.two}.wav")
        self.mgr.scan_voice_files()

    async def test_one_walk_matches_per_archive_and_global_scopes(self):
        # 目录下损坏 WAV 仍占空间；全局只到第四层，皮肤包另含第五层。
        extra = [
            self.root / "loose.WAV",
            self.root / "Unknown" / "unknown.wav",
            self.base / "other" / "unknown.wav",
            self.base / "cn" / "broken.WaV",
            self.base / "cn" / "sub" / "nested.wav",
            self.skin / "loose.wav",
            self.skin / "unknown" / "other.wav",
            self.skin / "cn" / "deep" / "fifth.wav",
            self.skin / "cn" / "deep" / "more" / "sixth.wav",
        ]
        for i, path in enumerate(extra, 1):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * i)
        (self.base / "cn" / "readme.txt").write_bytes(b"ignore")
        expected = [
            self.pm._archive_summary("Operator"),
            self.pm._archive_summary("Operator皮肤[Winter]"),
        ]
        scans = Counter()
        scandir = os.scandir
        loop_thread = threading.get_ident()

        def count(directory):
            path = Path(directory)
            if path.is_relative_to(self.root):
                self.assertNotEqual(threading.get_ident(), loop_thread)
                scans[path] += 1
            return scandir(directory)

        with patch.object(os, "scandir", count):
            overview, listing = await asyncio.gather(
                self.pm.overview(), self.pm.archives()
            )
            self.assertEqual(listing["items"], expected)
            base, skin = listing["items"]
            self.assertEqual(
                (skin["ownVoiceCount"], skin["playableVoiceCount"]), (1, 2)
            )
            self.assertEqual(base["bytes"], self.first.stat().st_size + 4)
            self.assertEqual(skin["bytes"], self.second.stat().st_size + 6 + 7 + 8)
            total = sum(p.stat().st_size for p in [self.first, self.second, *extra[:7]])
            self.assertEqual(
                overview["storage"],
                {"wavFiles": 9, "bytes": total, "trashItems": 0},
            )
            self.assertEqual(scans[self.root], 1)
            self.assertEqual(max(scans.values()), 1)
            scans.clear()
            trash = self.pm.trash_dir / ("a" * 32)
            trash.mkdir()
            (trash / "metadata.json").write_bytes(b"{}")
            write_wav(trash / "file.wav")
            page.request.query = {"kind": "skin", "language": "cn", "q": "win"}
            self.assertEqual((await self.pm.archives())["items"], [skin])
            self.assertEqual((await self.pm.overview())["storage"]["trashItems"], 1)
            self.assertEqual(self.pm._all_archives(), expected)
            self.assertFalse(scans)

    def pause_first(self, method):
        """Pause after computing the first answer, before it can be published."""
        ready = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        original = getattr(self.pm, method)

        def paused(*args):
            result = original(*args)
            if not release.is_set():
                loop.call_soon_threadsafe(ready.set)
                if not release.wait(5):
                    raise TimeoutError("archive worker was not released")
            return result

        worker_patch = patch.object(self.pm, method, side_effect=paused)
        worker = worker_patch.start()
        self.addCleanup(worker_patch.stop)
        self.addCleanup(release.set)
        return worker, ready, release

    async def test_cancelled_reader_does_not_restart_shared_work(self):
        worker, ready, release = self.pause_first("_scan_archive_storage")
        first = asyncio.create_task(self.pm.archives())
        await asyncio.wait_for(ready.wait(), 3)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        readers = [asyncio.create_task(self.pm.overview()) for _ in range(6)]
        await asyncio.sleep(0)
        self.assertFalse(any(reader.done() for reader in readers))
        release.set()
        for response in await asyncio.gather(*readers):
            self.assertEqual(response["storage"]["wavFiles"], 2)
        self.assertEqual(worker.call_count, 1)

    async def test_rescan_mid_build_discards_unlocked_old_generation(self):
        worker, ready, release = self.pause_first("_build_all_archives")
        first = asyncio.create_task(self.pm.overview())
        await asyncio.wait_for(ready.wait(), 3)
        self.assertTrue(self.mgr.file_lock.acquire(blocking=False))
        self.mgr.file_lock.release()
        write_wav(self.root / "Other" / "jp" / self.first.name)
        self.mgr.scan_voice_files("Other")
        second = asyncio.create_task(self.pm.rescan())
        await asyncio.sleep(0)
        self.assertIsNone(self.pm._archive_cache)
        release.set()
        overview, rescan = await asyncio.gather(first, second)
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(overview["operators"], 2)
        self.assertEqual(overview["storage"]["wavFiles"], 3)
        self.assertEqual(rescan["archives"], 3)
        self.assertEqual(self.pm._archive_cache.generation, self.mgr.scan_generation)

    async def test_build_error_is_not_cached(self):
        with patch.object(
            self.pm, "_build_all_archives", side_effect=ValueError("bad")
        ):
            with self.assertRaisesRegex(ValueError, "bad"):
                await self.pm.archives()
        self.assertIsNone(self.pm._archive_cache)
        self.assertEqual((await self.pm.archives())["total"], 2)

    async def test_terminate_waits_for_worker_even_if_cancelled(self):
        _, ready, release = self.pause_first("_scan_archive_storage")
        reader = asyncio.create_task(self.pm.archives())
        await asyncio.wait_for(ready.wait(), 3)
        closing = asyncio.create_task(self.pm.terminate())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        with self.assertRaises(asyncio.CancelledError):
            await reader
        self.assertIsNone(self.pm._archive_task)
        self.assertIsNone(self.pm._archive_cache)
