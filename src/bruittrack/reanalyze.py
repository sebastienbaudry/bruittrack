"""Recalculate snapshot summaries offline, leaving the original records intact."""

import argparse
import json
import sqlite3
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from scipy.signal import resample_poly

from bruittrack.config import Config, load_config
from bruittrack.rate_history import RateHistory
from bruittrack.rotation import WINDOW
from bruittrack.snapshot_metrics import analyze, compare_history, save_metrics


def recalculate(
    conn: sqlite3.Connection, cfg: Config, rates: RateHistory, log_id: int, t: float
) -> dict[str, Any]:
    """Recover a complete 30 s stereo excerpt using verified clock intervals."""
    base = Path(cfg.storage.snapshots_dir) / f"snap_{log_id}"
    with wave.open(str(base.with_suffix(".wav")), "rb") as wav:
        fs = wav.getframerate()
        if wav.getnchannels() != 2 or wav.getsampwidth() != 2 or wav.getnframes() != WINDOW * fs:
            raise ValueError("Format audio ou durée incompatible")
        audio = (
            np.frombuffer(wav.readframes(WINDOW * fs), dtype="<i2").reshape(-1, 2).astype("f")
            / 32768
        )
    if len(audio) != WINDOW * fs:
        raise ValueError("Extrait tronqué")
    scale = rates.scale if rates.applies(t) else 1.0
    if any(t - WINDOW / scale < boundary <= t for boundary in rates.starts + rates.ends):
        raise ValueError("Transition de cadence dans la fenêtre")
    if scale != 1:
        ratio = Fraction(1 / scale).limit_denominator(10000)
        audio = resample_poly(audio, ratio.numerator, ratio.denominator, axis=0)[-WINDOW * fs :]
    meta = analyze(audio, fs, cfg)
    meta["frequency_scale"] = scale
    with np.load(base.with_suffix(".npz")) as data:
        if "complete" in data and not data["complete"]:
            raise ValueError("Fenêtre partielle")
        psds = (data["psd_ch1"], data["psd_ch2"])
        freqs = data["freqs"] * scale
        if not all(p.ndim == 2 and p.shape[1] == len(freqs) for p in psds):
            raise ValueError("Grille de spectre incompatible")
        compare_history(meta, conn, rates, cfg, t, freqs, psds)
    return meta


def main() -> None:
    """Write sidecar files into a separate directory for verification."""
    parser = argparse.ArgumentParser(description="Recalcul des indicateurs de gêne")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    cfg = load_config(args.config)
    db = Path(cfg.storage.db_path)
    rates = RateHistory(db.with_name(db.name + ".rates.json"))
    args.output.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        logs = conn.execute("SELECT id,t0,level FROM discomfort_log ORDER BY t0").fetchall()
        for log_id, t, level in logs:
            info = {"id": log_id, "t0": t, "level": level}
            try:
                meta = recalculate(conn, cfg, rates, log_id, t)
                save_metrics(args.output / f"snap_{log_id}.v2.json", meta)
                info.update(meta)
            except (OSError, ValueError, KeyError, wave.Error, EOFError) as exc:
                info["error"] = str(exc)
            print(json.dumps(info, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
