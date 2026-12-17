"""Regression tests for the unified snapshot estimator and log association."""

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from bruittrack.config import Config
from bruittrack.events import SoundEvent
from bruittrack.snapshot_metrics import analyze, compare_history
from bruittrack.store import EventStore
from bruittrack.viz import BruitTrackHandler


@pytest.mark.parametrize(
    ("hz", "rate", "key"),
    [(15, 0.38, "mod_infra_pct"), (39, 1, "mod_hum_pct"), (119.9, 0.8, "mod_high_pct")],
)
def test_modulation(hz: float, rate: float, key: str) -> None:
    t = np.arange(30000) / 1000
    a = 0.2 * np.sin(2 * np.pi * hz * t) * (1 + 0.4 * np.sin(2 * np.pi * rate * t))
    m = analyze(np.column_stack([t * 0, a]), 1000, Config())
    assert m["mod_period_s"] == pytest.approx(1 / rate, abs=0.02)
    assert m["mod_sensor"] == "structure"
    assert m[key] == pytest.approx(40, abs=2)


def test_ramp_and_partial_have_no_period() -> None:
    t = np.arange(30000) / 1000
    a = (0.1 + 0.01 * t) * np.sin(2 * np.pi * 15 * t)
    stereo = np.column_stack([a, a])
    assert analyze(stereo, 1000, Config())["mod_period_s"] == 0
    assert not analyze(stereo, 1000, Config(), False)["complete"]


def test_overlap() -> None:
    with EventStore(":memory:") as store:
        store.log_discomfort(t0=1000)
        for t in (680, 695, 1301):
            store.add_event(SoundEvent(t, 10, 10, 5, 12, 13, 0, bytes(16), cluster=t))
        assert store.get_discomfort_logs(snapshots_dir=None)[0]["cluster_ids"] == [695]


def test_relative_levels_and_overlay(tmp_path: Path) -> None:
    cfg = Config()
    cfg.spectrum.n_bands = 1
    meta = {"sensors": {name: {"peaks": [{"hz": 39}]} for name in ("air", "structure")}}
    with EventStore(":memory:") as store:
        i = store.log_discomfort(t0=5000)
        for t in range(1100, 4700, 5):
            store.add_spectrum(t, 5, 1, bytes([0, 40, 0, 100]))
        store.flush()
        with store._db() as conn:
            compare_history(
                meta,
                conn,
                store.rates,
                cfg,
                5000,
                np.array([39]),
                (np.full((300, 1), -32.0), np.full((300, 1), -12.0)),
            )
        assert meta["dominant_ch"] == "air"
        (tmp_path / f"snap_{i}.json").write_text('{"mod_period_s": 0.5}')
        (tmp_path / f"snap_{i}.v2.json").write_text('{"analysis_version":2,"mod_period_s": 2.6}')
        assert store.get_discomfort_logs(snapshots_dir=tmp_path)[0]["mod_period_s"] == 2.6
        store.delete_discomfort_log(i, tmp_path)
        assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "path", ["/api/discomfort", "/api/discomfort/3/delete", "/api/clusters/3/triage"]
)
def test_writes_check_auth_and_origin(path: str) -> None:
    h = MagicMock()
    h.path = path
    h.config.viz.auth_token = "token"
    h._check_auth = lambda: BruitTrackHandler._check_auth(h)
    h.headers = {}
    BruitTrackHandler.do_POST(h)
    assert h._send_json.call_args.kwargs["status"] == 401
    h.headers = {
        "Origin": "http://other.invalid",
        "Host": "localhost",
        "Authorization": "Bearer token",
    }
    BruitTrackHandler.do_POST(h)
    assert h._send_json.call_args.kwargs["status"] == 403
    assert not h.store.mock_calls
