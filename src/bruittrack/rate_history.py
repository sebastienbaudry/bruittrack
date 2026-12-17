"""Reversible frequency calibration for historical spectra, without rewriting raw data."""

from __future__ import annotations

import json
from bisect import bisect_right
from pathlib import Path

import numpy as np


class RateHistory:
    """Intervals verified offline against both the mains line and the block period."""

    def __init__(self, path: Path) -> None:
        self.starts: list[float] = []
        self.ends: list[float] = []
        self.scale = 1.0
        self.bands = 0
        self.mapping = np.empty(0, dtype=int)
        if not path.is_file():
            return
        meta = json.loads(path.read_text(encoding="utf-8"))
        self.scale = meta["source_rate"] / meta["target_rate"]
        self.bands = meta["bands"]
        if not 0 < self.scale < 1 or self.bands <= 0:
            raise ValueError("Grille de correction invalide")
        for start, end in meta["intervals"]:
            if not start < end or (self.ends and start < self.ends[-1]):
                raise ValueError("Intervalles de correction invalides")
            self.starts.append(start)
            self.ends.append(end)
        edges = np.linspace(meta["min_hz"], meta["max_hz"], self.bands + 1)
        centers = (edges[:-1] + edges[1:]) / 2
        self.mapping = np.searchsorted(edges, centers * self.scale, side="right") - 1

    def applies(self, start: float, duration: float = 0) -> bool:
        """Require complete containment. Do not shift events crossing a boundary."""
        i = bisect_right(self.starts, start) - 1
        return i >= 0 and start < self.ends[i] and start + duration <= self.ends[i]

    def event_frequency(self, freq: float, start: float, duration: float) -> float:
        """Frequency estimate for an event fully contained in a verified interval."""
        return freq * self.scale if self.applies(start, duration / self.scale) else freq

    def project(self, rows: np.ndarray) -> np.ndarray:
        """Project peak envelopes by band center, leaving unobserved high bands empty."""
        out = np.zeros_like(rows)
        valid = self.mapping >= 0
        np.maximum.at(out.swapaxes(0, 1), self.mapping[valid], rows[:, valid].swapaxes(0, 1))
        return out

    def spectrum(self, start: float, duration: float, data: bytes) -> bytes:
        """Return the nominal display grid for a single historical row."""
        if len(data) != self.bands * 4 or not self.applies(start, duration):
            return data
        return self.project(np.frombuffer(data, dtype=np.uint8).reshape(1, self.bands, 4)).tobytes()
