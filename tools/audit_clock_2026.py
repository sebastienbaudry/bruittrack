"""Audit an offline BruitTrack backup for historical M-Track clock changes.

Only for the 2026 grid (2..150 Hz, 150 bands, 5 s, -60..60 dB).
Never run on a live DB. Review the JSON before installing beside the DB.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bruittrack.rate_history import RateHistory

# Specific to the archived configuration, not the current recording device.
SOURCE, TARGET, BLOCK = 44100, 48000, 4800
BANDS = 150
STEP_DB = 120 / 255
MIN_RUN = 12
MIN_AGREEMENT = 0.70
TIME_TOLERANCE = 0.04  # fraction of one input block


def intervals(db: sqlite3.Connection) -> list[tuple[float, float, int, int]]:
    """Require consecutive spectral evidence plus independent timing evidence."""
    result = []
    start = end = 0.0
    count = timed = 0

    def close() -> None:
        if count >= MIN_RUN and timed >= MIN_AGREEMENT * count:
            result.append((start, end, count, timed))

    for t, d, n, data in db.execute("SELECT t0,dur,n_bands,data FROM spectrum ORDER BY t0"):
        good = False
        if n == BANDS and len(data) == BANDS * 4 and 5 <= d < 5.3:
            # Piezo minima at 53.8 and 54.8 Hz versus the normal 49.85 Hz band.
            high = min(data[52 * 4 + 2], data[53 * 4 + 2])
            good = (high - data[48 * 4 + 2]) * STEP_DB >= 9 and high * STEP_DB - 60 >= -27
        if not good or abs(t - end) > 0.001:
            close()
            count = timed = 0
        if good:
            if not count:
                start = t
            end = t + d
            count += 1
            ticks = d * SOURCE / BLOCK
            timed += int(abs(ticks - round(ticks)) <= TIME_TOLERANCE)
    close()
    return result


def main() -> None:
    """Export a non-destructive overlay and the affected event frequencies."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(args.backup.resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("BEGIN")
    runs = intervals(db)
    path = args.out / (args.backup.name + ".rates.json")
    path.write_text(
        json.dumps(
            {
                "source_rate": SOURCE,
                "target_rate": TARGET,
                "bands": BANDS,
                "min_hz": 2,
                "max_hz": 150,
                "intervals": [r[:2] for r in runs],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    history = RateHistory(path)
    zone = ZoneInfo("Europe/Paris")

    def stamp(t: float) -> str:
        return datetime.fromtimestamp(t, zone).isoformat(timespec="seconds")

    with (args.out / "intervalles.csv").open("w", encoding="utf-8-sig", newline="") as file:
        w = csv.writer(file, delimiter=";")
        w.writerow(["Début", "Fin exclue", "Fenêtres", "Cadences concordantes"])
        for start, end, n, ok in runs:
            w.writerow([stamp(start), stamp(end), n, ok])
    total = 0
    with (args.out / "evenements.csv").open("w", encoding="utf-8-sig", newline="") as file:
        w = csv.writer(file, delimiter=";")
        w.writerow(["ID", "Début", "Hz bruts", "Hz corrigés (estimation)"])
        for eid, t, d, freq in db.execute("SELECT id,t0,dur,freq FROM events ORDER BY t0"):
            if history.applies(t, d / history.scale):
                w.writerow(
                    [
                        eid,
                        stamp(t),
                        str(freq).replace(".", ","),
                        f"{freq * history.scale:.2f}".replace(".", ","),
                    ]
                )
                total += 1
    print(len(runs), sum(r[2] for r in runs), sum(r[1] - r[0] for r in runs) / 3600, total)
    db.close()


if __name__ == "__main__":
    main()
