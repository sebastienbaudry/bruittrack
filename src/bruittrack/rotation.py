"""Track the 7.7 Hz family without retaining audio. Report local-time plateaus."""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
import time
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from statistics import median

import numpy as np

from bruittrack.config import RotationConfig, load_config

WINDOW = 30  # existing audio_ring_30s
GRID_HZ = 0.01  # zero padding, physical resolution remains 1/30 Hz
MARGIN_HZ = 0.9


def estimate(audio: np.ndarray, rate: float, cfg: RotationConfig) -> tuple[int, int]:
    """Return tenths of equivalent RPM and sensor mask (air=1, structure=2)."""
    if len(audio) < rate * WINDOW - 1 or not np.isfinite(audio).all():
        return 0, 0
    return estimate_spectrum(magnitude(audio, rate), cfg)


def magnitude(audio: np.ndarray, rate: float) -> np.ndarray:
    """Shared 30 s Hann amplitude spectrum."""
    size = round(rate / GRID_HZ)
    return np.abs(np.fft.rfft(audio * np.hanning(len(audio))[:, None], size, axis=0))


def estimate_spectrum(spectrum: np.ndarray, cfg: RotationConfig) -> tuple[int, int]:
    """Estimate rotation using a shared stereo transform."""
    peaks, salient = [], []
    for order in (1, 2, 4, 5):
        lo = round(order * cfg.min_rpm / (60 * GRID_HZ))
        hi = round(order * cfg.max_rpm / (60 * GRID_HZ))
        pad = round(MARGIN_HZ / GRID_HZ)
        band = spectrum[lo : hi + 1]
        if not len(band):
            return 0, 0
        baseline = np.median(spectrum[max(0, lo - pad) : hi + pad], axis=0)
        peaks.append((lo + band.argmax(axis=0)) * GRID_HZ)
        salient.append(
            band.max(axis=0) > np.maximum(baseline, 1e-12) * 10 ** (cfg.contrast_db / 20)
        )
    h1, h2, h4, h5 = peaks
    a, b, c, d = salient
    tol = cfg.tolerance_hz + 1e-9
    pair = b & d & (abs(h5 - 2.5 * h2) <= tol)
    support = (a & (abs(h1 - h2 / 2) <= tol)) | (c & (abs(h4 - 2 * h2) <= tol))
    if pair.all() and abs(h5[0] - h5[1]) > tol:
        return 0, 0
    valid = pair & (support | pair.all())
    if not valid.any():
        return 0, 0
    return round(float(h5[valid].mean()) * 120), int(valid[0]) + 2 * int(valid[1])


Row = tuple[int, int, int]


def plateaus(
    rows: Iterable[Row], cfg: RotationConfig
) -> Iterator[tuple[int, int, float, int, int, str]]:
    """Confirm changes on successive windows. Never bridge missing recordings."""
    run: list[Row] = []
    pending: list[Row] = []
    previous = None
    threshold = cfg.regime_step_rpm * 10

    def report(reason: str) -> tuple[int, int, float, int, int, str]:
        return (
            run[0][0],
            run[-1][0] + WINDOW,
            median(x[1] for x in run) / 10,
            len(run),
            sum(x[2] == 3 for x in run),
            reason,
        )

    for row in rows:
        t, rpm, _ = row
        if previous is not None and abs(t - previous - WINDOW) > 2:
            if run:
                yield report("lacune")
            run, pending = [], []
        previous = t
        center = median(x[1] for x in run[-10:]) if run else 0
        if (not rpm and not run) or (run and rpm and abs(rpm - center) < threshold):
            pending = []
            if rpm:
                run.append(row)
            continue
        if pending and (bool(pending[0][1]) != bool(rpm) or abs(pending[0][1] - rpm) >= threshold):
            pending = []
        pending.append(row)
        if len(pending) >= cfg.confirmation:
            if run:
                yield report("changement" if rpm else "disparition")
            run = pending if rpm else []
            pending = []
    if run:
        yield report("fin des données" if not pending else "transition incertaine")


def main() -> None:
    """Export observed plateaus in local time."""
    parser = argparse.ArgumentParser(description="Régimes de rotation équivalents")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--hours", type=float, default=24)
    args = parser.parse_args()
    cfg = load_config(args.config)
    uri = Path(cfg.storage.db_path).resolve().as_uri() + "?mode=ro"
    out = csv.writer(sys.stdout, delimiter=";")
    out.writerow(
        ["Début observé", "Fin observée", "tr/min", "Fenêtres", "Deux capteurs", "Fin de régime"]
    )
    with sqlite3.connect(uri, uri=True) as db:
        rows = db.execute(
            "SELECT t0,rpm10,sensors FROM rotation WHERE t0>=? ORDER BY t0",
            (time.time() - 3600 * args.hours,),
        )
        for start, end, *details in plateaus(rows, cfg.rotation):
            out.writerow(
                [datetime.fromtimestamp(t).astimezone().isoformat() for t in (start, end)] + details
            )


if __name__ == "__main__":
    main()
