"""Regression cases for non-destructive historical clock correction."""

import base64
import json
from pathlib import Path

import numpy as np

from bruittrack.store import EventStore


def test_historical_clock_overlay(tmp_path: Path) -> None:
    """Independent clocks, mixed grids, collisions, and partial events."""
    db = tmp_path / "test.db"
    sidecar = tmp_path / "test.db.rates.json"
    sidecar.write_text(
        json.dumps(
            {
                "bands": 150,
                "source_rate": 44100,
                "target_rate": 48000,
                "min_hz": 2,
                "max_hz": 150,
                "intervals": [[10, 20]],
            }
        )
    )
    raw = np.zeros((150, 4), dtype=np.uint8)
    raw[97] = [80, 100, 11, 15]
    raw[130] = [60, 90, 9, 10]
    raw[52] = [0, 0, 45, 55]
    raw[53] = [0, 0, 60, 70]
    with EventStore(db) as store:
        for t in (5, 10, 15, 20):
            store.add_spectrum(t, 5, 150, raw.tobytes())
        store.add_spectrum(1, 1, 24, bytes(96))
        rows = store.get_spectrum()
        assert len(rows) == 5
        for row in rows[1:]:
            decoded = np.frombuffer(base64.b64decode(row["data"]), np.uint8).reshape(150, 4)
            if row["t0"] in (10, 15):
                assert decoded[89, 1] == 100 and decoded[119, 1] == 90
                assert decoded[48, 3] == 70
                assert not decoded[140:].any()
            else:
                np.testing.assert_array_equal(raw, decoded)
        assert store.get_spectrum_png(since=10, until=15) != store.get_spectrum_png(
            since=20, until=25
        )
        assert store.get_spectrum_png().startswith(b"\x89PNG")
        with store._db() as con:
            con.executemany(
                "INSERT INTO events(t0,dur,bin_i,freq,lvl_g,lvl_d,off_ms,fp,cluster) VALUES (?,2,200,100,1,1,0,?,1)",
                [(10, bytes(16)), (19, bytes(16))],
            )
            con.commit()
        first, second = store.get_events(order="asc")
        assert first["freq"] == 91.88 and second["freq"] == 100
        assert first["raw_freq"] == 100
        assert store.get_clusters_summary()[0]["avg_freq"] == 95.94
    sidecar.unlink()
    with EventStore(db) as store:
        assert store.get_events(order="asc")[0]["freq"] == 100
        assert base64.b64decode(store.get_spectrum()[2]["data"]) == raw.tobytes()
