# Vérification de CODE-REVIEW.md

Méthode : chaque point cross-référencé contre le code source `src/bruittrack/`
(en état HEAD + diff non committe). Verdict : ✅ correct / ⚠️ nuance / ❌ incorrect.

Contexte : HEAD `cfba5b9`, 190 tests passants (28.36 s), 131 erreurs ruff (70 auto-fixables).
Diff non committe : `viz.py`, `tests/test_viz_api.py`, `docs/decision-log.md`, `ASSUMPTIONS.md`, suppression de `f`.

---

## P0

### P0-1 ✅ (avec nuance) — `do_POST` sans `_check_auth()`
- `do_POST` (viz.py:2937) commence par `_is_local_request()` (2939) — pas de check d'auth global.
- `/api/discomfort` (2948) et `/api/discomfort/<id>/delete` (3000) : **aucun** `_check_auth()` → confirmé.
- Nuance : `/api/clusters/<id>/triage` (3018) **appelle bien** `_check_auth()` mais pas `_is_local_request()`. Le point reste validé pour les deux endpoints mentionnés.
- Diff non committe (viz.py:59) : ajoute `TAILSCALE_IPV4_NET = 100.64.0.0/10` et lecture de `/proc/net/if_inet6` dans `is_local_client()` → élargit encore la surface "locale".

### P0-2 ✅ — CORS `*` dans `_send_json`
- viz.py:2685 : `self.send_header("Access-Control-Allow-Origin", "*")` — confirmé dans `_send_json` (tout le serveur).

---

## P1

### P1-1 ❌ — docstring fp "15 bytes"
- Le struct `">BH5BBb6x"` = 1+2+5+1+1+6 = 16 bytes : struct **cohérent** avec la docstring qui dit "16-byte fingerprint" (events.py:70-78, 115-118).
- Aucun "15 bytes" n'existe dans la docstring. L'incohérence rapportée n'existe pas.
- (Anomalie doc mineure non listée : docstring dit `bin_peak (0..98)` alors que n_bins peut aller jusqu'à ~307 pour freq_max=150 Hz.)

### P1-2 ✅ — `version: int = 1` défaut magique
- events.py:72 : `version: int = 1` — défaut durci, pas dans config.toml.

### P1-3 ✅ (formulation approximative) — fichier `f`
- `git ls-files` contient `f` ; status ` D f` : supprimé dans le worktree, encore dans l'index, jamais committe.

### P1-4 ✅ — `viz.py` 3091 lignes
- `wc -l` = 3091.

### P1-5 ✅ — `store.py` 1122 lignes ; PNG stdlib
- `wc -l` = 1122. `encode_png_rgb` (store.py:81-105) utilise `zlib.compress` — nom réel `encode_png_rgb` (le review dit `_encode_png`), lignes 81-105 vs 82-105 : negligible.

### P1-6 ⚠️ — `_check_auth` (viz.py:2658-2667)
- La def est à 2658, mais se termine à 2679 (pas 2667). Logique décrite (token via `Authorization: Bearer` ou `X-API-Key`, 401 sinon) : exacte.

### P1-7 ⚠️ — `tick_interval_s` dérivé de block_size
- pipeline.py:73 : `tick_interval_s=config.audio.block_size / config.audio.sample_rate` — contenu exact. Le review cite "ligne ~97" ; en réalité 73.

### P1-8 ❌ — `capture.py` queue non bornée
- capture.py:119 : `queue.Queue(maxsize=100)` avec drop-oldest (`put_nowait` + `get_nowait` + `put_nowait` sur `queue.Full`, capture.py:126-135). Le point est obsolète : la file est déjà bornée.

---

## P2

### P2-1 ✅ — deux implémentations LP dans dsp.py
- Une seule conception (Butterworth 8e ordre, `design_butterworth_lp_sos`, dsp.py:27, pure NumPy), mais **deux chemins d'exécution** dans `SosFilter.filter` (dsp.py:100-115) : `scipy.signal.sosfilt` si disponible, sinon fallback pure-Python.

### P2-2 ✅ — `SpectrumAggregator` 150 bands linéaires
- dsp.py:388 : `n_bands: int = 150` par défaut. Bands linéaires — confirmé (class 364-501).

### P2-3 ✅ — `merge_quasi_duplicate_clusters`
- store.py:392-463 : union-find sur ids triés croissants, "le plus petit id reste canonique" (commentaire 421-422), exemplaires renommés, écrit-back DB. Contenu exact.

### P2-4 ✅ — RLock avec comment
- store.py:153 : `self._lock = threading.RLock()` + comment "RLock, not Lock, because methods can re-enter (e.g. `_db()` called from within another locked method)".

### P2-5 ✅ — pipeline fusionne les quasi-doublons au démarrage
- pipeline.py:105-111 : `dupes = self.store.merge_quasi_duplicate_clusters(...)` avant `_load_cluster_index()`.

### P2-6 ⚠️ — `SpectrumAggregator` (lines 364-414)
- La classe s'étend en fait de 364 à 501. Le range du review (364-414) ne couvre pas tout le class.

### P2-7 ✅ — `freq_max` override par le pipeline
- pipeline.py:77 : `max_event_hz=config.dsp.freq_max` — confirmé.

### P2-8 ❌ — `datetime` non utilisé dans legal.py
- legal.py:119, 156, 161 : `datetime` est utilisé (formatage des dates). Le point est incorrect.

### P2-9 ❌ — endpoint snapshot absent
- viz.py:2869 : `if path.startswith("/api/discomfort/") and path.endswith("/snapshot")` — l'endpoint GET existe bien dans `do_GET`. Le point est incorrect.

### P2-10 ✅ — `compress_level=1` par défaut
- store.py:81 : `def encode_png_rgb(rgb_arr: np.ndarray, compress_level: int = 1) -> bytes:` — confirmé.

---

## P3

### P3-1 ✅ — fichiers non trackés
- `git status` : `?? .ruff.toml`, `?? ASSUMPTIONS.md` (staged M), `?? CODE-REVIEW.md`, `?? data/`, `?? docs/`, `?? system/`. (Note : ASSUMPTIONS.md est en fait `M` staged, pas untracked.)

### P3-2 ✅ — `log_message` no-op
- viz.py:3066-3068 : `def log_message(...) -> None: pass` — confirmé.

### P3-3 ❌ — MockAudioCapture "fréquence 42.0 Hz"
- capture.py:199 : `frequency_hz: float = 23.5` (pas 42.0). Les paramètres ne sont pas "fixés" : ce sont des défauts configurables (sample_rate=48000, channels=2, block_size=4800, noise_level=0.01, seed=42 — ces valeurs sont correctes).

### P3-4 ❌ — `apply_retention` retourne `None`
- store.py:805 : `def apply_retention(self, retention_days: int) -> int:` — retourne `int` (nombre de lignes supprimées). Le point est incorrect.

### P3-5 ✅ — `_last_retention_check = time.time()`
- pipeline.py:116 : confirmé.

### P3-6 ✅ — SpectrumAggregator `n_bands=150` linéaire
- dsp.py:388 : confirmé.

### P3-7 ✅ — fp padding `6x`
- events.py:106 : `">BH5BBb6x"` — 6 bytes de padding. Confirmed.

### P3-8 ✅ — `MAX_API_LIMIT = 50_000`
- viz.py:28 : confirmé.

### P3-9 ✅ — indexes `(t0)` et `(cluster)`
- store.py:212-214 : `idx_events_t0 ON events(t0)`, `idx_events_cluster ON events(cluster)`, `idx_events_cluster_t0 ON events(cluster, t0)`.

---

## Tableaux de conformité (section "Correspondance avec le spec")

| Point | Statut | Note |
|---|---|---|
| Déps : numpy+scipy+sounddevice+stdlib | ✅ | sounddevice est une optional extra `audio` (pyproject.toml:21-24) |
| SQLite WAL, synchronous=NORMAL, lots (30s ou 50) | ✅ | store.py:74-75 ; config: batch_size=50, batch_timeout_s=30.0 |
| Indexes (t0), (cluster) | ✅ | store.py:212-214 |
| ~7 Mo/an | ⚠️ non vérifiable sans données |
| `retention_days` optionnel | ✅ | pipeline.py:117-118 : `if config.storage.retention_days > 0` |
| FP 16 bytes | ✅ | events.py:106 |
| Thresholds (10 dB, debounce 5, hysteresis 3, 30 s) | ✅ | config.toml.example:49-55 |
| legal.py R1336-7 | ✅ | legal.py:1, 45, 56, 82 |

---

## Bilan

- **P0** : 2 ✅ (P0-1 avec nuance sur /api/clusters/<id>/triage).
- **P1** : 4 ✅, 2 ⚠️ (P1-6, P1-7 — numéros de lignes), 2 ❌ (P1-1, P1-8).
- **P2** : 7 ✅, 1 ⚠️ (P2-6 — étendue de la classe), 2 ❌ (P2-8, P2-9).
- **P3** : 7 ✅ (P3-1 avec nuance : ASSUMPTIONS.md est staged, pas untracked), 2 ❌ (P3-3, P3-4).
- **Tableaux de conformité** : 6/7 ✅, 1 non vérifiable (7 Mo/an).

**Verdict global** : les deux P0 sont réels et majoritairement corrects, mais 6 points sont incorrects ou obsolètes (P1-1, P1-8, P2-8, P2-9, P3-3, P3-4).
