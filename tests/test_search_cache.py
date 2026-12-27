"""Offline keyword pagination with synthetic local audio and translations."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from test_voice_safety import REPO, VM, write_wav


class SearchCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mrfz-search-")
        self.addCleanup(temp.cleanup)
        self.manager = VM(Path(temp.name), REPO)
        self.library = self.manager.library
        self.search = self.library.search
        self.one, self.two = list(VM.VOICE_RESOURCE_IDS)[:2]

    def seed(self, count):
        for i in range(count):
            name = f"Unit{i:02d}"
            write_wav(self.manager.voices_dir / name / "cn" / f"{self.one}.wav")
            self.manager._store_voice_texts(name, {"": {self.one: {"cn": f"Line {i}"}}})
        self.manager.scan_voice_files()

    def reads(self):
        return patch.object(
            self.manager, "_read_json_file", wraps=self.manager._read_json_file
        )

    def test_next_page_reuses_hits_and_invalidates_only_one_operator(self):
        self.seed(40)
        with self.reads() as read:
            first = self.search(" Line ", limit=10)
            self.assertEqual(first["total"], 40)
            self.assertEqual(read.call_count, 40)
            first["items"][0]["text"] = "caller change"
            read.reset_mock()
            second = self.search("LINE", offset=10, limit=10)
            self.assertEqual(
                [r["text"] for r in second["items"]],
                [f"Line {n}" for n in range(10, 20)],
            )
            self.assertEqual(self.search("line")["items"][0]["text"], "Line 0")
            self.assertEqual(self.search("line", offset=40), {"total": 40, "items": []})
            read.assert_not_called()
            self.manager._store_voice_texts(
                "Unit03", {"": {self.one: {"cn": "updated"}}}
            )
            self.assertEqual(self.search("line")["total"], 39)
            read.assert_called_once_with(self.manager._voice_text_path("Unit03"))
            read.reset_mock()
            write_wav(self.manager.voices_dir / "Unit12" / "cn" / f"{self.two}.wav")
            self.manager.scan_voice_files("Unit12")
            self.assertEqual(self.search("line")["total"], 39)
            read.assert_called_once_with(self.manager._voice_text_path("Unit12"))

    def test_interleaved_refs_skin_fallback_languages_and_exact_filters(self):
        root = self.manager.voices_dir
        for name in ("A", "AB"):
            write_wav(root / name / "cn" / f"{self.one}.wav")
            self.manager._store_voice_texts(
                name, {"": {self.one: {"cn": f"{name} line"}}}
            )
        write_wav(root / "A" / "skin" / "Winter" / "cn" / f"{self.two}.wav")
        write_wav(root / "A" / "skin" / "Winter" / "fr" / f"{self.two}.wav")
        self.manager._store_voice_texts(
            "A",
            {
                "": {self.one: {"cn": "Base line"}},
                "Winter": {
                    self.one: {"cn": None},
                    self.two: {"cn": "Skin line", "fr": "LINE Fr"},
                },
            },
        )
        self.manager.scan_voice_files()
        ref = "A皮肤[Winter]"
        with self.reads() as read:
            first = self.search("line")
            self.assertEqual(read.call_count, 2)
            self.assertEqual(
                [r["text"] for r in first["items"]],
                ["Base line", "AB line", "Base line", "Skin line", "LINE Fr"],
            )
            self.assertEqual(
                self.search("LINE", offset=2, limit=2)["items"], first["items"][2:4]
            )
            self.assertEqual(read.call_count, 2)
            self.assertEqual(
                self.search("line", "Winter", "fr", self.two)["items"],
                [first["items"][-1]],
            )
            self.assertEqual(
                self.search("line", ref, "cn", self.one)["items"], [first["items"][2]]
            )
            self.assertEqual(self.search("line", "Missing")["total"], 0)
            self.assertEqual(self.search("line", voice=self.one)["total"], 3)
            self.assertEqual(self.search("line", language="jp")["total"], 0)
            self.assertEqual(self.search(f"{self.two} Skin")["total"], 1)
            self.assertEqual(self.search("Winter")["total"], 3)

    def test_missing_corrupt_replaced_and_transient_errors_do_not_stick(self):
        self.seed(1)
        path = self.manager._voice_text_path("Unit00")
        self.assertEqual(self.search("line")["total"], 1)
        path.unlink()
        self.assertEqual(self.search("line")["total"], 0)
        self.assertEqual(self.search("Unit00")["items"][0]["text"], "")
        path.write_text("not JSON", encoding="utf-8")
        self.assertEqual(self.search("line")["total"], 0)
        self.manager._store_voice_texts("Unit00", {"": {self.one: {"cn": "Line B"}}})
        with patch.object(self.manager, "_read_json_file", return_value=None):
            self.assertEqual(self.search("line")["total"], 0)
        self.assertEqual(self.search("line")["items"][0]["text"], "Line B")
        self.assertEqual(self.search("Unit00")["items"][0]["text"], "Line B")

    def test_read_during_replacement_is_not_cached(self):
        self.seed(1)
        original = self.manager._read_json_file

        def replace(path):
            payload = original(path)
            self.manager._store_voice_texts(
                "Unit00", {"": {self.one: {"cn": "Line new"}}}
            )
            return payload

        with patch.object(self.manager, "_read_json_file", side_effect=replace):
            self.assertEqual(self.search("line")["items"][0]["text"], "Line 0")
        self.assertEqual(self.search("line")["items"][0]["text"], "Line new")

    def test_cache_limits_and_no_cache_fallback(self):
        self.seed(1)
        self.library._MAX_SEARCH_ENTRIES = 2
        with self.reads() as read:
            for q in ("line", "unit", "line", "absent", "line", "unit"):
                self.search(q)
            self.assertEqual(read.call_count, 4)
            self.assertEqual(len(self.library._search_cache), 2)
            self.assertLessEqual(
                self.library._search_bytes, self.library._MAX_SEARCH_BYTES
            )
            read.reset_mock()
            text = "Huge " + "台词" * 8192
            self.manager._store_voice_texts("Unit00", {"": {self.one: {"cn": text}}})
            self.library._MAX_SEARCH_BYTES = 8192
            for _ in range(2):
                self.assertEqual(self.search("huge")["items"][0]["text"], text)
            self.assertEqual(read.call_count, 2)

    def test_concurrent_pages_share_cold_reads(self):
        self.seed(8)
        barrier = Barrier(8, timeout=10)

        def get_page(offset):
            barrier.wait()
            return self.search("line", offset=offset, limit=1)["items"][0]["text"]

        with self.reads() as read, ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(
                list(pool.map(get_page, range(8))), [f"Line {i}" for i in range(8)]
            )
            self.assertEqual(read.call_count, 8)

    def test_different_operators_can_read_in_parallel(self):
        self.seed(2)
        barrier = Barrier(2, timeout=5)
        original = self.manager._read_json_file

        def read(path):
            barrier.wait()
            return original(path)

        with (
            patch.object(self.manager, "_read_json_file", side_effect=read),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            rows = list(
                pool.map(lambda name: self.search("line", name), ("Unit00", "Unit01"))
            )
        self.assertEqual([r["items"][0]["text"] for r in rows], ["Line 0", "Line 1"])
        self.assertFalse(self.library._search_readers)

    def test_total_byte_budget_evicts_oldest(self):
        self.seed(4)
        self.library._MAX_SEARCH_BYTES = 4096
        self.assertEqual(self.search("line")["total"], 4)
        self.assertLess(len(self.library._search_cache), 4)
        self.assertGreater(len(self.library._search_cache), 0)
        self.assertEqual(
            self.library._search_bytes,
            sum(entry.size for entry in self.library._search_cache.values()),
        )
        self.assertLessEqual(self.library._search_bytes, self.library._MAX_SEARCH_BYTES)
