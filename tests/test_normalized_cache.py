"""Offline regression tests for normalized playback copies."""

import hashlib
import importlib
import os
import tempfile
import time
import unittest
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from test_voice_safety import REPO, VM, write_wav

normalized = importlib.import_module("safety_plugin.normalized_cache")


class NormalizedCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mrfz-normalized-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manager = VM(self.root, REPO)
        self.cache = normalized.NormalizedCache(self.manager)
        self.source = write_wav(self.manager.voices_dir / "测试" / "语音.wav")
        self.directory = self.root / "normalized"

    def test_preserves_cache_key_gain_and_original(self):
        before = self.source.read_bytes()
        stat = self.source.stat()
        key = hashlib.sha256(
            f"{self.source}/{stat.st_size}/{stat.st_mtime_ns}".encode()
        ).hexdigest()
        target = self.cache.normalize(self.source)
        self.assertEqual(target, self.directory / f"{key}.wav")
        with wave.open(str(target), "rb") as handle:
            # Source PCM is 0x0201; the gain ceiling is 8x.
            self.assertEqual(
                handle.readframes(100), (0x0201 * 8).to_bytes(2, "little") * 100
            )
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.source.stat().st_mtime_ns, stat.st_mtime_ns)
        write_wav(self.source, b"\x01\x00")
        os.utime(self.source, (stat.st_mtime + 5, stat.st_mtime + 5))
        self.assertNotEqual(self.cache.normalize(self.source), target)

    def test_concurrent_same_key_converts_and_writes_once(self):
        workers = 8
        gate = Barrier(workers, timeout=10)
        convert = self.cache._convert

        class WaitingFuture(Future):
            def result(self, timeout=None):
                gate.wait()
                return super().result(timeout)

        def delayed_convert(path, target):
            # Release the owner only after all seven waiters joined its work.
            gate.wait()
            return convert(path, target)

        with (
            patch.object(normalized, "Future", WaitingFuture),
            patch.object(self.cache, "_convert", side_effect=delayed_convert) as run,
            patch.object(
                self.manager,
                "_atomic_write_bytes",
                wraps=self.manager._atomic_write_bytes,
            ) as write,
            ThreadPoolExecutor(max_workers=workers) as pool,
        ):
            paths = list(pool.map(self.cache.normalize, [self.source] * workers))
        run.assert_called_once()
        write.assert_called_once()
        self.assertEqual(len(set(paths)), 1)
        self.assertNotEqual(paths[0], self.source)
        self.assertTrue(paths[0].is_file())
        self.assertFalse(self.cache._pending)

    def test_pruning_protects_hit_even_after_snapshot(self):
        target = self.cache.normalize(self.source)
        old = time.time() - 3600
        os.utime(target, (old, old))
        for i in range(110):
            path = self.directory / f"{i:064x}.wav"
            path.write_bytes(b"old")
            os.utime(path, (old + i + 1, old + i + 1))
        unrelated = self.directory / "user.wav"
        unrelated.write_bytes(b"user")
        os.utime(unrelated, (old, old))

        def hit_before_eviction():
            self.assertEqual(self.cache.normalize(self.source), target)
            return time.time()

        # Refresh a queued copy between the initial stat and final unlink.
        with patch.object(normalized, "time", wraps=time) as clock:
            clock.time.side_effect = hit_before_eviction
            self.cache._prune(self.directory)
        self.assertTrue(target.is_file())
        self.assertGreater(target.stat().st_mtime, old)
        self.assertFalse((self.directory / f"{0:064x}.wav").exists())
        self.assertEqual(unrelated.read_bytes(), b"user")
        # Next sweep ranks the hit among the newest 100 rather than deleting it.
        self.cache._prune(self.directory)
        self.assertTrue(target.is_file())
        self.assertEqual(len(list(self.directory.glob("*.wav"))), 101)

    def test_cold_burst_runs_one_sweep_and_rearms(self):
        with (
            patch.object(normalized, "time", wraps=time) as clock,
            patch.object(self.cache, "_prune", wraps=self.cache._prune) as prune,
        ):
            clock.monotonic.return_value = 10
            for i in range(12):
                path = write_wav(self.root / f"{i}.wav")
                self.assertNotEqual(self.cache.normalize(path), path)
            prune.assert_called_once_with(self.directory)
            clock.monotonic.return_value = 70
            self.cache.normalize(self.source)
            self.assertEqual(prune.call_count, 2)

    def test_recover_from_failed_write_and_skip_invalid_audio(self):
        with patch.object(self.manager, "_atomic_write_bytes", side_effect=OSError):
            self.assertEqual(self.cache.normalize(self.source), self.source)
        self.assertFalse(self.cache._pending)
        with patch.object(self.cache, "_prune", side_effect=OSError):
            self.assertNotEqual(self.cache.normalize(self.source), self.source)
        invalid = self.root / "broken.wav"
        invalid.write_bytes(b"not a wave")
        silent = write_wav(self.root / "silent.wav", b"\x00\x00")
        for path in (invalid, silent, self.root / "missing.wav"):
            self.assertEqual(self.cache.normalize(path), path)
        with patch.object(normalized.constants, "MAX_VOICE_BYTES", 1):
            self.assertEqual(self.cache.normalize(self.source), self.source)
