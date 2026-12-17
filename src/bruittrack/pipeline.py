"""Pipeline orchestration engine for BruitTrack.

Connects AudioCapture -> DspPipeline -> FloorTracker -> EventDetector -> EventStore.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from bruittrack.capture import SLOW_BLOCK_STREAK, AudioCapture, MockAudioCapture
from bruittrack.config import Config
from bruittrack.dsp import DspPipeline, FloorTracker, SpectrumAggregator, compute_channel_delay_ms
from bruittrack.events import EventDetector, SoundEvent
from bruittrack.rotation import WINDOW, estimate_spectrum, magnitude
from bruittrack.store import EventStore
from bruittrack.tracking import summarize

logger = logging.getLogger("bruittrack.pipeline")


class Engine:
    """Core BruitTrack capture and analysis engine."""

    def __init__(
        self,
        config: Config,
        capture: AudioCapture | MockAudioCapture | None = None,
        store: EventStore | None = None,
    ) -> None:
        self.config = config

        # Audio capture
        if capture is not None:
            self.capture = capture
        else:
            self.capture = AudioCapture(
                device=config.audio.device,
                sample_rate=config.audio.sample_rate,
                channels=config.audio.channels,
                block_size=config.audio.block_size,
                alternate_rate=config.audio.alternate_rate,
                clock_check_s=config.audio.clock_check_s,
            )

        # DSP Pipeline
        self.dsp = DspPipeline(
            config=config,
            sample_rate=config.audio.sample_rate,
            decimation=config.audio.decimation,
            n_seg=config.dsp.n_seg,
            noverlap=config.dsp.noverlap,
            n_buffer=config.dsp.n_buffer,
            freq_max=config.dsp.freq_max,
            ema_alpha=config.dsp.ema_alpha,
            lp_cutoff_hz=config.dsp.lp_cutoff_hz,
        )

        # Floor tracker
        self.floor_tracker = FloorTracker(
            n_bins=self.dsp.n_bins,
            history_len=config.dsp.floor_history_len,
            warmup_ticks=config.detector.warmup_ticks,
        )

        # Event detector
        self.detector = EventDetector(
            threshold_db=config.detector.threshold_db,
            hysteresis_db=config.detector.hysteresis_db,
            debounce_ticks=config.detector.debounce_ticks,
            max_duration_s=config.detector.max_duration_s,
            bin_resolution_hz=self.dsp.bin_resolution,
            tick_interval_s=config.audio.block_size / config.audio.sample_rate,
            exemplars_dir=config.storage.exemplars_dir,
            record_exemplars=config.storage.record_exemplars,
            min_event_hz=config.dsp.min_event_hz,
            max_event_hz=config.dsp.freq_max,
            cluster_freq_tolerance_hz=config.detector.cluster_freq_tolerance_hz,
        )

        # Storage
        if store is not None:
            self.store = store
        else:
            self.store = EventStore(
                db_path=config.storage.db_path,
                batch_size=config.storage.batch_size,
                batch_timeout_s=config.storage.batch_timeout_s,
            )

        # Spectrum history (bandes linéaires, cf. docs/decision-log.md I63/I64c)
        self.spectrum_agg: SpectrumAggregator | None = None
        if config.spectrum.enabled:
            self.spectrum_agg = SpectrumAggregator(
                freqs_hz=self.dsp.freqs,
                n_bands=config.spectrum.n_bands,
                min_hz=config.dsp.min_event_hz,
                max_hz=config.dsp.freq_max,
                db_min=config.spectrum.db_min,
                db_range=config.spectrum.db_range,
                interval_s=config.spectrum.interval_s,
            )

        # I59 : fusionner d'abord les quasi-doublons pour un index propre
        dupes = self.store.merge_quasi_duplicate_clusters(
            self.detector.cluster_max_bin_delta,
            exemplars_dir=config.storage.exemplars_dir,
        )
        if dupes:
            logger.info(f"I59: {dupes} paire(s) de clusters quasi-doublons fusionnees")

        # Load existing clusters into detector index
        self._load_cluster_index()

        # Retention: apply once at start, then daily during runtime
        self._last_retention_check = time.time()
        self._retention_interval_s = 86400.0
        self._tracking_days = config.spectrum.retention_days if config.tracking.enabled else None
        if config.storage.retention_days is not None or self._tracking_days is not None:
            self.store.apply_retention(
                config.storage.retention_days,
                exemplars_dir=config.storage.exemplars_dir,
                tracking_days=self._tracking_days,
                spectrum_days=(config.spectrum.retention_days if config.spectrum.enabled else None),
            )

        self._is_running = False
        self._tick_count = 0
        self._rotation_samples = 0

    def _load_cluster_index(self) -> None:
        """Reconstruct cluster index from SQLite at startup."""
        fps = self.store.load_all_cluster_fingerprints()
        for cluster_id, fp in fps.items():
            self.detector.cluster_index.add_existing(cluster_id, fp)
        logger.info(f"Rebuilt ClusterIndex with {len(fps)} known clusters.")

    def step(
        self, raw_block: np.ndarray | None = None
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[SoundEvent]]:
        """Process a single 100 ms audio block.

        Returns:
            (psd_smooth1, psd_smooth2, emergence1, emergence2, events_emitted)
        """
        if raw_block is None:
            raw_block = self.capture.get_block(timeout=1.0)
            if raw_block is None:
                zeros = np.zeros(self.dsp.n_bins, dtype=np.float32)
                return zeros, zeros, zeros, zeros, []
            self._check_capture_health()

        # All entry points must discard partial measurements across an input gap.
        invalid = not np.isfinite(raw_block).all()
        if invalid or getattr(self.capture, "discontinuity", False):
            if getattr(self.capture, "discontinuity", False):
                self.capture.discontinuity = False
            self.dsp.reset()
            self._rotation_samples = 0
            self.floor_tracker.reset()
            self.detector.is_active = False
            self.detector.active_ticks = self.detector.candidate_ticks = 0
            self.detector.cum_duration_s = 0.0
            if self.spectrum_agg is not None:
                self.spectrum_agg.reset()
            if invalid:
                logger.warning("Bloc audio non fini ignoré")
                zeros = np.zeros(self.dsp.n_bins, dtype=np.float32)
                return zeros, zeros, zeros, zeros, []

        # 1. Process DSP
        psd1, psd2 = self.dsp.process_block(raw_block)

        if self.config.rotation.enabled or self.config.tracking.enabled:
            self._rotation_samples += len(raw_block) // self.config.audio.decimation
            if self._rotation_samples >= self.dsp.snapshot_samples:
                self._rotation_samples %= self.dsp.snapshot_samples
                start = round(time.time() - WINDOW)
                audio = self.dsp.audio_ring_30s
                if np.isfinite(audio).all():
                    spectrum = magnitude(audio, self.dsp.fs_low)
                    if self.config.rotation.enabled:
                        rpm10, mask = estimate_spectrum(spectrum, self.config.rotation)
                        self.store.add_rotation(start, rpm10, mask)
                    if self.config.tracking.enabled:
                        try:
                            data = summarize(audio, spectrum, self.config)
                        except Exception:
                            logger.exception("Fenêtre de suivi spectral perdue")
                        else:
                            self.store.add_tracking(start, data)
                else:
                    logger.warning("Suivi spectral ignoré, échantillons non finis")

        # 2. Update floor tracker
        self.floor_tracker.update(psd1, psd2)
        em1, em2, _, _ = self.floor_tracker.compute_emergence(psd1, psd2)

        # 2b. Spectrum history (quasi permanent signals never trigger events)
        if self.spectrum_agg is not None:
            row = self.spectrum_agg.update(time.time(), psd1, psd2)
            if row is not None:
                t0_spec, dur_spec, blob = row
                self.store.add_spectrum(t0_spec, dur_spec, self.config.spectrum.n_bands, blob)

        events: list[SoundEvent] = []
        # 3. Detect events once warmed up
        if self.floor_tracker.is_warmed_up:
            off_ms = compute_channel_delay_ms(self.dsp.audio_buffer_low, fs_low=self.dsp.fs_low)
            events = self.detector.update(
                emergence1=em1,
                emergence2=em2,
                audio_buffer_low=self.dsp.audio_buffer_low,
                off_ms=off_ms,
            )
            for ev in events:
                self.store.add_event(ev)

        # Periodic retention check (daily)
        now_wall = time.time()
        has_retention = (
            self.config.storage.retention_days is not None
            and self.config.storage.retention_days > 0
        ) or (
            self.config.spectrum.enabled
            and self.config.spectrum.retention_days is not None
            and self.config.spectrum.retention_days > 0
        )
        if (
            has_retention or self._tracking_days is not None
        ) and now_wall - self._last_retention_check >= self._retention_interval_s:
            self.store.apply_retention(
                self.config.storage.retention_days,
                exemplars_dir=self.config.storage.exemplars_dir,
                tracking_days=self._tracking_days,
                spectrum_days=(
                    self.config.spectrum.retention_days if self.config.spectrum.enabled else None
                ),
            )
            self._last_retention_check = now_wall

        self.store.maybe_flush()
        self._tick_count += 1
        if self._tick_count % 3 == 0:
            self._check_snapshot_requests()
        return psd1, psd2, em1, em2, events

    def _check_snapshot_requests(self) -> None:
        """Check for external snapshot triggers from the web viz process."""
        sdir = Path(self.config.storage.snapshots_dir)
        if sdir.is_dir():
            for req_file in sdir.glob("req_*.trigger"):
                try:
                    disc_id = int(req_file.stem.split("_")[1])
                    self.capture_discomfort_snapshot(disc_id)
                except Exception as e:
                    logger.warning("Error processing snapshot trigger %s: %s", req_file, e)
                finally:
                    try:
                        req_file.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _check_capture_health(self) -> None:
        """Warn sur SLOW_BLOCK_STREAK blocs de capture lents consecutifs."""
        if getattr(self.capture, "consecutive_slow", 0) >= SLOW_BLOCK_STREAK:
            streak = self.capture.consecutive_slow
            self.capture.consecutive_slow = 0  # evite les warnings dupliques par bloc
            logger.warning(
                "capture lente : %d blocs consecutifs > %.0f ms (dernier : %.1f ms)",
                streak,
                self.capture.slow_read_us / 1000.0,
                self.capture.last_read_us / 1000.0,
            )

    def start(self, on_tick: Callable[[dict[str, Any]], None] | None = None) -> None:
        """Start the live capture loop."""
        self._is_running = True
        self.capture.start()
        logger.info("BruitTrack capture engine started.")

        try:
            while self._is_running:
                raw_block = self.capture.get_block(timeout=0.5)
                if raw_block is None:
                    continue

                self._check_capture_health()
                psd1, psd2, em1, em2, events = self.step(raw_block)

                if on_tick is not None:
                    on_tick(
                        {
                            "tick": self._tick_count,
                            "warmed_up": self.floor_tracker.is_warmed_up,
                            "psd1": psd1,
                            "psd2": psd2,
                            "em1": em1,
                            "em2": em2,
                            "events": events,
                        }
                    )
        finally:
            self.stop()

    def capture_discomfort_snapshot(self, discomfort_id: int) -> Path:
        """Capture and save current 30s rolling buffer snapshot for a discomfort event."""
        snapshot = self.dsp.get_snapshot()
        return self.store.save_discomfort_snapshot(
            discomfort_id=discomfort_id,
            snapshot_data=snapshot,
            config=self.config,
            snapshots_dir=self.config.storage.snapshots_dir,
        )

    def stop(self) -> None:
        """Stop capture and flush storage."""
        self._is_running = False
        self.capture.stop()
        self.store.close()
        logger.info("BruitTrack capture engine stopped and flushed.")
