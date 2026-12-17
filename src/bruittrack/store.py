"""SQLite storage layer for BruitTrack.

Features:
- Write-Ahead Logging (WAL) and synchronous=NORMAL for SSD endurance
- In-memory batching of insertions (50 events or 30 seconds)
- Fast indexed queries on (t0) and (cluster)
- Automatic retention policy enforcement
- Cluster metadata and triage status management
"""

from __future__ import annotations

import base64
import logging
import os
import re
import sqlite3
import struct
import threading
import time
import wave
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import numpy as np

from bruittrack.events import FLAG_EXEMPLAR, FLAG_INVALID, FLAG_OVER_LEGAL, SoundEvent
from bruittrack.rate_history import RateHistory


@contextmanager
def cursor(
    db_path: str | Path,
    *,
    readonly: bool = False,
    timeout_s: float = 10.0,
) -> Iterator[sqlite3.Connection]:
    """Open a short-lived, fully thread-safe SQLite connection.

    Each call creates its own connection closed in ``finally``.
    With WAL enabled, concurrent readers + a single writer are safe
    across threads/processes (viz dashboard + capture daemon).

    Args:
        db_path: Path to the SQLite database file.
        readonly: Open with ``PRAGMA query_only=ON`` for read queries.
        timeout_s: Busy-timeout in seconds before raising on lock contention.
    """
    if db_path == ":memory:":
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            if readonly:
                conn.execute("PRAGMA query_only = ON;")
            yield conn
        finally:
            conn.close()
        return
    path = Path(db_path)
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=timeout_s, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA mmap_size = 67108864;")  # 64 Mo mmap zero-copy en RAM
        conn.execute("PRAGMA cache_size = -32000;")  # 32 Mo cache de pages
        conn.execute("PRAGMA temp_store = MEMORY;")
        if readonly:
            conn.execute("PRAGMA query_only = ON;")
        else:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        yield conn
    finally:
        conn.close()


def encode_png_rgb(rgb_arr: np.ndarray, compress_level: int = 1) -> bytes:
    """Encode HxWx3 uint8 numpy array to standard PNG bytes using stdlib zlib."""
    h, w, c = rgb_arr.shape
    if c != 3 or rgb_arr.dtype != np.uint8:
        raise ValueError("Expected HxWx3 uint8 array")
    line_len = w * 3 + 1
    raw_lines = bytearray(h * line_len)
    rgb_bytes = rgb_arr.tobytes()
    row_bytes = w * 3
    for y in range(h):
        raw_lines[y * line_len + 1 : (y + 1) * line_len] = rgb_bytes[
            y * row_bytes : (y + 1) * row_bytes
        ]
    compressed = zlib.compress(raw_lines, level=compress_level)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    png = bytearray(b"\x89PNG\r\n\x1a\n")
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png += chunk(b"IHDR", ihdr)
    png += chunk(b"IDAT", compressed)
    png += chunk(b"IEND", b"")
    return bytes(png)


# Palette de couleurs précalculée Inferno / Viridis (256x3 uint8)
SPECTRUM_COLORMAP = np.zeros((256, 3), dtype=np.uint8)
for _i in range(256):
    _t = _i / 255.0
    if _t < 0.25:
        _k = _t * 4
        SPECTRUM_COLORMAP[_i] = [int(8 + _k * 20), int(12 + _k * 45), int(18 + _k * 120)]
    elif _t < 0.5:
        _k = (_t - 0.25) * 4
        SPECTRUM_COLORMAP[_i] = [int(28 + _k * 30), int(57 + _k * 95), int(138 + _k * 105)]
    elif _t < 0.75:
        _k = (_t - 0.5) * 4
        SPECTRUM_COLORMAP[_i] = [int(58 + _k * 180), int(152 + _k * 70), int(243 - _k * 180)]
    else:
        _k = (_t - 0.75) * 4
        SPECTRUM_COLORMAP[_i] = [int(238 + _k * 17), int(222 - _k * 150), int(63 - _k * 63)]


class EventStore:
    """Manages SQLite storage of sound events and clusters with batching.

    Thread safety: all DB access uses :func:`cursor` (one connection per
    operation) — the batch buffer itself is guarded by a lock.
    Safe to share between the capture process's flush path and the viz server.
    """

    def __init__(
        self,
        db_path: str | Path = "data/bruittrack.db",
        batch_size: int = 50,
        batch_timeout_s: float = 30.0,
    ) -> None:
        self.db_path = Path(db_path)
        self.rates = RateHistory(self.db_path.with_name(self.db_path.name + ".rates.json"))
        self.batch_size = batch_size
        self.batch_timeout_s = batch_timeout_s

        self._buffer: list[SoundEvent] = []
        self._tracking_buffer: list[tuple[int, bytes]] = []
        self._rotation_buffer: list[tuple[int, int, int]] = []
        self._spec_buffer: list[tuple[float, float, int, bytes]] = []
        self._last_flush_time = time.monotonic()
        self._retry_after = 0.0
        self._failures = 0
        # RLock : _db() is re-entered by flush()/add_event() which already
        # hold the lock; a plain Lock would self-deadlock (:memory: path).
        self._lock = threading.RLock()

        # Mode :memory: — schéma non persistant entre connexions éphémères,
        # donc une seule connexion partagée (protégée par self._lock en écriture).
        self._is_memory = str(db_path) == ":memory:"
        self._mem_conn: sqlite3.Connection | None = None
        if self._is_memory:
            self._mem_conn = sqlite3.connect(":memory:")
            self._mem_conn.row_factory = sqlite3.Row

        # WAL mode is set on every connection inside cursor(); the schema
        # itself migrates from any prior (non-WAL) database on first open.
        self._init_db()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_val: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> None:
        self.close()

    @contextmanager
    def _db(
        self,
        readonly: bool = False,
        timeout_s: float = 10.0,
    ) -> Iterator[sqlite3.Connection]:
        """Connexion : persistante en mode :memory:, éphémère sinon (WAL)."""
        if self._is_memory:
            with self._lock:
                assert self._mem_conn is not None
                yield self._mem_conn
            return
        with cursor(self.db_path, readonly=readonly, timeout_s=timeout_s) as conn:
            yield conn

    @contextmanager
    def keep_writer_open(self) -> Iterator[None]:
        """Keep WAL sidecars under the writer account without holding a transaction."""
        if self._is_memory:
            yield
        else:
            with self._db() as conn:
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                yield

    def _init_db(self) -> None:
        """Initialize tables and indices if not present."""
        with self._db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    t0 REAL NOT NULL,
                    dur REAL NOT NULL,
                    bin_i INTEGER NOT NULL,
                    freq REAL NOT NULL,
                    lvl_g REAL NOT NULL,
                    lvl_d REAL NOT NULL,
                    off_ms REAL NOT NULL,
                    fp BLOB NOT NULL,
                    flags INTEGER NOT NULL DEFAULT 0,
                    cluster INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_events_t0 ON events(t0);
                CREATE INDEX IF NOT EXISTS idx_events_cluster ON events(cluster);
                CREATE INDEX IF NOT EXISTS idx_events_cluster_t0 ON events(cluster, t0);

                CREATE TABLE IF NOT EXISTS clusters (
                    id INTEGER PRIMARY KEY,
                    label TEXT DEFAULT '',
                    flags INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tracking (
                    t0 INTEGER PRIMARY KEY,
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rotation (
                    t0 INTEGER PRIMARY KEY,
                    rpm10 INTEGER NOT NULL,
                    sensors INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS spectrum (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    t0 REAL NOT NULL,
                    dur REAL NOT NULL,
                    n_bands INTEGER NOT NULL,
                    data BLOB NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_spectrum_t0 ON spectrum(t0);

                CREATE TABLE IF NOT EXISTS discomfort_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    t0 REAL NOT NULL,
                    level INTEGER NOT NULL DEFAULT 3,
                    note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_discomfort_t0 ON discomfort_log(t0);
                """
            )
            conn.commit()

    def add_event(self, event: SoundEvent) -> None:
        """Add an event to the in-memory batch buffer."""
        with self._lock:
            self._buffer.append(event)
            self._maybe_do_flush()

    def add_tracking(self, start: int, data: bytes) -> None:
        """Queue a stereo spectral observation."""
        with self._lock:
            self._tracking_buffer.append((start, data))
            self._maybe_do_flush()

    def add_rotation(self, start: int, rpm10: int, sensors: int) -> None:
        """Queue a 30 s observation, including explicit non-detections."""
        with self._lock:
            self._rotation_buffer.append((start, rpm10, sensors))
            self._maybe_do_flush()

    def add_spectrum(self, t0: float, dur: float, n_bands: int, data: bytes) -> None:
        """Add a spectrum history row (blob uint8 n_bands×[min_g,max_g,min_d,max_d])."""
        with self._lock:
            self._spec_buffer.append((t0, dur, n_bands, data))
            self._maybe_do_flush()

    def _maybe_do_flush(self) -> None:
        """Déclenche le flush si l'un des deux buffers atteint la taille du lot."""
        if self._failures > 1 and time.monotonic() < self._retry_after:
            return
        if (
            max(
                len(self._tracking_buffer),
                len(self._buffer),
                len(self._spec_buffer),
                len(self._rotation_buffer),
            )
            >= self.batch_size
        ):
            self._do_flush()

    def maybe_flush(self) -> int:
        """Flush buffer if batch size or timeout condition is met."""
        now = time.monotonic()
        with self._lock:
            if now < self._retry_after:
                return 0
            if (
                self._buffer or self._spec_buffer or self._tracking_buffer or self._rotation_buffer
            ) and now - self._last_flush_time >= self.batch_timeout_s:
                return self._do_flush()
            return 0

    def _do_flush(self) -> int:
        """Write buffered events + spectrum rows to SQLite (caller holds self._lock)."""
        if (
            not self._buffer
            and not self._spec_buffer
            and not self._tracking_buffer
            and not self._rotation_buffer
        ):
            self._last_flush_time = time.monotonic()
            return 0

        events_to_write = list(self._buffer)
        rows = [
            (
                e.t0,
                e.dur,
                e.bin_i,
                e.freq,
                e.lvl_g,
                e.lvl_d,
                e.off_ms,
                e.fp,
                e.flags,
                e.cluster,
            )
            for e in events_to_write
        ]
        spec_rows = list(self._spec_buffer)

        try:
            with self._db() as conn:
                cursor_obj = conn.cursor()
                if rows:
                    cursor_obj.executemany(
                        """
                        INSERT INTO events (t0, dur, bin_i, freq, lvl_g, lvl_d, off_ms, fp, flags, cluster)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        rows,
                    )

                    # Ensure cluster entries exist in clusters table
                    clusters_seen = {e.cluster for e in events_to_write if e.cluster is not None}
                    for c_id in clusters_seen:
                        cursor_obj.execute(
                            """
                            INSERT OR IGNORE INTO clusters (id, label, flags, created_at)
                            VALUES (?, '', 0, ?);
                            """,
                            (c_id, time.time()),
                        )
                if self._tracking_buffer:
                    cursor_obj.executemany(
                        "INSERT OR IGNORE INTO tracking(t0,data) VALUES (?,?)",
                        self._tracking_buffer,
                    )
                if self._rotation_buffer:
                    cursor_obj.executemany(
                        "INSERT OR IGNORE INTO rotation(t0,rpm10,sensors) VALUES (?,?,?)",
                        self._rotation_buffer,
                    )
                if spec_rows:
                    cursor_obj.executemany(
                        """
                        INSERT INTO spectrum (t0, dur, n_bands, data)
                        VALUES (?, ?, ?, ?);
                        """,
                        spec_rows,
                    )
                conn.commit()

            # Only clear buffers after successful write
            n_written = (
                len(rows) + len(spec_rows) + len(self._tracking_buffer) + len(self._rotation_buffer)
            )
            self._buffer.clear()
            self._spec_buffer.clear()
            self._tracking_buffer.clear()
            self._rotation_buffer.clear()
            self._last_flush_time = time.monotonic()
            self._retry_after = 0.0
            self._failures = 0
            return n_written
        except Exception:
            self._failures += 1
            self._retry_after = time.monotonic() + self.batch_timeout_s
            if self._mem_conn is not None:
                self._mem_conn.rollback()
            import logging

            logging.getLogger(__name__).exception(
                "EventStore flush failed; events preserved in buffer for retry"
            )
            return 0

    def flush(self) -> int:
        """Flush all pending buffered events to SQLite (thread-safe)."""
        with self._lock:
            return self._do_flush()

    # Read path: each call opens a fresh short-lived connection, so no
    # connection is ever shared across threads.

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        """Check a table exists without erroring on fresh/empty DB."""
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        return row is not None

    def load_all_cluster_fingerprints(self, limit: int = 100_000) -> dict[int, bytes]:
        """Load representative fingerprints for all known clusters.

        Capped at ``limit`` groups (safeguard RAM T620) ; logged warning if truncated.
        """
        with self._db(readonly=True) as conn:
            if not self._table_exists(conn, "events"):
                return {}  # base vide/DB initialisée : aucun cluster connu
            rows = conn.execute(
                """
                SELECT cluster, MIN(id) AS first_id
                FROM events WHERE cluster IS NOT NULL
                GROUP BY cluster
                ORDER BY MIN(id)
                LIMIT ?;
                """,
                (limit,),
            ).fetchall()
            if len(rows) >= limit:
                import logging

                logging.getLogger(__name__).warning(
                    f"ClusterIndex: cap {limit} atteint, troncature possible"
                )
            result: dict[int, bytes] = {}
            for group in rows:
                rid, cid = group["first_id"], group["cluster"]
                row = conn.execute("SELECT fp FROM events WHERE id = ?", (rid,)).fetchone()
                if row is not None:
                    result[cid] = bytes(row["fp"])
            return result

    def merge_quasi_duplicate_clusters(
        self,
        max_bin_delta: int = 1,
        exemplars_dir: str | Path | None = None,
    ) -> int:
        """I59 : fusionner les clusters quasi-doublons (fp compatibles). Le plus
        petit id reste canonique ; les exemplaires sont renommés en conséquence.

        Deterministe : paires parcourues par ordre d'id croissant.
        Retour : nombre de paires effectivement fusionnees.
        """
        from .events import fingerprints_match  # local : pas de cycle au chargement

        logger = logging.getLogger(__name__)
        merged = 0
        with self._db() as conn:
            if not self._table_exists(conn, "events"):
                return 0
            groups = conn.execute(
                "SELECT cluster, MIN(id) AS fid FROM events "
                "WHERE cluster IS NOT NULL GROUP BY cluster"
            ).fetchall()
            fps: dict[int, bytes] = {}
            for g in groups:
                row = conn.execute("SELECT fp FROM events WHERE id = ?", (g["fid"],)).fetchone()
                if row is not None and row["fp"]:
                    fps[g["cluster"]] = bytes(row["fp"])
            cids = sorted(fps)
            # Union-find par id croissant : le racine d'une classe est toujours
            # l'id minimal de celle-ci ; un groupe deja absorbe n'est plus canonique.
            roots: dict[int, int] = {c: c for c in cids}

            def _find(x: int) -> int:
                while roots[x] != x:
                    roots[x] = roots[roots[x]]
                    x = roots[x]
                return x

            merged_pairs: list[int] = []  # ids effectivement absorbes (fondu, non canonique)
            # Keep the original merge order, excluding impossible peak pairs.
            peaks: dict[int, int] = {}
            buckets: dict[int, list[int]] = {}
            for cid in cids:
                if len(fps[cid]) == 16:
                    peak = int.from_bytes(fps[cid][1:3], "big")
                    peaks[cid] = peak
                    buckets.setdefault(peak, []).append(cid)
            for i in range(len(cids)):
                a = cids[i]
                ra = _find(a)
                fp_a = fps[a]  # membre (absorbe ou non) : laisse la chaine a~b~c fonctionner
                if a not in peaks:
                    continue
                peak = peaks[a]
                candidates = (
                    cid
                    for key in range(peak - max_bin_delta, peak + max_bin_delta + 1)
                    for cid in buckets.get(key, ())
                    if cid > a
                )
                for b in sorted(candidates):
                    if _find(b) != b:
                        continue  # deja absorbe dans une classe
                    try:
                        compatible = fingerprints_match(fp_a, fps[b], max_bin_delta)
                    except Exception as exc:  # corruption fp tollerale
                        logger.debug(f"I59: paire ({ra},{b}) inanalysable: {exc}")
                        continue
                    if not compatible:
                        continue
                    roots[b] = ra  # class(b) absorbee par la classe minimale compatiple
                    merged_pairs.append(b)
            merges: list[tuple[int, int]] = []
            for b in sorted(merged_pairs):
                a = _find(b)
                cur = conn.execute(
                    "UPDATE events SET cluster = ? WHERE cluster = ?",
                    (a, b),
                )
                if cur.rowcount:
                    merged += 1
                    merges.append((a, b))
                    logger.info(f"I59: fusion cluster {b} -> {a} ({cur.rowcount} evts)")
            if merged:
                conn.commit()
        if merged and exemplars_dir is not None:
            self._rename_merged_exemplars(exemplars_dir, merges)
        return merged

    def _rename_merged_exemplars(
        self, exemplars_dir: str | Path, merges: list[tuple[int, int]]
    ) -> None:
        """I59 : renommer les exemplaires du cluster fondu vers le canonique.

        Gère les deux schémas d'implantation : le nom réel ``ex_<cluster>.raw»
        et le nom de la documentation ``ex_<cluster>_<id>.raw » (ce dernier n'est
        renommé que si l'événement référencé porte bien le flag exemplaire)."""
        d = Path(exemplars_dir)
        if not d.is_dir():
            return
        for canon, old in merges:
            try:
                with self._db(readonly=True) as conn:
                    rows = conn.execute(
                        "SELECT id FROM events WHERE cluster = ? AND (flags & ?) != 0",
                        (canon, FLAG_EXEMPLAR),
                    ).fetchall()
            except sqlite3.Error:
                continue
            by_id = {r["id"] for r in rows}
            # Schéma réel : un seul fichier par cluster, ex_<cluster>.raw
            legacy = d / f"ex_{old}.raw"
            if legacy.is_file():
                target = d / f"ex_{canon}.raw"
                try:
                    os.replace(legacy, target)
                except OSError:
                    pass
            # Schéma doc : ex_<cluster>_<id>.raw par événement exemplaire.
            for f in sorted(d.glob(f"ex_{old}_*.raw")):
                m = re.fullmatch(rf"ex_{old}_(\d+)\.raw", f.name)
                if not m or int(m.group(1)) not in by_id:
                    continue
                target = d / f"ex_{canon}_{m.group(1)}.raw"
                try:
                    os.replace(f, target)
                except OSError:
                    pass

    def get_events(
        self,
        limit: int = 100,
        offset: int = 0,
        since: float | None = None,
        cluster: int | None = None,
        order: str = "desc",
    ) -> list[dict[str, Any]]:
        """Fetch events with optional filters (thread-safe read).

        order: "desc" (plus récents d'abord, défaut historique) ou "asc"
        (plus anciens ≥ since d'abord) — le fenêtrage UI utilise "asc" pour
        garantir un chargement continu depuis ``since`` même si plus de
        ``limit`` événements plus récents existent (I59).
        """
        if order not in ("asc", "desc"):
            raise ValueError("order doit valoir 'asc' ou 'desc'")
        limit = max(1, min(int(limit), 50_000))
        offset = max(0, int(offset))
        self.flush()
        query = "SELECT * FROM events WHERE 1=1"
        params: list[Any] = []

        if since is not None:
            query += " AND t0 >= ?"
            params.append(since)

        if cluster is not None:
            query += " AND cluster = ?"
            params.append(cluster)

        query += f" ORDER BY t0 {'ASC' if order == 'asc' else 'DESC'} LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        with self._db(readonly=True) as conn:
            results = []
            for row in conn.execute(query, params).fetchall():
                d = dict(row)
                if self.rates.applies(d["t0"], d["dur"] / self.rates.scale):
                    d["raw_freq"] = d["freq"]
                    d["frequency_scale"] = self.rates.scale
                    d["freq"] = round(d["freq"] * self.rates.scale, 2)
                flags_val = int(d.get("flags") or 0)
                d["over_legal"] = bool(flags_val & FLAG_OVER_LEGAL)
                d["is_invalid"] = bool(flags_val & FLAG_INVALID)
                if isinstance(d.get("fp"), (bytes, memoryview)):
                    d["fp_hex"] = bytes(d["fp"]).hex()
                    del d["fp"]
                results.append(d)
            return results

    def get_spectrum(
        self,
        since: float | None = None,
        until: float | None = None,
        limit: int = 20000,
        order: str = "asc",
        step: int = 1,
    ) -> list[dict[str, Any]]:
        """Fetch spectrum history rows (thread-safe read).

        order: "asc" (chronologique ancien -> récent) ou "desc" (plus récents d'abord).
        step: sous-échantillonnage régulier (1 = toutes les tranches, >1 = 1 tranche sur step)
              pour accélérer drastiquement les transferts sur les vues temporelles larges.
        Chaque ligne : {t0, dur, n_bands, data} avec data en base64 (blob uint8
        n_bands×[min_g, max_g, min_d, max_d]).
        """
        if order not in ("asc", "desc"):
            raise ValueError("order doit valoir 'asc' ou 'desc'")
        step = max(1, int(step))
        self.flush()
        limit = max(1, min(int(limit), 50_000))
        query = "SELECT t0, dur, n_bands, data FROM spectrum WHERE 1=1"
        params: list[Any] = []
        if since is not None:
            query += " AND t0 >= ?"
            params.append(since)
        if until is not None:
            query += " AND t0 <= ?"
            params.append(until)
        query += f" ORDER BY t0 {order.upper()} LIMIT ?"
        params.append(limit)
        with self._db(readonly=True) as conn:
            raw_rows = conn.execute(query, params).fetchall()
            if step > 1:
                raw_rows = raw_rows[::step]
            return [
                {
                    "t0": row["t0"],
                    "dur": row["dur"] * step,
                    "n_bands": row["n_bands"],
                    "data": base64.b64encode(
                        self.rates.spectrum(row["t0"], row["dur"], row["data"])
                    ).decode("ascii"),
                    **(
                        {"frequency_scale": self.rates.scale}
                        if row["n_bands"] == self.rates.bands
                        and self.rates.applies(row["t0"], row["dur"])
                        else {}
                    ),
                }
                for row in raw_rows
            ]

    def get_spectrum_png(
        self,
        since: float | None = None,
        until: float | None = None,
        target_width: int = 1000,
        n_bands: int = 150,
        min_hz: float = 2.0,
        max_hz: float = 150.0,
        f_lo: float | None = None,
        f_hi: float | None = None,
        channel: str = "both",
    ) -> bytes:
        """Génère une image PNG du spectrogramme avec Max-Pooling vectorisé NumPy.

        Préserve 100% des crêtes sonores et infrasons, encodée en PNG standard
        optimisé pour un affichage instantané et un transfert ultra-léger (< 120 Ko).
        """
        self.flush()
        target_width = max(10, min(int(target_width), 4000))
        # Avoid mixing incompatible historical grids or materializing a year of blobs.
        query = "SELECT t0, dur, data FROM spectrum WHERE n_bands=?"
        params: list[Any] = [n_bands]
        if since is not None:
            query += " AND t0 >= ?"
            params.append(since)
        if until is not None:
            query += " AND t0 <= ?"
            params.append(until)
        edges = np.linspace(min_hz, max_hz, n_bands + 1)
        b0 = (
            0
            if f_lo is None
            else int(np.clip(np.searchsorted(edges, f_lo, side="left"), 0, n_bands - 1))
        )
        b1 = (
            n_bands
            if f_hi is None
            else int(np.clip(np.searchsorted(edges, f_hi, side="right"), b0 + 1, n_bands))
        )
        matrix = np.zeros((target_width, b1 - b0), dtype=np.uint8)
        with self._db(readonly=True) as conn:
            if since is None or until is None:
                bounds = query.replace("t0, dur, data", "t0, dur")
                first = conn.execute(bounds + " ORDER BY t0 ASC LIMIT 1", params).fetchone()
                if first is None:
                    return encode_png_rgb(SPECTRUM_COLORMAP[matrix.T])
                last = conn.execute(bounds + " ORDER BY t0 DESC LIMIT 1", params).fetchone()
                if since is None:
                    since = first["t0"]
                if until is None:
                    until = last["t0"] + last["dur"]
            scale = target_width / max(1.0, until - since)
            cur = conn.execute(query + " ORDER BY t0 ASC", params)
            while rows := cur.fetchmany(2048):
                rows = [r for r in rows if len(r["data"]) == 4 * n_bands]
                if not rows:
                    continue
                arr = np.frombuffer(b"".join(r["data"] for r in rows), np.uint8).reshape(
                    -1, n_bands, 4
                )
                if channel in ("l", "1", "g", "in1", "left"):
                    values = arr[:, :, 1]
                elif channel in ("d", "2", "r", "in2", "right"):
                    values = arr[:, :, 3]
                elif channel in ("none", "neither", "0"):
                    continue
                else:
                    values = np.maximum(arr[:, :, 1], arr[:, :, 3])
                if self.rates.bands == n_bands:
                    mask = np.array([self.rates.applies(r["t0"], r["dur"]) for r in rows])
                    if mask.any():
                        values = values.copy()
                        values[mask] = self.rates.project(values[mask])
                values = values[:, b0:b1]
                ts = np.array([r["t0"] for r in rows]) - since
                durations = np.array([r["dur"] for r in rows])
                x0 = np.clip(np.rint(ts * scale).astype(int), 0, target_width - 1)
                x1 = np.clip(np.rint((ts + durations) * scale).astype(int), x0 + 1, target_width)
                np.maximum.at(matrix, x0, values)
                for j in np.flatnonzero(x1 > x0 + 1):
                    sub = matrix[x0[j] + 1 : x1[j]]
                    np.maximum(sub, values[j], out=sub)

        # Inverser l'axe Y : fréquences hautes en haut, infrasons en bas
        img_bands = np.flipud(matrix.T)  # shape (n_kept_bands, target_width)

        # Contraste percentiles p5..p98 calculé uniquement sur les données réelles
        non_zero = img_bands[img_bands > 0]
        if len(non_zero) > 30:
            p5 = float(np.percentile(non_zero, 5))
            p98 = float(np.percentile(non_zero, 98))
            if p98 <= p5 + 6:
                p98 = p5 + 25.0
        else:
            p5, p98 = 20.0, 100.0

        # Les colonnes sans données (ex: temps futur ou coupure) restent à 0 (fond sombre)
        norm = np.zeros_like(img_bands, dtype=np.uint8)
        mask = img_bands > 0
        norm[mask] = np.clip(
            (img_bands[mask].astype(np.float32) - p5) / max(1.0, p98 - p5) * 254.0 + 1.0, 1, 255
        ).astype(np.uint8)
        rgb = SPECTRUM_COLORMAP[norm]

        return encode_png_rgb(rgb)

    def get_stats(self) -> dict[str, Any]:
        """Get aggregate statistics (thread-safe read)."""
        self.flush()
        cutoff_24h = time.time() - 86_400.0
        with self._db(readonly=True) as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) as total_events,
                    COUNT(DISTINCT cluster) as total_clusters,
                    MIN(t0) as min_t0,
                    MAX(t0) as max_t0,
                    AVG(dur) as avg_dur,
                    SUM(CASE WHEN t0 >= ? THEN 1 ELSE 0 END) as events_last_24h
                FROM events;
                """,
                (cutoff_24h,),
            ).fetchone()
            stats = dict(row) if row else {}

        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0
        stats["db_size_bytes"] = db_size
        return stats

    def get_clusters_summary(self) -> list[dict[str, Any]]:
        """Get summary list of all clusters (thread-safe read)."""
        self.flush()
        with self._db(readonly=True) as conn:
            conn.create_function("event_hz", 3, self.rates.event_frequency)
            rows = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT
                        e.cluster as cluster_id,
                        COUNT(e.id) as event_count,
                        MIN(e.t0) as first_seen,
                        MAX(e.t0) as last_seen,
                        ROUND(AVG(event_hz(e.freq,e.t0,e.dur)), 2) as avg_freq,
                        ROUND(MAX(e.lvl_g), 1) as max_lvl_g,
                        ROUND(MAX(e.lvl_d), 1) as max_lvl_d,
                        COALESCE(c.label, '') as label,
                        COALESCE(c.flags, 0) as flags
                    FROM events e
                    LEFT JOIN clusters c ON e.cluster = c.id
                    WHERE e.cluster IS NOT NULL
                    GROUP BY e.cluster
                    ORDER BY event_count DESC;
                    """
                )
            ]
        # Clusters triaged before any event was assigned must stay visible.
        with self._db(readonly=True) as conn:
            orphans = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT
                        c.id AS cluster_id,
                        0 AS event_count,
                        NULL AS first_seen,
                        NULL AS last_seen,
                        0.0 AS avg_freq,
                        0.0 AS max_lvl_g,
                        0.0 AS max_lvl_d,
                        COALESCE(c.label, '') AS label,
                        COALESCE(c.flags, 0) AS flags
                    FROM clusters c
                    WHERE NOT EXISTS (
                        SELECT 1 FROM events e WHERE e.cluster = c.id
                    );
                    """
                )
            ]
        rows.extend(orphans)
        return rows

    def set_cluster_triage(self, cluster_id: int, flags: int, label: str | None = None) -> bool:
        """Set triage flags (known/ignored) and optional label on a cluster."""
        with self._db() as conn:
            if label is not None:
                rowcount = conn.execute(
                    """
                    INSERT INTO clusters (id, label, flags, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET flags = ?, label = ?;
                    """,
                    (cluster_id, label, flags, time.time(), flags, label),
                ).rowcount
            else:
                rowcount = conn.execute(
                    """
                    INSERT INTO clusters (id, label, flags, created_at)
                    VALUES (?, '', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET flags = ?;
                    """,
                    (cluster_id, flags, time.time(), flags),
                ).rowcount
            conn.commit()
            return rowcount > 0

    def apply_retention(
        self,
        retention_days: float | None = None,
        exemplars_dir: str | Path | None = None,
        spectrum_days: float | None = None,
        tracking_days: float | None = None,
    ) -> int:
        """Delete events and/or spectrum rows older than retention periods.

        When ``exemplars_dir`` is given, orphaned exemplar files (clusters
        no longer present in DB) are pruned after the delete (I52).
        ``spectrum_days`` : rétention dédiée de la table spectrum (indépendante
        de celle des événements ; None ou <= 0 = pas de purge spectre).
        """
        deleted_events = 0
        deleted_spectrum = 0
        with self._db() as conn:
            if retention_days is not None and retention_days > 0:
                cutoff = time.time() - (retention_days * 86400.0)
                deleted_events = conn.execute("DELETE FROM events WHERE t0 < ?", (cutoff,)).rowcount
            if spectrum_days is not None and spectrum_days > 0:
                cutoff_spec = time.time() - (spectrum_days * 86400.0)
                deleted_spectrum = conn.execute(
                    "DELETE FROM spectrum WHERE t0 < ?", (cutoff_spec,)
                ).rowcount
                conn.execute("DELETE FROM rotation WHERE t0 < ?", (cutoff_spec,))
            days = spectrum_days if tracking_days is None else tracking_days
            if days is not None and days > 0:
                conn.execute("DELETE FROM tracking WHERE t0 < ?", (time.time() - days * 86400,))
            if (
                (days or 0) > 0
                or deleted_events > 0
                or deleted_spectrum > 0
                or (spectrum_days or 0) > 0
            ):
                conn.commit()
        if deleted_events > 0 and exemplars_dir is not None:
            self.prune_orphaned_exemplars(exemplars_dir)
        return deleted_events + deleted_spectrum

    def prune_orphaned_exemplars(self, exemplars_dir: str | Path) -> int:
        """Delete `ex_<cluster>.raw` files whose cluster no longer exists in DB.

        Returns the number of orphaned files removed. Missing dir → 0.
        """
        d = Path(exemplars_dir)
        if not d.is_dir():
            return 0
        with self._db(readonly=True) as conn:
            known = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT cluster FROM events WHERE cluster IS NOT NULL"
                )
            }
        removed = 0
        for f in d.glob("ex_*.raw"):
            m = re.fullmatch(r"ex_(\d+)\.raw", f.name)
            if not m:
                continue
            if int(m.group(1)) not in known:
                f.unlink(missing_ok=True)
                removed += 1
        return removed

    def log_discomfort(
        self,
        t0: float | None = None,
        level: int = 3,
        note: str = "",
    ) -> int:
        """Record a human sensation / discomfort event (t0 defaults to now)."""
        now = time.time()
        event_t0 = now if t0 is None else float(t0)
        level_clamped = max(1, min(int(level), 5))
        note_clean = str(note).strip()
        with self._db() as conn:
            cur = conn.execute(
                "INSERT INTO discomfort_log (t0, level, note, created_at) VALUES (?, ?, ?, ?)",
                (event_t0, level_clamped, note_clean, now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_discomfort_logs(
        self,
        since: float | None = None,
        until: float | None = None,
        limit: int = 1000,
        snapshots_dir: str | Path | None = "snapshots",
        correlation_window_s: float = 300.0,
    ) -> list[dict[str, Any]]:
        """Fetch discomfort log entries with correlated clusters, newest first by default.

        For each discomfort log entry, computes the clusters present in the ±correlation_window_s
        (default ±5 min / 300 s) time window.
        """
        self.flush()
        limit = max(1, min(int(limit), 50_000))
        query = "SELECT id, t0, level, note, created_at FROM discomfort_log WHERE 1=1"
        params: list[Any] = []
        if since is not None:
            query += " AND t0 >= ?"
            params.append(since)
        if until is not None:
            query += " AND t0 <= ?"
            params.append(until)
        query += " ORDER BY t0 DESC LIMIT ?"
        params.append(limit)
        sdir = Path(snapshots_dir) if snapshots_dir else None
        with self._db(readonly=True) as conn:
            rows = [dict(row) for row in conn.execute(query, params).fetchall()]
            conn.create_function("event_hz", 3, self.rates.event_frequency)
            for r in rows:
                t0_val = r["t0"]
                cl_rows = conn.execute(
                    """
                    SELECT
                        e.cluster,
                        COUNT(e.id) AS event_count,
                        ROUND(AVG(event_hz(e.freq,e.t0,e.dur)), 1) AS avg_freq,
                        ROUND(MAX(MAX(e.lvl_g, e.lvl_d)), 1) AS max_emergence,
                        COALESCE(c.label, '') AS label
                    FROM events e
                    LEFT JOIN clusters c ON e.cluster = c.id
                    WHERE e.t0 >= ? AND e.t0 <= ? AND e.cluster IS NOT NULL
                    GROUP BY e.cluster
                    ORDER BY event_count DESC, max_emergence DESC;
                    """,
                    (t0_val - correlation_window_s, t0_val + correlation_window_s),
                ).fetchall()
                correlated = [
                    {
                        "cluster_id": int(crow["cluster"]),
                        "count": int(crow["event_count"]),
                        "avg_freq": float(crow["avg_freq"])
                        if crow["avg_freq"] is not None
                        else 0.0,
                        "max_emergence": float(crow["max_emergence"])
                        if crow["max_emergence"] is not None
                        else 0.0,
                        "label": str(crow["label"] or ""),
                    }
                    for crow in cl_rows
                ]
                r["correlated_clusters"] = correlated
                r["cluster_ids"] = [c["cluster_id"] for c in correlated]

                if sdir and sdir.is_dir():
                    meta_path = sdir / f"snap_{r['id']}.json"
                    npz_path = sdir / f"snap_{r['id']}.npz"
                    if meta_path.is_file():
                        try:
                            import json

                            with open(meta_path, "r", encoding="utf-8") as f:
                                meta = json.load(f)
                            r.update(meta)
                        except Exception:
                            r["has_snapshot"] = True
                    elif npz_path.is_file():
                        r["has_snapshot"] = True
                    else:
                        r["has_snapshot"] = False
                else:
                    r["has_snapshot"] = False
            return rows

    def save_discomfort_snapshot(
        self,
        discomfort_id: int,
        snapshot_data: dict[str, Any],
        snapshots_dir: str | Path = "snapshots",
    ) -> Path:
        """Save high-definition snapshot (audio & PSD matrix) for a discomfort event."""
        sdir = Path(snapshots_dir)
        sdir.mkdir(parents=True, exist_ok=True)
        npz_path = sdir / f"snap_{discomfort_id}.npz"
        wav_path = sdir / f"snap_{discomfort_id}.wav"
        json_path = sdir / f"snap_{discomfort_id}.json"

        # 1. Save NPZ with matrices
        freqs_arr = np.asarray(snapshot_data["freqs"], dtype=np.float32)
        psd1_arr = np.asarray(snapshot_data["psd_ch1"], dtype=np.float32)
        psd2_arr = np.asarray(snapshot_data["psd_ch2"], dtype=np.float32)
        np.savez_compressed(
            npz_path,
            freqs=freqs_arr,
            psd_ch1=psd1_arr,
            psd_ch2=psd2_arr,
            mod_infra_pct=float(snapshot_data.get("mod_infra_pct", 0.0)),
            mod_hum_pct=float(snapshot_data.get("mod_hum_pct", 0.0)),
            mod_period_s=float(snapshot_data.get("mod_period_s", 0.0)),
        )

        # 2. Save 16-bit WAV (stéréo 1000 Hz)
        audio = np.asarray(snapshot_data["audio"], dtype=np.float32)  # shape (N, 2)
        pcm16 = np.clip(audio * 32767.0, -32768.0, 32767.0).astype(np.int16)
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(int(snapshot_data.get("fs", 1000)))
            wf.writeframes(pcm16.tobytes())

        # 3. Save JSON metadata for instant dashboard access
        # Ignore 50 Hz electrical mains artifact specifically on piezo (IN2)
        is_piezo_50hz = (freqs_arr >= 49.0) & (freqs_arr <= 51.0)
        mean_p1 = float(np.mean(psd1_arr)) if psd1_arr.size else 0.0
        if psd2_arr.ndim == 2 and np.any(~is_piezo_50hz):
            mean_p2 = float(np.mean(psd2_arr[:, ~is_piezo_50hz]))
        else:
            mean_p2 = float(np.mean(psd2_arr)) if psd2_arr.size else 0.0

        mean1 = np.mean(psd1_arr, axis=0) if psd1_arr.ndim == 2 else np.zeros_like(freqs_arr)
        mean2 = np.mean(psd2_arr, axis=0) if psd2_arr.ndim == 2 else np.zeros_like(freqs_arr)
        clean_mean2 = mean2.copy()
        clean_mean2[is_piezo_50hz] = -120.0  # Ignore 50Hz electrical hum on piezo

        mean_spec_max = np.maximum(mean1, clean_mean2)
        top_idx = int(np.argmax(mean_spec_max)) if mean_spec_max.size > 0 else 0
        peak_freq = float(freqs_arr[top_idx]) if freqs_arr.size > top_idx else 0.0
        meta = {
            "has_snapshot": True,
            "mod_infra_pct": float(snapshot_data.get("mod_infra_pct", 0.0)),
            "mod_hum_pct": float(snapshot_data.get("mod_hum_pct", 0.0)),
            "mod_period_s": float(snapshot_data.get("mod_period_s", 0.0)),
            "dominant_ch": "air"
            if mean_p1 > mean_p2 + 1.5
            else ("struct" if mean_p2 > mean_p1 + 1.5 else "both"),
            "peak_freq_hz": round(peak_freq, 1),
            "peak_level_db": round(float(mean_spec_max[top_idx]), 1)
            if mean_spec_max.size > top_idx
            else 0.0,
        }
        try:
            import json

            with open(json_path, "w", encoding="utf-8") as jf:
                json.dump(meta, jf)
        except Exception:
            pass

        return npz_path

    def get_discomfort_snapshot(
        self,
        discomfort_id: int,
        snapshots_dir: str | Path = "snapshots",
    ) -> dict[str, Any] | None:
        """Load high-definition snapshot for a discomfort event."""
        sdir = Path(snapshots_dir)
        npz_path = sdir / f"snap_{discomfort_id}.npz"
        if not npz_path.is_file():
            return None
        with np.load(npz_path) as data:
            freqs = data["freqs"]
            p1 = data["psd_ch1"]
            p2 = data["psd_ch2"]
            mean1 = np.mean(p1, axis=0) if p1.ndim == 2 else np.zeros_like(freqs)
            mean2 = np.mean(p2, axis=0) if p2.ndim == 2 else np.zeros_like(freqs)
            rms1 = (
                np.sqrt(np.mean(10.0 ** (p1 / 10.0), axis=1))
                if p1.ndim == 2
                else np.zeros(p1.shape[0])
            )
            rms2 = (
                np.sqrt(np.mean(10.0 ** (p2 / 10.0), axis=1))
                if p2.ndim == 2
                else np.zeros(p2.shape[0])
            )

            # Find top 3 peaks in combined spectrum, ignoring 50Hz piezo electrical artifact
            is_piezo_50hz = (freqs >= 49.0) & (freqs <= 51.0)
            clean_mean2 = mean2.copy()
            clean_mean2[is_piezo_50hz] = -120.0
            comb_mean = np.maximum(mean1, clean_mean2)
            peak_indices = []
            for i in range(1, len(comb_mean) - 1):
                if 49.0 <= freqs[i] <= 51.0 and mean1[i] <= clean_mean2[i]:
                    continue  # Ignore 50 Hz piezo electrical artifact
                if comb_mean[i] > comb_mean[i - 1] and comb_mean[i] > comb_mean[i + 1]:
                    peak_indices.append(i)
            peak_indices.sort(key=lambda idx: comb_mean[idx], reverse=True)
            top_peaks = [
                {
                    "freq_hz": round(float(freqs[idx]), 1),
                    "level_db": round(float(comb_mean[idx]), 1),
                }
                for idx in peak_indices[:3]
            ]

            return {
                "freqs": freqs.tolist(),
                "psd_ch1": p1.tolist(),
                "psd_ch2": p2.tolist(),
                "mean_psd_ch1": [round(float(v), 2) for v in mean1],
                "mean_psd_ch2": [round(float(v), 2) for v in mean2],
                "rms_env_ch1": [round(float(v), 4) for v in rms1],
                "rms_env_ch2": [round(float(v), 4) for v in rms2],
                "peaks": top_peaks,
                "mod_infra_pct": float(data.get("mod_infra_pct", 0.0)),
                "mod_hum_pct": float(data.get("mod_hum_pct", 0.0)),
                "mod_period_s": float(data.get("mod_period_s", 0.0)),
            }

    def delete_discomfort_log(
        self, log_id: int, snapshots_dir: str | Path | None = "snapshots"
    ) -> bool:
        """Delete a discomfort log entry by ID and clean associated snapshot files."""
        if snapshots_dir is not None:
            sdir = Path(snapshots_dir)
            for ext in (".npz", ".wav", ".json"):
                p = sdir / f"snap_{log_id}{ext}"
                if p.is_file():
                    try:
                        p.unlink()
                    except OSError:
                        pass
        with self._db() as conn:
            cur = conn.execute("DELETE FROM discomfort_log WHERE id = ?", (int(log_id),))
            conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        """Flush pending buffer, then release the persistent :memory: connection."""
        self.flush()
        if self._mem_conn is not None:
            self._mem_conn.close()
            self._mem_conn = None
