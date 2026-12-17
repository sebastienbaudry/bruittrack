"""Regression cases for gaps, spectral leakage and discomfort records."""

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from bruittrack.capture import AudioCapture
from bruittrack.clock_rate import StereoRateAdapter
from bruittrack.config import Config
from bruittrack.pipeline import Engine
from bruittrack.rotation import magnitude
from bruittrack.store import EventStore
from bruittrack.tracking import decode, summarize
from bruittrack.viz import BruitTrackHandler


def test_overrun_resets_only_at_gap() -> None:
    cap = AudioCapture()
    cap._is_running = True
    cap.clock.next_check = float("inf")
    cap.adapter = StereoRateAdapter(44100, 48000, 4800)
    block = np.ones((4800, 2), dtype="f")
    cap._audio_callback(block, 4800, None, None)
    cap._audio_callback(block, 4800, None, SimpleNamespace(input_overflow=True))
    cap._audio_callback(-block, 4800, None, None)
    assert np.all(cap.get_block(0) == 1)
    assert not cap.discontinuity
    assert np.all(cap.get_block(0) == -1)
    assert cap.discontinuity


def test_full_queue_invalidates_partial_window() -> None:
    cap = AudioCapture()
    cap._is_running = True
    cap.clock.next_check = float("inf")
    with EventStore(":memory:") as store:
        engine = Engine(Config(), capture=cap, store=store)
        engine._rotation_samples = 29900
        block = np.zeros((4800, 2), dtype="f")
        for _ in range(cap._queue.maxsize + 1):
            cap._audio_callback(block, 4800, None, None)
        engine.step()
        assert engine._rotation_samples == 100
        assert store.flush() == 0


def test_invalid_samples_do_not_poison_filter() -> None:
    with EventStore(":memory:") as store:
        engine = Engine(Config(), capture=AudioCapture(), store=store)
        block = np.zeros((4800, 2), dtype="f")
        engine.step(block)
        block[0, 0] = np.nan
        engine.step(block)
        engine.step(np.zeros_like(block))
        assert np.isfinite(engine.dsp.audio_ring_30s).all()
        assert engine._rotation_samples == 100


def test_no_hann_sidelobes_and_correct_am_center() -> None:
    t = np.arange(30000) / 1000
    x = 0.5 * np.sin(2 * np.pi * 39.34 * t)
    a = np.column_stack([x, x * (1 + 0.5 * np.cos(2 * np.pi * 0.8 * t))]).astype("f")
    d = decode(summarize(a, magnitude(a, 1000), Config()))
    assert [p["hz"] for p in d["air"]["peaks"]] == [39.34]
    assert sorted(p["hz"] for p in d["structure"]["peaks"]) == [38.54, 39.34, 40.14]
    assert d["structure"]["modulations"][0]["center_hz"] == 39.34


@pytest.mark.parametrize("payload", [{"level": 6}, {"level": 1.5}, {"t0": "inf"}])
def test_invalid_entry_not_persisted(payload: dict) -> None:
    handler = MagicMock()
    handler.path = "/api/discomfort"
    body = json.dumps(payload).encode()
    handler.headers = {"Content-Length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    BruitTrackHandler.do_POST(handler)
    handler.store.log_discomfort.assert_not_called()
    assert handler._send_json.call_args.kwargs["status"] == 400


def test_malformed_delete_keeps_record() -> None:
    handler = MagicMock()
    handler.path = "/api/discomfort/1/extra/delete"
    BruitTrackHandler.do_POST(handler)
    handler.store.delete_discomfort_log.assert_not_called()


def test_snapshot_error_does_not_report_committed_log_as_failed(tmp_path) -> None:
    handler = MagicMock()
    handler.path = "/api/discomfort"
    handler.config.storage.snapshots_dir = tmp_path / "not_a_directory"
    handler.config.storage.snapshots_dir.write_text("occupied")
    handler.headers = {"Content-Length": "2"}
    handler.rfile = io.BytesIO(b"{}")
    with EventStore(":memory:") as store:
        handler.store = store
        BruitTrackHandler.do_POST(handler)
        assert len(store.get_discomfort_logs(snapshots_dir=None)) == 1
        assert handler._send_json.call_args.args[0] == {"ok": True, "id": 1, "has_snapshot": False}
