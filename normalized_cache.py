"""Shared playback copies of local voice files, independent of event lifetimes."""

import hashlib
import os
import re
import sys
import time
import wave
from array import array
from concurrent.futures import Future
from io import BytesIO
from pathlib import Path
from threading import Lock

from . import constants


class NormalizedCache:
    """Coalesce concurrent conversions without serializing unrelated WAVs."""

    _CLEANUP_INTERVAL = 60
    _KEEP_FILES = 100
    _PLAYBACK_GRACE = 600

    def __init__(self, manager):
        self.manager = manager
        self._lock = Lock()
        self._pending: dict[Path, Future[Path]] = {}
        self._next_cleanup = 0.0

    def normalize(self, path: Path) -> Path:
        """Return a cached 16-bit PCM copy, or the original on failure."""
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
            with self._lock:
                if target.is_file():
                    # Keep a queued hit safe even across plugin reloads. Unlike
                    # Path.touch(), utime cannot recreate a vanished file.
                    os.utime(target, None)
                    return target
                pending = self._pending.get(target)
                if pending is None:
                    self._pending[target] = future = Future()
            if pending is not None:
                return pending.result()
        except (OSError, ValueError, OverflowError):
            return path

        try:
            try:
                result = self._convert(path, target)
            except (wave.Error, EOFError, OSError, ValueError, OverflowError):
                result = path
            future.set_result(result)
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[target]
        if result == target:
            self._cleanup_if_due(cache)
        return result

    def _convert(self, path: Path, target: Path) -> Path:
        """Target -18 dBFS RMS without modifying the original."""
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
        return target

    def _cleanup_if_due(self, cache: Path) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_cleanup:
                return
            self._next_cleanup = now + self._CLEANUP_INTERVAL
        try:
            self._prune(cache)
        except OSError:
            # A failed directory listing must not discard a successful conversion.
            pass

    def _prune(self, cache: Path) -> None:
        """Keep the latest 100 copies plus anything queued in the last 10 minutes."""
        entries = []
        for path in cache.glob("*.wav"):
            try:
                if re.fullmatch(r"[a-f0-9]{64}", path.stem) and not path.is_symlink():
                    entries.append((path.stat().st_mtime, path))
            except OSError:
                continue
        cutoff = time.time() - self._PLAYBACK_GRACE
        for modified, path in sorted(entries, reverse=True)[self._KEEP_FILES :]:
            if modified >= cutoff:
                continue
            # A hit can refresh this copy while the directory is being sorted.
            try:
                with self._lock:
                    if path not in self._pending and not path.is_symlink():
                        if path.stat().st_mtime < cutoff:
                            path.unlink(missing_ok=True)
            except OSError:
                continue
