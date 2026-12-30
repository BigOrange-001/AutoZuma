"""Measured performance of completed gameplay frames, excluding menus and loading."""

from dataclasses import dataclass, field

import numpy as np


@dataclass
class FrameMetrics:
    elapsed_ms: list[float] = field(default_factory=list)
    intervals: list[float] = field(default_factory=list)
    previous: float | None = None

    def observe(self, start: float, elapsed_ms: float, *, playing: bool) -> None:
        if not playing:
            self.previous = None
            return
        self.elapsed_ms.append(elapsed_ms)
        if self.previous is not None and start > self.previous:
            self.intervals.append(start - self.previous)
        self.previous = start

    def summary(self, target_fps: float) -> dict[str, float | int]:
        if not self.elapsed_ms:
            return {"frames": 0}
        times = np.asarray(self.elapsed_ms)
        p50, p95, p99 = np.percentile(times, [50, 95, 99])
        result = {
            "frames": len(times),
            "mean_ms": round(float(times.mean()), 3),
            "median_ms": round(float(p50), 3),
            "p95_ms": round(float(p95), 3),
            "p99_ms": round(float(p99), 3),
            "within_budget_pct": round(100 * float(np.mean(times <= 1000 / target_fps)), 2),
            "half_budget_pct": round(100 * float(np.mean(times <= 500 / target_fps)), 2),
        }
        if self.intervals:
            result["fps"] = round(len(self.intervals) / sum(self.intervals), 3)
        return result
