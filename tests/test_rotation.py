"""Synthetic harmonic tracking and storage tests."""

import numpy as np

from bruittrack.capture import MockAudioCapture
from bruittrack.config import Config, RotationConfig
from bruittrack.pipeline import Engine
from bruittrack.rotation import estimate, plateaus
from bruittrack.store import EventStore


def tone(rpm: float, orders: tuple[int, ...] = (1, 2, 4, 5)) -> np.ndarray:
    t = np.arange(30000) / 1000
    return sum(np.sin(t * 2 * np.pi * rpm * k / 60) for k in orders)


def test_rotation() -> None:
    cfg = RotationConfig()
    x = tone(462)
    assert estimate(np.column_stack([x, x]), 1000, cfg) == (4620, 3)
    assert estimate(np.column_stack([x, x * 0]), 1000, cfg) == (4620, 1)
    assert estimate(np.column_stack([x, tone(457)]), 1000, cfg) == (0, 0)
    assert estimate(np.column_stack([tone(462, (5,)), x * 0]), 1000, cfg) == (0, 0)
    assert estimate(np.zeros((30000, 2)), 1000, cfg) == (0, 0)


def test_plateaus() -> None:
    rows = [
        (k * 30, r, 3 if r else 0)
        for k, r in enumerate([0, 4600, 4600, 0, 4600, 4650, 4650, 0, 0, 4610, 4610])
    ]
    rows.extend([(420, 4620, 1), (450, 4620, 1)])
    out = list(plateaus(rows, RotationConfig()))
    assert [(a, b, r) for a, b, r, *_ in out] == [
        (30, 150, 460),
        (150, 210, 465),
        (270, 330, 461),
        (420, 480, 462),
    ]
    assert [v[-1] for v in out][:3] == ["changement", "disparition", "lacune"]


def test_rotation_store() -> None:
    store = EventStore(":memory:")
    store.add_rotation(100, 4610, 3)
    assert store.flush() == 1
    with store._db() as db:
        assert tuple(db.execute("select * from rotation").fetchone()) == (100, 4610, 3)
    store.apply_retention(spectrum_days=1)
    with store._db() as db:
        assert not db.execute("select * from rotation").fetchall()


def test_pipeline_rotation() -> None:
    cfg = Config()
    cfg.rotation.enabled = True
    store = EventStore(":memory:")
    engine = Engine(cfg, capture=MockAudioCapture(), store=store)
    engine._rotation_samples = 29900
    engine.dsp.audio_ring_30s[:] = tone(462)[:, None]
    engine.step(np.zeros((4800, 2), dtype=np.float32))
    store.flush()
    with store._db() as db:
        assert tuple(db.execute("select rpm10,sensors from rotation").fetchone()) == (4620, 3)
