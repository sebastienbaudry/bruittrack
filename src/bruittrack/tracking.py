"""Compact stereo observations on consecutive 30 second windows."""

import argparse
import json
import sqlite3
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from scipy import fft
from scipy.signal import find_peaks

from bruittrack.config import Config, TrackingConfig, load_config
from bruittrack.rotation import GRID_HZ, WINDOW

PEAK = struct.Struct("<HbB")  # centihertz, dBFS, local contrast
MOD = struct.Struct("<BHB")  # peak index, millihertz, depth %
PAIR = struct.Struct("<BBB")  # peak indices, matching modulation index or 255
ENV_RATE = 24
ENV_SIZE = ENV_RATE * 100
MATCH = 0.06


def _peaks(spec: np.ndarray, cfg: Config) -> list[tuple[int, int, int]]:
    """Rank resolved local maxima against the nearby spectral median."""
    db = 20 * np.log10(np.maximum(spec[: round((cfg.dsp.freq_max + 3) / GRID_HZ)], 1e-10))
    ids = find_peaks(db, distance=14, prominence=6, height=-126)[0]
    ids = ids[(ids * GRID_HZ >= cfg.dsp.min_event_hz) & (ids * GRID_HZ <= cfg.dsp.freq_max)]
    if not ids.size:
        return []
    offsets = np.arange(15, 251, 5)
    neighbors = ids[:, None] + np.r_[-offsets, offsets]
    contrast = db[ids] - np.median(db[neighbors.clip(0, len(db) - 1)], axis=1)
    # Hann sidelobes fall as 1/(pi*k*(k^2-1)) at k native bins.
    # Check strong lines beyond the local median window too. Allow 6 dB
    # for the sampled peak position and overlapping sidelobes.
    clean = np.ones(len(ids), dtype=bool)
    for anchor in ids[np.argsort(-db[ids])[: cfg.tracking.max_peaks]]:
        k = np.maximum(2.0, abs(ids - anchor) * GRID_HZ * WINDOW - 0.5)
        limit = db[anchor] + 6 - 20 * np.log10(np.pi * k * (k**2 - 1))
        clean &= db[ids] > limit
    threshold = cfg.tracking.contrast_db
    valid = (contrast >= threshold) & clean
    # Allow a weaker companion only near a strong, comparable-level line.
    for anchor in ids[valid & (contrast >= threshold + 3)]:
        delta = abs(ids - anchor) * GRID_HZ
        valid |= (
            (contrast >= threshold - 2)
            & (delta >= cfg.tracking.min_rate_hz)
            & (delta <= cfg.tracking.max_rate_hz)
            & (abs(db[ids] - db[anchor]) <= 12)
            & clean
        )
    order = np.argsort(-contrast)
    return [
        (int(ids[i]), round(float(db[ids[i]])), round(float(contrast[i])))
        for i in order[valid[order]][: cfg.tracking.max_peaks]
    ]


def _modulations(
    raw: np.ndarray, peaks: list[tuple[int, int, int]], cfg: TrackingConfig
) -> list[tuple[int, int, int]]:
    """Recover narrow-band analytic envelopes and verify persistence in both halves."""
    if not peaks:
        return []
    centers = np.array([p[0] for p in peaks]) * GRID_HZ
    radius = cfg.max_rate_hz + 0.35
    width = int(np.ceil(radius * WINDOW))
    bins = np.rint(centers[:, None] * WINDOW).astype(int) + np.arange(-width, width + 1)
    weights = np.clip((radius - abs(bins / WINDOW - centers[:, None])) / 0.35, 0, 1)
    weights *= (bins > 0) & (bins < len(raw))
    bands = raw[bins.clip(0, len(raw) - 1)] * weights
    # Translating an analytic band to baseband preserves its magnitude.
    env = abs(fft.ifft(bands, n=WINDOW * ENV_RATE, axis=1))[:, ENV_RATE:-ENV_RATE]

    def measure(x: np.ndarray) -> np.ndarray:
        win = np.hanning(x.shape[1])
        norm = x / np.maximum(x.mean(axis=1, keepdims=True), 1e-15) - 1
        return abs(fft.rfft(norm * win, n=ENV_SIZE, axis=1)) * (200 / win.sum())

    amps = measure(env)
    lo, hi = round(cfg.min_rate_hz * 100), round(cfg.max_rate_hz * 100)
    idx = np.argmax(amps[:, lo : hi + 1], axis=1) + lo
    rows = np.arange(len(peaks))
    depth = amps[rows, idx]
    baseline = np.median(amps[:, 15 : hi + 51], axis=1)
    # A resolved pair supplies an independent prediction for the envelope rate.
    spacing = abs(centers[:, None] - centers)
    levels = np.array([p[1] for p in peaks])
    predicted = (
        (abs(spacing - idx[:, None] / 100) <= MATCH)
        & (spacing >= cfg.min_rate_hz)
        & (spacing <= cfg.max_rate_hz)
        & (abs(levels[:, None] - levels) <= 12)
    ).any(axis=1)
    good = (depth >= cfg.min_depth_pct) & (depth > np.where(predicted, 3.5, 5) * baseline)
    good &= (depth > amps[rows, idx - 1]) & (depth >= amps[rows, idx + 1])
    if not good.any():
        return []
    for half in np.split(env, 2, axis=1):
        a = measure(half)
        best = a[:, lo : hi + 1].argmax(axis=1) + lo
        good &= (predicted | (abs(best - idx) <= round(MATCH * 100))) & (
            a[rows, idx] >= cfg.min_depth_pct * 2 / 3
        )
    result = []
    # Equivalent overlapping bands should report the carrier, not a sideband.
    for i in np.lexsort((-levels, -np.rint(depth))):
        if good[i] and not any(
            abs(centers[i] - centers[j]) <= cfg.max_rate_hz and abs(idx[i] * 10 - rate) <= 30
            for j, rate, _ in result
        ):
            result.append((int(i), int(idx[i]) * 10, round(float(depth[i]))))
    return result


def summarize(audio: np.ndarray, magnitude: np.ndarray, cfg: Config) -> bytes:
    """Encode two channels including silence. Store no waveform or phase."""
    raw = fft.rfft(audio, axis=0)
    payload = bytearray([1])
    for channel in range(2):
        peaks = _peaks(magnitude[:, channel] * (4 / (len(audio) - 1)), cfg)
        mods = _modulations(raw[:, channel], peaks, cfg.tracking)
        pairs = []
        for i, (f, x, _) in enumerate(peaks):
            for j, (g, y, _) in enumerate(peaks[:i]):
                delta = abs(f - g) * GRID_HZ
                if (
                    cfg.tracking.min_rate_hz <= delta <= cfg.tracking.max_rate_hz
                    and abs(x - y) <= 12
                ):
                    match = next(
                        (
                            k
                            for k, (p, r, _) in enumerate(mods)
                            if max(abs(peaks[p][0] - f), abs(peaks[p][0] - g)) * GRID_HZ
                            <= cfg.tracking.max_rate_hz
                            and abs(r / 1000 - delta) <= MATCH + 1e-9
                        ),
                        255,
                    )
                    pairs.append((i, j, match))
        pairs.sort(key=lambda pair: pair[2] == 255)
        pairs = pairs[: cfg.tracking.max_peaks]
        payload.extend((len(peaks), len(mods), len(pairs)))
        for fmt, records in ((PEAK, peaks), (MOD, mods), (PAIR, pairs)):
            for record in records:
                payload.extend(fmt.pack(*record))
    return bytes(payload)


def decode(data: bytes) -> dict[str, Any]:
    """Expand v1 payloads with candidate spacings and observed periods."""
    if data[:1] != b"\x01":
        raise ValueError("Format de suivi inconnu")
    offset = 1

    def read(fmt: struct.Struct, count: int) -> list[tuple]:
        nonlocal offset
        values = list(fmt.iter_unpack(data[offset : offset + count * fmt.size]))
        offset += count * fmt.size
        return values

    result = {}
    for sensor in ("air", "structure"):
        n, m, b = data[offset : offset + 3]
        offset += 3
        peaks = read(PEAK, n)
        mods = read(MOD, m)
        pairs = read(PAIR, b)
        result[sensor] = {
            "peaks": [
                {"hz": f / 100, "dbfs": x, "contrast_db": c, "near_mains": 4900 <= f <= 5100}
                for f, x, c in peaks
            ],
            "modulations": [
                {
                    "center_hz": peaks[i][0] / 100,
                    "rate_hz": r / 1000,
                    "period_s": round(1000 / r, 3),
                    "depth_pct": d,
                }
                for i, r, d in mods
            ],
            "beats": [
                {
                    "tones_hz": sorted([peaks[i][0] / 100, peaks[j][0] / 100]),
                    "delta_hz": abs(peaks[i][0] - peaks[j][0]) / 100,
                    "period_s": round(100 / abs(peaks[i][0] - peaks[j][0]), 3),
                    "envelope_hz": None if k == 255 else mods[k][1] / 1000,
                }
                for i, j, k in pairs
            ],
        }
    if offset != len(data):
        raise ValueError("Taille de suivi incorrecte")
    return result


def main() -> None:
    """Stream local-time JSON lines from a read-only database."""
    parser = argparse.ArgumentParser(description="Exporter le suivi spectral stéréo")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--hours", type=float, default=1)
    args = parser.parse_args()
    path = Path(load_config(args.config).storage.db_path)
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        for t, data in db.execute(
            "SELECT t0,data FROM tracking WHERE t0>=? ORDER BY t0",
            (time.time() - 3600 * args.hours,),
        ):
            print(
                json.dumps(
                    dict(start=datetime.fromtimestamp(t).astimezone().isoformat(), **decode(data))
                )
            )


if __name__ == "__main__":
    main()
