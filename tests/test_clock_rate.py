"""Regression tests for the ALSA clock guard and retry path."""

import os
from pathlib import Path

import numpy as np
import pytest

from bruittrack.capture import AudioCapture
from bruittrack.clock_rate import CaptureClock, StereoRateAdapter
from bruittrack.store import EventStore


def test_actual_frame_clock(tmp_path: Path) -> None:
    """Ignore foreign devices, discontinuities and nominal ALSA config."""
    path = tmp_path / "card2/pcm0c/sub0/status"
    path.parent.mkdir(parents=True)
    clock = CaptureClock(0.5, tmp_path)
    for t, trigger, frames, expected in [
        (1, 0, 48000, None),
        (2, 0, 92100, 44100),
        (3, 2, 500, None),
        (4, 2, 48500, 48000),
        (5, 2, 123, None),
    ]:
        path.write_text(
            f"state: RUNNING\nowner_pid : {os.getpid()}\ntrigger_time: {trigger}\ntstamp: {t}\nhw_ptr: {frames}\n"
        )
        assert clock.measure(t) == expected
    path.write_text("state: RUNNING\nowner_pid: -1")
    assert clock.measure(6) is None


@pytest.mark.parametrize("size", [4800, 48])
def test_stereo_adapter(size: int) -> None:
    """No channel skew, block edge transients or cumulative sample drift."""
    adapter = StereoRateAdapter(44100, 48000, size)
    freq = np.array([90, 120])
    audio = np.sin(2 * np.pi * np.arange(44100)[:, None] * freq / 44100).astype("f")
    output = []
    for block in np.array_split(audio, 13):
        adapter.push(block)
        while (result := adapter.pop()) is not None:
            output.append(result)
    expected = np.sin(2 * np.pi * (np.arange(48000)[:, None] / 48000 - 1 / 44100) * freq)
    expected[:2] = 0  # Before the first input frame, hold its value.
    np.testing.assert_allclose(np.concatenate(output), expected, atol=0.00005)


def test_reopen_once_then_adapt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolated outliers must not switch modes or cause a restart loop."""
    cap = AudioCapture()
    calls = []
    monkeypatch.setattr(cap, "start", lambda: calls.append(1))
    for value in (44100, 48000, 44100):
        assert not cap._check_rate(value)
    assert cap._check_rate(44100)
    assert not cap._check_rate(44101)
    assert cap._check_rate(44095)
    assert cap.adapter and len(calls) == 1
    assert not cap._check_rate(48005)
    assert cap._check_rate(48000)
    assert cap.adapter is None


def test_failed_batch_recovery() -> None:
    """Roll back partial writes and throttle persistent errors."""
    with EventStore(":memory:", batch_size=2) as store, store._db() as db:
        db.execute(
            "CREATE TRIGGER broken BEFORE INSERT ON spectrum WHEN NEW.t0=2 BEGIN SELECT RAISE(FAIL,'busy'); END"
        )
        for t in range(1, 5):
            store.add_spectrum(t, 5, 1, bytes(4))
        assert store._failures == 2
        assert db.execute("SELECT COUNT(*) FROM spectrum").fetchone()[0] == 0
        db.execute("DROP TRIGGER broken")
        assert store.flush() == 4
