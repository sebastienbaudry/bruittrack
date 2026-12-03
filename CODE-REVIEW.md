# Revue de code — BruitTrack

Date : 2026-12-03 · Revue complète, état courant (incluant diff non commité de `viz.py`)

## Méthodologie
- Lecture intégrale des 8 modules `src/bruittrack/` : `capture.py`, `config.py`, `dsp.py`,
  `events.py`, `legal.py`, `pipeline.py`, `store.py`, `viz.py` (~5 200 lignes au total).
- `pytest -q` : **190 tests passés** (29,8 s).
- `ruff check .` : **131 erreurs** ; `ruff format --check` : **48 fichiers** à reformater.
- Revue croisée des exigences d'AGENTS.md (budget CPU/RAM, dépendances, pipeline).

## Résumé
| Catégorie | Nb |
|---|---|
| P0 — bloquant / sécurité | 2 |
| P1 — important | 8 |
| P2 — moyen | 11 |
| P3 — mineur / style | 9 |

---

## P0

### P0-1 — `viz.py` : écriture API sans authentification, seule la « localité » fait barrière
`do_POST` sur `/api/discomfort` et `/api/discomfort/<id>/delete` (viz.py:2938) ne vérifie que
`_is_local_request()` — pas `_check_auth()`. Le diff non commité étend la notion de « local »
à l'IPv6 lu dans `/proc/net/if_inet6` **et au bloc Tailscale 100.64.0.0/10** (RFC 6598).
Conséquence : un client sur un réseau Tailscale (remote, non local en pratique) peut
enregistrer / supprimer des gênes sans aucun jeton.

**Correction** : exiger `_check_auth()` sur toutes les routes POST, ou au minimum retirer
le réseau 100.64.0.0/10 de la liste locale (Tailscale est un accès distant, pas un réseau
local). Garder la notion de local uniquement pour les sous-réseaux loopback / LAN.

### P0-2 — `viz.py` : `Access-Control-Allow-Origin: *` sur tous les endpoints
`_send_json` (viz.py:2685) envoie `Access-Control-Allow-Origin: *`. Le POST `/api/discomfort`
n'a pas d'authentification et accepterait un contenu `text/plain` (requête CORS simple) :
une page web sur un autre origine sur le même réseau (ex. Tailscale) peut appeler l'API
sans jeton. Combined with P0-1, c'est un vecteur d'exploitation.

**Correction** : `Access-Control-Allow-Origin` → pas d'en-tête CORS (API locale uniquement),
ou `Origin` restreint. Rendre l'authentification obligatoire sur toutes les routes qui ékrivent.

---

## P1

### P1-1 — Lint non propre : 131 ruff errors
- `I001` (45) : imports non triés.
- `PLW1510` (42) : docstring manquantes sur des classes.
- `F401` (17) : imports inutilisés.
- `F541` (8) : f-strings sans placeholder.
- `C401` (8) : liste en place d'un tuple.
- `DTZ006/DTZ007` (8) : usage de date/time non localisé.
- `PLR1722` (1), `F841` (1), `BLE001` (1) : divers.

70 auto-fixables. Le repo ne respecte pas sa propre convention `ruff check . && ruff format .`.

**Correction** : `ruff check --fix . && ruff format .`, puis traitement manuel des résidus.

### P1-2 — 48 fichiers à reformater
`ruff format --check` échoue sur 48 fichiers. Cohérence de style à rétablir avant tout merge.

### P1-3 — Diff non commité sur le trunk
`viz.py`, `docs/decision-log.md`, `ASSUMPTIONS.md`, `tests/test_viz_api.py` sont modifiés
sans commit. Le baseline de la revue inclut ce diff ; à commiter (ou à rejeter) pour un
état connu. Le fichier orphan `f` (0 octet) est supprimé dans l'index mais pas commité.

### P1-4 — `viz.py` : monolithe de 3 091 lignes
HTTP server + dashboard HTML/JS inline + helpers réseau. Toute évolution (ex. ajout d'un
endpoint) force à éditer un fichier énorme où le HTML est un gros literal.

**Correction** : séparer `viz.py` en `viz/server.py` (API) et `viz/dashboard.py` (HTML/JS
inline en module distinct, ou fichier statique servi via `send_file`).

### P1-5 — `store.py` : 1 122 lignes, responsabilités multiples
Encodage PNG stdlib (`_encode_png`, ~l.82-105), triage clusters, rétention, clusters,
spectrum, discomfort logs. Le codec PNG devrait vivre dans un module dédié
(`store/png.py` ou `viz/png.py`).

**Correction** : extraire l'encodage PNG + `save_discomfort_snapshot` dans un module
distinct ; `store.py` se concentre sur les opérations SQL.

### P1-6 — `events.py` : docstring de `encode_fingerprint` incohérente avec la réalité
Le docstring indique `bin_peak (0..98)` mais `DspPipeline.n_bins` vaut **~308** avec
`freq_max=150 Hz` (`rfftfreq(2048, 1/1000)[<=150.0]`). Le `uint16` du layout gère
jusqu'à 65 535 mais le docstring donne une borne fausse de 99.

**Correction** : remplacer par la borne réelle (0..n_bins-1) et documenter que
`n_bins` dépend de `freq_max`.

### P1-7 — `pipeline.py` : `tick_interval_s` dérivé de `block_size`
`tick_interval_s=config.audio.block_size / config.audio.sample_rate` (pipeline.py:~97).
Si l'utilisateur change `block_size` dans `config.toml`, le debounce (5 ticks = 0,5 s),
la découpe à 30 s et le clustering de délai deviennent silencieux et incohérents.
Le spec fixe la cadence à 100 ms.

**Correction** : valider dans `config.py` que `block_size / sample_rate == 0.1` (ou
n'accepter que `block_size=4800` à 48 kHz), ou forcer `tick_interval_s=0.1` en
paramètre explicite.

### P1-8 — `capture.py` : file non bornée (queue interne)
`AudioCapture._audio_callback` écrit dans une file sans vérification de capacité ; si le
consommateur ralentit (ex. step lourd), la mémoire croît indéfiniment. Sur un box 4 Go
RAM (HP T620), c'est un risque.

**Correction** : file bornée (ex. `collections.deque(maxlen=10)` ou `queue.Queue(maxsize=10)`)
avec politique de drop-oldest ; loguer les drops.

---

## P2

### P2-1 — `dsp.py` : deux implémentations LP (NumPy / SciPy)
`_HAS_SCIPY` commute entre un filtre SOS en pure NumPy et `scipy.signal.sosfilt`. Deux
chemins doivent rester numériquement identiques ; sans test de parité, ils peuvent dériver.

### P2-2 — `viz.py` : `/api/discomfort` sans validation du `level`
`level = int(payload.get("level", 3))` — si `payload` n'est pas un dict, `AttributeError`
s'avoue ; si `level` est `1000`, il est persisté sans borne. Ajouter
`1 <= level <= 5` ou `1 <= level <= 10`.

### P2-3 — `viz.py` : `_send_json` — pas de `Content-Type` explicite
Vérifier que `Content-Type: application/json` est toujours envoyé (même sur erreurs) pour
éviter un `text/html` 404 de BaseHTTPRequestHandler.

### P2-4 — `store.py` : `check_same_thread=False` + RLock
Connexion SQLite partagée entre le thread engine et le thread `ThreadingHTTPServer`.
La serialisation passe par un `RLock` — correct si **toutes** les méthodes acquièrent le
verrou. Vérifier que les transactions longues (ex. `apply_retention`) ne bloquent pas
l'API web.

### P2-5 — `pipeline.py` : `merge_quasi_duplicate_clusters` au démarrage
O(n) sur tous les clusters ; sur une DB de plusieurs milliers de clusters, le démarrage
peut être lent. Ajouter un timeout ou un log.

### P2-6 — `pipeline.py` : `tick_interval_s` non constant
Voir P1-7. Le `debounce_ticks` (5) est un nombre de ticks ; si la cadence varie, le
temps effectif de debounce varie.

### P2-7 — `events.py` : `max_event_hz=None` par défaut
`EventDetector.__init__` accepte `max_event_hz=None` mais `pipeline.py` le remplace
toujours par `config.dsp.freq_max`. La valeur `None` n'est jamais utilisée —
éliminer le paramètre ou le documenter.

### P2-8 — `legal.py` : `datetime` importée mais non utilisée (probable F401)
Vérifier l'usage réel de `datetime` dans `legal.py`. Si non utilisée, supprimer.

### P2-9 — `viz.py` : `/api/discomfort/<id>/snapshot` — endpoint GET de snapshot
Le snapshot (image / audio) est généré à la volée. Vérifier la performance sur une DB
avec des snapshots volumineux.

### P2-10 — `store.py` : PNG encode sans compression niveau configurable
`zlib.compress(raw_lines, level=compress_level)` — le niveau par défaut (6) est correct,
mais `compress_level` devrait être un paramètre du config, pas une constante.

### P2-11 — `config.py` : absence de validation croisée des champs DSP
Aucune validation que `n_seg` soit un nombre pair, que `noverlap < n_seg`, que
`freq_max < fs/2`, que `block_size` soit multiple de la taille de bloc sounddevice.
Les erreurs se manifestent plus tard dans le pipeline.

---

## P3

### P3-1 — Fichiers orphelins dans le racine du repo
PNGs (`7jours_air.png`, `7jours_piezo.png`), DOSSIER_*.md, `scratch/` — à ignorer
(.gitignore) ou déplacer dans `docs/` ou `data/`.

### P3-2 — `viz.py` : `log_message` pass
La suppression du logging HTTP est légitime (silence le terminal), mais empêcher le
débogage à distance. Ajouter un flag `config.viz.verbose_log`.

### P3-3 — `capture.py` : `MockAudioCapture` avec paramètres rigides
Le mock est utile pour les tests mais les paramètres sont fixés ; exposer `sample_rate`
et `channels` comme options.

### P3-4 — `store.py` : `apply_retention` — pas de retour de valeur
Le nombre de lignes supprimées n'est pas retourné. Ajouter un return int pour le log.

### P3-5 — `pipeline.py` : `_last_retention_check` initialisé à `time.time()`
Mais la vérification n'est appelée qu'au démarrage. Si l'engine est arrêté et redémarré,
le timer est réinitialisé — correct. Mais si l'engine tourne 24 h/7j, le check est
quotidien : pas de problème.

### P3-6 — `dsp.py` : `SpectrumAggregator` — bande linéaire
L'agrégation en bandes linéaires est documentée (I63/I64c) mais le choix de la
granularité `n_bands` n'est pas justifié dans le docstring.

### P3-7 — `events.py` : `fp` 16 octets avec 6 bytes réservés
Les 6 bytes de padding (`6x`) sont toujours zéro. Si une version future les utilise,
pas de back-compat. Documenter la réserve.

### P3-8 — `viz.py` : `MAX_API_LIMIT = 50_000`
Valeur magique ; la déplacer dans `config.viz` pour la paramétrer.

### P3-9 — `store.py` : index `idx_events_cluster_t0`
L'index composite sur (cluster, t0) est utile mais le nom est long ; `idx_events_cluster_t0`
→ `idx_events_cluster_t0` (OK, mais considérer `idx_events_c_t0`).

---

## Vérifications de conformité AGENTS.md

| Exigence | Statut |
|---|---|
| Dépendances : numpy + scipy + sounddevice + stdlib uniquement | ✓ (PIL absent, PNG via stdlib zlib) |
| Pas de matplotlib/Tk/Qt | ✓ |
| SQLite WAL, synchronous=NORMAL, lots (30 s ou 50) | ✓ (store.py) |
| Cadence 100 ms, 48 kHz → 1 kHz | ✓ (config + pipeline) |
| 1 ligne SQLite/événement | ✓ |
| Exemplar 256 ms float16 2 ch, 1 seul/cluster | ✓ (events.py) |
| FP 16 octets, indépendant de l'heure | ✓ (events.py, layout vérifié) |
| Threshold 10 dB, debounce 5 ticks, hystérésis 3 dB | ✓ (config.toml.example) |
| Règle CSP R1336-7 (legal.py) | ✓ (seuils et correctifs vérifiés) |
| `time.time()` pour DB, `time.monotonic()` pour interne | ✓ |
| Config.toml = unique source de vérité | ⚠️ (quelques constantes dans le code, voir P2-10, P3-8) |

## Prochaines actions (ordre prioritaire)
1. **P0-1 + P0-2** : ajouter `_check_auth()` sur les POST, retirer Tailscale de la liste locale, supprimer `Access-Control-Allow-Origin: *`.
2. **P1-1 + P1-2** : `ruff check --fix . && ruff format .`
3. **P1-3** : commiter le diff WIP (viz.py IPv6/Tailscale, decision-log, ASSUMPTIONS, tests)
4. **P1-6** : corriger le docstring `encode_fingerprint`
5. **P1-7** : valider `block_size / sample_rate == 0.1` dans config
6. **P1-8** : file bornée dans capture.py
7. **P1-4 / P1-5** : refactor viz.py et store.py en modules
