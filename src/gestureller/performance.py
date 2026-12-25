# MODULE: Background FPS/latency/CPU/RAM logging, separate from gesture decisions.
"""Local, bounded performance sampling; never records frames, ink or window titles."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from pathlib import Path
import queue
import platform
import threading
import time

import psutil


class PerformanceLogger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._samples: queue.Queue[tuple[float, float, float]] = queue.Queue(maxsize=128)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error = ""
        self.dropped_samples = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="gestureller-metrics", daemon=True)
        self._thread.start()

    def record(self, fps: float, latency_ms: float, profile_ms: float = 0.0) -> None:
        # Queue bounded samples without blocking the camera/input worker.
        try:
            self._samples.put_nowait((fps, latency_ms, profile_ms))
        except queue.Full:
            self.dropped_samples += 1  # Never stall input because a disk or sampler is slow.

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        # EXTEND: New metrics belong in this logger, keeping units explicit and
        # buffers bounded. Process memory excludes the separate Ink helper;
        # processing latency is not full camera-to-display latency.
        process = psutil.Process()
        process.cpu_percent(None)
        latencies: deque[float] = deque(maxlen=10000)
        profile_times: deque[float] = deque(maxlen=10000)
        total, count, latest_fps = 0.0, 0, 0.0
        started = last_write = time.monotonic()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", buffering=1) as stream:
                stream.write(f"\nSESSION {datetime.now(timezone.utc).isoformat()}\n")
                stream.write(f"platform={platform.platform()} python={platform.python_version()} logical_cpus={psutil.cpu_count()}\n")
                stream.write("Units: FPS, milliseconds, MiB. CPU raw=process percent; normalized=raw/logical CPUs. "
                             "Capture+processing latency excludes display/input delivery. "
                             "Profile lag measures foreground observation to dispatch, not OS event time.\n")
                while True:
                    try:
                        latest_fps, latency, profile_lag = self._samples.get(timeout=0.1)
                        latencies.append(latency)
                        if profile_lag:
                            profile_times.append(profile_lag)
                        total += latency
                        count += 1
                    except queue.Empty:
                        pass
                    now = time.monotonic()
                    if now-last_write >= 1 or (self._stop.is_set() and self._samples.empty()):
                        cpu = process.cpu_percent(None)
                        rss = process.memory_info().rss / (1024**2)
                        stream.write(f"t={now-started:.2f} fps={latest_fps:.2f} "
                                     f"cpu_raw_pct={cpu:.2f} cpu_normalized_pct={cpu/(psutil.cpu_count() or 1):.2f} "
                                     f"rss_mib={rss:.2f}\n")
                        last_write = now
                    if self._stop.is_set() and self._samples.empty():
                        ordered = sorted(latencies)
                        p95 = ordered[min(len(ordered)-1, int((len(ordered)-1)*0.95))] if ordered else 0
                        stream.write(f"SUMMARY measured_frames={count} dropped_samples={self.dropped_samples} latency_mean_ms={total/count if count else 0:.2f} "
                                     f"latency_p95_recent_10000_ms={p95:.2f} "
                                     f"profile_lag_max_recent_10000_ms={max(profile_times, default=0):.2f}\n")
                        break
        except (OSError, psutil.Error) as exc:
            self.error = f"Performance report unavailable: {exc}"
