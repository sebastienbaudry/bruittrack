"""Read bounded windows of the continuous stereo history for the dashboard."""

from __future__ import annotations

import time
from typing import Any

from bruittrack.config import Config
from bruittrack.rotation import WINDOW, plateaus
from bruittrack.store import EventStore
from bruittrack.tracking import decode

MAX_SPAN = 6 * 3600


def read_monitor(store: EventStore, config: Config, span: int, end: int | None) -> dict[str, Any]:
    """Join measurements at the same timestamp without filling recording gaps."""
    now = int(time.time())
    if not 60 <= span <= MAX_SPAN or (end is not None and not 0 < end <= now + 60):
        raise ValueError("Fenêtre de suivi invalide")
    with store._db(readonly=True) as db:
        latest = db.execute("SELECT MAX(t0) FROM tracking").fetchone()[0]
        if end is None:
            end = (
                latest + WINDOW if latest is not None and 0 <= now - latest - WINDOW <= 90 else now
            )
        start = end - span
        rotation = [
            tuple(r)
            for r in db.execute(
                "SELECT t0,rpm10,sensors FROM rotation WHERE t0>=? AND t0<? ORDER BY t0",
                (start, end),
            )
        ]
        tracking = db.execute(
            "SELECT t0,data FROM tracking WHERE t0>=? AND t0<? ORDER BY t0", (start, end)
        ).fetchall()
        logs = [
            tuple(r)
            for r in db.execute(
                "SELECT id,t0,level FROM discomfort_log WHERE t0>=? AND t0<? ORDER BY t0",
                (start, end),
            )
        ]
    samples = []
    invalid = 0
    for t, blob in tracking:
        try:
            channels = decode(blob)
        except (ValueError, IndexError, ZeroDivisionError):
            invalid += 1
            continue
        samples.append(
            [
                t,
                *[
                    [
                        [[p["hz"], p["dbfs"], p["contrast_db"]] for p in ch["peaks"]],
                        [[m["center_hz"], m["rate_hz"], m["depth_pct"]] for m in ch["modulations"]],
                        [[*b["tones_hz"], b["envelope_hz"]] for b in ch["beats"]],
                    ]
                    for ch in (channels["air"], channels["structure"])
                ],
            ]
        )
    return {
        "now": now,
        "latest": latest,
        "start": start,
        "end": end,
        "samples": samples,
        "rotation": rotation,
        "regimes": list(plateaus(rotation, config.rotation)),
        "logs": logs,
        "invalid": invalid,
        "window": WINDOW,
        "enabled": config.tracking.enabled,
        "rpm_enabled": config.rotation.enabled,
    }
