# Revue de code — BruitTrack

Date : 2026-12-03 · Revue complète, état courant (incluant diff non commité de `viz.py`)

> **Corrigée** : chaque point a été cross-référencé contre le code source
> (`CODE-REVIEW-VERIFICATION.md`). 6 points ont été retirés ou marqués ❌
> (incorrects/obsolètes) ; 2 points ont été reformulés (P2-5, P2-9) et 3
> détails corrigés (P1-3, P1-5, P1-7, P2-10).

## Méthodologie
- Lecture intégrale des 8 modules `src/bruittrack/` : `capture.py`, `config.py`, `dsp.py`,
  `events.py`, `legal.py`, `pipeline.py`, `store.py`, `viz.py` (~7 000 lignes au total).
- `pytest -q` : **190 tests passés** (28,4 s).
- `ruff check .` : **131 erreurs** ; `ruff format --check` : **48 fichiers** à reformater.

## État courant (prérequis de la revue)
- Le diff non committe inclut l'extension de l'authentification locale en
  `viz.py` (Tailscale `100.64.0.0/10` + détection d'interface IPv6 via
  `/proc/net/if_inet6`) — c'est **cette modification** qui introduit les P0 ci-dessous.
- Le fichier `f` existe dans l'index git (jamais committe) et est supprimé dans
  le worktree.

---

## P0 — Sécurité / blocage (à traiter immédiatement)

### P0-1 : `do_POST` sans `_check_auth()` — endpoints non protégés
`do_POST` (viz.py:2937) commence par `_is_local_request()` (2939) **sans**
`_check_auth()` (viz.py:2658). En l'absence de token, **tout** client "local"
pour écrire.

- `/api/discomfort` (viz.py:2948) : `level = int(payload.get("level", 3))`
  écrit un log de désagrément avec un snapshot.
- `/api/discomfort/<id>/delete` (viz.py:3000) : suppression.
- **Nuance** : `/api/clusters/<id>/triage` (viz.py:3018) appelle bien
  `_check_auth()` mais pas `_is_local_request()`.

Le diff non committe (viz.py:59) ajoute Tailscale `100.64.0.0/10` à la liste
des "clients locaux", ce qui élargit la surface exposée aux clients Tailscale.

**Fix suggéré** : ajouter `_check_auth()` au début de `do_POST` (sauf pour
`/api/clusters/<id>/triage` qui l'a déjà), ou retirer Tailscale de la liste
des réseaux locaux.

### P0-2 : CORS `*` dans `_send_json`
`_send_json` (viz.py:2680-2690) envoie `Access-Control-Allow-Origin: *`.
Combiné avec P0-1, un site web tiers peut appeler l'API.

**Fix suggéré** : remplacer `*` par un domaine spécifique ou retirer l'en-tête
en l'absence d'authentification.

---

## P1 — Bugs et problèmes majeurs

### P1-1 : Lint non propre
`ruff check .` rapporte **131 erreurs** (70 auto-fixables) :
- 45 × `I001` (imports non triés)
- 42 × `PLW1510` (variable non assignée dans un scope local — probablement des
  closures)
- 17 × `F401` (imports inutilisés)
- 8 × `F541` (f-string sans placeholder)
- 8 × `C401` (list comprehension in unnecessary)
- 5 × `DTZ006` / 3 × `DTZ007` (datetimes sans timezone)
- 1 × `PLR1722` (multiple statements dans un if)
- 1 × `F841` (variable non utilisée)
- 1 × `BLE001` (exception trop large)

**Fix suggéré** : `ruff check --fix . && ruff format .` puis inspection
manuelle.

### P1-2 : 48 fichiers à reformater
`ruff format --check` : 48 fichiers ne respectent pas le format ruff.

**Fix suggéré** : `ruff format .` (à valider avec les devs).

### P1-3 : Diff non committe + fichier orphelin `f`
Le diff non committe inclut :
- `viz.py` : extension Tailscale/IPv6 dans `is_local_client()` (voir P0-1)
- `tests/test_viz_api.py` : tests associés
- `docs/decision-log.md` : entrées liées
- `ASSUMPTIONS.md` : modifications
- `f` : **supprimé dans le worktree, encore présent dans l'index git** (jamais
  committe)

**Fix suggéré** : commiter le diff WIP (viz.py IPv6/Tailscale, decision-log,
ASSUMPTIONS, tests) et retirer `f` de l'index (`git rm --cached f`).

### P1-4 : `viz.py` — 3 091 lignes
Trop grand pour un module.

**Fix suggéré** : refactoriser en sous-modules :
- `viz/api.py` : endpoints API
- `viz/html.py` : template HTML
- `viz/static.py` : fichiers statiques

### P1-5 : `store.py` — 1 122 lignes
Trop grand pour un module.

**Fix suggéré** : refactoriser en sous-modules :
- `store/events.py` : CRUD events
- `store/spectrum.py` : spectrum + PNG
- `store/discomfort.py` : discomfort logs + snapshots
- `store/retention.py` : retention + pruning

Le PNG est encodé en stdlib (`encode_png_rgb`, store.py:81-105, `zlib.compress`)
— pas de dépendance externe.

### P1-6 : Fingerprint — docstring incohérente
`encode_fingerprint` (events.py:70-78) :
```
16-byte fingerprint:
  1 B  version (1)
  2 H  bin_peak (0..98)
  ...
```
`n_bins` ≈ 308 (150 Hz / 0.48828 Hz par bin ≈ 307 + DC = 308 bins). Le
docstring dit `bin_peak (0..98)` mais devrait dire `(0..307)`.

**Fix suggéré** : corriger le docstring pour refléter le vrai nombre de bins.

### P1-7 : `tick_interval_s` dérivé de `block_size`
pipeline.py:73 :
```python
tick_interval_s=config.audio.block_size / config.audio.sample_rate
```
Si `block_size` change, `tick_interval_s` change. Le pipeline est "supposé"
à 100 ms mais ce n'est pas garanti.

**Fix suggéré** : valider explicitement que `block_size / sample_rate == 0.1`
dans config.py (ou le documenter clairement).

### P1-8 : ~~File non bornée dans `capture.py`~~ ✅ CORRECT
**Point obsolète** — la file est déjà bornée :
- `queue.Queue(maxsize=100)` (capture.py:119)
- `put_nowait` + drop-oldest sur `queue.Full` (capture.py:126-135)

Aucune action nécessaire.

---

## P2 — Problèmes mineurs / improvements

### P2-1 : Deux implémentations du filtre LP (sans test de parité)
Il n'y a **une seule conception** (Butterworth 8e ordre, `design_butterworth_lp_sos`,
dsp.py:27, pure NumPy), mais **deux chemins d'exécution** dans `SosFilter.filter`
(dsp.py:100-115) :
- `scipy.signal.sosfilt` (si scipy est installé)
- Fallback pure-Python (sinon)

Aucun test de parité entre les deux chemins.

**Fix suggéré** : ajouter un test qui compare les deux sorties (ou retirer le
fallback si scipy est toujours requis).

### P2-2 : `/api/discomfort` — pas de validation du niveau
`level = int(payload.get("level", 3))` — pas de validation de range.
Si `level` est une chaîne non numérique → `ValueError` → 500. Si `level` est
un entier hors plage → accepté.

**Fix suggéré** : valider `1 <= level <= 3` et retourner 400 sinon.

### P2-3 : ~~`_send_json` — pas de Content-Type explicite~~ ❌ INCORRECT
**Point retiré** — le Content-Type est bien envoyé :
`self.send_header("Content-Type", "application/json; charset=utf-8")` (viz.py:2683).

### P2-4 : `store.py` — `check_same_thread=False` + `RLock`
store.py:65 : `sqlite3.connect(str(path), timeout=timeout_s, check_same_thread=False)`
store.py:153 : `self._lock = threading.RLock()` avec commentaire :
> RLock, not Lock, because methods can re-enter (e.g. `_db()` called from within
> another locked method)

**Problème** : `check_same_thread=False` + `RLock` est un pattern fragile.
Si un thread crash pendant une transaction, la conn est corrompue.

**Fix suggéré** : documenter clairement ou utiliser un pool de connexions
(ou un thread dédié au DB).

### P2-5 : `merge_quasi_duplicate_clusters` au démarrage — complexité O(k²)
store.py:392-463 :
- Union-find sur les clusters existants
- Le plus petit id reste canonique (commentaire 421-422)
- L'exemplaire du cluster gagnant est conservé
- Écrit-back dans la DB

Combinée au fait que `pipeline.py:105-111` l'appelle au démarrage, c'est un
**O(k²)** sur le nombre de clusters k (comparaison par paires de fingerprints).
Pour 10 000 clusters → 50 M de comparaisons → lent.

**Fix suggéré** : indexer par `bin_peak` + briques quantifiées (table de hash)
pour la comparaison.

### P2-6 : `tick_interval_s` non constant
Même problème que P1-7 — le pipeline est "supposé" à 100 ms mais si
`block_size` change, tout change.

### P2-7 : `events.py` — `max_event_hz=None` par défaut
`EventDetector.__init__` (events.py:219-232) :
```python
max_event_hz: float | None = None,
```
Si `max_event_hz` est None, le détecteur analyse tous les bins (jusqu'à
~308 bins = 150 Hz). Cela peut être surdimensionné.

**Fix suggéré** : vérifier que `max_event_hz` est passé par le pipeline
(déjà fait — pipeline.py:77) et documenter le comportement par défaut.

### P2-8 : ~~`legal.py` — `datetime` importé mais non utilisé~~ ❌ INCORRECT
**Point retiré** — `datetime` est utilisé dans legal.py (lignes 119, 156, 161)
pour formater les dates.

### P2-9 : `/api/discomfort/<id>/snapshot` — performance
`get_discomfort_snapshot` (store.py:1038) lit un fichier `.npz` **persisté**
(`snap_{id}.npz`) — pas généré à la volée. Le POST capture le snapshot
(`save_discomfort_snapshot`, store.py:962). Le GET juste lit le fichier.

**Problème** : pour un snapshot de 30 s à 1 kHz/2ch → ~300 Ko en float32,
l'npz peut être plus grand. Lire et charger en mémoire sur HP T620 (4 Go RAM)
peut être lourd si fait en masse.

**Fix suggéré** : documenter la taille typique ; éventuellement servir en
stream.

### P2-10 : PNG encode — niveau de compression non configurable
`encode_png_rgb` (store.py:81) : `compress_level: int = 1` par défaut.
Le niveau 1 est rapide mais les fichiers PNG sont plus gros.

**Fix suggéré** : faire un paramètre de config (ex: `png_compression_level = 1`).

### P2-11 : ~~`config.py` — pas de cross-validation DSP~~ ❌ INCORRECT
**Point retiré** — la validation existe (config.py:104-127) :
- `block_size % decimation == 0`
- `freq_max <= fs_low / 2`
- `1.0 <= min_event_hz < freq_max`
- `n_seg` power of 2
- `noverlap < n_seg`
- `n_buffer >= n_seg`

---

## P3 — Notes / improvements futures

### P3-1 : Fichiers orphelins
Les documents personnels et les fichiers de travail locaux restent hors du dépôt.

### P3-2 : `log_message` no-op
viz.py:3066-3068 :
```python
def log_message(self, format, *args) -> None:
    pass
```
Le logging HTTP est entièrement supprimé. Pour le debug en production,
il faudrait un flag.

### P3-3 : ~~`MockAudioCapture` — paramètres rigides~~ ❌ INCORRECT
**Point retiré** — les paramètres de `MockAudioCapture` (capture.py:191-221)
sont des **valeurs par défaut configurables** (pas "fixées") :
`sample_rate=48000`, `channels=2`, `block_size=4800`, `frequency_hz=23.5`,
`noise_level=0.01`, `seed=42`, `stall_s`, `burst_ticks`.

### P3-4 : ~~`apply_retention` — pas de retour de valeur~~ ❌ INCORRECT
**Point retiré** — `apply_retention` (store.py:805) retourne bien `int`
(nombre de lignes supprimées).

### P3-5 : `_last_retention_check = time.time()`
pipeline.py:116. Pas de problème en soi, mais si le processus est relancé,
le check est réinitialisé.

### P3-6 : `SpectrumAggregator` — bandes linéaires non justifiées
dsp.py:364-501 : `n_bands=150` par défaut. Les bandes sont linéaires en Hz.
Le docstring explique la formule mais pas le choix de 150.

**Fix suggéré** : documenter pourquoi 150 bandes (résolution, compression,
affichage).

### P3-7 : Fingerprint — 6 bytes de padding
events.py:106 : format `">BH5BBb6x"` — 16 bytes au total, dont 6 bytes de
padding. Le padding est inutile mais inoffensif.

**Fix suggéré** : documenter pourquoi 6 bytes de padding (alignement ?
futur extension ?).

### P3-8 : `MAX_API_LIMIT = 50_000`
viz.py:28. C'est un plafond raisonnable pour l'API.

### P3-9 : Indexes DB — nommées `idx_events_t0`, `idx_events_cluster`
store.py:212-214. Les index sont bien nommés.

---

## Correspondance avec le spec (AGENTS.md)

| Point du spec | Statut |
|---|---|
| Deps : numpy + scipy + sounddevice + stdlib uniquement | ✅ (sounddevice optionnel via extra `audio`) |
| SQLite WAL, synchronous=NORMAL, lots (30s ou 50) | ✅ (store.py:74-75 ; batch_size=50, batch_timeout_s=30.0) |
| Indexes (t0), (cluster) | ✅ (store.py:212-214) |
| ~7 Mo/an | ⚠️ non vérifiable sans données réelles |
| `retention_days` optionnel | ✅ (pipeline.py:117-118 : `if config.storage.retention_days > 0`) |
| FP 16 bytes | ✅ (events.py:106) |
| Thresholds (10 dB, debounce 5, hysteresis 3, 30 s) | ✅ (config.toml.example:49-55) |
| legal.py R1336-7 | ✅ (legal.py:1, 45, 56, 82) |

---

## Liste des fixes (priorisé)

1. **P0-1 + P0-2** : auth sur `do_POST` + CORS
2. **P1-1 + P1-2** : `ruff check --fix . && ruff format .`
3. **P1-3** : commiter le diff WIP (viz.py IPv6/Tailscale, decision-log,
   ASSUMPTIONS, tests) + retirer `f` de l'index
4. **P1-6** : corriger le docstring `encode_fingerprint`
5. **P1-7** : valider `block_size / sample_rate == 0.1` dans config
6. **P1-4 / P1-5** : refactor viz.py et store.py en modules
7. **P2-1** : test de parité des deux chemins du filtre LP
8. **P2-5** : index hash pour `merge_quasi_duplicate_clusters`
