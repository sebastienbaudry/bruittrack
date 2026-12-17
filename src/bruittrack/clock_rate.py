"""Measure the Linux capture clock from actual ALSA frame counts."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np


class CaptureClock:
    """Track only a running capture substream owned by this process."""

    def __init__(self, interval: float, root: Path = Path("/proc/asound")) -> None:
        self.interval = interval
        self.root = root
        self.path: Path | None = None
        self.previous: tuple[str, float, int] | None = None
        self.next_check = 0.0

    def measure(self, now: float) -> float | None:
        """Return frames/second, excluding restarts, counter wraps and short reads."""
        if now < self.next_check:
            return None
        self.next_check = now + self.interval
        paths = [self.path] if self.path else self.root.glob("card*/pcm*c/sub*/status")
        for path in paths:
            try:
                fields = {
                    k.strip(): v.strip()
                    for line in path.read_text().splitlines()
                    if ":" in line
                    for k, v in [line.split(":", 1)]
                }
                if fields["owner_pid"] != str(os.getpid()) or fields["state"] != "RUNNING":
                    continue
                stamp = float(fields["tstamp"])
                frames = int(fields["hw_ptr"])
                trigger = fields["trigger_time"]
            except (OSError, KeyError, ValueError):
                continue
            self.path = path
            old = self.previous
            self.previous = trigger, stamp, frames
            if (
                old
                and old[0] == trigger
                and stamp - old[1] >= self.interval / 2
                and frames > old[2]
            ):
                return (frames - old[2]) / (stamp - old[1])
            return None
        self.previous = self.path = None
        return None


class StereoRateAdapter:
    """Continuous linear interpolation before the low-frequency anti-alias filter."""

    def __init__(self, source: int, target: int, size: int) -> None:
        self.span = size * source
        self.target = target
        self.phase = 0
        self.positions = np.arange(size, dtype=float) * source
        self.grid = np.arange(self.span // target + 3, dtype=float)
        self.pending = np.empty((0, 2), dtype=np.float32)

    def push(self, block: np.ndarray) -> None:
        """Append both synchronized channels."""
        if not len(self.pending):
            self.pending = block[:1]
        self.pending = np.concatenate((self.pending, block))

    def pop(self) -> np.ndarray | None:
        """Emit exactly one nominal block, keeping any unused input."""
        take, phase = divmod(self.span + self.phase, self.target)
        # One frame of delay preserves continuity, even for fractional block ratios.
        positions = (self.positions + self.phase) / self.target
        required = max(take, int(np.ceil(positions[-1]))) + 1
        if len(self.pending) < required:
            return None
        data = self.pending[:required]
        self.pending = self.pending[take:]
        self.phase = phase
        return np.column_stack(
            [np.interp(positions, self.grid[:required], ch) for ch in data.T]
        ).astype(np.float32)
