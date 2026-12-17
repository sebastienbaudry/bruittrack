"""Synthetic stereo observations and SQLite lifecycle."""

import numpy as np
import pytest

from bruittrack.capture import MockAudioCapture
from bruittrack.config import Config
from bruittrack.pipeline import Engine
from bruittrack.rotation import magnitude
from bruittrack.store import EventStore
from bruittrack.tracking import decode, summarize

T = np.arange(30000) / 1000


def tone(f: float) -> np.ndarray:
    return np.sin(2 * np.pi * f * T) * 0.25


def test_beating_and_modulation() -> None:
    audio = np.column_stack([tone(48.94) + tone(49.32), tone(39.3) * (1 + 2 * tone(0.8))])
    data = decode(summarize(audio, magnitude(audio, 1000), Config()))
    pair = data["air"]["beats"][0]
    assert pair["tones_hz"] == [48.94, 49.32]
    assert pair["envelope_hz"] == pytest.approx(0.38, abs=0.01)
    assert pair["period_s"] == 2.632
    mod = data["structure"]["modulations"][0]
    assert mod["rate_hz"] == 0.8
    assert mod["depth_pct"] == pytest.approx(50, abs=2)
    assert mod["period_s"] == 1.25


def test_steady_and_silent() -> None:
    audio = np.column_stack([tone(119.9) + tone(90.3), T * 0])
    data = decode(summarize(audio, magnitude(audio, 1000), Config()))
    assert sorted(p["hz"] for p in data["air"]["peaks"]) == [90.3, 119.9]
    assert not data["air"]["modulations"]
    assert not data["air"]["beats"]
    assert not any(data["structure"].values())


def test_automatic_tracking() -> None:
    cfg = Config()
    store = EventStore(":memory:")
    engine = Engine(cfg, capture=MockAudioCapture(), store=store)
    engine._rotation_samples = 29800
    block = np.zeros((4800, 2), dtype=np.float32)
    engine.step(block)
    assert store.flush() == 0
    engine.step(block)
    store.flush()
    with store._db() as db:
        [(blob,)] = db.execute("select data from tracking").fetchall()
        assert not any(decode(blob)["air"].values())
    store.add_tracking(100, blob)
    store.flush()
    store.apply_retention(tracking_days=1)
    with store._db() as db:
        assert db.execute("select count(*) from tracking").fetchone()[0] == 1
    cfg.tracking.enabled = False
    engine._rotation_samples = 29900
    engine.step(block)
    assert engine._rotation_samples == 29900


def test_invalid_tracking() -> None:
    cfg = Config()
    cfg.tracking.max_rate_hz = float("nan")
    with pytest.raises(ValueError):
        cfg.validate()


def test_noise_and_band_limits() -> None:
    rng = np.random.default_rng(42)
    audio = rng.normal(0, 0.001, (30000, 2))
    audio[:, 0] += tone(2) + tone(150) + tone(160)
    data = decode(summarize(audio, magnitude(audio, 1000), Config()))
    assert {2, 150} <= {p["hz"] for p in data["air"]["peaks"]}
    assert all(2 <= p["hz"] <= 150 for p in data["air"]["peaks"])
    assert not data["structure"]["modulations"]
    assert not data["structure"]["beats"]
