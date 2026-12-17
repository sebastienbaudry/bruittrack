"""Shared snapshot analysis and per-channel historical references."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np

from bruittrack.config import Config
from bruittrack.rate_history import RateHistory
from bruittrack.rotation import WINDOW

SENSORS = ("air", "structure")


def analyze(audio: np.ndarray, rate: float, cfg: Config, complete: bool = True) -> dict[str, Any]:
    """Use exactly the same stereo estimator as continuous monitoring."""
    result: dict[str, Any] = {
        "analysis_version": 2,
        "complete": complete,
        "has_snapshot": True,
        "mod_infra_pct": 0.0,
        "mod_hum_pct": 0.0,
        "mod_high_pct": 0.0,
        "mod_period_s": 0.0,
        "dominant_ch": "unknown",
        "peak_freq_hz": None,
        "peak_level_db": None,
        "sensors": {},
        "near_mains": False,
    }
    if not complete or audio.shape != (round(rate * WINDOW), 2) or not np.isfinite(audio).all():
        result["complete"] = False
        return result
    from bruittrack.rotation import magnitude
    from bruittrack.tracking import decode, summarize

    sensors = decode(summarize(audio, magnitude(audio, rate), cfg))
    result["sensors"] = sensors
    best = 0
    peaks = []
    for name, channel in sensors.items():
        for peak in channel["peaks"]:
            result["near_mains"] |= peak["near_mains"]
            peaks.append((name, peak))
        for mod in channel["modulations"]:
            f = mod["center_hz"]
            key = "mod_infra_pct" if f <= 35 else ("mod_hum_pct" if f <= 70 else "mod_high_pct")
            result[key] = max(result[key], mod["depth_pct"])
            if mod["depth_pct"] > best:
                best = mod["depth_pct"]
                result.update(mod_period_s=mod["period_s"], mod_sensor=name, mod_center_hz=f)
    if peaks:
        name, p = max(peaks, key=lambda item: item[1]["contrast_db"])
        result.update(peak_freq_hz=p["hz"], peak_level_db=p["dbfs"], peak_sensor=name)
    return result


def compare_history(
    meta: dict[str, Any],
    conn: sqlite3.Connection,
    rates: RateHistory,
    cfg: Config,
    t0: float,
    freqs: np.ndarray,
    psds: tuple[np.ndarray, np.ndarray],
) -> None:
    """Compare median short-window maxima to the same sensor and band before the log."""
    if not meta.get("sensors"):
        return
    spec = cfg.spectrum
    n = spec.n_bands
    count = round(WINDOW / spec.interval_s)
    if not 1 <= count <= len(psds[0]):
        return
    # Compare like-for-like on the original band grid. Exclude windows
    # recorded under another clock instead of merging mismatched bins.
    scale = meta.get("frequency_scale", 1.0)
    history = []
    for t, d, b in conn.execute(
        "SELECT t0,dur,data FROM spectrum WHERE t0 BETWEEN ? AND ? AND n_bands=? ORDER BY t0",
        (t0 - 3900, t0 - 300, n),
    ):
        if len(b) == 4 * n and 0.7 * spec.interval_s <= d <= 1.4 * spec.interval_s:
            if (rates.scale if rates.applies(t, d) else 1.0) != scale or t + d > t0 - 300:
                continue
            row = b
            history.append(np.frombuffer(row, dtype=np.uint8).reshape(n, 4)[:, 1::2])
    if len(history) * spec.interval_s < 1800:
        return
    baseline = np.median(np.stack(history), axis=0)
    edges = np.linspace(cfg.dsp.min_event_hz, cfg.dsp.freq_max, n + 1) * scale
    bins = np.minimum(np.searchsorted(edges, freqs, side="right") - 1, n - 1)
    candidates = []
    for name in SENSORS:
        for peak in meta["sensors"][name]["peaks"]:
            f = peak["hz"]
            if f > edges[-1]:
                continue
            i = min(int(np.searchsorted(edges, f, side="right")) - 1, n - 1)
            mask = (bins == i) & (freqs <= edges[-1])
            if i < 0 or not mask.any():
                continue
            delta = {}
            for ch, values in enumerate(psds):
                q = baseline[i, ch]
                if q <= 0 or q >= 255:
                    continue
                band = 10 * np.log10(np.sum(10.0 ** (values[:, mask] / 10), axis=1) + 1e-12)
                current = np.median([a.max() for a in np.array_split(band, count)])
                delta[SENSORS[ch]] = round(
                    float(current - spec.db_min - q * spec.db_range / 255), 1
                )
            peak["rise_db"] = delta
            if len(delta) == 2 and name in delta:
                candidates.append((delta[name], f, delta))
    if candidates:
        rise, f, delta = max(candidates, key=lambda x: x[0])
        meta.update(reference_hz=f, rise_db=delta)
        if rise >= 3:
            diff = delta["air"] - delta["structure"]
            meta["dominant_ch"] = "both" if abs(diff) < 3 else ("air" if diff > 0 else "struct")


def save_metrics(path: Path, meta: dict[str, Any]) -> None:
    """Atomically publish a complete summary."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(meta, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def read_metrics(directory: Path, log_id: int) -> dict[str, Any]:
    """Prefer recalculated data without replacing archived originals."""
    for ext in (".v2.json", ".json"):
        path = directory / f"snap_{log_id}{ext}"
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                continue
    return {}
