# mcpbrain — engineering history (moved out of CLAUDE.md on 2026-11-13)

This is the full record CLAUDE.md used to carry: releases, incidents, measurements
and the reasoning behind each design decision, unedited. CLAUDE.md now holds only
the rules that are true today. Search here when you need the *why* behind a rule,
a past measurement, or the SHA that shipped something. Entries are not in strict
date order; each carries its own date.

---

## 0.7.154 released (2026-12-17) — sensitive sources, drainer cap

Source `09f305b4`, gh-pages `75857230`, plugin `48dfd3a`. CI green on the release
commit; full suite **5907 passed** under the lock and under the fleet's resolved
set (re-resolved through the published index: identical). Published wheel
byte-identical to the build. Installed from the index: `/api/status` 0.7.154,
doctor integrity ok, 0 need action. Contents: see "Sensitive sources and the
drainer cap" below.

- **fastembed 0.10.0 reaches the fleet** (`fastembed>=0.3` is unbounded; the lock
  has 0.8.0). It hands `onnx_embed` a pre-tokenised `TokenBatch`, which broke only
  the batch-cap test's spy (`len()`); production slices passages into
  `PASSAGE_BATCH` itself, so the cap held. bge-small passage and query vectors are
  identical between 0.8.0 and 0.10.0 (cosine 1.0 on all probes), so stored
  vectors stay valid. Not bounded: it did not bite. The spy now counts both forms.
- On this install the HR sender rule marked 276 threads (875 chunks) on the
  first cycle; prompt recall for an HR query returned no sensitive hit and
  `brain_search` returned 3 withheld stubs. A pre-change store copy was kept at
  `brain.pre-sensitive-2026-12-17.sqlite3` (integrity ok).

---

## 0.7.152 released (2026-11-24) — fleet-report, control-API log noise, dev_reinstall

Source `61f402dd` (fixes `ca3dbf12`), gh-pages `7dc3a7ea`, plugin `c9f7b40`. CI
green on the release commit; full suite **5729 passed** under the lock and
under the fleet's resolved set (re-resolved through the published index:
identical). Published wheel byte-identical to the build. Installed from the
index: `/api/status` 0.7.152, doctor integrity ok, 0 need action; the tray had
no crash report for over an hour after the 0.7.151 fix went on.

- **fleet-report never wrote a report on a normal install.** `write_report`
  read the folder from config `fleet.folder_id` only; the beacon (fixed in
  0.7.150) falls back to the tenant profile, and setup never sets the config
  key. The report printed "fleet.folder_id not set" and wrote nothing, then the
  CLI printed "Fleet report written" anyway. Its CLI tests stubbed
  `write_report`, so neither half was exercised. Now both use
  `fleet_storage.fleet_folder_id`; `write_report` returns the beacon count and
  the CLI exits 1 unless it wrote. First real report: 2 installs, one on
  0.7.151 and one on 0.7.150 (its last beacon 2026-11-23 08:46 UTC).
- **Control API tracebacks on client disconnect.** 369 tracebacks (~4 MB) in
  `com.mcpbrain.err` were clients hanging up mid-reply. `_ControlHTTPServer`
  drops BrokenPipe/ConnectionReset/ConnectionAborted; other handler errors
  still print. The log's `OSError 49` entries (Google calls while the network is
  down) and old nameparser `ImportError`s were left alone.
- **`bin/dev_reinstall.py --help` ran the reinstall** (daemon booted out). It
  now parses arguments before touching launchd; unknown flags exit 2.
- Not changed: the tray's `MallocStackLogging` stderr line is printed by macOS
  once per process start (1,412 of them = tray restarts, mostly the crash loop).

---

## 0.7.151 released (2026-11-24) — tray crash loop on macOS 27.2

**Incident.** From 2026-11-23 12:13 the tray crash-looped under launchd (60
`python3.12-*.ips` reports in ~20 h, SIGTRAP, launchd last exit -5); the daemon
was unaffected (one run, 4+ days up). Every report: thread 5 (pystray's setup
thread) → `-[NSStatusItem setMenu:]` → `-[BSServiceMainRunLoopQueue
assertBarrierOnQueue]`. pystray's macOS backend mutates the status item from
whichever thread sets `icon`/`title`/`visible` or calls `update_menu`/`notify`,
and our poll loop did that every 3 s from the setup thread; macOS 27.2.1
(26B131) now enforces main-thread status-item work. **Fix** (`aa703823`): the
loop moved to `tray._poll_loop`; every icon mutation goes through
`_main_thread_dispatcher` (`AppHelper.callAfter` on darwin, inline elsewhere).
A standalone pystray repro of the old pattern dies with SIGTRAP (exit 133); the
fixed pattern survived 743 menu updates on the fleet's pyobjc 13.0.

**Release.** Source `aeb4c06a`, gh-pages `fb1db011` (+ `dcb405c6`, below),
plugin `cd76fe9`. CI green on the release commit. Full suite **5719 passed**
under the lock and again under exactly the fleet's resolved set (mcp/mcp-types
2.3.0, fastembed 0.9.1, nameparser 1.4.0, pyobjc 13.0, pystray 0.19.5;
re-resolved through the published index afterwards: identical). Published
wheel byte-identical to the build and carries `_main_thread_dispatcher`.
Installed from the published index: `/api/status` 0.7.151, `stalled: None`,
doctor integrity ok, 0 need action; tray up with no crash report in the 33 min
after the fix went on (8 in the half hour before).

**Pages 503 on missing paths.** After the publish, `uv tool install --index
mcpbrain=…` (the exact command `update.py` runs fleet-wide) failed: uv asks the
named index for every dependency, and Pages answered **503** instead of 404 for
any path not already cached at the edge (cold MISS → 503; cached 404 → fine;
githubstatus "operational"). A static `404.html` on `gh-pages` (`dcb405c6`)
made cold misses answer 404 again and the index install succeeded. Without it
an auto-update can fail silently. Keep `404.html` on the branch.

---

## 0.7.150 released (2026-11-13)

Source `40d8c339`, gh-pages `56422852`, plugin `5282445`; the index serves only
`mcpbrain-0.7.150-py3-none-any.whl`, `install.ps1` 200. CI green on the release
commit (first green since 2026-09-08). Full suite **5714 passed** under exactly
the fleet's resolved set (mcp/mcp-types 2.3.0, fastembed 0.9.1, nameparser 1.4.0,
pymupdf 1.28.2; re-resolved after publishing: identical). Wheel contents asserted
(14 checks: item_trace, /api/trace, the console panel, `_run_fleet_beacon`, the
beacon's tenant fallback, the deferred-import DEFER, the removed flags and
maintenance package absent, tenant files present, no gold set or
tenant_people). Installed from the published index; `/api/status` 0.7.150,
`stalled: None`; doctor integrity ok, 0 need action; this install's beacon
written to the fleet folder (first since 2026-06-18).

**What it ships:** a deferred shared-drive import waits 10 min instead of
counting a failure; the four dead switches and the maintenance package removed;
the daemon writes the fleet beacon hourly (setup's beacon job retired);
"Not in yet" and "Find an item" on the Overview; `bin/release.py` refuses a
commit CI has not passed. **Fleet effects:** every install starts sending its
owner email, version and connection states to the fleet folder hourly.

---

## Retired 2026-11-13 (recover any of these from git history)

- `mcpbrain/maintenance/` (graph_cleanup, salience_backfill) and the daemon's
  `_graph_cleanup_once` / `_graph_recompute_once`. The package was excluded from
  the wheel, so on every install the import failed and the one-shot was marked
  done without running: dead code everywhere. `bin/resalience.py` covers the
  salience sweep.
- `bin/stamp_audited_prose.py`, `bin/sweep_merge_residue.py`,
  `bin/rechunk_notes.py`: one-offs whose results were verified (see their
  entries below). New notes chunk losslessly at capture.
- `bin/probe_backup_snapshot.py`, `bin/probe_wal_contention.py`: investigation
  probes for closed questions.
- `bin/clean_ingestion.py`: a wrapper; `mcpbrain clean-ingestion` is the tool.
- The setup-installed fleet beacon job: the daemon writes the beacon now.
- Config switches `schema_grounding`, `embed_skip_tabular`,
  `recall_excludes_cold`, `incremental_communities` (findings below).

**Not retired, on purpose:** the daemon one-shot migrations (ingestion clean-up,
oversize heal, reflow). They run once per install on upgrade, and until
2026-11-13 no install sent a working beacon, so there is no evidence every
install has run them. Retire each once `mcpbrain fleet-report` shows every
install past the release that added it.

---

## This is a distributed PLUGIN, not just a local app

mcpbrain ships to other users as a **Claude Code plugin + a pip-installable package**.
There are **three repos** (all under the `Centrepoint-Church` org; `mcpbrain-tenant` is private and carries the OAuth client, and the wheel index is a branch of this repo rather than a fourth repo), and a change only
reaches users when the relevant ones are **pushed/released** — committing here and
running `uv tool install` only affects *this* machine.

| Repo | What it is | How users get it |
|---|---|---|
| **mcpbrain** (this repo) | Python package (`mcpbrain/`), plugin source assets (`plugin/`), routines (`mcpbrain/routines/`), tests | source of truth; not installed directly |
| **mcpbrain `gh-pages`** (worktree at `../mcpbrain-pages`) | PEP 503 wheel index on GitHub Pages (`centrepoint-church.github.io/mcpbrain/simple/`) — an **orphan branch of THIS repo**, not a separate repo (moved 2026-09-09; `mcpbrain-dist` is archived) | `uv tool install --index` pulls the wheel; installed daemons **auto-update daily** from here (`update.py`) |
| **mcpbrain-plugin** (`../mcpbrain-plugin`) | Public Claude Code plugin (agents/skills/hooks/commands + `.claude-plugin/` + `mcpb/`), mirrored from this repo's `plugin/` | org **plugin marketplace** (Claude Team/Enterprise settings) |
| **mcpbrain-tenant** (`../mcpbrain-tenant`) | Private tenant repo: `google_oauth_client.json` (the OAuth client secret, never committed here) + a reference copy of `tenant.json` | `bin/tenant.py use ../mcpbrain-tenant` copies the OAuth client into a fresh checkout before a build |

## CRITICAL: local work ≠ shipped to users

- `git commit` here → local until `git push`. `uv tool install --force .` and
  `launchctl kickstart` → **this machine only.** Neither changes what any other user installs.
- Do **not** push or release without an explicit instruction — shipping is an all-users action.

## Releasing to prod

**`docs/RELEASE-RUNBOOK.md` is the authoritative, step-by-step procedure** (the *do*);
`docs/DISTRIBUTION.md` is the *why*. Follow the runbook. The things that are easy to get
wrong and MUST be right:

- **Version lives in FOUR files, keep them equal:** `pyproject.toml`, `mcpbrain/__init__.py`,
  `plugin/.claude-plugin/plugin.json`, `plugin/.claude-plugin/marketplace.json`. The plugin
  manifests are the marketplace's version — **easy to forget**; bumping only
  `__init__.py`/`pyproject.toml` ships a wrong plugin version. (`uv.lock`'s
  mcpbrain entry is also kept in step but isn't a marketplace source-of-truth.)
- **There is no `.mcpb` Desktop Extension — it was REMOVED 2026-08-24, do not reintroduce it.**
  It registered a server under the same name (`mcpbrain`) as the connector `mcpbrain setup`
  writes into `claude_desktop_config.json`, **won** that collision, then failed to launch:
  mcpb's `server.type: "uv"` drops the `--from mcpbrain mcpbrain` argv, so Desktop ran a bare
  `uv mcp-server` → `unrecognized subcommand`, taking the brain tools down on a machine where
  they had been working. Its manifest was unresolvable anyway (no `--index`, and mcpbrain is
  not on PyPI). `mcpbrain setup` is the ONLY supported connector registration; the plugin
  deliberately bundles no server. Guarded by `tests/test_plugin_manifest.py`
  (`test_no_mcpb_extension_dir`, `test_mcp_json_bundles_no_server`).
- Release = push `mcpbrain` source → `python bin/release.py --dist ../mcpbrain-pages`
  (a **git worktree of the `gh-pages` branch**; create once with `git worktree add
  ../mcpbrain-pages gh-pages`) then commit+push that worktree to `gh-pages` (mind the
  stale-wheel gotcha in the runbook) → sync `plugin/` into `mcpbrain-plugin` via
  `git archive HEAD:plugin` + push. Source, index branch and plugin end at the same version.
- If extraction rules changed, run `python bin/sync_agents.py` first (keeps
  `plugin/agents/enrich-batch.md` byte-identical to `mcpbrain/enrich_prompt.md`).

## STORE CORRUPTION INCIDENT — 2026-09-10, recovered

**`sync_cursors` was physically corrupted during the chunker repair, and the cause was
almost certainly TWO CONCURRENT WRITERS. Read this before running any `bin/repair.py`
phase.**

**What broke.** `PRAGMA integrity_check` reported 17 problems, ALL confined to
`sync_cursors`: `wrong # of entries in index sqlite_autoindex_sync_cursors_1` and
`NULL value in sync_cursors.source`. A NULL in a `TEXT PRIMARY KEY` on a **STRICT**
table is not reachable by any normal write — and the surviving `cursor` values were
chunk doc-ids (`enriched-note-<hash>`), i.e. pages belonging to another table had been
linked into this b-tree. Physical corruption, not a logic bug. The daemon then raised
`sqlite3.DatabaseError: database disk image is malformed` on every `/api/status`
(`backfill_progress` → `get_cursor`), which is what surfaced it.

**Dated to a ~93-second window** by comparing three snapshots — this is why taking them
mattered: `bak-1789004577` (09:42) integrity **ok**, 61 healthy cursors;
`bak-1789009913` (11:11) integrity **ok**, 61 healthy; `bak-1789010006` (11:13)
**already corrupt** but rows still readable; live store, later, down to 8 garbage rows.

**Probable cause — two writers.** In that window `bin/repair.py reingest-stale` was
started, crashed mid-run on the `limit=None` TypeError, and was relaunched, while the
daemon had been **restarted behind us by launchd's KeepAlive** after a `launchctl stop`.
`repair.py` pauses the daemon via the control API, but it correctly skipped pausing
because the daemon was down when it started — so nothing held that guarantee once
KeepAlive brought it back. SQLite here is single-writer by design; the repair docstring
says pausing "is cheaper and more honest than racing it and relying on busy_timeout".
Disk pressure is a contributing suspect (the volume hit ~99% full during this work; ENOSPC
mid-write is a classic corruption source) but is not established.

**Recovery, and why it was cheap.** The corruption was confined to sync watermarks, NOT
content — 248,673 chunks / 31,912 entities / 81,566 relations / 184,186 email_entities all
verified intact, `foreign_key_check` 0. So the fix was targeted, not a full restore:
`ATTACH` the last clean snapshot, `DROP`/`CREATE` `sync_cursors`, re-`INSERT` its 61 rows
in one `BEGIN IMMEDIATE`. Afterwards `integrity_check` **ok**, and the gold gate was
unchanged at 0.850/0.546 before and after, proving the repair touched nothing else.
Cost of restoring 11:11 cursors: a re-walk of a few hours of changes (the sync queue went
to 17,489 pending and drains on its own). **Losing sync_cursors is never data loss** —
the cursor is a watermark and every write is checkpointed by id+hash.

**RULES FOR NEXT TIME.**
1. **`launchctl stop` is NOT sufficient — KeepAlive re-launches within seconds.** Use
   **`launchctl bootout gui/$(id -u)/com.mcpbrain`** before any attended store operation,
   and **`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.mcpbrain.plist`**
   afterwards. `bootout` also unregisters the login agent, so forgetting the bootstrap
   leaves the daemon gone across reboots.
2. **Confirm no daemon process exists before starting a repair phase**, not just that you
   asked it to stop — and re-confirm partway through a long phase.
3. **Run `PRAGMA integrity_check` after any attended store operation.** This went
   undetected for hours because nothing checks it; `doctor` reports `foreign_key_check`
   but not `integrity_check`.
4. **Keep the snapshots.** Three snapshots at different times are what made the cause
   datable and the fix targeted rather than a wholesale restore.
5. **Scheduled Claude sessions can restart a booted-out daemon.** On 2026-10-23 the
   `brain-enrich-hourly` task found the daemon gone mid-maintenance, took it for a wedge and
   ran `launchctl bootstrap` within minutes. Its guidance now says: never bootstrap a service
   that is NOT LOADED (bootout = deliberate); only `kickstart -k` a loaded-but-wedged one.
   Still, re-confirm no daemon process right before any attended write.

## HISTORY REWRITTEN — 2026-10-22, the owner's email in two backup docs

The incremental-backup spec and plan (pushed 2026-10-19) named the owner's
work email and per-user backup folder. Owner approved a rewrite: `git
filter-branch --tree-filter` scoped to exactly those two files over the 39
commits from the spec commit onward, then `push --force-with-lease`.
Verified: final tree byte-identical, no rewritten commit adds the literals,
0 forks/stars/watchers, `gh-pages` untouched. No SHA this file cites was in
the range, so none needed remapping. As before, **GitHub still serves the old
SHAs (e.g. `c1e0baef`, `b3b2986c`) until it GCs them — ask GitHub Support to
purge the cached views.** Do NOT use `git filter-repo` here without first
moving `.git/filter-repo/` aside: its leftover state makes it wait forever on
a hidden Y/N prompt.

## HISTORY REWRITTEN AGAIN — 2026-09-22, two real people's names

**Two real people's names were in this PUBLIC repo's `tests/` and docs, and are
now removed from every commit.** `git filter-repo --replace-text
--replace-message --refs refs/heads/main`, force-pushed to `main`.

**How they got there and why nothing caught them.** `tests/test_no_tenant_literals.py`
was blind twice over: `_ROOTS` was `("mcpbrain", "plugin")` so `tests/` was never
scanned, and its patterns only covered ORG names — no person name would have been
caught even if it had scanned. Both blind spots are now closed: `tests` is in
`_ROOTS`, and a person-name check reads an OPTIONAL `mcpbrain/tenant_people.json`
that is **gitignored** and copied in by `bin/tenant.py use`, exactly like the gold
eval sets — a guard that listed real names in a public repo would defeat itself.
It skips honestly when the file is absent, so a fork gets a clean skip.
Adding `tests` to `_ROOTS` surfaced ~190 further org-name hits across ~40 files;
all renamed to the neutral fictional cast.

**Verified.** Fresh clone (what a fork gets): **0 occurrences across all 1,457
commits**, content and commit messages. `gh-pages` was NOT touched — it is an
orphan branch, held none of the names, and its SHA is unchanged, so the published
wheel index and every install are unaffected. Only `main` was force-pushed.
Conditions were the same ones that made the 2026-09-09 rewrite safe and will not
recur: 0 forks, 0 stars, 0 watchers.

**SHAs remapped, as the last rewrite's rule requires.** 19 SHAs this file cited
moved; all were remapped through `filter-repo`'s `commit-map` and spot-checked to
still name the same commit (the 0.7.128 SHA still resolves to
"chore(release): bump to 0.7.128", etc.). **Any future rewrite must do the same.**

**What this does NOT do.** As with the OAuth client: **GitHub still serves the
pre-rewrite commits at their old SHAs** — verified immediately after the push
(`commits/9ac8aebd` resolves, and `contents/tests/test_store.py?ref=9ac8aebd`
still returns 73,567 bytes). Unreferenced objects stay reachable until GitHub GCs
them; **ask GitHub Support to purge the cached views to close that.** A rewrite
stops PROPAGATION; it cannot un-publish. Unlike the OAuth secret there is no
rotation equivalent — a name is a name.

- **Current state (2026-09-24): the four version files (+ `uv.lock`) are at `0.7.131`,
  RELEASED** — source `36a8556e`, gh-pages `d385fb1d`, plugin `6bfb6f3`; the published
  index serves only `mcpbrain-0.7.131-py3-none-any.whl` and `install.ps1` is live (200).
  Full suite **3963 passed** under the lock AND again under the fleet's resolved versions
  (`uv run --with mcp==2.2.0 --with mcp-types==2.2.0 --with fastembed==0.8.1`), lock/venv
  unmutated; ruff clean; tenant check passed. Fleet resolution against the published index:
  `mcpbrain==0.7.131`, `mcp==2.2.0`, `fastembed==0.8.1`. Wheel CONTENTS asserted (16 checks:
  `graph_corrections.py`, `entity_resource.py`, `brain_graph_correct`, `applied_order`, no
  top-level `allOf`, `_merge_entities_tx`, `_confirm_correction`, `mcpbrain://entity/`,
  `_NOREPLY_SEGMENT_RE`, `_RELAY_SUFFIX_RE`, `_alias_match_set`, the dashboard card, tenant
  files present, no gold set, no `tenant_people.json`). Installed from the PUBLISHED index
  (bootout → `--upgrade --reinstall-package mcpbrain` → clear `__pycache__` → bootstrap) and
  verified against the RUNNING process: `/api/status` reports `0.7.131`, `stalled: None`;
  `doctor` integrity ok, 0 need action.
  **0.7.131 = graph corrections + entity resources** (see the section below) **plus the
  relay-sender fix**: `is_role_address` now treats a no-reply SEGMENT inside a longer
  local-part as a role address (`drive-shares-noreply@google.com`, `cloudplatform-noreply@`,
  `noreply-ott@`), and `_extract_name` drops a trailing `(via <service>)`. Before it, a Google
  Drive share notification keyed a person on Google's relay address and minted
  `<name>-via-google-sheets`, which the org curator then merged a real person into (live: one
  such record holds a real person's 1,858 email links; a second person record has the same
  shape). **Both are origin='org' and still carry the relay address in the
  shared snapshot — tidying them is a CURATOR-side job** (a member-side edit is reverted at
  import); the fix already stops the address keying or merging anything new.
  **Behaviour changes every install gets:** 27 tools; `resources/list` adds the top-100
  entities; aliases are written with `|` and read tolerant of `,` (entity matching on every
  store — the change most likely to move numbers on stores with other legacy alias mixes);
  more addresses count as role addresses. Nothing correction-related activates until a
  correction is made. Schema change is additive only.
  **The Windows HARDWARE QA GATE remains OPEN** — unchanged by this release.
- **Superseded: 0.7.130 (2026-09-23)** — source `0274cd2b`, gh-pages `4adf98fc`, plugin `3a40cd6`; the published
  index serves only `mcpbrain-0.7.130-py3-none-any.whl` and `install.ps1` is live (200).
  Full suite **3787 passed**, ruff clean, tenant check passed. Fleet resolution verified
  against the published index: `mcpbrain==0.7.130`, `mcp==2.2.0`, **`fastembed==0.8.1`**.
  Wheel CONTENTS asserted: `sync/anarlog.py` present carrying `?mode=ro`,
  `external_event_id` and `_DISCOVER_LIMIT`; `prepare.py` carrying
  `"table", "transcript"`; `org_contrib.py` carrying `"anarlog": "meeting"`;
  `store.py` carrying `idx_chunks_sessionid`; tenant files present; **no gold set and
  no `tenant_people.json`**. Verified against the RUNNING process after installing from
  the PUBLISHED index (bootout -> `--reinstall --force` -> clear `__pycache__` ->
  bootstrap): `/api/status` reports `0.7.130`, `stalled: None`.
  **`fastembed` drifted 0.8.0 -> 0.8.1 and the local lock still pins 0.8.0**, so the
  fleet would have run a version the suite never exercised — the same shape as the
  0.7.112 `mcp` outage. Full suite re-run under `uv run --with "fastembed==0.8.1"`:
  **3787 passed**, lock/venv unmutated. **`pyproject` still says `fastembed>=0.3`
  (unbounded) — bound it if "the suite tested what the fleet gets" is meant to stay
  true**, the same argument already recorded for `ruff` and `mcp`.
  **0.7.130 is the anarlog meeting source** (see the section below) plus the privacy
  work: two real people's names removed from this public repo AND from all history,
  and the tenant guard's two blind spots closed.
  **ONE BEHAVIOUR CHANGE THAT AFFECTS EVERY USER, not just anarlog adopters:**
  org contribution now FAILS CLOSED when a relation's source chunk no longer exists
  (`_chunk_provenance`). Measured on this store: **87 of 11,456 local allowlisted
  relations, 0.8%** stop contributing. Correct — an unverifiable provenance should not
  ship a claim — but an install with more aggressive retention will see a larger,
  silent drop in contribution count.
  **The Windows HARDWARE QA GATE remains OPEN** — unchanged by this release.

## anarlog meeting source (added 2026-09-22, source-only, NOT released)

Ingests meetings (AI notes, summaries, transcripts) from **anarlog**
(`fastrepl/anarlog`, MIT, formerly Hyprnote) by reading its own SQLite database
**READ-ONLY**. Spec: `docs/superpowers/specs/2026-09-21-anarlog-meeting-source-design.md`.
Granola was evaluated first and ruled out: its local cache is encrypted as of
7.568.0 and its API is gated to the Business plan — OAuth succeeds on any plan
because it proves identity, not entitlement, which is why its connector reports
"connected" while importing nothing, with no error.

- **Ingestion is EXPLICIT OPT-IN** via `anarlog.enabled` in `config.json`. With
  the flag absent, `config.anarlog_db_path(home)` returns None WITHOUT reading
  `Path.home()` — that hermeticity is load-bearing: an accessor that reads the
  OS home is not a function of `home`, and merely having anarlog installed broke
  13 pre-existing sync-cycle tests. The deeper reason is consent: meeting
  transcripts carry third parties' recorded speech, so ingesting them is the
  user's decision, not a consequence of an app being on disk.
- **Transcripts are cold, notes/summaries are hot.** `prepare.should_enrich`
  gates on `content_subtype in ("table", "transcript")`, source-agnostically.
  Measured live: 84 chunks from 2 meetings — 18 hot, 66 cold, i.e. **79% never
  enters the enrichment queue** while staying searchable.
- **Meetings NEVER contribute to the org shared graph.** `_source_kind` maps
  `anarlog -> "meeting"` and `collect_from_drain` skips it. Josh's meetings are
  personnel-adjacent by nature. Verified: meeting-sourced claims 0, gmail 3.
- **`sessions.event_id` is NOT the Google Calendar event id** — it is anarlog's
  own fk into its `events` table. The Google id is `external_event_id`, and only
  when `external_provider` is Google-labelled (a Granola import's
  `external_event_id` is a *Granola* uuid). Stamping the wrong one asserts a
  calendar linkage that does not exist. `series_id` is always `''`; recurrence
  actually lives in `events.recurrence_series_id` and is NOT wired.
- **`thread_enrich._chunk_key` checks `session_id` BEFORE `event_id`, and that
  ordering is a PRIVACY BOUNDARY, not a preference.** If an anarlog chunk shared
  a key with a calendar chunk, `graph_write`'s `prov_doc_id = doc_ids[0]`
  (rowid order) would stamp `source_doc_id = cal-<id>`, `_source_kind` would
  return "calendar", and the meeting guard would not fire. Do not "tidy" it.
- Deletion/stale-sweep call `invalidate_local_relations_for_docs` (reasons
  `anarlog_session_removed` / `anarlog_note_shrank`), matching the Drive path —
  without it, a relation whose source chunk was deleted defeats BOTH
  fail-closed guards (`_is_cold` and `_source_kind` both read "fine" for an
  ABSENT row) and contributes mislabelled as `unknown`.
- **UNVERIFIED:** the calendar linkage has never run against a real NATIVE
  session — every native session in the live anarlog DB is soft-deleted, so only
  Granola imports exist. Each mechanism was verified separately (the id gate on
  real shapes, `cal-<eid>` resolving both chunks, the grouping staying
  separate). The first natively-recorded meeting is the real test.

## Graph corrections + entity resources (2026-09-24, source-only, NOT released)

`brain_graph_correct` (hide / not_same / set_field / reject_relation /
assert_relation / merge / undo, each with `basis` user_stated|inferred) plus
`mcpbrain://entity/<id>` MCP resources. Plan/briefs:
`.superpowers/sdd/2026-09-24-graph-corrections-and-entity-resources/`. Source is at
0.7.130 still; nothing is on the index.

- **A user correction is sticky BY DESIGN: automated writers skip locked fields and
  rejected triples; `undo` is the only way back.** Do not "fix" an extraction that
  cannot update a locked org/name/email, or a re-extracted relation that stays
  rejected — that is the feature. Every automated `UPDATE entities SET` must go
  through the lock guard (a grep test pins the literal).
- **Verified live on this machine, 2026-09-24** (bootout → `--reinstall --force
  ".[daemon]"` → `__pycache__` cleared → bootstrap; installed `store.py` carries
  `_merge_entities_tx`; `/api/status` 0.7.130, `stalled: None`). Verified snapshot
  first (`Connection.backup`, `integrity_check` ok). Migration landed on the live store:
  `graph_corrections` (incl. `applied_order`), `entity_distinct_pairs`,
  `entity_field_locks` + `idx_efl_field`, `entity_relations.user_verdict`.
- **Each op ran LIVE through the daemon's `/api/tool` and was undone**, on vendor/project
  entities: #1 hide `reckon` (gone from `/api/graph/search`, entity route 404) → undo;
  #2 not_same `reckon`/`myob` → undo; #3 set_field org `the005` (lock row written) →
  undo restored org AND the blank `org_valid_from`; #4 reject relation 75479 → undo;
  #5 assert `reckon -mentioned_with-> myob` → undo; #6 hide `myob` with basis
  `inferred` and no client confirmation → `pending` + a `graph_correction` finding →
  `POST /api/corrections/6/decline` → declined, finding resolved. End state: 5 reverted,
  1 declined, 0 locks / distinct pairs / verdicts left.
- **Stickiness and MERGE were exercised on a COPY of the snapshot, never live.** Lock:
  `update_entity_org` returned False and a newer-dated `upsert_entity` left the locked org
  alone. Reject: `upsert_relation` re-extracting the rejected triple returned the same row,
  still `rejected`. Merge → undo on two genuine duplicate org pairs. Pair 1 (0+3 relations):
  relation/observation/email/community counts and both entity rows identical after undo,
  `entity_merge_log` back to its prior count. Pair 2 (5+21 relations / 16+23 email links,
  3 relations collapsed by the merge): **exhaustive row-level equality after undo** —
  entity rows, every relation row, every email link, community rows.
- **After:** live `integrity_check` ok, `foreign_key_check` 0, `doctor` 0 actions (its two
  warnings are the pre-existing re-chunk/oversize items). **Gold 0.850 / 0.545 on the live
  store and 0.850 / 0.545 on the pre-work snapshot, same harness** — corrections do not
  touch retrieval (CLAUDE.md's last record was 0.546; the 0.001 is not this work).
- **Client support, measured:** headless Claude Code 2.1.281 (`claude -p --mcp-config
  <scratch> --strict-mcp-config`, no user config touched) lists 100 entity resources and
  reads one to its markdown profile via `@mcpbrain:mcpbrain://entity/<id>`. Task 9's
  finding stands: `resources/templates/list` and completion are never called headless.
- **Also fixed here:** `graph_write`'s alias MATCHING splits on both `|` and `,`
  (`_alias_match_set`). `split_aliases` picks one separator per value, so a legacy mixed
  value (`"A, B|C"`; 16 on the live store, read-only count 2026-09-24: 630 aliased, 42 pipe-only, 16 comma-only, 16 mixed) read as the alias `"A, B"` and upsert minted a
  duplicate. Writers stay on `|`.
- **Verified in Claude Desktop (2026-09-24):** the attach menu lists mcpbrain entities
  ("Add from mcpbrain") and attaching one calls `resources/read`; Desktop never calls
  `resources/templates/list` or `completion/complete`. Desktop REWROTE
  `claude_desktop_config.json` during the restart and dropped an entry added while it ran.
- **OPEN, owner-only:** an inferred correction from Desktop landing pending (approve it on
  the dashboard); the interactive `@` picker in Claude Code;
  the elicitation accept path (`confirmed_via='elicitation'`) in an interactive session;
  the dashboard Pending-corrections click-through.

## brain_owner_context (2026-09-29, RELEASED in 0.7.134)

**Voice/identity/preferences were unreachable in Claude Desktop and Cowork.** They
were offered only as MCP *resources*, and those clients give the model no tool to
read a resource. One reaches the model only when the user attaches it by hand.
Both the connect-time instructions and the SessionStart hook told the model to
read them anyway ("no tool call needed"). A Cowork session asked where voice.md was,
searched the workspace, and found nothing. New tool `brain_owner_context`
(local, read-only, plain file reads, no daemon): a bare call returns identity,
voice, preferences and decisions in full (~31 KB on the live records repo) plus a
list of the rest (`reference/*`, `MEMORY.md`, `CLAUDE.md`, `memory.md`) to fetch by
`name`. `mcpbrain/owner_context.entries()` is now the ONE allowlist for both the
tool and `resources/list`, so they cannot disagree. Both instruction texts now
say "call brain_owner_context". **28 tools** after release (was 27).

## Incremental backup (2026-10-19, RELEASED in 0.7.144)

Spec `docs/superpowers/specs/2026-10-19-incremental-backup-design.md`; operator
notes in `docs/RELEASE-RUNBOOK.md` ("Backup and restore").

**Why.** (1) Every backup was a full ~750 MB `VACUUM INTO` upload; on a hotspot it
failed four days running (2026-10-15..18) and left the store unprotected.
(2) Uploads and auto-restore used different folders: auto-restore read
`<escrow folder>/<email>/`, which held only the **16 June 2026** backup, so a new
laptop would have restored a four-month-old brain. (3) The wizard path
(`enable_backup`) wrote an escrow FOLDER id into `backup.shared_drive_id`, which
Drive rejects as a drive id, so three other staff had **no backups at all**.
(4) Review found the escrow-key overwrite hazard: re-running setup could replace
the Drive key and strand every existing backup.

**Layout.** Capture (hourly, `Connection.backup()` copy, per-page blake2b digests
vs `pages.idx`) writes changed pages as encrypted zlib segments to
`app_dir()/backup/outbox/`; a separate time-boxed upload (Drive resumable
protocol, offsets in `journal.json`) commits each item with a manifest. Drive:
`<backup drive>/<email>/chain-YYYYMMDD-xxxxxx/` (folder named by the chain id).
Modules: `backup_location`, `backup_pages`, `backup_outbox`, `drive_resumable`,
`backup_uploader`, `backup_prune`, `backup_restore`, `backup_state`, `backup_now`.

**Rulings (the code is authoritative where the spec differs).**
- Prune TRASHES (`trashed=True`), not permanent delete: works for Content
  managers, keeps 30-day recovery. A refused file is retried each prune and shown
  in doctor after 3 refusals.
- The Drive escrow key is canonical and never overwritten: setup adopts an
  existing one and refuses if the local key differs; the file is named by the
  lower-cased email.
- `/api/backup/auto` returns 503 retry only on transient detection failures.
- Restore picks the newest restore point by capture time across the new layout
  and all legacy folders; transient download or local disk errors abort rather
  than fall back to an older point; only damaged backups fall back. Records and
  config are placed atomically; a records failure after the store swap is a
  "partial restore" shown in status/doctor/wizard.
- A new base is taken when the delta bytes since the base exceed
  `base_threshold` × the base; default **0.5**, PLUS a new base whenever the
  chain's base is older than `base_max_age_days` (default **14**, wall clock;
  `CaptureState.base_at`, a missing value in an old capture.json counts as "now"
  so an upgrade forces no base). Live measurement 2026-10-21 14:08 to 10-22 08:12
  (18 h, 12 hourly deltas): 14 MB total, ~0.8 MB/h, against a 921 MB base. The
  earlier 2.0 (R37) would have waited ~1.8 GB of deltas, i.e. months, leaving a
  restore applying thousands of small files and pages unverified against the live
  store. Expected average upload is about 80 MB/day, versus about 750 MB/day
  before the incremental scheme.
- Capture skips an empty store; a full outbox pauses capture (recorded once) and
  `mcpbrain backup` explains it; idle installs prune once a day; a discarded
  damaged local backup forces a fresh base and shows in doctor for 7 days.

**Measurements (live store, 2026-10-19).** Two `VACUUM INTO` snapshots 1 h-ish
apart: only 14% (1 day) to 25% (25 min) of pages unchanged, because it renumbers
pages. Two `Connection.backup()` copies 1 h apart: **97.9% unchanged, 18 MB**
upload at page granularity (larger blocks cost far more: 32 KiB 37 MB, 1 MiB
265 MB). `backup()` 5 s vs `VACUUM INTO` 84 s on the 2 GB store. zlib-6 81 MB vs
zstd-3 77 MB on scattered pages; stdlib zlib used, no new dependency.

**NOT done, on purpose:** local rollback points (disk was ~90% full), fuzzy
(piecewise) base capture, content-addressed dedup across chains.

**Rollout notes.** Mixed fleet is safe: old daemons read only legacy files, new
ones read both. First run after upgrade is a full base; other staff's installs
upload for the first time. `bin/optimise_store.py` still uses
`make_encrypted_snapshot` for its own local safety copy.

**Live verification (2026-10-21, this machine, installed from the working tree via bootout → reinstall → clear __pycache__ → bootstrap):** first base 921 MB / 42 files captured and uploaded in 11 min 13 s and committed; the stale 790 MB `snapshot.enc` was removed after the commit; Drive layout `<backup drive>/<email>/chain-20261021-5d5299/` (42 base files + records + manifest, 923 MB); prune's `name contains 'base-'` query matched 42 of 42 on real Drive. A second `mcpbrain backup` 10 minutes later produced a 4.1 MB delta and finished in 43 s. A resumable upload stopped at 32 MiB of 40 MiB resumed from a fresh transport using only the saved session and verified by md5 on real Drive. `mcpbrain restore --check` picks the new chain; the 16 June 2026 legacy file is now the LAST fallback. A scratch restore rebuilt the store from base + delta in 2 min 50 s: `integrity_check` ok, 255,149 chunks / 33,025 entities, sha256 equal to the capture's `db_sha256`, records + config restored, staging cleaned up. Still to measure: the 24-hour delta size (sets `base_threshold`, now 2.0).

## Ingestion integrity (2026-10-22, RELEASED in 0.7.144)

**LIVE on this machine (2026-10-23, installed from the working tree, NOT released).**
The one-shot clean-up ran by the DAEMON at 01:54Z, not the attended CLI: a scheduled
enrich session re-bootstrapped the booted-out daemon (rule 5 above), and the new code's
migration then ran itself (backup gate passed, all 13 steps, integrity ok). Open actions
12,522 -> 2,604; gold on the live store 0.900 / 0.601, identical to the copy rehearsal.
Then the owner-identity fix (`action_owner.py`, daily in `action_hygiene`): the owner's
open actions were split across the derived config id, the real graph node and a name
variant, so owner-scoped dedupe let paraphrases through. Live: 1,342 rows canonicalised,
18 same-thread duplicates archived (`dedup_owner`), open 2,586. A single-token name counts
as the owner only when it is a config alias (the node's bare first-name alias matched 23
people), and a name never overrides an id that points at another real person.

Spec `docs/superpowers/specs/2026-10-22-ingestion-integrity-design.md`, plan
`docs/superpowers/plans/2026-10-22-ingestion-integrity.md`. **The brain was reading its
own output back as evidence and counting repeats as support**: Claude session
transcripts made 62% of open actions, daily briefs came back twice a day, drafts counted
as commitments, consolidated notes and digests were re-extracted, and relation strength
counted re-extractions, not sources.

- **`mcpbrain/source_class.py` is the ONE classification** of every chunk's source:
  evidence = `primary_mail` / `primary_doc` / `primary_event`; derived = `session` /
  `brief` / `draft` / `consolidated` / `digest`; plus `duplicate`. Derived chunks are
  COLD (searchable, never enriched, no owner/salience boost). Brief rules are config,
  never code (`ingest.generated_gmail_subject_prefixes`, `ingest.generated_drive_folders`,
  plus the `mcpbrain/generated` Gmail label / Drive `appProperties.mcpbrain_generated`).
  A brief must be from AND to/cc only owner addresses. Attachments inherit their parent.
- **Sessions:** one cold note per Claude session id (`note-session-<sha>`), FULL
  transcript, never mined; subagent / SDK / scheduled-task transcripts are not captured.
- **Strength = distinct EVIDENCE source keys** (`relation_sources` /
  `observation_sources`), set, never incremented. The legacy marker
  (`graph_write.legacy_relation_sql`, ruling I8) is "a LOCAL relation with no
  EVIDENCE `relation_sources` row"; `legacy_strength` is only the saved prior value,
  not part of the marker. `origin='org'` rows are never legacy (their strength is the
  curator's count). Derived rows (`derived=1`) are excluded from the graph view,
  entity resources, prompts, org contribution and decay.
- **A derived-class source writes NOTHING in `graph_write.apply`** (ruling I14): no
  action, entity, link, relation, observation, topic, occurrence, context row or
  digest. Enforced in `apply` itself, not only by prepare's gate and `drop_cold`
  (a unit built before an upgrade still reaches `apply`).
- **Source removal counts per source** (M3): the gone source's `relation_sources`
  rows are deleted, strength is recounted, and a relation is invalidated only when no
  evidence source remains (a message deleted from a live thread keeps the thread's
  support). Owner/salience boost follows `source_class` (M6). Core tier = identity
  seed + procedural notes + semantic notes surfaced by recall in >= 3 distinct weeks,
  never tied salience (M8).
- **Action dedupe is by meaning:** bge-small cosine >= 0.88 within the logical source,
  owner-compatible (blank / 'unclear' match anything); lexical fallback if the embedder
  fails. **Supersede-on-silence was built and REMOVED** — the extraction prompt tells the
  model to stay silent about still-valid actions, so silence is not completion. Do not
  reintroduce it.
- **Duplicate carry is narrow ON PURPOSE:** only My Drive files and notes (>= 200 chars,
  from an enriched evidence canonical). Never Gmail (a carried message loses its sender
  links and thread actions) and never shared drives (the payload would be withheld forever).
- Notes extract as one thread (`note_id`); threads sort by real time
  (`parsedate_to_datetime`), not the date string. Source removal archives actions
  (`source_gone`) and marks links derived, revived if the source returns.
- **The clean-up is in the package** (`mcpbrain/ingestion_cleanup.py`; `mcpbrain
  clean-ingestion`; `bin/clean_ingestion.py` is a thin wrapper) and **runs ONCE on every
  install as a daemon migration** (ruling I13): `ingestion_cleanup` cadence pass under
  the bulk lock (embedder built BEFORE the lock; a failed build means lexical dedupe,
  never `failed`), gated on the fleet flag `ingestion_cleanup_enabled` (default ON) and a
  restore point CAPTURED < 24 h ago (`probes.last_restore_point`); `Store.init` first
  (a wizard-restored store was never initialised); `source_brief` skipped when no brief
  rule; `integrity_check` after; error / failed check -> `failed`, never retried. The
  CLI claims the marker as `running` before it writes (stale after 2 h = interrupted,
  daemon takes over); only a FULL run marks it done. One marker (meta
  `ingestion_cleanup`) shared with the attended CLI, so it never runs twice by itself;
  state in `/api/status` and doctor. Attended CLI: dry-run default; `--yes` refuses
  while the daemon runs, snapshots first; `--undo STEP` restores from `cleanup_log`
  (drifted rows are skipped and kept). A relation is marked derived only at strength
  <= 1. `source_draft` re-queues the thread's evidence chunks. `derived_observations`
  (I15) marks `llm_extraction` observations of DERIVED-ONLY entities (>= 1
  class-derived link/derived relation and no other link or live relation): 225 of
  33,615 on the live copy; the other 33,390 stay live (source unknowable).
- **Measured on a VACUUM INTO copy of the live store (2026-10-22):** open actions
  **12,522 -> 2,552** (session 7,727; consolidated 430; draft 410; digest 407; brief 183;
  source_gone 452; embed dedupe 361); 41 draft threads re-queued for extraction. Gold on
  the copy vs an untouched copy, same harness: **recall@10 0.867 -> 0.900, MRR 0.604 ->
  0.601**. Full 13-step undo (now incl. `derived_observations`) restores every ordinary table row-for-row.
- **Communities reshape at install and STAY reshaped — the clean-up does not restore
  historic weights** (measured on the copy, 2026-10-22): `sources_backfill` recovers a
  source only where `source_doc_id` still resolves (4,275 of 80,813 live relations, all
  strength 1); the other 76,445 stay legacy and weigh 1. Pre-upgrade (raw bump counts)
  -> after clean-up: 50 -> 62 communities, 29% of entities move (NMI 0.64); install
  alone moves 27.5%, the clean-up 14% on top. Flattening is by design (I8). The live
  store has no `cleanup_log` until the new-schema daemon or a first `--yes` runs
  `Store.init`. Procedure: `docs/RELEASE-RUNBOOK.md` §9.

- **Parked minors CLOSED (2026-10-26, source-only).** Owner repair backs off a failing embedder (60 s
  doubling to 3,600 s, hygiene due at retry time), logs to `cleanup_log` step `owner_repair`
  (`--undo owner_repair --yes`, drift judged per action row per column group); canonicalise
  runs without a model; `/api/recall` answers before writing exposure rows (N5); new step
  `derived_salience` (-1.5, floor 1.0, pre-M6 owner rule, identity seed untouched; N7); new
  step `recount_mentions` (mentions := non-derived link count, all local entities) and the
  live writer bumps/decrements `mentions` for all types. **The clean-up is now 15 steps.**
  An install whose clean-up is already `done` runs the ADDED steps once under the same gates
  (marker stays done; `pending_steps` while gated; `added_error` if they fail, never retried,
  doctor warns). The CLI full run on a done install names the pending steps; the daemon runs them.

## Oversized chunks, CSS leak and the held owner (2026-10-26, RELEASED in 0.7.144)

Found by auditing why chunks exceeded the embed window and why one owner stayed held.

- **Findings.** 193 chunks raw > 2,000 chars (79 from ONE Gmail receipt's CSS; 98 wide-sheet
  rows/summaries in 7 files; 15 enriched digests; 1 identity seed). **Counting the contextual
  prefix (what is actually embedded) 7,013 chunks were over the window** — raw length
  understates it ~36x. **The over-window measure is the prefixed passage via
  `embed.passage_over_window`**, the ONE definition used by heal, doctor and cache import.
  Do not measure raw length.
- **CSS leak.** `bs4` was never a dependency; the regex fallback kept `<style>` / `<script>` /
  `<head>` / comment text (516 Gmail messages). `strip_html` is regex-only now: hidden
  elements and comments dropped, `html.unescape` applied. **Do not reintroduce a bs4 branch.**
  **A `<head>`/`<title>` ends at its close tag OR the first `<body`** (`6491f3b2`): live
  marketing mail closes `</head>` after the body, and the first version of the rule
  swallowed whole bodies. Found on the heal's 9th Gmail reflow (it raised "no chunks", so
  nothing was applied); reflow paused via local `reflow_enabled=false`, the 18 messages
  already reflowed were checked against Gmail (none lost text), and the fixed cleaner was
  validated over all 516 targets before re-enabling (0 empty, 0 CSS left; 105 no longer
  fetchable). Validate a cleaner change on REAL mail before it re-renders history.
- **Wide tables.** Tabular splits wide summaries (`columns cont.`, `summary_part`) and wide
  rows (`row N (cont.)`); output is byte-identical for sheets that fit.
- **Embedding.** `embed.embed_chunk_passages` = even, length-weighted multi-window mean.
  `ingest_cache` import writes over-window rows `embedded=0`, so a cache from another install
  is re-embedded locally.
- **Held owner.** A shared-drive Google Doc whose text was replaced by images exported EMPTY,
  so the stale chunks were kept and reflow held the owner daily. `drive.drop_emptied_native`:
  changed Google-native file + successful empty export -> chunks dropped via the remove path.
  PDFs, unchanged files and partial exports keep theirs.
- **Heal is a one-shot marker (`oversize_heal`), not a version bump.** Reset (kill switch only)
  + reflow enqueue bounded by `REFLOW_WINDOW` behind the seed gates, live sources only.
  **Do NOT bump `CHUNKER_VERSION` / `SPLIT_VERSION` / `EXTRACTION_VERSIONS` to heal** — that
  re-fetches the whole corpus. Doctor's `Chunk-window` line counts the prefixed measure and
  shows "re-embed pending (M left)" until done; no attended step.
- **Measured (VACUUM INTO copy, 2026-10-26):** gold untouched 0.867 / 0.597 -> after reset +
  windowed re-embed of 7,015 chunks **0.900 / 0.604** (913 s in one go).
- **Live on the author machine (installed from the working tree, NOT released):** 516 Gmail /
  7 Drive owners queued (window-bounded), 7,015 reset; daemon ran the added steps
  (`recount_mentions` 9,204 entities, `derived_salience` 10 brief + 125 draft chunks);
  `quick_check` ok. Re-embed drain and the held owner's daily retry were still in progress.
- **Fleet effects on upgrade:** one windowed re-embed of each install's over-window chunks
  (here ~15 min CPU spread over cycles), reflow of CSS-polluted / oversized-table owners,
  mentions recount, derived-salience unboost.
- **Still open:** unclosed `<style>`/`<title>` keeps text; comment regex vs a stray `<!--`
  in script; pathological sheet/file-name length; `/api/recall` BrokenPipe logs a 40-line
  ERROR when the hook times out (pre-existing).

## Recall latency, daemon memory and full-context search (2026-12-14, NOT released)

Found while following up an enrichment drain: every brain_search in the session came back `[]`
for text that was in the store.

- **Silent empty search** (`958152f0`). `ControlClient.recall` used the tray's 5s timeout and
  returned `[]` on any failure; brain_search swallowed the rest into `[]`. Recall now waits
  `TOOL_CALL_TIMEOUT_S` and raises; the MCP dispatch reports a timeout / absent daemon as isError.
  **`[]` means "nothing matched", never "the daemon did not answer".**
- **Why recall was slow (0.3-24s).** Not embedding contention (query embed 8-44ms under load).
  The vec0 index held 256k vectors in 773k slots (755 chunks, 3.0x): vec0 only appends to its
  newest chunk and frees a chunk only when every slot is empty, so churn left dead slots. Each
  KNN read 1.19 GB, evicted from the page cache by memory pressure. `Store.compact_vec_index`
  (`5fa246a1`) moves vectors out of <=half-full chunks, per-chunk transactions, called from
  `index_pending`. Then (`7efc93bf`, `9bc375d0`): a pool of <=4 idle read-only connections
  (16 MiB cache, default 64 MiB mmap — whole-file mmap per connection showed ~5 GB RSS), FTS
  ranks inside FTS5 before joining chunks (the OR fallback had joined most of the corpus), and
  daemon.search reuses the off-topic gate's KNN instead of scanning twice. Gold unchanged
  (30 cases: recall@10 0.867 / MRR 0.569); serial recall on a compacted copy 0.6-0.9s median.
  Four concurrent recalls are CPU-bound and not faster (open).
- **Concurrent recall** (2026-12-15). Not the GIL, the pool or a SQLite mutex: four
  *processes* running the OR-fallback FTS query scaled no better than four threads (wall
  4.7 s vs 4.6 s, serial 7.4 s). The Mac has 4 performance cores and a load average of ~6-8
  (the daemon itself often at 100%), so concurrent recalls share the few free cores. The fix
  is less CPU per recall. Every synthetic prompt fell back from AND to OR, and the OR of a
  prompt's words matched a median 73% of chunks ("the", "to", "what"), each scored by bm25
  with a docsize lookup. The OR fallback now leaves out words in >= 20% of chunks
  (`Store.FTS_OR_MAX_DF`, floor 5000 rows; counts from FTS5 itself, cached an hour). Gold
  recall@10 0.867 -> 0.867, MRR 0.569 -> 0.567 (a 10% cap cost 0.021 and was rejected).
  Copy of the live store, full recall path, 40 prompts x 2: 1 caller median 0.45 -> 0.18 s,
  4 callers median 1.93 -> 0.79 s / p90 2.43 -> 1.14 s. Duplicate in-flight queries were not
  cached: the hook fires once per prompt and brain_search sends Claude's own query, so
  nothing showed identical concurrent queries. Vector KNN (~0.1 s serial) is the remaining
  cost; numpy over an in-memory matrix would add ~0.39 GB (float32) to the daemon.
  Found alongside it: bm25's statistics were wrong (next bullet).
- **FTS5 averages record** (2026-12-15). FTS5 keeps bm25's row count and token total in one
  record (`fts_chunks_data` id=1). Before SQLite 3.54.0 a `contentless_delete=1` table never
  decrements it on DELETE (UPDATE and REPLACE add to it too), so every chunk rewrite
  (reindex_fts_batch, write_embedding, reflow, retention GC) left a phantom row. Fixed
  upstream 2026-09-16 (check-in `b0d5cbda9c`, forum post `5e6f15753a`), released in 3.54.0;
  the fleet's uv Python ships 3.50.4, and the fix does not repair a drifted record. The live
  copy: 1,592,563 rows / avg length 262 for a true 256,439 / 206. `'rebuild'` is refused on a
  contentless table and `'optimize'`/`'merge'` leave the record alone; `'delete-all'` empties
  the index. `%_docsize` holds one row per document with its token count, so
  `Store.recalibrate_fts_averages` recomputes the record from it and rewrites it in one
  IMMEDIATE transaction (0.12 s at 256k chunks; bm25 then equals a freshly built index's).
  The daemon's `fts_calibrate` pass (hourly, bulk lock, not during a restore) heals once
  (meta marker `fts_averages_heal`, written in the same transaction) and then rewrites
  whenever drift exceeds 1%. Gold on the healed copy: recall@10 0.867 -> 0.867, MRR 0.567 ->
  0.551 (one case 1 -> 3, one 3 -> 2: within one rank step, 0.0167 at n=30). Shipped for
  correctness: the old numbers were an accident of each install's rewrite history and
  drifted further with every rewrite. FTS stage latency unchanged (median ~0.07 s both).
  `FTS_OR_MAX_DF` re-checked: caps 0.1/0.2/0.3/0.5 gave MRR 0.552/0.551/0.549/0.565; 0.5 is
  score-neutral (bm25 clamps the IDF of a word in half the rows) but its OR query is 3-5x
  slower, so 0.2 stays.
- **In-memory vector KNN** (2026-12-15). `Store.vec_knn` in the daemon now scans a
  float32 numpy matrix (`mcpbrain/vec_matrix.py`; fleet flag `vec_matrix_enabled`, default
  ON) and returns exactly what the vec0 scan returns. The matrix only picks candidates
  (approximate distances within a float32 error bound of the k-th). Their distances
  come from sqlite-vec's `vec_distance_l2`, the same C function vec0 uses, so they are
  bit-identical. Ties (duplicate vectors are common) follow vec0's order: chunk_id
  ascending, then slot descending (its `min_idx` uses `<=`). Without that rule the
  tie test fails. Vectors with no chunk row take a slot and are then dropped, as the
  JOIN does. For freshness, triggers on vec0's own `vec_chunks_rowids` shadow table
  append every vector insert, update and delete (from any process) to
  `vec_chunks_changelog`. Each recall checks the log's seq in the same read transaction
  that reads its candidates' distances, slots and doc_ids. Small deltas are applied
  inline: a compaction move with the same vector is a no-op, and new vectors go to an
  overlay that is rebuilt past 20k. Large deltas, a pruned gap, missing triggers or a
  different file identity send recall to the SQLite scan while a background thread
  catches up. A restore drops the matrix in `restoring_gate`. A rebuild frees the old
  matrix first, so memory never doubles. `index_pending` prunes the log to its newest
  200k rows and refreshes the matrix. Results on a compacted copy of the live store
  (258k vectors):
  - **Identity:** 30 gold + 500 synthetic + 100 random queries at k = 10/100/200 gave
    1,890 of 1,890 identical results.
  - **Gold:** 0.867 / 0.567 with and without the matrix (`run_eval.py --vec-matrix`), on a
    copy whose FTS averages were not yet healed.
  - **Build and memory:** build 0.4-4 s; daemon RSS about +0.40 GB.
  - **KNN alone:** median 117 -> 9 ms.
  - **Full recall path, 40 prompts x 2:** 1 caller median 0.178 -> 0.083 s (p90
    0.28 -> 0.14, max 3.2 -> 0.34); 4 callers 0.51 -> 0.37 s (p90 0.80 -> 0.56). FTS is
    now the larger part.

  float16 was not adopted. It halves the matrix (189 MiB), but numpy has no half-precision
  BLAS, so the scan is 2.4x slower (12.8 vs 5.4 ms). Accelerate's default threads beat
  `VECLIB_MAXIMUM_THREADS=1` at 4 callers. Open: on Linux, OpenBLAS threads could
  oversubscribe alongside onnxruntime; this was not measured.
- **Daemon memory ~3 GB** (`9f835d66`, `dd607740`). Not a leak: onnxruntime's CPU arena grows
  to the largest batch and never shrinks, and fastembed defaulted to 256 passages per run.
  `embed.PASSAGE_BATCH = 16` (4.1 GB -> 0.39 GB, same speed), and a gate admits one
  window-sized bulk batch at a time (3 concurrent bulk threads ~900 -> ~400 MB). **embed_query
  never takes the gate**; short-text batches skip it. Do not turn the arena off (malloc keeps
  it anyway).
- **waiting_on cursor** (`ae4293ec`). It compared RFC 2822 date TEXT, so it stuck; and with no
  cursor it fetchall'd the whole corpus. Now pages Gmail rows by rowid (`waiting_on_rowid_cursor`);
  an upgrade starts at the newest rowid (rereading history would clear every open wait).
- **Large Drive files** (`b7b78a25`). Downloads spool to a temp file and extract page/row-wise
  (487 MB CSV 2.8 GB -> 68 MB peak). `FILE_TEXT_CAP` = 5M chars (largest live file 3.83M; 99.9th
  percentile 950K), recorded as `text_truncated`; listed size > 1 GiB is skipped as `too_large`.
  459 real files extracted identically. Killed downloads are swept (`mcpbrain-drive-*`).
- **Full context** (`fded1e7a`). Hits carry a `source` block (kind, title, date, from/file,
  thread/file id, link, thread summary). `brain_read(scope=document|thread, max_chars, offset)`
  returns a whole file or Gmail thread, paged. Ranking/collapse unchanged (Gmail still per
  message). File and note hits (and their scope=document reads) carry the document's own
  enrichment summary via `Store.doc_summaries`: apply already writes it, for every
  enriched Drive file and note, into `email_context` under the file_id / note_id
  (`_chunk_key` makes that the lead message id), so no `doc_context` table and no
  backfill: 10,431 of 14,508 Drive files on the live store (every enriched one; the rest are
  cold-only) get a summary at once, 5,111 the longer `contextual_summary`. Meetings
  never get one.
- Also: gardener routines read config via `mcpbrain auto-change-mode` / `records-digest`
  (`b481215a`; system python3 cannot import the uv-installed package, so the reference-gardener
  skipped every week); brain_enrich_push rejects thread_ids not in the unit (`e524fa62`).

## Sensitive sources and the drainer cap (2026-12-17, NOT released)

Why: a drainer report listed HR reviews, contracts, conveyancing identity
documents, legal advice and safeguarding records in the enrichment queue, and
in the same session the prompt hook injected a staff member's full annual
review as "possibly relevant" context. Nothing classified content by
sensitivity; the only controls were the ingest keep-out lists, which remove mail
from the brain entirely. The owner now leads HR, so that mail must stay findable.

- **Sensitive sources** (`sensitivity.py`). Owner rules in config
  `sensitive.{senders,gmail_labels,drive_folders}` (console: Settings, "Sensitive:
  HR, legal and safeguarding"). A match marks the whole source
  (`source_class.source_key`: Gmail thread, Drive file, note) in
  `sensitive_sources`; `chunks.sensitive` is its projection. `refresh` runs every
  cycle after sync and before the enrichment producer: incremental over new
  chunks, a full recompute when the metadata rules change, and a Gmail
  `label:"X"` thread lookup at most hourly (labels applied after ingest count;
  the history sync only sees new messages). A Gmail failure keeps the old marks.
- **Gates.** Prompt recall drops sensitive hits before the off-topic gate and
  never stitches them in by expansion. `brain_search` returns a text-less
  pointer (`withheld`, `source.sensitive: "withheld"`, no title or sender) unless
  `include_sensitive=true`; a served hit or a `brain_read` carries
  `source.sensitive: true`. Not sent to drainers (`unenriched_chunks`, review
  packet spans, thread synthesis), consolidation (selection and proposal
  re-read), the salience LLM, org contribution (`_chunk_provenance` unusable)
  or the shared-drive ingest cache (checked against the rules at publish time,
  because publishing can run inside the sync before the refresh).
- **Session notes.** A session whose transcript holds a tool result with
  `"sensitive": true` is captured marked (rule `session`), and stays marked on
  every later capture, so what the owner read on purpose cannot come back
  through recall of the session. An unreadable transcript counts as served.
- **Left as is.** Actions and graph facts extracted before a source was marked
  stay (they are the owner's own tasks); the org outbox holds only HMAC refs
  and names, and nothing new from a marked source joins it. A new message in a
  marked thread is unflagged between its sync write and the refresh a moment
  later in the same cycle.
- **Drainer cap.** `brain_enrich_claim` returns a `drainer` token and refuses
  a sixth claim for it (`{"empty": true, "cap_reached": true}`); the cap used to
  live only in the prompt and drainers overran it. `brain_enrich_push` refuses a
  unit that is no longer queued (`already_applied`): the drain deletes a unit
  once applied, so that push would re-apply it.

---

## Shipping caveats

- **Current state (2026-11-10): the four version files (+ `uv.lock`) are at
  `0.7.149`, RELEASED** — source `3f02aa85`, gh-pages `3844182d`, plugin `862da39`;
  index serves only `mcpbrain-0.7.149-py3-none-any.whl`. Changes on 0.7.148:
  console Diagnostics shows server-side words per doctor check
  (`diag_words.py`, generic sentence for an unworded check, never raw text;
  a test fails on a doctor line with no wording), problems first, no doctor
  header/summary; doctor treats the uv link and the venv script as one
  install (no false connector alarm from the launchd daemon); sync queue
  warns only once its oldest item is an hour old; every test gets an empty
  `MCPBRAIN_HOME` (tests/eval excepted), since 4 drain tests had been reading
  the owner's real `auto_changes.tidy`. Fleet dependency set unchanged.
- **Previous (2026-11-10): `0.7.148`, RELEASED** — source `614d0af6`, gh-pages
  `1d53a35c`, plugin `75b4220`. One change on 0.7.147:
  the consolidator replies with a JSON card (note, title, description,
  `standing`) and only a `standing` note graduates to memory/*.md, under the
  model's title; a plain-text reply is kept as a note and never graduates;
  ask-first proposals carry the verdict (proposals queued earlier never
  graduate). Fleet dependency set unchanged from 0.7.147.
- **Previous (2026-11-10): `0.7.147`, RELEASED** — source `b42b1a77`, gh-pages
  `d42c044c`, plugin `46b58c0`. Three fixes on 0.7.146:
  (1) consolidation never graduates a note holding personal identifiers
  (`personal_data.find`: personal mailboxes, AU phones, dates of birth, booking
  refs), and records-health flags memory files that hold them instead of the
  borrowed 180-line MEMORY.md count (nothing truncates that file); (2) every part
  of a split thread gets its own unit id (they shared one and overwrote each
  other, so only part k of k was queued) and prepare_units skips threads with a
  queued unit (a rewrite under a worker made drain mark the wrong part's chunks);
  (3) `_strip_preamble` drops the model's task commentary from summaries. The
  Pages deploy timed out in GitHub's queue once ("Deployment failed, try again
  later") and succeeded on `gh run rerun --failed`. Fleet resolve matched the
  0.7.146 set except transitive `filelock` 4.2.10.
- **Previous (2026-11-09): `0.7.146`, RELEASED** — source `012f321f`, gh-pages `7f60a6dd`, plugin `6b0886e`;
  index serves only `mcpbrain-0.7.146-py3-none-any.whl`. **0.7.146 ships the console
  redesign** (Overview, Settings, Graph, Setup; spec
  `docs/superpowers/specs/2026-11-06-console-redesign-design.md`, plans
  `2026-11-09-console-redesign.md` and `-followups.md`) **plus the nameparser bound.**
  **0.7.145 was broken on a fresh resolve and lived ~1 h on the index:**
  `nameparser>=1.1` was unbounded, the fleet resolved nameparser 3.0.1 (a rewrite with
  no `HumanName`), and `graph_write` failed at import, so the daemon, CLI and MCP server
  could not start. Caught by the runbook's install-from-index step on the author
  machine, not by the suite (the lock held 1.1.3). Fixed in 0.7.146 with `<2` and
  `tests/test_nameparser_pin.py`. Fleet resolves mcp/mcp-types 2.3.0, fastembed 0.9.1,
  nameparser 1.4.0, and new majors cryptography 50, filelock 4, oauthlib 4, pillow 13,
  pyobjc 13, python-dateutil 4; the full suite under exactly that set **5701 passed**.
  One full-suite run under that set hung with every worker idle; eight repeats of the
  lock and multiprocess tests and a full re-run with `--timeout=120` all passed, so the
  hang is intermittent and its test is unidentified. Installed from the published
  index; doctor 0 need action. **The Windows HARDWARE QA GATE remains OPEN**, and the
  owner acceptance checklist for the console was not run before release.
- **Current state (2026-10-27): the four version files (+ `uv.lock`) are at
  `0.7.144`, RELEASED** — source `46b39883`, gh-pages `50cd0a6c`, plugin `9871f2c`;
  index serves only `mcpbrain-0.7.144-py3-none-any.whl`, `install.ps1` 200; fleet
  resolves mcp/mcp-types 2.3.0, **fastembed 0.9.1** (drifted from 0.9.0; embeddings
  verified BIT-IDENTICAL, max diff 0.0), google-auth 2.62.0, pymupdf 1.28.2, httplib2
  0.32.0; full suite under exactly that set **5198 passed, 0 failed**; ruff clean;
  tenant check passed; live gold 0.900 / 0.601. Wheel contents asserted (heal,
  windowed embed, `drop_emptied_native`, the `<head>`/`<body` rule, 15-step clean-up,
  backup modules, `action_owner`, `source_class`, tenant files; no gold set, no
  `tenant_people.json`). Installed from the published index (bootout → reinstall →
  clear `__pycache__` → bootstrap); `/api/status` 0.7.144, `stalled: None`; doctor
  integrity ok, 0 need action. **0.7.144 ships four bodies of work** (sections above):
  incremental backup, the backup drive excluded from ingestion, ingestion integrity +
  owner identity + the parked minors, and the oversized-chunk / CSS-leak / held-owner
  heal. **Fleet effects on upgrade:** a full first backup base (~1 GB here; other
  staff's FIRST backups ever), the one-shot 15-step clean-up (communities reshape),
  a windowed re-embed of over-window chunks, reflow of CSS-polluted mail and wide
  sheets. **The Windows HARDWARE QA GATE remains OPEN.**
- **Current state (2026-09-29): the four version files (+ `uv.lock`) are at
  `0.7.134`, RELEASED** — source `be855d3d`, gh-pages `315c3ef8`, plugin `b29c282`;
  index serves only `mcpbrain-0.7.134-py3-none-any.whl`, `install.ps1` 200. Full
  suite **4369 passed** under the lock AND under the fleet's resolution
  (`mcp==2.2.0`, `mcp-types==2.2.0`, `fastembed==0.8.1`, `pymupdf==1.28.2`); ruff
  clean; tenant check passed. Wheel CONTENTS asserted (`owner_context.py`, the tool
  declaration + dispatch, resources delegating to `owner_context.entries()`, both
  instruction texts naming the tool, tenant files; no gold set, no
  `tenant_people.json`). Installed from the PUBLISHED index (bootout →
  `--upgrade --reinstall-package` → clear `__pycache__` → bootstrap):
  `/api/status` 0.7.134, `stalled: None`; `doctor` integrity ok, 0 need action.
  **Called through the INSTALLED stdio server:** 28 tools, `initialize`
  instructions name `brain_owner_context`, a bare call returned all four core
  files, a named call returned `reference/systems.md`. **0.7.134 is only
  `brain_owner_context`** (section above). Transitive drift noticed:
  `sse-starlette` resolves 3.5.0 for the fleet vs 3.4.4 in the lock — only mcp's
  SSE transport uses it (mcpbrain serves stdio), and the live stdio call above ran
  on 3.5.0. **The Windows HARDWARE QA GATE remains OPEN.**
- **Current state (2026-10-14, later): the four version files (+ `uv.lock`) are at
  `0.7.143`, RELEASED** — source `74f05cf0`, gh-pages `b9129c2c`, plugin `4fcc08e`;
  index serves only `mcpbrain-0.7.143-py3-none-any.whl`; fleet resolves mcp 2.3.0 /
  fastembed 0.9.0 / google-auth 2.62.0 / pymupdf 1.28.2 / httplib2 0.32.0; full suite
  under that set **4604 passed, 0 failed** (the live-store three-axis gold gate is
  GREEN again). Installed from the index; `/api/status` 0.7.143; doctor 0 need action.
  **0.7.143 fixes the three-axis ranker** (investigation 2026-10-14; it lost to
  relevance-only, MRR 0.558 → 0.538). Two DEFECTS, not store drift: (1)
  `importance.recency_decay` scored an UNKNOWN age 0.5 — a 69-day-old document — so
  ~44k undated chunks (notes/meetings whose `captured_at`/`started_at` were never
  read, enriched digests) systematically outranked aging documents; the gate flipped
  only because the June gold answers aged past ~100 days (today's store re-run at a
  June clock reproduces the old pass). Unknown age now scores 0.0 and
  `captured_at`/`started_at` are read (~17.3k chunks rescued). ~17.6k enriched-note +
  4.3k enriched-gdrive digests stay UNDATED ON PURPOSE — dating them measured worse
  (0.547 vs 0.568); do not "fix" it. (2) `_three_axis_boost`'s decay term read a
  `_decay_factor` nothing sets and fell back to recency, so production ran recency at
  0.25 and no real decay; decay now counts only with a real factor. Defaults
  re-derived on a plateau (leave-one-set-out held): **recency 0.05, importance 0.15,
  decay 0.0** (a configured `decay_weight` > 0 logs once that it is inert). The
  decay/tier pass still does NOT read `captured_at`/`started_at` — deliberate, so
  notes get no source-date decay anchor (the salience-floor tier pass still applies).
  The gold gate and `production_search_kwargs` now use the configured weights and
  honour `importance_recall`. **Gold (30-case main set, production path): 0.602 /
  0.867** (relevance-only 0.535/0.833; before the fix 0.528/0.900 — one case lost at
  rank 10 that the over-weighted recency had rescued); older set 0.287/0.40 →
  0.361/0.45. **Main gold set grew 20 → 30** (10 owner-store multi-part cases drafted by
  Claude, owner may edit; 10 candidates rejected: 7 marketing/template emails, 3
  personnel) — `mcpbrain-tenant` `664f6b6`. Snapshots `brain.sqlite3.pre-*` and old
  `config.json.bak-*` deleted after the 13 Oct backup.
- **Earlier (2026-10-14): the four version files (+ `uv.lock`) are at
  `0.7.142`, RELEASED** — source `4b324bfb`, gh-pages `75aafa65`, plugin `32adb3d`;
  index serves only `mcpbrain-0.7.142-py3-none-any.whl`, `install.ps1` 200; fleet
  resolves mcp 2.3.0 / fastembed 0.9.0 / **google-auth 2.62.0** / pymupdf 1.28.2 /
  httplib2 0.32.0; full suite under that set **4589 passed, 1 failed** — the failure is
  `test_gold_three_axis_does_not_regress_on_production_path` (live store; fails
  identically on pre-change code). **OPEN: the three-axis recency/importance weights
  no longer beat relevance-only on today's store** (MRR 0.558 off vs 0.538 on) —
  investigate on its own; do NOT loosen that test's epsilon.
  Installed from the index; `/api/status` 0.7.142; doctor 0 need action.
  **BINDING GOLD GATE FOR THE 0.7.140 EXTRACTION/TABLE-FLOW ROLLOUT: PASSED** on the
  live store via `run_eval.py --gold`: **recall@10 0.900, MRR 0.543** (pre-rollout
  9 Oct store 0.850 / 0.439; older set 0.283/0.40 → 0.289/0.40). Gold files remapped
  through `reflow_map` id 434285 and committed to `mcpbrain-tenant` (`aa241dd`).
  **0.7.142 = fixed-depth fusion.** Root cause found while running that gate: RRF
  ordering depended on the CALLER'S `limit` (each ranker fetched `limit*2`, and
  0.7.140's collapse fetched `limit*6`) — deeper lists let "moderate in both rankers"
  beat "top in one", so 0.7.140's collapse pushed two gold answers out of the top 10
  (recall 0.85 → 0.80) and a document's rank changed with how many results were asked
  for. Now `retrieval.FUSION_DEPTH = 100` per ranker (`max(FUSION_DEPTH, limit*2)`),
  `collapse_documents` is a PURE POST-FILTER (keep first hit per document, then cut —
  can only promote, never reorder), and the digest rule is WHOLE-POOL: an
  `enriched-<cluster>` digest is dropped whenever any raw sibling of its cluster is in
  the fixed pool (synthetic text is never the citable source), applied before the
  content-hash dedupe (measured: after it scored 0.536/0.85). The 0.7.140
  limit-derived digest horizon ("M1") is GONE — kept, it left digests in 18 of 20 main
  top-10s and scored 0.460/0.80. CRAG merge now dedupes digests across both sides
  before collapsing and cutting; `hybrid_search` and `/api/recall` clamp `limit` ≥ 1
  (a negative limit used to return the whole pool). Pinned by prefix-stability tests
  (top-5 ⊂ top-10 ⊂ top-20, collapse on/off, digests included) that FAIL on 0.7.141.
  Latency p95 468 ms vs 404 ms (1.16×, gate 1.25×). The daemon's distance KNN also runs
  at FUSION_DEPTH (two depth-100 KNNs per recall; within the gate).
  **Rollout closure:** both attended reflow drains done (11,510 + 5,268 owners);
  39,691 queued Drive `remove` events from a confirmed shared-drive clean-up were
  cleared by an attended pass with the daemon booted out (2 min 13 s; 226 files had
  content; snapshot `brain.sqlite3.pre-remove-drain-*`) — at the default
  `sync_work_limit` they would have taken weeks behind shared-drive upserts. The
  temporary local `sync_work_limit` 1000 / `tuning.cycle_budget_s` 240 were REVERTED
  (backup `config.json.bak-pre-revert-*`). Leftover: 9 owners failing every attempt
  (7 OCR-empty PDFs, 2 Gmail attachments the lineage guard refuses) — they give up and
  keep their old chunks. 20 draft gold candidates still await owner queries in
  `mcpbrain-tenant/eval/candidates-2026-10.yaml`.
  **The Windows HARDWARE QA GATE remains OPEN.**
- **Earlier (2026-10-12): the four version files (+ `uv.lock`) are at
  `0.7.141`, RELEASED** — source `7c0dc234`, gh-pages `acebf6d5`, plugin `9a4db87`;
  index serves only `mcpbrain-0.7.141-py3-none-any.whl`, `install.ps1` 200; fleet
  resolves mcp 2.3.0 / fastembed 0.9.0 / google-auth 2.61.0 / pymupdf 1.28.2 /
  httplib2 0.32.0 and the full suite passed under exactly that set (**4575 passed**).
  Installed from the index (bootout → reinstall → clear `__pycache__` → bootstrap):
  `/api/status` 0.7.141, doctor 0 need action.
  **LIVE INCIDENT this fixes (2026-10-09 → 10-12): a transient network failure at
  daemon start disabled Gmail/Drive/Calendar sync, backups AND (via the backup gate)
  the reflow for the WHOLE process — three days, one log line each, while doctor said
  "Google Verified".** The trigger was the attended reflow drain's restart on an iPhone
  hotspot (flaky DNS; Errno 49 during the drain). `ensure_services`,
  `_backup_from_config` and the org-config merge treated ANY error as "no
  credentials". Now: classified via `reflow_handler._is_transient` (EADDRNOTAVAIL
  added); transient → `_GoogleBackoff` retry 60 s doubling to 900 s (backup/org land
  at the next loop iteration), visible as `google_unavailable` in `/api/status` +
  a doctor ⚠️; permanent (no token / invalid_grant / no scope) behaves exactly as
  before. **Review found that retrying created a worse hole — four fix rounds, each
  re-reviewed:** a login-time boot without network on an EMPTY store (reinstall
  recovery) skipped the restore, then sync refilled the store and backup rotated out
  every good snapshot. Final design, **"hold, don't overwrite"**: a transiently skipped
  restore writes `restore_pending.json`; while set, sync, content passes, baseline
  bootstrap (doctor's `_repair_baseline` included) and backups do NOT run and
  store-writing routed tools are refused (409) — the store stays empty; the loop
  probes Drive and, when reachable, restarts (watchdog budget) into the ordinary
  empty-store restore. **No path ever overwrites a store that has content.** EVERY
  restore (start-up, wizard `/api/backup/auto`, CLI) now goes through
  `backup.swap_in_store`: decrypt to a staging file, then inside a gate (control API
  503 + `Store.restoring_gate`) `wal_checkpoint(TRUNCATE)` must report busy==0, then
  `os.replace` — the old `shutil.copy2` over a live file was the 2026-09-10 corruption
  class (reproduced in review). **`mcpbrain restore` (CLI) now REFUSES while the
  daemon runs** (raw TCP probe of `control_port`; `--force` does not bypass): a
  daemon connection writing across the swap silently rolled the restored DB back
  (reproduced). Stop it with `launchctl bootout`, restore, then `bootstrap`.
  `prune_snapshots` skips the prune when the newest snapshot is < 50% of an older one
  (`prune_held` in status/doctor). **Also learned:** a big Drive clean-up arrives as
  tens of thousands of `remove` events (39k distinct here, ~1% touching stored files);
  at the default `sync_work_limit` 50 they starve the reflow rows behind them. The
  local config was raised to 1000 to drain them (backup `config.json.bak-worklimit-*`;
  revert after). **Open:** the 0.7.140 reflow backlog (5,239 queued) resumes behind
  those removes; binding gold check at backlog 0 still to run; the three-axis-vs-
  relevance gold test passed this time (it failed on 0.7.140's run — live-data drift).
  **The Windows HARDWARE QA GATE remains OPEN** (the CLI restore refusal message is
  macOS-only).
- **Earlier (2026-10-08): the four version files (+ `uv.lock`) are at
  `0.7.140`, RELEASED** — source `0edca490`, gh-pages `6181bfac`, plugin `34c291c`;
  index serves only `mcpbrain-0.7.140-py3-none-any.whl`, `install.ps1` 200. Fleet
  resolves mcp/mcp-types 2.3.0, **fastembed 0.9.0** (drifted from 0.8.1 — embeddings
  verified BIT-IDENTICAL to 0.8.1 on sample passages and a query, max diff 0.0),
  google-auth 2.61.0, pymupdf 1.28.2, httplib2 0.32.0; full suite under exactly that
  set **4514 passed, 1 failed** — the failure is
  `test_gold_three_axis_does_not_regress_on_production_path` against the LIVE store
  (three-axis MRR 0.439 vs relevance-only 0.446 without collapse) and it fails
  IDENTICALLY on the pre-branch code `b65bf521`: live-data drift, not this release.
  **OPEN: the three-axis weights no longer beat relevance-only on today's store** —
  investigate separately (do not loosen that test's epsilon).
  Installed from the published index (bootout → reinstall → clear `__pycache__` →
  bootstrap); `/api/status` 0.7.140; live stdio `brain_search` OK, 28 tools.
  **0.7.140 = table flow + document collapse** (spec
  `docs/superpowers/specs/2026-10-07-table-flow-and-document-collapse-design.md`),
  which fixes the extraction-fidelity gold failure (live MRR 0.548 pre-drain → 0.464
  after). **Cause:** the new block extractors keep tables in true document order, and
  a table mid-document flushed the open prose chunk, splitting related prose across
  chunks. **Fix:** `blocks.render` packs prose and table pieces in two streams (prose
  flows across tables; tables pack together within a section; a heading closes the
  table chunk; chunks ordered by first piece) → `EXTRACTION_VERSIONS` 1 → 2 for all
  six block MIMEs, i.e. **one more reflow of every Word/Google-Doc/PDF/PPTX/RTF owner
  on every install** (10,426 Drive files / 67,446 chunks here; enrichment carries
  over). Plus **one search result per document** (`hybrid_search(collapse_documents)`,
  MaxP — best chunk represents the document, `doc_hits` counts the rest, 6× fetch
  depth; Gmail grouped by MESSAGE, never thread; fleet flag
  `retrieval_collapse_documents` default ON, local False = kill switch; re-collapsed
  after the CRAG merge). Summed/bonus aggregation was measured and LOST — do not add
  it. `Store.get_chunks` batches the candidate fetch (latency on/off p95 1.04-1.05×;
  per-candidate connections had made it 1.5-1.65×). `+x<N>` cache artifacts now carry
  the same stamp guard `+s` got in 0.7.138 (`_carries_extraction_stamp`). New attended
  `bin/gold_candidates.py` drafts multi-part gold candidates into the PRIVATE tenant
  repo (inode-based guard refuses any path inside this repo — a string check was
  bypassable by case on APFS).
  **Measured before release** (fair 344-file competition set re-rendered on a store
  copy, n=20 per set, MRR / recall@10): main 0.506/0.85 live → **0.543/0.90**; ops
  0.283/0.40 → **0.315/0.40**. Dry run (250 owners): 243 carried, 7 deferred, 0
  failed, no new orphans, integrity ok, nothing published.
  **Known effects, not defects:** `unequal_lineages` / doctor's "owner(s) whose text
  differed" reads HIGH during this reflow (chunks are no longer contiguous in source
  order); 8.7% of re-rendered chunks are under 600 chars (whole small tables standing
  alone — accepted, collapse prevents flooding); injected prompt context shows one
  window per large file (collapse) instead of several; `brain_search` `distance` is
  `null` for hits the KNN window never measured; `+x1` artifacts stay in the fleet
  folder until cleaned by hand.
  **Binding gold bar CHANGED by the owner (2026-10-08):** at backlog 0, recall@10 ≥
  0.850 AND MRR no worse than the pre-drain snapshot measured the same day on the
  same harness (0.548 on 2026-10-06) by more than one rank step; no ops regression.
  The fixed 0.546 floor is retired (n=20: one rank step = 0.01-0.05). 20 draft gold
  candidates (10 Drive, 10 Gmail) await owner queries in
  `mcpbrain-tenant/eval/candidates-2026-10.yaml`.
  **The Windows HARDWARE QA GATE remains OPEN.**
- **Earlier (2026-10-06): the four version files (+ `uv.lock`) are at
  `0.7.139`, RELEASED** — source `f15ed121`, gh-pages `d8763cee`, plugin `5de829d`;
  index serves only `mcpbrain-0.7.139-py3-none-any.whl`, `install.ps1` 200. Fleet
  resolves mcp/mcp-types 2.3.0, **google-auth 2.60.0** (drifted again), fastembed
  0.8.1, pymupdf 1.28.2, httplib2 0.32.0; full suite **4464 passed** under exactly
  that set. Installed from the published index (bootout → `--reinstall --force` →
  clear `__pycache__` → bootstrap); `/api/status` 0.7.139, `stalled: None`.
  **Fixes the shared-drive cache GC starving every sync cycle.**
  `DriveFleetStorage.delete` had no permanent-refusal handling (`put_bytes` has had
  it since 0.7.128): GC lists with drive.readonly reach, finds superseded artifacts
  another install created, and drive.file refuses the delete forever. Since
  2026-10-02, 124 such artifacts were retried **11,858 times at ~3 s each**, spending
  each cycle's budget before the work queue ran — the reflow queue sat unattempted
  for long stretches (due Gmail rows untouched for an hour). Now a refused delete is
  recorded in `_PERMANENT_REFUSALS`, logged once, and later deletes of that path make
  no Drive call; transient failures still raise. Verified live: one `cannot delete`
  line per artifact, 0 repeats, 0 `failed to delete` tracebacks. The first pass after
  each restart still pays ~3 s per foreign artifact once (~6 min for 124); deleting
  them by hand in Drive removes even that. **The 27 held drive owners from 0.7.138
  were released by hand** (their `reflow_owners.at` backdated past 24 h, daemon
  booted out, integrity ok; originals saved to `reflow_held_release_backup.json` in
  the app dir) and **all converged under 0.7.138** — 4,028 chunks now carry
  `split_version` 1, which confirms the `+s` fix on the exact owners that looped.
  Reflow then: 12,963 owners done, 8 Gmail queued, 0 remaining, 0 held.
  **The Windows HARDWARE QA GATE remains OPEN.**
- **Earlier (2026-10-05, latest): the four version files (+ `uv.lock`) are at
  `0.7.138`, RELEASED** — source `66d1ce4c`, gh-pages `960b5983`, plugin `4196ecc`;
  index serves only `mcpbrain-0.7.138-py3-none-any.whl`, `install.ps1` 200. **Fleet
  drift caught: `mcp`/`mcp-types` now resolve 2.3.0 (was 2.2.0) and google-auth
  2.59.1**; full suite **4462 passed** under exactly that set (+ fastembed 0.8.1,
  pymupdf 1.28.2, httplib2 0.32.0). 2.3.0 renamed client-side result attributes to
  snake_case (`server_info`, `is_error`); mcpbrain reads none of the old names
  (grepped), and a live stdio call through the INSTALLED server returned 28 tools and a
  real `brain_search`. Installed from the published index (bootout → `--reinstall
  --force` → clear `__pycache__` → bootstrap): `/api/status` 0.7.138, `stalled: None`;
  doctor integrity ok. **Fixes a live reflow re-queue loop:** shared-drive
  `text/html` (and other chunk_text prose MIMEs) re-imported pre-`SPLIT_VERSION`
  ingest-cache artifacts under the base fingerprint, so their chunks never got
  `split_version` and the selector re-seeded them every cycle (66 of 80 queued drive
  owners, 200–750 chunks each). Prose MIMEs now get a `+s<SPLIT_VERSION>` fingerprint
  (`effective_chunker_version`, MIME set derived from drive routing); import refuses
  an unstamped `+s` artifact and publish never labels unstamped chunks `+s`; GC and
  bootstrap know the new fingerprints, and bootstrap only lets an artifact under its
  OWN MIME's current version compete for newest. **Fleet cost:** shared-drive cache
  artifacts for those MIMEs go stale and are re-extracted once per install.
  `reflow_candidates` holds an owner whose 'ordinary' outcome is <24 h old OUT OF THE
  SEED ONLY. **Review caught that the first version also hid held owners from the
  counts**, so doctor read ✅ and the end-of-backlog integrity check fired while
  owners were stuck, daily. Counting now goes through `Store.reflow_live_counts` →
  `(remaining, held)`, `remaining` INCLUDES held, the backlog is done only with
  `held == 0`, and doctor shows `⚠️ N owner(s) held: ordinary path did not converge`.
  Live right after install: 27 held, 112 queued, 12,915 of 13,054 owners done.
  **The Windows HARDWARE QA GATE remains OPEN.**
- **Earlier (2026-10-05, later): the four version files (+ `uv.lock`) are at
  `0.7.137`, RELEASED** — source `5afda50d`, plugin `f0a57cc`; index serves only
  `mcpbrain-0.7.137-py3-none-any.whl`, `install.ps1` 200; fleet resolves the same
  tested set (full suite 4440 passed under it). **Auto-update's check now counts
  time asleep too** (`_last_auto_update_wall`, max of monotonic and wall-clock
  elapsed), mirroring 0.7.136's backup fix. Auto-update persists no last-check
  record, so the first check after a restart was always due; the bug only bit a
  daemon left running across long sleeps. The other daily cadences (action_hygiene,
  communities, review, …) still count awake time — judged not worth it.
- **Earlier (2026-10-05): the four version files (+ `uv.lock`) are at `0.7.136`,
  RELEASED** — source `4ed799a1`, gh-pages `22539dca`, plugin `cb5b6ab`; index serves
  only `mcpbrain-0.7.136-py3-none-any.whl`, `install.ps1` 200; fleet resolves
  mcp 2.2.0 / fastembed 0.8.1 / pymupdf 1.28.2 / google-auth 2.58.1 / httplib2
  0.32.0 and the full suite passed under that set (4436). **The backup cadence now
  counts time asleep:** on macOS `time.monotonic()` pauses during sleep, so the
  "daily" backup needed 24 h of AWAKE time — live, a sleepy laptop went ~50 h with
  no backup attempted, which also blocked the reflow seed's 24 h wall-clock backup
  gate. `maybe_backup` now uses max(monotonic, wall-clock) elapsed (`_last_backup_wall`).
  **`auto_update` and the other daily cadences still count awake time only** — a
  sleepy laptop can lag days behind a release; worth the same fix for auto_update.
  Reflow at release: 12,914 of 13,053 owners done, final 139 queued; gave_up 6
  (genuinely unreadable files — old chunks kept).
- **Earlier (2026-10-01): the four version files (+ `uv.lock`) are at `0.7.135`,
  RELEASED** — source `51bf830d`, gh-pages `24c4c039`, plugin `808159d`; index serves
  only `mcpbrain-0.7.135-py3-none-any.whl`, `install.ps1` 200. Full suite **4431
  passed** under the lock and under the fleet's resolution (pymupdf 1.28.2, mcp
  2.2.0, fastembed 0.8.1, google-auth 2.58.1, httplib2 0.32.0). **Fixes a live
  defect found during an attended drain:** a DNS outage ("Unable to find the server
  at oauth2.googleapis.com") was classified permanent, so 2,980 queued reflow rows
  spent give-up attempts and 320 owners were stamped `gave_up`. Network-layer
  failures (httplib2 ServerNotFoundError/ProxiesUnavailableError, google-auth
  TransportError / transport-caused or retryable RefreshError, gaierror, non-cert
  SSL errors, network errnos, wrapped causes) are now transient; `bin/reflow_drain.sh
  --reset-transient-attempts --retry-gave-up` recovers the damage (daemon-stopped
  window only). The reflow was paused meanwhile via the local `reflow_enabled=false`
  kill switch (rows DEFER, no attempts spent) and re-enabled after install. 0.7.134
  was another session's release (`brain_owner_context` + the drain tool).
  Reflow at release: 9,874 of 13,043 owners done.
- **Earlier (2026-09-28, later): the four version files (+ `uv.lock`) are at
  `0.7.133`, RELEASED** — source `e3b41c09`, gh-pages `5d3f54a2`, plugin `f53988b`;
  index serves only `mcpbrain-0.7.133-py3-none-any.whl`, `install.ps1` 200. Full
  suite **4320 passed** under the lock AND under the fleet's resolution
  (`pymupdf==1.28.2`, `mcp==2.2.0`, `fastembed==0.8.1`). **pymupdf is now imported
  by name and bounded `>=1.27,<1.29`** (the `fitz` alias is deprecated; a guard
  test fails on any `fitz` import). Also: every deferred per-unit review minor that
  does not change chunk/render/extraction output was fixed; the 14 that would are
  recorded in the spec's "Known limitations" with the version bump that fixes each
  (do NOT fix those mid-rollout — they would churn already-reflowed owners);
  consecutive transient reflow defers are bounded at 12; `backup_state.json` is
  written atomically. Installed from the published index; `/api/status` 0.7.133,
  reflow resumed after the restart (89 carried, 0 halted). **Gold: interim run
  (≈80 of 12,968 owners reflowed) 0.850 / 0.577; both gold files now carry a
  `# remap-gold` watermark (id 57), so the binding run at backlog 0 is
  `remap-gold <file> --write` WITHOUT `--from-start`, then `run_eval.py --gold`,
  then copy the files to `mcpbrain-tenant/eval/`.** Reflow backlog ≈4 days at
  ~130 owners/hour.
- **Earlier (2026-09-28): the four version files (+ `uv.lock`) were at `0.7.132`,
  RELEASED** — source `950b8bd9`, gh-pages `105058ed`, plugin `a443263`; the index
  serves only `mcpbrain-0.7.132-py3-none-any.whl`, `install.ps1` 200. Full suite
  **4268 passed**, ruff clean, tenant check passed. Fleet resolution:
  `mcpbrain==0.7.132`, `mcp==2.2.0`, `fastembed==0.8.1`, **`pymupdf==1.28.2`** —
  the lock pins pymupdf 1.27.2.3, so the new PDF extractor had never run on what
  the fleet gets; full suite re-run under `uv run --with pymupdf==1.28.2 --with
  mcp==2.2.0 --with fastembed==0.8.1`: 4268 passed. **pymupdf 1.28 deprecates the
  `fitz` import name the extractors use** — works today, will break in a future
  pymupdf; switch to `import pymupdf` and bound the dependency before it bites.
  Wheel CONTENTS asserted (blocks/rtf/reflow_handler present, `sort=True`,
  `apply_reflow`, `sweep_changed_chunks`, `SPLIT_VERSION = 1`, tenant files; no
  gold set, no `tenant_people.json`). Installed on this machine from the PUBLISHED
  index (bootout → `--reinstall-package` → clear `__pycache__` → bootstrap);
  `/api/status` reports `0.7.132`, not stalled, 0 watchdog exits.
  **Pre-release dry runs on store copies** (`bin/reflow_dryrun.py`): #2 FAILED the
  orphan gate and exposed real defects that only a real store has — Gmail and
  calendar owners carrying legacy duplicate/tail rows (a pre-split `cal-<eid>` row
  beside `cal-<eid>-0/1`; Gmail bodies with 40–60 never-deleted legacy tail
  chunks) were misread as "source changed" and sent down the destructive ordinary
  path. Fixed (Gmail always carries; calendar/anarlog use bidirectional
  containment), then #3 (400 owners) and #4 (250, final code) passed: 0 failures,
  0 source-changed, no new orphans, fk 0, integrity ok; #3 chunks 2,081 carried /
  488 uncovered (genuine new extraction) / 498 inherited-unenriched; gold 0.850 /
  0.577 unchanged. `apply_reflow` p95 ≤ 78 ms; extraction p95 ~6 s, one OCR PDF at
  288 s (under `STALL_S` 1800, so no watchdog loop). **The live store already holds
  pre-existing dangling references** (e.g. 27,545 `entity_observations.source`,
  7,114 `recall_feedback`, 5,997 `actions`, 449 relations — many are message ids,
  not doc ids), which is why the dry-run gate is on NEW orphans.
- **Extraction fidelity (2026-09-24 spec) — RELEASED in 0.7.132.**
  Spec `docs/superpowers/specs/2026-09-24-extraction-fidelity-design.md`. PDF,
  DOCX, PPTX, RTF, Google Docs and Slides are now extracted as structured blocks
  (headings, paragraphs, tables, slide notes) and rendered with a
  `heading_trail`; long paragraphs split at sentence seams (`chunking.SPLIT_VERSION
  = 1`, prose budget `prose_max_chars()` = 1800; `CHUNKER_VERSION` stays **3**).
  Chunks stamp `split_version`, `extraction_version` (per MIME,
  `sync/blocks.EXTRACTION_VERSIONS`) and `heading_trail`.
  **The reflow re-chunks ~7,000 already-enriched owners on EVERY install**, in
  place: `reflow.plan` + `Store.apply_reflow` carry enrichment and remap every
  `_REFLOW_REF_COLUMNS` reference simultaneously in one transaction, logged in
  `reflow_map`; an orphan reference raises `ReflowOrphanError`, rolls back and
  HALTS the reflow (`reflow:halted`; clear with `bin/reflow.py resume --yes`
  after investigating). Gates: kill switch `reflow_enabled` (fleet-flippable),
  seeds only with a backup in the last 24 h, 200-item window, ≤10 items / 15 s
  per cycle, only the sources this install can work
  (`reflow.workable_reflow_sources`). Visible in doctor (`Reflow` line),
  `/api/status` and the dashboard — a gated seed shows BLOCKED, never idle.
  **New schema:** `entity_relations.contrib_doc_id` (the pre-remap id, so org
  contribution's `source_ref` does not change under a remap — otherwise one
  document would count as two corroborating sources), `enrich_payloads.covers`
  (a payload publishes to the shared-drive cache only when it covers every
  non-cold chunk), `reflow_owners.outcome`, `reflow_map`.
  **Gold:** `bin/tenant.py remap-gold <file> [--from-start] --write` repoints gold
  ids through `reflow_map` and records a `# remap-gold: reflow_map applied through
  id N` watermark; `--from-start` only for a file that predates the reflow.
  **Two attended scripts:** `bin/reflow_dryrun.py` (store COPY only, never
  publishes; the pre-release gate) and `bin/reflow.py status|resume`.
  **Rollout procedure: `docs/RELEASE-RUNBOOK.md` §8** — dry run on a VACUUM INTO
  copy (no new orphans, integrity ok), then after release on backlog 0:
  integrity ok, remap-gold, gold gate recall@10 ≥ 0.850 and MRR ≥ 0.546.
  Also in this work: Drive contributions are now labelled `source_kind "drive"`
  (were "unknown"; labelling only — the meeting guard is the only reader).

- **Current state (2026-09-10): the four version files (+ `uv.lock`) are at `0.7.128`,
  RELEASED** — source `2b806ee`, gh-pages `0cdedcb`, plugin `ee26349`; the published index
  serves only `mcpbrain-0.7.128-py3-none-any.whl` and `install.ps1` is live (200). Full
  suite **3692 passed**, ruff clean, tenant check passed. Fleet resolution verified against
  the published index: `mcpbrain==0.7.128`, `mcp==2.2.0`, `fastembed==0.8.0`. Wheel CONTENTS
  asserted: `log_cap.py` present, `doctor` carrying `integrity_line` AND
  `PRAGMA integrity_check` AND no `PRAGMA quick_check`, `store` carrying
  `GROUP BY owner_id`, `fleet_storage` carrying `is_permanent_write_refusal`, tenant files
  present, no gold set. **Verified against the RUNNING process:** `/api/status` reports
  `0.7.128`, `stalled: None`, 0 watchdog exits, and `doctor` shows
  `✅ Integrity integrity_check ok`. Installed from the PUBLISHED index (not the working
  tree) using **`bootout` → `uv tool install --reinstall --force` → clear `__pycache__` →
  `bootstrap`** — all three install traps below apply and every one of them bit during this
  session's work.
  **0.7.128 ships the chunker repair's fixes plus the two silent-failure gaps it exposed**
  — the `oid`/`rowid` grouping bug (a 17x Drive over-fetch), `--limit 0` crashing, the
  permanent-403 retry loop, the total absence of launchd log rotation,
  `doctor`'s missing `integrity_check`, and `bin/stamp_audited_prose.py`. Detail below.
  **Two things it does NOT fix, both open:** the MRR drift (0.601 on 2026-08-31 → 0.546
  now, pre-existing and unexplained — see the repair entry), and the Windows hardware QA
  gate.
- **Chunker repair COMPLETE (2026-09-10), RELEASED in 0.7.128.** The 60,767-item
  "Items awaiting re-chunk" backlog is down to **7** (files deleted upstream that can
  never be re-fetched), and oversize chunks from **3,617 → 564**.
  **The backlog was never 60,767 items — that number was a BUG.** `stale_chunker_ids` did
  `SELECT ... AS oid ... GROUP BY oid`, and **`oid` is a built-in SQLite alias for
  `rowid`**, resolved BEFORE the output alias — so the GROUP BY was inert and every chunk
  formed its own group. Verified: `GROUP BY oid` → 49,526 rows, any other alias → 3,019,
  `SELECT oid=rowid` → true. Since `repair.py` fetches one item per entry, **a 16-chunk
  spreadsheet was re-fetched 16 times**: a 17x over-fetch of the Google APIs. The real
  scope was **3,180 items**. Fixed (alias → `owner_id`) with regression tests on the
  file_id and thread_id branches. `--limit 0` ("no limit for any phase") also crashed with
  a TypeError, so the one flag meant for sweeping a whole backlog never worked.
  **What was actually stale, and what was deliberately NOT touched.** v2→v3 changed table
  rendering ONLY (schema-enriched row sentences replacing the fixed-width markdown grid);
  `chunk_text` is unchanged, so **v2 PROSE is byte-identical at v3** and re-fetching it
  would burn quota for nothing — `stale_chunker_ids`' two version floors already avoid
  that. Of 117,022 stale chunks: 55,638 v2 tables (categorically old rendering, **zero of
  them enriched** — the salience gate cold-marks tabular content, so re-fetching cost no
  extraction work), 519 oversize v0 prose (provable content loss), and 60,865 v0 prose with
  **no detectable defect** — all three v1→v2 criteria inapplicable (0 content-free, not
  oversize, not tabular). Re-fetching that last group would have discarded enrichment on
  ~60,500 chunks to re-derive text that is not broken, so it was **stamped, not re-fetched**
  (`bin/stamp_audited_prose.py`, 60,920 chunks). The stamp records
  `chunker_upgraded_from` + `chunker_audited` alongside `chunker_version`, so the set stays
  findable: a bare version stamp would have asserted these came from the current chunker and
  made a future prose fix skip them forever. **A detector I invented for "character-split
  tables" was WRONG and its conclusion discarded** — validated against known-good v3 tables
  it false-positived 93%, because the redesign made row *sentences* correct and I had
  assumed grid-shaped meant correct. The numbers above come from categorical facts
  (version + subtype), not a proxy.
  **Gold gate: recall@10 0.850 held; MRR 0.517 → 0.546 (+0.029).** Measured on the same
  harness against the pre-repair snapshot, so this is a true before/after, not a guess.
  **MRR 0.546 is 0.004 UNDER the documented 0.550 floor — and that shortfall is
  PRE-EXISTING, not caused by this work**: the store measured 0.525 before any of today's
  changes and 0.517 immediately pre-reingest. It was last recorded at 0.601 on 2026-08-31,
  so **MRR has drifted ~0.06-0.08 over ten days independently of this repair** — that is a
  separate open question, and the repair moved the number UP toward the floor, not away.
  An interim gold run mid-repair read 0.517 and looked like a regression; it was measuring
  a half-migrated store (45,901 re-chunked chunks with no vectors yet). **The repair is
  two-phase — `reingest-stale` then `embed-pending` — and a gold number taken between them
  is meaningless.**
  **Also fixed in this pass** (both source-only, unreleased): the `fleet_storage`
  permanent-403 loop (78 Drive files, 98,964 tracebacks, 658 MB log — a scope mismatch where
  `_find_child` lists with `drive.readonly` reach and discovers artifacts `drive.file` can
  never update; now absorbed and reported once per path) and the **complete absence of
  launchd log rotation** (`mcpbrain/log_cap.py`, hourly, truncates in place keeping the tail
  — never rename, launchd holds the file open with O_APPEND). Verified live: 0 tracebacks in
  90 s where the same window had produced ~2 MB.
- **Current state (2026-09-09): the four version files (+ `uv.lock`) are at `0.7.126`,
  RELEASED** — source `5cc390d`, dist `1c9795e`, plugin `0e4ff5d`; the published index
  serves only `mcpbrain-0.7.126-py3-none-any.whl` and `install.ps1` is live (200). Full
  suite **3662 passed**, ruff clean. Fleet resolution verified against the published
  index: `mcpbrain==0.7.126`, `mcp==2.2.0`, `fastembed==0.8.0`. Wheel CONTENTS asserted:
  tenant files present, `doctor` carrying the multi-client remedy, `tenant.py` carrying
  `_gh_repo_probe`, and **no gold set**. This machine updated and verified against the
  RUNNING process — `/api/status` reports `0.7.126` (use `launchctl kickstart -k`, never
  stop/start: see the KeepAlive race below).
  **DONE 2026-09-09 — `mcpbrain-dist` is retired; the wheel index is now the
  `gh-pages` orphan branch of THIS repo**, served at
  `https://centrepoint-church.github.io/mcpbrain/simple/`. Orphan, so wheels never
  enter `main`'s history or a source checkout. Publishing goes through a worktree
  (`git worktree add ~/GitHub/mcpbrain-pages gh-pages`), which leaves
  `bin/release.py --dist <dir>` unchanged — it only ever wrote to a directory. The
  old repo is **archived, not deleted** (read-only, and its Pages site still
  answers), so there is a fallback if something was missed.
  **This was safe ONLY because there was exactly one install.** An install
  auto-updates from the URL baked into ITS OWN installed wheel, so moving a live
  `index_url` means publishing the new URL via the OLD index and keeping that alive
  until every machine reports the new version — anything missing the window stops
  updating silently and says nothing. **If a second machine ever exists, do not move
  this URL casually.** Warning written into both `RELEASE-RUNBOOK.md` §1b and
  `DISTRIBUTION.md`.
  Verified end to end, not just published: new index serves `0.7.127` only,
  `install.ps1` 200, `uv pip compile` against it resolves `mcpbrain==0.7.127` /
  `mcp==2.2.0` / `fastembed==0.8.0`, this machine reinstalled FROM the new index
  reports `0.7.127` on `/api/status`, and `mcpbrain update` resolves against the new
  URL ("Already up to date").
    **RESEARCHED 2026-09-09 — the four-repo topology, settled against the actual docs
  rather than assumption.** `mcpbrain-plugin` **must stay a separate PRIVATE repo**:
  claude.ai organization-settings distribution *requires* the marketplace repository
  to be private or internal (org sync reads it via the Claude GitHub App and packages
  the plugin per user, so nobody needs access to it). Folding it into the public
  source repo would break distribution — an earlier suggestion here to do exactly
  that was WRONG. The current shape, plugin files inside the marketplace repo
  referenced as `"source": "./"`, is what the docs recommend. The old fear about a
  top-level `bin/` was also unfounded: a repo-root `bin/` "is not touched by Claude
  Code", only a *plugin's* own `bin/` is restricted — moot now, but do not
  re-litigate it. `mcpbrain-dist` genuinely IS eliminable (Pages publishes from any
  branch, root or `/docs`, so a `gh-pages` orphan branch here would serve the index;
  limits are irrelevant at 912 KB against a 1 GB ceiling) — **not done**, because
  installs auto-update from the URL baked into their OWN installed wheel, so moving
  it means shipping the new URL via the old index and keeping the old index alive
  until the fleet rolls over, with a silent failure mode for anything that misses
  the window. `mcpbrain-tenant` stays: secrets, public source. **Do not merge tenant
  into plugin** — org sync gives an external GitHub App read access to that repo.
  **Users install the plugin from the app catalogue** (Customize → Plugins → Browse
  plugins → filter by org → Install), NOT via `claude plugin marketplace add`. The
  docs said the latter for months and it cannot work for a private marketplace:
  each person would need git credentials (GitHub shorthand clones over SSH by
  default), and background refreshes disable credential helpers, silently pinning
  them to whatever they first cloned. Three separate checks pinned the wrong command
  (`test_install_docs_single_source`, `test_plugin_assets`, and `tenant._check_install_surface`);
  all three now assert the ORG NAME appears instead — that is what a user filters
  the catalogue by, and what a fork must change — plus a guard that fails if anyone
  reintroduces the command as an instruction.
  **A minimal fork is now ONE repo plus a private home for the OAuth client.** The
  three `marketplace_*` fields were REQUIRED, which forced an org wanting no plugin
  distribution to invent values and create a repo; they are optional now
  (all-three-or-none — a partially filled marketplace is a typo and is rejected),
  and `_check_install_surface` skips when none is configured. Verified end-to-end:
  a fork tree with blank fleet/escrow/index/marketplace passes `check_offline`.
  `docs/FORKING.md` §0 now maps what you need against what you want.
  **0.7.126 is the post-0.7.125 fix set** — the two defects found by running the commands
  rather than trusting the tests (`doctor`'s Desktop-only remedy; `tenant check --online`
  failing permanently on the correct configuration), the gold-set removal, the ruff pin,
  and the consent-screen confirmation.
  **Superseded: 0.7.125 was the tenant profile itself** — source `03461cf`, dist
  `e716a0b`, plugin `77867d2`. Full
  suite **3654 passed**, ruff clean. Fleet resolution verified against the published
  index: `mcpbrain==0.7.125`, `mcp==2.2.0` (inside the `>=2.0,<3` pin), `fastembed==0.8.0`.
  Wheel CONTENTS asserted, not just the build: `tenant.py`/`tenant.json`/
  `google_oauth_client.json` present, `org_defaults.py` absent, `enrich_prompt.md` carrying
  the neutral cast and no real names, `update.py` carrying no hardcoded index URL.
  **0.7.125 is the tenant profile** — all 13 plan tasks, plus four things done on top:
  **(1) `Centrepoint-Church/mcpbrain-tenant` now EXISTS** (private, commit `695b46f`). Until
  2026-09-09 it was only the plan's local stand-in — a plain folder, no git, no remote — so
  the OAuth client lived in two untracked places on one machine. It now holds
  `google_oauth_client.json` + a reference `tenant.json` + a README covering the
  rotation cost. **A fresh checkout has no OAuth client until
  `python bin/tenant.py use ../mcpbrain-tenant`; `bin/release.py` refuses to build without it.**
  **(2) The ruff backlog is cleared, 86 → 0.** It was PRE-EXISTING, not from the tenant
  work (86 at the pre-tenant commit; none in a file that plan touched) and had accumulated
  silently despite past releases recording "ruff clean" — most likely ruff version drift,
  since `pyproject.toml` pins only `ruff>=0.8` and the toolchain now resolves **0.15.16**.
  `E401` joined the ignore list (`import gzip, json` in a test helper is the same
  compaction instinct as the already-ignored `E701`/`E702`); `F401`/`F541` auto-fixed;
  the 30 `F841` fixed by hand-classified rule and **NOT** `--unsafe-fixes`, which can drop
  the whole statement — where the RHS is a call the test needs for its side effect
  (`s.record_finding(...)`, 19 of them in `test_review_apply.py`) only the binding was
  removed. **Pin `ruff` if "ruff clean" is meant to stay a meaningful release gate.**
  **(3) A flaky test de-flaked**, found by this release's own full-suite run.
  `test_drive_sync.py::test_reingest_files_with_workers_uses_a_fresh_service_per_worker_thread`
  asserted `1 < len(built)` — that `ThreadPoolExecutor(max_workers=3)` spawns more than one
  thread for 8 trivial tasks. **CPython does not promise that**: `_adjust_thread_count`
  checks `_idle_semaphore` and reuses an idle thread rather than spawning, so under xdist
  load all 8 can legitimately run on one thread. A single-threaded run is evidence of no
  overlap, not of a shared service. Now asserts the real invariant — no service instance
  touched by two threads — which is deterministic. Passed 5/5 isolated, 3/3 under xdist.
  **(4) `docs/FORKING.md` gained the step it was missing.** A full fork dry-run (whole tree
  archived out, synthetic Northgate Trust profile, own OAuth client) reached a green
  `check_offline` — but only after hand-editing **five install-surface files** step 4 never
  mentioned (`marketplace.json`, `plugin.json`, `install.ps1`, `commands/install.md`,
  `INSTALL.md`). The checker caught each one, but the doc now names them up front.
  **HISTORY REWRITTEN 2026-09-09 — the OAuth client is gone from every commit, so a
  fork no longer carries it forward.** `git filter-repo --invert-paths --path
  mcpbrain/google_oauth_client.json`, force-pushed to `main`. Verified on a FRESH
  CLONE (which is what a fork gets): 0 blobs of the real client file, the only
  surviving `GOCSPX-` string in all 1,410 commits is the `GOCSPX-fake` test fixture,
  and the old adding commit does not exist. **`gh-pages` was byte-identical and
  untouched** (orphan branch, never held the file), so the published wheel index and
  every install were unaffected — only `main` was force-pushed. Conditions were
  ideal and will not be again: 0 forks, 0 stars, 0 watchers, 1 install.
  **A history rewrite invalidates every commit SHA cited as evidence.** This file
  cites 18; `filter-repo`'s `commit-map` was used to remap all 17 that moved (the
  18th, `fb03f1b`, predates the client file and is unchanged), and each was
  spot-checked to still name the same commit — e.g. the 0.7.126 release SHA still
  resolves to "chore(release): bump to 0.7.126". **Any future rewrite must do the
  same remap, or this file's entire evidence trail silently dangles.**
  **What this does NOT do, and the decision behind it:** the secret was public for
  ~3 months, and **GitHub still serves it at the old commit SHA** — verified
  immediately after the push: `contents/...?ref=2714ae1` still returns the file, and
  that commit still resolves through the API. Unreferenced objects stay reachable
  until GitHub GCs them; ask GitHub Support to purge the cached views to close that.
  A rewrite stops PROPAGATION; it cannot un-publish. **Josh decided (2026-09-09) to
  keep the current secret rather than rotate**, on the basis that nobody else has it
  yet — a judgement, not a verified fact. It is defensible because the consent screen
  is **Internal**: a stranger holding the secret still cannot obtain a token for any
  account outside the Centrepoint Workspace, so the live exposure is quota and
  branding, not data. **Rotation remains the only thing that makes the old copy
  worthless, and it now costs ONE re-consent (a single install), not a fleet event —
  the reason it kept being deferred no longer applies.**
    **The BIGGER public-repo exposure was not the secret — it was the gold eval set
  (found and removed 2026-09-09).** `tests/eval/golden_retrieval_set.yaml` (30 cases)
  and `..._mcpbrain_candidate.yaml` (20) carried real Centrepoint content in a PUBLIC
  repo since 2026-06-16: `notes:` fields naming staff tied to **employment
  agreements**, a **2018 EOY performance review**, and **WWCC / Safer-Churches
  training status**, plus queries mapping campuses, Miracle Offering, Singleton
  tithes, Byford Lotterywest scenarios, the ACC grievance procedure and a Safer
  Church audit. The documents themselves were never reachable (chunk ids are opaque
  pointers into one Google account) — the descriptions were.
  **The tenant-literal guard could not have caught this, by design:** the spec
  excludes `tests/` as "fixtures and history", which is correct for a `slugify`
  assertion and wrong for a curated corpus about real people. **If anything else
  real ever lands under `tests/`, nothing will flag it — the exclusion is a
  deliberate blind spot, so treat `tests/eval/` as data, not fixtures.**
  Fixed by treating a gold set as what it is: **tenant data.** Its chunk ids point
  into one organisation's own store, so a fork cannot use another's. Both files now
  live in `mcpbrain-tenant/eval/` and take exactly the OAuth client's path — copied
  in by `bin/tenant.py use`, gitignored here. `use_profile` gained
  (source → destination) mapping and creates missing parents. Verified both
  directions: present → the gold gate runs (8 passed against the live store);
  absent → it skips honestly (`no gold cases file found`), which is what a fork gets.
  **Same history caveat as the secret: removal is from HEAD only.** Unlike the
  secret there is no rotation equivalent — the content is the content. It has been
  public ~3 months and any clone or fork already has it.
  **`ruff` is now PINNED `>=0.15,<0.16`.** It was `>=0.8`, which resolved to 0.15.16,
  and each release adds rules to the default set — that is how a gate recorded as
  "ruff clean" at one release silently reached 86 errors by the next with nothing to
  say when it happened. An unpinned linter is a gate that redefines itself. Bump it
  deliberately and fix the new findings in that same commit.
  **Two defects in 0.7.125's own output, found by RUNNING the commands rather than
  trusting the tests, fixed on `main` for the next release:** `doctor`'s
  version-drift remedy said only "restart Claude Desktop", but a live MCP server
  belongs to whichever client spawned it and two of five stale servers here were
  `claude` CLI sessions 6-7 days old that no Desktop restart can touch; and
  `tenant check --online` exited 1 permanently on the CORRECT configuration,
  because it probed the deliberately-private `mcpbrain-plugin` anonymously and a
  private repo 404s exactly as a nonexistent one does — it now asks `gh` first, so
  a definitively-missing repo still fails while "cannot tell" degrades to a note.
    **RESOLVED 2026-09-09 — the OAuth consent screen IS Internal** (confirmed by Josh in
  the GCP console; it had never been recorded anywhere before, only *asked for* by
  `RELEASE-RUNBOOK.md` §3 and left as an unticked checkbox in the 2026-06-15 plan).
  **What that settles:** the client secret is still in this PUBLIC repo's git history —
  `git rm --cached` removed it from HEAD only, and `git show <old>:mcpbrain/google_oauth_client.json`
  still returns it — but with an Internal screen **only `@centrepoint.church` Workspace
  accounts can complete consent**, so a stranger holding the secret cannot obtain a token
  for their own account. The residual exposure is quota consumption and the app name on a
  consent screen, not data access and not a phishing primitive. **This is why the repo can
  stay PUBLIC**, which the fork model requires anyway — an earlier follow-up here suggested
  "consider making the source repo private"; that was the wrong instinct and is withdrawn.
  **Rotating the secret is therefore OPTIONAL, and deliberately NOT done** (Josh's call,
  2026-09-09). It stays available as the clean remedy if the screen is ever switched to
  External or the client is otherwise abused; the cost is unchanged — on Google,
  regenerating an installed-app secret invalidates existing refresh tokens, i.e. a
  fleet-wide re-consent event for every user. **If anyone ever flips this project to
  External, rotate FIRST.**
- **Superseded (kept for the detail): the tenant-profile plan as of 2026-09-08 was
  IMPLEMENTED and COMMITTED to `main`, NOT released** — version files unchanged, per the plan's
  own Global Constraints. `docs/superpowers/plans/2026-09-02-tenant-profile.md` /
  `docs/superpowers/specs/2026-09-02-tenant-profile-design.md`. `mcpbrain/tenant.py`
  replaces `org_defaults.py`; every fleet/escrow/index call site now degrades to
  `None`/disabled rather than falling back to Centrepoint's infrastructure when
  unconfigured; the OAuth client is out of git (`git rm --cached`, still on disk,
  gitignored); `bin/tenant.py use`/`check`/`check --online` and a `bin/release.py`
  pre/post-build gate exist; the wizard names its tenant from `/api/config` instead
  of hardcoding "Centrepoint"; every shipped prompt/routine/source-comment example
  naming a real Centrepoint/ACC person now uses the neutral fictional cast (Dana
  Okafor, Marcus Reyes, Priya Anand, Rina T; Northgate Trust, Southbank Community
  Trust, The Lantern Co, Harbourview Arena, NCF/NCFI).
  **Task 11's A/B gate (attended, 2026-09-08) is DONE — result: PASS, no
  regression.** 3 real units claimed from the live queue (one heavily exercising
  the exact "Ps Marcus Reyes"/honorific-stripping case the old prompt's example
  was built around, one a genuine `waiting_on` scenario, one mostly generic/
  low-signal content), each extracted twice — once following the rules the live
  daemon actually served (pre-rewrite, confirmed unmodified by this session's
  working-tree changes) and once following the current committed
  `enrich_prompt.md` (post-rewrite) — and diffed with `bin/enrich_ab.py`'s own
  `score_pair`/`score` functions. **`entities_lost: []`, `org_lost: []`,
  `role_lost: []` across all 3 units — zero losses.** The two rule texts were
  diffed line-by-line first and confirmed to differ in EXACTLY the four
  illustrative-example substitutions Task 10 made (the `waiting_on` example, two
  naming-stripping examples, the `org_move` example) and nothing else, so this
  gate is a clean test of whether a fictional example generalizes as well as one
  built from a real name that happens to appear in the data — it does. All 3
  units' post-rewrite extractions were pushed for real via `brain_enrich_push`,
  genuinely advancing the backlog (601 → 598 pending) rather than being a
  throwaway test. **Note on `bin/enrich_ab.py`'s CLI (`prep`/`score`):** its
  `prep()` function does NOT vary the prompt at all — it was built for the
  unrelated, already-completed 0.7.120 packing-budget experiment (full vs.
  per-unit-scoped `known_people` context) and requires a `--full-context`
  snapshot file that was never committed and no longer exists. It was not usable
  for this gate as originally assumed by the plan; `score()`/`score_pair()` were
  reused directly against hand-constructed extraction pairs instead. A future
  session wanting to re-run a prompt-content A/B should do the same, not assume
  `prep` fits.
  **Task 12 (tenant-literal guard) has a known pre-existing condition to handle
  when dispatched:** `mcpbrain/tenant.py` and `mcpbrain/fleet_storage.py:358`
  carry real "Centrepoint" mentions in docstrings describing the actual
  historical `org_defaults` bug this plan fixed — correctly outside Task 10's
  scope, but not on Task 12's `_ALLOWED` exemption list either, so its guard test
  will fail on them until those two docstrings are rewritten to drop the literal.
  **Parked, not fixed:** `tenant check --online`'s marketplace-reachability check
  will report a "problem" (and cause a hard `--online` failure) for every
  correctly-configured tenant, since the plan's own design recommends the plugin
  mirror repo be private — this is baked into the plan's own verbatim spec, not
  a Task 6 defect. Needs a caveat in Task 13's `docs/FORKING.md`, and possibly a
  design fix at some point (not scheduled).
  **Tasks 12-13 complete (2026-09-08):** Task 12 shipped the permanent tenant-literal
  guard test (`tests/test_no_tenant_literals.py`, `043c984`), including rewriting the
  two pre-existing `mcpbrain/tenant.py` / `mcpbrain/fleet_storage.py:358` docstrings
  flagged above so they no longer trip it. Task 13 shipped `docs/FORKING.md` (the
  one-time fork setup runbook, including the `tenant check --online` marketplace-
  reachability caveat parked above), corrected `docs/DISTRIBUTION.md`'s stale
  `DEFAULT_INDEX_URL`/`CHANGE-ME.github.io` step to point at the tenant profile,
  added the tenant-check gate to `docs/RELEASE-RUNBOOK.md` §1, pointed `README.md`
  at the fork path, and added the `mcpbrain-tenant` repo row above. The tenant-profile
  plan (Tasks 1-13) is now fully implemented and committed to `main`, still **NOT
  released** per the plan's Global Constraints.
- **Current state (2026-09-08): the five version files are at `0.7.124`, RELEASED** —
  source `5661461`, dist `486cf47`, plugin `9bda998`; the index serves only
  `mcpbrain-0.7.124-py3-none-any.whl` and `install.ps1` is live (200). Full suite **3601
  passed**, ruff clean.
  **0.7.124 is two follow-up fixes to the shared-drive queue migration's final review**,
  both left deliberately open at that release and closed here on request: (1)
  `Store.purge_drive_sync_state(drive_id)` — `ingest_cache.purge_drive` (deliberately
  unchanged by the migration; it predates it) had no idea `sync_queue`/`sync_cursors`/
  `shared_drive_pending_publish` rows exist per drive, so a revoked/unpinned drive's
  queued items KeyError'd forever and its cursor/pending-publish rows sat orphaned.
  Wired into `run_sync_cycle` in the discovery-phase try block (unconditional), **not**
  the publish/backfill block (gated on `drives_fs` being non-empty) — a fully-revoked
  fleet makes `drives_fs` empty *because of* the revocation this cleanup reacts to, so
  the first wiring attempt (in the gated block) silently never ran; caught by writing
  the end-to-end test before trusting it, not by inspection. (2) Skip-report
  accounting (`fetch_content`'s unsupported-mime/empty-extraction tally) stopped
  reaching `change_log` for Drive sync when the queue redesign moved fetching into
  per-item handlers with no per-round flush hook — `handle_drive_item`/
  `handle_shared_drive_item` both already accepted a `report` parameter, `run_sync_cycle`
  never passed one. Fixed for both My Drive and every Shared Drive via a per-source
  hoisted dict (`folder_cache`'s existing pattern), flushed after `work_queue` drains.
  Gmail/Calendar were never in scope — `handle_gmail_item` has no `report` parameter at
  all, confirmed before assuming symmetry. Also closes a test-coverage gap the final
  review flagged: the widened cursor-cleanup test now asserts the shared-drive backfill
  floor cursors (`drive:<id>_backfill_until`/`_backfill_empty`) survive, not just the one
  cursor shape the cleanup targets.
  **Fleet-resolution gate caught something real before this shipped**: `mcp` resolved to
  **2.2.0** against the published index (up from `2.1.1` at 0.7.123's release), while the
  local dev `uv.lock` still pins `2.0.0` — meaning the full local test run had NOT
  exercised the version the fleet would actually get. Given this repo's own 0.7.112/
  0.7.113 history (an unconstrained `mcp` bump broke the MCP server fleet-wide because
  `update.py` only pins `mcpbrain=`, leaving `mcp` to float), this was treated as a real
  gap, not noise: ran the full suite AND the MCP-specific suite under an ephemeral
  `uv run --with "mcp==2.2.0"` overlay (3601 passed both times, no lock/venv drift), plus
  a live stdio handshake (`initialize`, `tools/list` → 26 tools, a real `brain_search`
  call) — all clean. `mcp<3,>=2.0` pin unchanged; 2.2.0 confirmed compatible, not just
  assumed compatible because it's within range.
  Local machine fully reinstalled from the **published** index (`uv tool install
  --force ".[daemon]"`-equivalent, `__pycache__` cleared, daemon+tray restarted) and
  confirmed against the **running process**: control API reports `0.7.124`, and the
  real installed environment pulled `mcp==2.2.0` exactly as validated (not a different
  version than what was tested). `doctor`: `Sync queue 0 pending` (the shared-drive
  migration draining cleanly in production). One **unrelated, pre-existing** doctor
  finding surfaced during verification, not caused by this release and not
  investigated here: backup upload failing, last success 4 days prior to this release,
  2 failed attempts — flagged to the user, not silently fixed.
- **Current state (2026-09-03): the five version files are at `0.7.123`, RELEASED** —
  source `b4de1d3`, dist `3bd3b69`, plugin `2710e04`; the index serves only
  `mcpbrain-0.7.123-py3-none-any.whl` and `install.ps1` is live (200). Full suite **3576
  passed**, ruff clean. Fleet resolution verified against the published index:
  `mcpbrain==0.7.123`, `mcp==2.1.1` (inside the `>=2.0,<3` pin), `fastembed==0.8.0`. Wheel
  CONTENTS asserted, not just the build (`page_token` resume, the `all_written`/
  `all_handled` gates, the ABSENCE of `if not pagination_interrupted:`, `GRAPH_HUB_DEGREE`,
  `GRAPH_MAX_EDGES`, `store.get_entities`/`entity_degrees`).
  **0.7.123 is two independent fixes, both found by investigating "searches are timing
  out" and "the daemon is burning a core".**
  **(1) `brain_graph` was unbounded in BREADTH.** Depth was capped (`GRAPH_MAX_HOPS`),
  breadth never was, and `josh-kemp` carries **7,262 relations** — so any 2-hop walk that
  reached the owner node fanned out to 18,397 nodes / 55,034 edges. Measured on the real
  store through the MCP protocol: hops=2 **34.2s / 14.2 MB**, hops=3 **177.5s / 17.9 MB**
  (a 12.4 MB result blew the tool-result token limit outright). hops=2 is the depth the
  MCP server instructions actively RECOMMEND, so the advertised usage was the broken one.
  It also ran one `get_entity` per visited node — 18,397 single-row queries.
  Now bounded three ways, none silent: a hub (degree > `GRAPH_HUB_DEGREE` 150, above the
  graph's p99 of 81) is still RETURNED but not traversed THROUGH — a node adjacent to
  everything says nothing about how its neighbours relate — while the CENTER always
  expands, so asking about a hub still works; `GRAPH_MAX_NODES` 150 / `GRAPH_MAX_EDGES`
  1500 backstop a merely-wide graph, sized for this tool's only consumer (a model reading
  the result — the `/graph` explorer has its own routes and does NOT come through here);
  and `edges` is now the subgraph INDUCED on `nodes`, because the walk records every
  relation it reads including ones reaching neighbours the budget refused, so edges could
  previously reference ids absent from `nodes`. `truncated`/`hubs_not_expanded` ride in the
  result AND the advertised description — a silently truncated graph is indistinguishable
  from a sparse one. After: hops=2 **1.39s / 162 KB**, hops=3 **1.17s / 162 KB**; ordinary
  low-degree entities return complete and unflagged, which is the regression that matters.
  **`brain_search` was NOT the problem and was measured healthy** (91 `/api/recall` probes
  across two full daemon cycles, max 0.86s, none over the 5s client budget; cold MCP stdio
  path 1.09s) — do not go looking there again.
  **(2) The Drive sync was LIVELOCKED, and had been since 2026-07-29 — five weeks.** The
  `drive` cursor had not advanced in that time while `gmail`/`calendar` advanced daily. A
  round advances the cursor only if it finishes clean
  (`if new_start and not interrupted and pending_keys <= resumed_ids`), and
  **`newStartPageToken` is returned ONLY on the feed's last page** — so once the backlog
  outgrew one `CYCLE_BUDGET_S` (60s), every round ended with `new_start=None` AND
  `interrupted=True`: two independent reasons the cursor could not move. Each cycle
  re-walked the same ~5,000-change prefix and threw it away. The write loop already had a
  forward-progress guarantee ("Guaranteeing one item per call is what makes the round
  monotonic and the livelock impossible") — **the PAGING loop had none.** This is a
  livelock, not slow convergence: waiting longer never fixes it.
  Cost: ~25% of a core burned continuously (in ~20s bursts at ~85% every 60s — NOT a full
  core; a `ps` %CPU snapshot is a decaying average and will lie to you here), 434
  `ingest_skip` rows/day into the user-facing `change_log`, and **not one Drive change
  ingested for five weeks** — the freshness cost, far worse than the CPU.
  Fixed in BOTH functions. `sync_drive` persists its paging offset
  (`<source>:page_token`) and resumes from it, clearing it on a completed round; the offset
  moves only once everything the round paged past is durably handled (`all_written`),
  because paging past a file the write loop never reached would step over it for good. The
  durable watermark is still `cursor`, so a lost page_token costs a re-walk, never a missed
  change. `sync_shared_drive` needed that AND the removal of `if not
  pagination_interrupted:`, which skipped ALL processing on an interrupted round so nothing
  ever reached `resumed_ids` and its offset could never move either — safe because `events`
  is a fileId-collapsed view and every write is checkpointed by id+version, so acting on a
  PREFIX can only be superseded by a later page, never contradicted (the collapse is a
  work-saving optimisation, not a correctness requirement). `live_ids` becomes partial on an
  interrupted round, which is harmless and was CHECKED not assumed: `sync_shared_drives`
  does not propagate `live_file_ids` and deliberately never calls `sweep_drive` with it.
  **Verified in production, not just in tests:** after the reinstall the paging offset
  advanced 336793 → 339421 → 343514 → 348561 where it had been pinned at 336793 for five
  weeks; `drive:resume_ids` grows steadily and Drive chunks are being written again. Daemon
  CPU is now **3-10% of a core with no bursts**, and the per-cycle `ingest skip` tally fell
  from thousands of files to single digits because it resumes instead of re-walking.
  Progress is ~1 file/cycle while it works through a span of OCR-heavy PDFs — that is the
  60s budget being spent on real extraction, not waste. **`brain_actions` at ~8.9s and the
  68,007-item `bin/repair.py` re-chunk backlog were both seen and NOT addressed** — neither
  is implicated in either fix.
- **Current state (2026-09-02): the five version files are at `0.7.122`, RELEASED** —
  source `cd39e23`, dist `dbe7b11`, plugin `ec89092`; the index serves only
  `mcpbrain-0.7.122-py3-none-any.whl` and `install.ps1` is live (200). Full suite **3565
  passed**, ruff clean. Fleet resolution verified against the published index:
  `mcpbrain==0.7.122`, `mcp==2.1.1` (inside the `>=2.0,<3` pin), `fastembed==0.8.0`. Wheel
  contents asserted directly (not just the build): `mcpbrain/wizard/index.html` inside the
  built wheel no longer contains `model-btn` or `autoEnsureModel`.
  **0.7.122 removes the wizard's "Search model" step** (card + `ensureModel`/
  `autoEnsureModel`/`refreshModel` JS + the `/api/model/status`/`/api/model/ensure` calls) —
  it told the user to click "Download model", but `Daemon._embedder` already builds the
  embedder lazily (and therefore downloads the same `bge-small` weights) on the daemon's
  first sync/enrich/search cycle after install, so the wizard step never gated anything real.
  The backend (`daemon.ensure_model`/`model_status`, the `/api/model/*` control-API routes,
  `tests/test_control_api_model.py`) was left in place — nothing else calls it, but removing
  it was out of scope for this change. `docs/RELEASE-RUNBOOK.md` §5's Windows QA checklist
  still has one stale line ("Wizard launches and model-download step reaches 'Ready'") from
  before this removal — harmless (that gate is already open/unvalidated) but worth fixing the
  next time §5 is touched. Local machine reinstalled from the published wheel (`uv tool
  install --force`, `[daemon]` extra, `__pycache__` cleared under the uv tool's
  site-packages per the 0.7.120 gotcha, daemon restarted): `mcpbrain doctor` confirms
  `installed is 0.7.122` and the daemon connected/healthy: `1 fixed automatically, 0 need
  your action`. The `MCP version` doctor line reports the **6 live MCP server processes**
  are still on `0.7.121` — expected, not a defect: a running MCP server holds its start-time
  code until its client (Claude Desktop) restarts, per the documented per-process lifecycle
  gap; resolves itself on next Claude Desktop restart, same as every prior release.
- Some feature flags (`schema_grounding`, `write_time_dedup`) still default **OFF** in
  `config.py` — releasing the wheel does NOT activate them; they need config + real-data validation.
- The **Q1 salience gate (`salience_gate`) is the exception: validated on the live store
  (~40% of the corpus gated as tabular/low-signal with no recall impact) and flipped default
  **ON** in 0.7.65** (commit `b139ee4`). It ships active for all users. Source-aware
  `should_enrich()` in `prepare.py` cold-marks promotional email + tabular/short Drive docs
  before extraction; cold-marking is reversible (chunks stay embedded/searchable). The aggressive
  `salience_require_drive_mention` sub-flag remains opt-in OFF.
- **Cold-marking is an ENRICHMENT-cost optimization, NOT a retrieval filter (0.7.72).** A
  one-shot backfill grew the cold set to ~40% of the corpus and HALVED gold recall@10
  (0.750→0.350) because `daemon.search` was excluding cold chunks from recall. Fixed in 0.7.72:
  cold-exclusion is decoupled from `tiered_memory` into `recall_excludes_cold` (**default OFF**),
  so cold chunks stay in recall (recall restored to 0.750, MRR 0.556) while still being skipped
  for graph-extraction. `tiered_memory` now controls only the core-tier prepend.
- **SQLite optimisation (2026-08-24 plan, Tasks 1-9 + PR #25 review fixes):
  RUN AND PROMOTED on the author's live store, 2026-08-25.** `bin/optimise_store.py`'s
  `rebuild()`/`main()` performs a full out-of-place rewrite of `brain.sqlite3`
  (page_size 4096→8192, contentless FTS5, STRICT tables + FK
  constraints) behind an attended CLI (`--yes` gate,
  verified encrypted snapshot before anything is written, `--swap` that
  retains the old file, and a sidecar-aware `--rollback --yes`) — see
  `docs/RELEASE-RUNBOOK.md` § 7 for the full procedure. **This is attended and
  NEVER automatic**, same posture as `bin/consolidate.py`: nothing in the
  daemon's cadences calls it — this run was a manual, attended terminal
  operation, not a daemon action. **Actually run against the real live store**
  (daemon stopped first): 2.62 GB (639,769 pages, 170,804 chunks) → 1.496 GB
  (57.1% of original), `has_stat1` false→true, `integrity_check`/
  `foreign_key_check` clean, row-count reconciliation clean, daemon restarted
  and confirmed serving `brain_search` from the promoted store immediately
  after. Orphan sweep matched the pre-registered baseline exactly: 256 rows
  dropped (`entity_relations.entity_a` 8, `email_entities.entity_id` 146,
  `entity_observations.entity_id` 96, `entity_communities.entity_id` 6) plus
  **416** `entity_relations.invalidated_by_relation_id` dangling pointers
  nullified. **Correction to an earlier claim here:** it was recorded that
  `merge_entities`/`decay_relations` would keep producing these. They do
  **not** — `be102ca` gave the column
  `REFERENCES entity_relations(id) ON DELETE SET NULL`, and a reproduction
  against current code (2026-08-25) shows a pointer to a nonexistent row is
  rejected with `FOREIGN KEY constraint failed` and a parent delete NULLs its
  children. That claim came from the PR body written *before* the constraint
  landed. Pinned by `tests/test_dangling_invalidators.py`. A residue of **13**
  rows survived the live rebuild by a route that could not be reconstructed
  (the pre-rebuild store and its sidecar were already gone); swept on
  2026-08-25 via `bin/optimise_store.py --nullify-dangling --yes`, leaving
  `foreign_key_check` at 0. Two caveats that keep this worth watching:
  `foreign_key_check` is **structurally blind** to any store that has not been
  rebuilt (no `REFERENCES` clause on the column), and `PRAGMA foreign_keys` is
  a **no-op inside an open transaction**, so enforcement depends on it being
  set at connect time. `doctor` now reports the count every run, and a
  non-zero on an already-rebuilt store means something wrote with foreign_keys
  OFF — investigate before sweeping.
  Old store retained at `brain.sqlite3.pre-rebuild-1787623472`, per policy,
  until the next successful scheduled backup cycle confirms the new store
  backs up correctly.
  The four 0.7.105 benchmark latencies, warmed (measured through the real
  `Store` API, comparing the live store against the rebuilt copy — NOT the
  misleading numbers an earlier note here cited, which were measured against
  a jsonb-index-drift bug state that was caught and fixed before ever
  shipping, so it never actually existed in production): `doc_ids_for_messages`
  ~71ms→~48-50ms, `thread_chunks` ~1.0-1.1ms→~1.1-1.3ms (essentially
  unchanged — this store's indexes were never actually broken), `chunks_for_file`
  ~0.8-0.9ms→~0.9ms (unchanged), `inbound_chunks_since` ~144ms→~140-143ms
  (unchanged). All four at least as good as the live store's, per the
  runbook's bar — the real win here is size (57.1%) and `has_stat1`/`ANALYZE`
  finally running, not a dramatic latency swing, since `_meta_extract`'s
  `json_extract` was never actually broken on this store (the jsonb bug was
  caught in review, before merge). **A cold first read of any freshly-written/
  copied file is ~10-15x slower than a warmed one on this hardware (OS page
  cache, not a query-plan issue) — verified directly on both the live store
  and the rebuilt copy, same pattern on both; always warm up (2-3 throwaway
  reads) before trusting a single latency measurement.**
  **Gold gate: recall@10 ≥ 0.780 / MRR ≥ 0.550 is the
  plan's non-negotiable floor (raised 2026-08-25 from the original 0.750/0.514,
  itself stale — see PR #25 review, flag-only, and the plan/spec/runbook
  correction notes). Measured 2026-08-25: live store 0.800/0.565, rebuilt
  copy 0.850/0.573 — both clear the floor, and the small pre→post movement is
  EXPLAINED, not a construction defect — but the mechanism is DATA drift from
  a metadata-only writer, not a code-versioning gap.** (Numbers from the
  original 2026-08-24 investigation — 0.800/0.591 pre-rebuild, 0.850/0.599
  post — are a separate, earlier measurement against the SAME mechanism on a
  different snapshot of the live corpus; both runs show the same upward
  direction and the same explained cause.) `contextual_prefix()`'s
  `folder_path` clause has existed since the initial commit (fb03f1b,
  2026-06-02); `FTS_CONTEXT_VERSION` was introduced seven weeks later
  (4158d9b, 2026-07-22, Phase C), so the clause cannot be what escaped that
  version. `folder_path` metadata itself only started being STAMPED onto
  Drive chunks on 2026-07-28 (`77a9039`, "C5"). The real gap:
  `Store.patch_chunk_metadata` (`mcpbrain/store.py`) writes
  `UPDATE chunks SET metadata=?` and returns — it never touches the
  `fts_chunks` mirror and never resets `fts_context_version`.
  `mcpbrain/sync/drive.py`'s re-sync path calls exactly this
  (`store.patch_chunk_metadata(c.doc_id, **c.metadata)`) whenever a Drive
  file's content is unchanged but its metadata should refresh — so a chunk
  that already carried `fts_context_version=1` (from before `folder_path`
  existed) silently acquires `folder_path` in `chunks.metadata` on its next
  Drive sync, while its `fts_chunks` row keeps the old, folder-less text
  forever: the version was never invalidated, so
  `reindex_fts_batch`'s `fts_context_version < FTS_CONTEXT_VERSION` check can
  never re-catch it. 7,343/170,705 chunks (4.3%) carry this drift today. The
  rebuild's `_rederive_fts` unconditionally regenerates FTS text for every row
  from current metadata, incidentally correcting all 7,343 in one pass.
  Confirmed directly on the ONE gold case that flipped
  (`gdrive_3_capes_budget_jan_to_sept`): its cross-acceptable P&L chunk
  (`gdrive-1IfsM_VJGu81hOY_8DeEvJ6_-g0ib8FZ0-0`) is one of the 7,343 — its
  stored FTS text lacked "in My Drive/…/2024 - Capes Church/Board
  Meetings/2026 Capes Community Board Meetings/2026.07.02 Capes Board Pack",
  a folder path that itself contains "Capes"/"Community"/"Board" — exactly
  the query's own terms. Re-deriving it directly boosted this document's
  keyword-search rank into the gold set's top 10 (a specific, direct token
  match, not a diffuse corpus-wide BM25 stat shift). Vector search and the
  `recall_max_distance` injection gate were spot-checked identical pre/post
  on real queries (unaffected — vectors are copied byte-exact). **~~Follow-up, not fixed here~~ — DONE.**
  `patch_chunk_metadata` now writes
  `UPDATE chunks SET metadata=?, fts_context_version=0` (`store.py:2660`) so
  `reindex_fts_batch`'s `< FTS_CONTEXT_VERSION` selector picks the row back up;
  pinned by `tests/test_chunk_metadata.py`. It was recorded here as needing to
  refresh the `fts_chunks` mirror, or at least reset `fts_context_version` to
  0, whenever it touches a metadata field `_fts_text`/`contextual_prefix`
  reads — otherwise the exact same drift resumes on the very next Drive sync
  after any future rebuild. Bumping `FTS_CONTEXT_VERSION` once would only
  clear today's backlog, not stop it recurring.
  **Metadata is JSON TEXT, NOT JSONB — Task 6 delivered the
  `store._meta_extract()` single-source-of-truth pattern, not a storage-format
  change, and the earlier "JSONB metadata" framing overstated it.** What is real
  and valuable: every expression INDEX in `init()` and every one of the ~24 query
  read sites that pull a value out of `chunks.metadata` now build their SQL
  through one function, so an index's expression and its query's expression
  cannot independently drift — which is exactly the 0.7.105 full-`SCAN chunks`
  failure mode. That function emits **`json_extract` unconditionally**, never
  `jsonb_extract` and never version-dependent: `CREATE INDEX IF NOT EXISTS` keys
  on the index NAME, so an existing store's five expression indexes
  (`idx_chunks_msgid`/`fileid`/`threadid`/`eventid`/`inbound_date`) are NOT
  rebuilt when the fragment changes, and SQLite does not match a `jsonb_extract`
  query against a `json_extract` index. The branch briefly did emit
  `jsonb_extract` behind a 3.45 guard; measured on the real live store that
  killed all five indexes on daemon restart (message_id 0.0ms→233.8ms, thread_id
  0.0ms→215.9ms — full scans), i.e. it would have reinstated the 0.7.105 outage
  fleet-wide, silently and with correct-but-slow results, the moment the wheel
  shipped. Fixed before merge, and pinned by
  `tests/test_metadata_jsonb.py::test_reinit_on_existing_store_*` (the missing
  test class: re-`init()` an ALREADY-init'd store and assert the plan is still
  `SEARCH … USING INDEX`; every prior index test built a FRESH store, where DDL
  and query text necessarily agree). Cost of staying on `json_extract`: 15.6ms
  vs 14.9ms over a 50k-row scan — noise. True JSONB *storage* was investigated
  and is **structurally foreclosed** by Task 7: `metadata` is declared `TEXT`
  inside a **STRICT** `chunks` table, so a `jsonb()` blob write is rejected
  outright, and `bin/optimise_store.py`'s `_copy_all` copies `metadata`
  verbatim. Enabling it would need that column loosened to `ANY`/`BLOB` plus a
  dedicated rebuild — a separate follow-up, not this plan. `jsonb_supported()`
  was deleted (PR #25 finding 7): a dead, unused version-guard utility is a
  trap that invites `_meta_extract` to call it again, exactly the mistake
  that caused the outage above.
  **PR #25's human review** (Josh, on the merged PR) found 8 further
  findings post-merge-to-branch, all fixed before merging to `main`: (1)
  `PRAGMA optimize` was gated on `not self.read_only` alone, firing on every
  read-only USE of a writable `Store` too (not just genuinely read-only
  connections) — reintroducing recall-path lock contention; now gated on
  `write and not self.read_only`. (2) `org_import._has_local_attachments`
  never checked `email_entities`, so an org entity the user's own mail
  mentions could be permanently deleted (not demoted) once
  `ON DELETE CASCADE` was actually enforced — now checked. (3) the rebuild's
  escrow key was a single shared `<store>.rebuild-key` while snapshots are
  timestamped and retained, so a second run silently orphaned the first
  snapshot's key — now one key file per snapshot. (4) `_swap` verified
  integrity but never freshness, so a stale rebuild left sitting too long
  could silently discard everything written to `src` since — now stamps and
  checks a row-count freshness snapshot. (5) `cache_size`/`mmap_size` were
  tuned unconditionally on every connection (~21 daemon threads × one
  connection per call), risking ~1 GB of RSS growth — now scoped to
  `bulk=True` connections only (the rebuild, `reindex_fts_batch`, backup's
  `VACUUM INTO`). (6) `fts_chunks_trigram` (Task 7) shipped with zero readers
  and cost +1.089 GB to populate — removed entirely, not left inert;
  `email_mentions`' `text LIKE` remains genuinely unindexed, same as before
  this plan. (7) the dead `jsonb_supported()` described above. (8)
  `resolve_owner_entity_id`'s email-match path didn't filter role addresses
  (`office@`, `info@`) the way every other identity resolution in
  `graph_write.py` already did — now filtered. Plus 3 flag-only quality
  items: the row-drop sanity bound in `_compare_counts` summed
  `_NULLIFY`-only columns (padding it past what a real over-drop bug could
  hide behind) — now excludes them; the gold floor recorded in the plan/spec/
  runbook was stale (see above); the latency table above is the
  re-measurement that finding asked for. PR #25 merged to `main` 2026-08-25
  (`501d191`) before this rebuild ran.
- **Current state (2026-08-31): the enrichment pipeline efficiency plan (Tasks 1-17,
  workstreams W3→W2→W1→W0→live validation) is IMPLEMENTED, REVIEWED, AND LIVE-VALIDATED
  on the author's real store — not yet version-bumped or released** (source only; local
  reinstall picked it up under the still-current `0.7.119` version string). Spec/plan:
  `docs/superpowers/specs/2026-08-27-enrichment-efficiency-design.md` /
  `docs/superpowers/plans/2026-08-27-enrichment-efficiency.md`. Built via
  `superpowers:subagent-driven-development` with a workstream-boundary review cadence
  (one consolidated two-stage review per workstream, not per task) and, at the packing-
  budget checkpoint, a live decision put to Josh rather than resolved unilaterally.
  **What shipped, by workstream:**
  W3 — Drive `text/html` (saved web pages) cold-marked; `bin/resalience.py` generalised
  sweep re-applies `should_enrich` to the existing corpus after any gate change.
  W2 — lossless message splitting at chunk seams (`_split_message_at_seams`, carrying real
  per-chunk pieces + a gap signal, not a re-split guess); part-precise chunk marking in
  `drain()` (`part_doc_ids` now stamped unconditionally from the unit file, keyed per
  `(thread_id, part)` — never trusted from the model's echo); captured notes now chunk
  through `chunk_text` instead of one giant row; `bin/rechunk_notes.py` backfill sweep,
  gated on a round-trip losslessness check (`chunk_text` is NOT lossless for single-
  paragraph oversize text — verified, and both the forward capture path and the sweep now
  refuse to split/delete when the check fails); `Store.read_doc` so a chunked note stays
  readable via `brain_read`/`memory_index` (the note-id base id has no row of its own).
  W1 — the core payload-economics change: `write_units` computes a PER-UNIT scoped
  `known_people` list (lexical + alias + the top-40 core, capped at 8,000 bytes) instead of
  writing a single shared `context.json` re-sent to every unit; rules served by unit kind
  (a thread unit gets ~12.4KB of the 24.5KB canonical block, not all of it); the packing
  budget is derived from the real rules reserve (was a stale `11_000` literal) AND targets
  the TIGHTER of `unit_pull_cap` (60,000) and a separate, pre-existing, real Claude-Code
  response-persistence threshold (`_PULL_SOFT_LIMIT`, 50,000) that the budget had never
  been reconciled against — unreconciled, it fired on 69% of real units and served 20% of
  them with `known_people` completely emptied; reconciled, non-legacy residual is ~1.4%/0%.
  A real, reproduced quality defect was also found and fixed in this workstream: the
  per-unit token-matching selector matched a multi-word name (`"Anthony Park"`) on ANY ONE
  of its tokens appearing anywhere in the unit text — including a coincidental match inside
  an unrelated place name (`"Wetherill Park"`) — feeding the model person entities it is
  told to TRUST or/role on. Fixed to require every token of a multi-word name; alias/core
  matching untouched. Also fixed: nondeterministic selection order (unseeded `set()`
  iteration + no sort tiebreak — the SAME unit could get a DIFFERENT `known_people` list
  across runs).
  W0 — `bin/enrich_ab.py`, a two-halves A/B extraction-quality harness (`prep`/`score`;
  mcpbrain has no model API key, so a human-driven Claude Code session runs the actual
  drain in between).
  **A recurring defect class, found and fixed THREE separate times in this plan**
  (`bin/resalience.py`, `tools._bump_unit_attempts`, `bin/enrich_ab.py`'s `prep()`): each
  one's own plan-brief code constructed `Store(str(config.app_dir()))` — missing the
  required `dim` argument, and passing the home directory rather than the sqlite file path
  (`config.store_path()`). Every instance was invisible to its own task's tests (all used
  `FakeStore`/mocks that never exercised the real constructor) and was only caught by
  actually running the script against a real store. No general fix landed for the pattern
  itself — each site was fixed individually — worth a fourth eye if a fifth `bin/*.py`
  script is ever added that touches the store directly.
  **Live validation (attended, Task 17, 2026-08-31):** A/B gate (n=5, reduced from the
  plan's example n=30 given session scope — 10 real units drained through ad-hoc Haiku
  subagents given the real thread-mode rules text, since `brain_enrich_claim`/`push` only
  work against the live queue, not arbitrary files): `entities_lost=[]`, `org_lost=[]`,
  one `role_lost` entry inspected and explained as a scoring-harness artifact (side A wrote
  the literal string `"Unknown"` into a role field for an unresolvable name; side B
  correctly omitted the field for the identical source text) — gate passed, no real
  regression found. Verified encrypted backup (decrypted to a throwaway temp dir,
  `integrity_check` = `ok`, 175,272 chunk rows) before anything destructive. Gold:
  recall@10 0.850/MRR 0.574 before the sweeps, 0.850/0.577 after — clears the 0.780/0.550
  floor, no regression. `bin/resalience.py --yes`: 3,006 chunks cold-marked (2,981 the W3
  Drive `text/html` fix; 25 a pre-existing `CATEGORY_PROMOTIONS` catch-up backlog unrelated
  to this plan, the sweep's first-ever live run). `bin/rechunk_notes.py --yes`: 250 notes
  re-chunked (3,270,319 chars); **944 notes skipped** — far more than the plan's ~2,109-
  untouched projection, because the losslessness-verification fix (W2) correctly declines
  to split any note whose content isn't provably byte-identical after chunking. The skip
  itself is the safety fix working as designed, not a defect.
  **CORRECTION (2026-08-31 review) — the CAUSE recorded here was wrong, and it pointed at
  the wrong fix.** It said the skips were "any oversize note without blank-line paragraph
  breaks". They are not: the largest skipped note (133,791 chars) has blank-line breaks
  throughout. The real cause is that **`chunk_text` is a RETRIEVAL chunker and was never
  lossless for a paragraph larger than the chunk budget** — `_split_paragraph` word-splits
  via `para.split()` (collapsing every internal run of whitespace to one space) and the
  caller rejoins pieces with `\n\n`, so an over-budget paragraph cannot be reconstructed
  byte-exactly by any join. The 50-word `overlap` also duplicates words, but that is NOT
  the binding constraint: measured against all 930 still-unchunked oversize notes,
  `overlap=0` rescues **zero** of them. So the rule is "any note containing at least one
  paragraph longer than ~1,600 chars", and **it cannot be fixed by tuning `chunk_text`.**
  **~~OPEN FOLLOW-UP~~ — CLOSED in 0.7.120 by `chunking.split_lossless`; re-verified
  live 2026-09-09 (zero note chunks over the 4,000-char embed window). The paragraph
  below is kept because the DIAGNOSIS is still the useful part — do not re-derive it,
  and do not read it as open work.** At the time: 930 notes held **16,022,678 chars of
  tail that no vector covered** — the sweep fixed 250 notes / 3.27M chars, i.e. ~17% of the problem. The
  W2 capture-path and sweep are both correct and safe; the recall hole they were meant to
  close is still mostly open. Closing it needs a DIFFERENT mechanism than re-chunking in
  place — most likely keeping the canonical full-text row and writing ADDITIONAL
  embedding-only chunk rows beside it, so losslessness is never at stake. Do not "fix" this
  by relaxing the round-trip check: that check is what stops a note being split and its
  original deleted when the pieces cannot reproduce it.
  Queue rebuilt (767 stale units / 151 stale claims /
  `context.json` removed) after a local reinstall (`uv tool install --force ".[daemon]"`)
  so the restarted daemon actually runs this session's code — **an operational gotcha found
  live and worth recording generally: the first post-reinstall daemon restart served STALE
  bytecode from a `__pycache__` that `uv tool install --force` did not invalidate**
  (verified: the exact running interpreter's `_build_context` returned the OLD shape —
  `known_people`/`community_summaries` present — while every static read of the same
  site-packages `.py` file showed the correct, fixed source; stopping the daemon
  deterministically halted the bad writes, proving it was that process). 234 units were
  written with this stale code before it was caught (no `context` key at all — matching the
  pre-Task-14 shape) and had to be deleted; the underlying chunks re-packed correctly (with
  per-unit `context`) on the next cycle once `__pycache__` was cleared and the daemon
  restarted again. **Any future local reinstall that changes `prepare.py`/`tools.py` should
  clear `__pycache__` under the uv tool's site-packages before trusting the first restart.**
  Confirmed post-rebuild: 458 units, 0 without a `context` key, 1 unit (0.2%) over 60,000
  bytes — a Drive document with a gap in its chunk sequence (partial prior enrichment),
  correctly falling back to ship-whole per the seam-splitter's documented safety behaviour
  rather than risk mis-attribution; not a defect. `bin/resalience.py` and
  `bin/rechunk_notes.py` remain attended-only, dry-run default, `--yes`-gated, and are
  called from no daemon cadence (grepped both the pre- and post-fix trees to confirm).
  **Post-merge review (2026-08-31) found two real defects in the merged work; both fixed.**
  (1) **The claim-time backstop was inert for 78% of units** (`961781f`).
  `tools._bump_unit_attempts` collected ids from `part_doc_ids` only and returned when
  empty — but a unit that could NOT be seam-split carries no `part_doc_ids`, and that is
  exactly the class the backstop exists to bound (the unsplittable oversize unit no drainer
  can hold, whose extraction never reaches push and so never trips
  `drain._give_up_or_bump`). Measured live: 357 of 457 thread units skipped, **including the
  one unit over `pull_cap`**. Now falls back to the messages' `chunk_doc_ids`, which
  `reassemble_thread` already stamps on every message split or not — 457/457 covered.
  Note this is the SECOND time this one function shipped inert (the first was the
  `Store(str(home))` signature bug); both times its tests passed against fakes.
  (2) **The model-echoed `part` was trusted outright** (`662f23d`). `part_doc_ids` is looked
  up by `(thread_id, part)` and decides which chunks get marked enriched, but `part` comes
  back from the model. If part 1's extraction claims part 2's number, part 2's chunks are
  marked enriched while only part 1's text was extracted — **silent content loss, and those
  chunks never re-queue**. Now verified per thread as a permutation of the unit's real
  parts, falling back to positional assignment (+ a warning) when it isn't; extracted to
  `drain._stamp_part_doc_ids` so the rule is testable alone.
  **Measured payload result (live, post-rebuild):** context/unit 45,511 → 7,564 bytes;
  0 of 467 units without a `context` key; 0 with an emptied `known_people`. Total payload
  fell 66% (44.1MB → 14.9MB), but that UNDERSTATES the change and the raw figure should not
  be quoted on its own: the old queue was **throttled** (868 units against `window=600`, so
  `write_units` was returning `window_full` and producing nothing) and held only 4.98MB of
  work against a 7,680-chunk backlog, while the new queue carries 2.3x more actual work. The
  honest metric is overhead per byte of work: **8.87 → 1.31 bytes sent per byte of work, an
  85.2% reduction** — essentially the plan's 87% projection.
  **Shipped in 0.7.120** (see the entry above).
- **Current state (2026-09-01): the five version files are at `0.7.121`, RELEASED** —
  source `aed06a4`, dist `a62f9b6`, plugin `a346a90`; the index serves only
  `mcpbrain-0.7.121-py3-none-any.whl` and `install.ps1` is live (200). Full suite **3566
  passed**, ruff clean. Fleet resolution verified against the published index:
  `mcpbrain==0.7.121`, `mcp==2.1.1` (inside the `>=2.0,<3` pin), `fastembed==0.8.0`. Wheel
  CONTENTS asserted, not just the build (`join_pieces`, `chunk_indexes`, the gapped-split
  docstring, `replace_communities`' live-id filter, `consolidation`'s `note_id`, and the
  ABSENCE of `_bump_unit_attempts`).
  **Local machine fully restarted on the shipped code:** daemon + tray stopped,
  `uv tool install --force ".[daemon]"` (the extra is mandatory — a bare `.` breaks the
  embedder), `__pycache__` cleared under the uv tool's site-packages per the 0.7.120
  gotcha, both restarted. **Verified against the RUNNING process, not the files:** the
  control API reports `version: 0.7.121`, and the community cadence — dead for three days
  — has logged **zero** FK errors since the restart (last one 06:26, restart 07:13).
  **A second restart trap, hit live on 2026-09-09:** `launchctl stop com.mcpbrain`
  followed by `uv tool install --force` and then `launchctl start` leaves the OLD
  code running. launchd's KeepAlive re-launches the daemon within seconds of the
  stop — *during* the reinstall — so the later `start` is a no-op on an
  already-running stale process. It reported `version: 0.7.124` while
  site-packages held 0.7.125. Use **`launchctl kickstart -k gui/$(id -u)/com.mcpbrain`**
  after the install instead, and always confirm against `/api/status` (which needs
  `Authorization: Bearer $(cat "$MCPBRAIN_HOME/control_token")` — an unauthenticated
  probe returns a bare 401 that is easy to misread as "daemon down").
  **A THIRD install trap, hit 2026-09-10: `uv tool install --force` silently
  reuses a CACHED WHEEL when the version string has not changed.** After editing
  `doctor.py` without bumping the version, `--force` reported "Installed 1
  executable" while the installed `doctor.py` kept its mtime from the previous
  install and none of the new code. Use **`uv tool install --reinstall --force
  ".[daemon]"`** for any same-version local reinstall, and verify by grepping the
  installed file for a symbol you just added — not by trusting the install output.
  Note `uv cache clean` can block on a lock held by another uv process; `--reinstall`
  alone was sufficient here.
  **All three traps have the same shape and the same fix: check the ARTIFACT, not
  the command's exit.** (1) `launchctl stop` + install + `start` leaves the old code
  running because KeepAlive relaunched mid-install — use `bootout`/`bootstrap`.
  (2) `__pycache__` under the uv tool's site-packages survives a reinstall — clear it.
  (3) this one. Each was found by comparing the RUNNING/INSTALLED thing against the
  source, never by reading the install log.
  **A verification trap worth remembering:** running
  `<uv-tool-python> -c "import mcpbrain; ..."` from inside the repo imports the WORKING
  TREE, not site-packages (cwd is `sys.path[0]`), so it proves nothing about what is
  installed. Check `module.__file__`, or run from a neutral cwd.
  **0.7.121 is the four findings below**, from asking
  whether `_bump_unit_attempts` needed anything. Full suite **3557 passed**, ruff clean.
  **(1) Community detection had been dead for three days, silently.**
  `replace_communities` inserts `entity_communities` from the partition; `build_graph`
  reads `entity_relations`, so a relation still pointing at a merged-away entity puts a
  dead id in it, the FK insert fails, and the **whole transaction rolls back** — which
  leaves the OLD rows in place, so nothing looks broken. 714 failures since 2026-08-28
  18:xx, every one caused by a SINGLE dead id, while `entity_communities`/
  `community_summaries` sat stale at 2026-08-26 and `brain_context(mode="communities")`
  and `/graph` kept serving it. Fixed: the store now skips partition ids with no
  `entities` row and returns the count (store.py carries no logger) for
  `communities._save` to log. **One dangling id must degrade one node, not the cadence.**
  **(2) The residue itself, swept.** `joshua-kemp` → `josh-kemp` (3 relations + 1
  community row) and `australian-christian-churches` →
  `australian-christian-churches-international` (2 email links), winners taken from
  `entity_merge_log`, never guessed. New attended `bin/sweep_merge_residue.py` (dry-run
  default, `--yes`, driven by the merge log, `UPDATE OR IGNORE` + delete mirroring
  `merge_entities`). Run live: 6 rows, `foreign_key_check` **6 → 0**, and community
  detection immediately recovered (**21,167 assignments / 40 summaries**, `updated`
  2026-08-26 → current).
  **Why residue existed at all:** `merge_entities` repoints relations/observations/email
  links correctly but is a **no-op once the loser row is gone**
  (`if loser is None or win is None: return`), so it cannot clean up after the fact; and
  it never touches `entity_communities`, relying on `ON DELETE CASCADE` — which cannot
  fire for a row inserted AFTER the entity was already deleted, which is exactly what
  `replace_communities` did while `foreign_keys` was off. The write path that minted the
  dead id (calendar attendee pass using `slugify(configured owner name)`) was already
  fixed by `graph_write.resolve_owner_entity_id` in PR #25 — **verified holding: zero
  dangling relations touched since 0.7.119 shipped on 2026-08-26**, so this was pre-fix
  residue and the sweep is sufficient.
  **(3) The claim-time attempt bump was REMOVED — reverting my own 0.7.120 addition.**
  It terminated nothing (the claim path bumped and discarded the return; only
  `drain._give_up_or_bump` acts on the cap), and making it enforce the cap — the obvious
  next step — **would have been a data-loss bug**: it bumps every chunk of every thread in
  the claimed unit, and post-W1 a unit packs a **median of 14 threads**, so "3 claims"
  would have marked ~14 threads of real, never-extracted content as enriched. The chunks
  found at 39 and 91 attempts are a 9-message board thread and four calendar events, with
  **no logged failure at all** — the counter was recording "a unit containing this chunk
  was handed out", not "this extraction failed". `tools.py` carries a comment saying not
  to reintroduce it without a SEPARATE counter. Live counters reset (434 un-enriched hot
  chunks): the bump inflated them indiscriminately, so the true count is unknowable and 0
  is honest for chunks nothing gave up on.
  **That residual gap is now CLOSED (2026-09-01).** A document with a HOLE in its chunk
  sequence used to fall back to ship-whole and was the last unbounded unit shape (one at
  142,666 bytes). The refusal was unnecessary: `chunk_pieces` and `chunk_doc_ids` stay
  correctly aligned across a gap — only the JOINED text differs — so the split was always
  safe; what was missing was knowing WHERE the holes are, the splitter having only a
  boolean `chunk_has_gap`. `reassemble_thread` now stamps `chunk_indexes`/`chunk_total`,
  the gap-joining logic is extracted into `thread_enrich.join_pieces` (pure, over parallel
  lists), and `_split_message_at_seams` REBUILDS each part's body with the same semantics —
  markers re-inserted where indexes are actually discontinuous, truncated-tail marker
  re-derived for whichever part ends the message. **The gap signal is preserved exactly:** a
  hole landing on a part boundary produces no stray marker; one inside a part keeps it.
  Verified end-to-end on the real document (`Hardy Final Report.pdf`, 92 hot chunks,
  indexes starting at 1 and skipping 6, `chunk_total` 94): **5 parts, largest body 28,090
  chars, all within budget, doc_ids covered in order, nothing lost.** No unbounded shape
  remains — the largest single hot chunk in the store is 2,836 chars and none exceed 4,000,
  so a single-chunk message cannot be oversize either.
  **Also guarded (and it had ALREADY fired — found pre-release, 2026-09-01):**
  `bin/rechunk_notes.py` must never split `note-core-identity-seed`.
  `memory_tier.seed_core_identity` writes it at a FIXED doc_id and then calls
  `set_chunk_type`/`set_chunk_tier`/`set_chunk_salience` on that exact id, so splitting it
  into `-0`/`-1` leaves the base id with no row and silently breaks all four. The next
  `--yes` run would have done exactly that. It is 2,836 chars, so leaving it whole costs a
  ~1,000-char tail past the embed window — far cheaper than breaking core-tier identity.
  **It had already happened.** The live store held the seed THREE times: the bare row plus
  `-0`/`-1` from an earlier sweep, after which `seed_core_identity` re-created the bare row
  on its next cadence. All three were embedded (duplicate identity text in recall),
  `note_chunks` returned TWO entries claiming the same `doc_id`, and the two pieces carried
  neither the tier nor the salience `memory_tier` sets by exact id. Cleaned: pieces
  deleted, authoritative bare row kept (existence verified first); the sweep is now a
  no-op on this store.
  **The guard was upgraded from a denylist to a SHAPE ALLOWLIST.** A denylist only covers
  what someone remembered. `bin/rechunk_notes.py` now sweeps only `note-<32 hex>` — the
  shape `drain_captures` mints (`content_hash[:32]`). Every other `note-` id belongs to
  code that references it verbatim, so this also protects `note-consolidated-<hash>`
  (consolidation.py owns that namespace and chunks it itself at write time) and anything
  added later. **Test fixtures must use that shape** — a made-up id like `"note-long"` now
  hits the exclusion path and silently tests nothing, so the fixtures moved to a `_nid()`
  helper.
  **Found alongside it:** `consolidation._write_note`'s multi-chunk path wrote
  `chunk_index`/`chunk_total` but NOT `note_id`. `store.note_chunks` groups on `note_id`
  falling back to `doc_id`, so every piece grouped to ITSELF — one consolidated note would
  surface as N notes in `memory_index` and collect N distil verdicts. Dormant (no such rows
  live), fixed at the source so both note-writing paths agree.
  **(4) A test-fixture trap worth knowing:** a dangling row cannot be seeded through the
  store. `_connect` turns FKs ON at connect time and `PRAGMA foreign_keys=OFF` inside an
  already-open transaction is a **documented no-op**, so
  `tests/test_sweep_merge_residue.py` seeds via a raw `sqlite3` connection — which is also
  how the real residue got written.
- **Current state (2026-08-31): the five version files are at `0.7.120`, RELEASED** — source
  `5993830`, dist `5293c6f`, plugin `f93683e`; the index serves only
  `mcpbrain-0.7.120-py3-none-any.whl` and `install.ps1` is live (200). Full suite **3555
  passed**. Fleet resolution verified end-to-end (`uv pip compile` against the published
  index): `mcpbrain==0.7.120`, `mcp==2.1.1` (inside the `>=2.0,<3` pin), `fastembed==0.8.0`.
  Wheel CONTENTS asserted, not just the build: `split_lossless`/`NOTE_MAX_CHARS` in
  `chunking.py`, `chunk_doc_ids` in `tools.py`, `_stamp_part_doc_ids` in `drain.py`.
  **0.7.120 is the post-review fix set for the enrichment-efficiency work**, three defects
  the merged branch shipped with:
  (1) **the claim-time backstop was inert for 78% of units** — `_bump_unit_attempts` read
  `part_doc_ids` only and returned when empty, but an unsplittable unit has none, which is
  exactly the class it exists to bound. 357 of 457 thread units skipped, including the one
  unit over `pull_cap`. Now falls back to the messages' `chunk_doc_ids`; 457/457 covered.
  (This is the SECOND time that one function shipped inert — the first was the
  `Store(str(home))` signature bug — and both times its tests passed against fakes.)
  (2) **the model-echoed `part` was trusted outright** — it selects which `part_doc_ids` get
  stamped, so a bad echo marks chunks enriched that were never extracted: silent content
  loss, and they never re-queue. Now verified per thread as a permutation of the unit's real
  parts, with a logged positional fallback (`drain._stamp_part_doc_ids`).
  (3) **the W2 note fix closed only ~17% of the recall hole it targeted.** 930 notes still
  held **16,022,678 chars of tail with no vector**. The recorded cause ("notes without
  blank-line paragraph breaks") was WRONG — the largest skipped note has them throughout.
  The real cause: **`chunk_text` is a RETRIEVAL chunker and cannot round-trip a paragraph
  larger than the budget** — `_split_paragraph` word-splits via `para.split()` (collapsing
  every internal run of whitespace) and the caller rejoins with `\n\n`. The 50-word
  `overlap` also duplicates words but is NOT the binding constraint: measured against all
  930, `overlap=0` rescues **zero**. New `chunking.split_lossless` carries each break's
  separator on the preceding piece, so `"".join(pieces) == text` by construction for any
  input; pieces are marked `"split": "lossless"` so `store.note_chunks` rejoins with `""`
  while the 250 notes chunked under the old convention keep their `\n\n` reassembly. The
  round-trip check stays in both the capture path and the sweep as a GUARD, not a gate —
  the sweep deletes the only whole-body row.
  **Live migration (attended, 2026-08-31):** daemon stopped, backup verified fresh (50 min
  old). `bin/rechunk_notes.py --yes`: **944 notes / 17,909,097 chars re-chunked, 0 skipped**
  (it was 250 re-chunked / 944 skipped before `split_lossless`). Notes with an unembedded
  tail: **930 → 0**; 1,194 notes now chunked across 16,083 rows; all 11,794 new pieces
  embedded. **Gold: 0.850/0.574 before → 0.850/0.601 after** — recall held, MRR UP, well
  clear of the 0.780/0.550 floor. The MRR gain is the point: that text had no vector at all
  before. Daemon restarted and confirmed running.
  **Payload result of the whole effort, measured live:** context/unit 45,511 → 7,564 bytes;
  0 of 467 units without a `context` key; 0 with an emptied `known_people`. Do NOT quote the
  raw total-payload drop (66%) on its own — it understates the change, because the OLD queue
  was throttled (868 units against `window=600`, so `write_units` returned `window_full` and
  produced nothing) and held only 4.98MB of work against a 7,680-chunk backlog, while the new
  queue carries 2.3x more actual work. The honest metric is overhead per byte of work:
  **8.87 → 1.31 bytes sent per byte of work, −85.2%.**
  **The Windows HARDWARE QA GATE remains OPEN** — unchanged by this release; do not onboard
  Windows users.
- **Earlier: the four version files (+ `uv.lock`) were at `0.7.119`,
  RELEASED** — source `41c7f98`, dist `3c00af3`, plugin `0e2ed3f`; the index serves only
  `mcpbrain-0.7.119-py3-none-any.whl` and `install.ps1` is live (200). Full suite 3464 passed.
  **0.7.119 is the three-stage install simplification (#28/#29/#30) plus a flag audit.**
  Install goes from ~20 manual actions to ~6: `/mcpbrain:install` now CREATES the four Local
  scheduled tasks itself (checking for pre-existing ones) instead of printing a table to
  retype; `fastembed` moves to base deps with `daemon = []` kept as a permanently-declared
  empty alias so deployed `update.py` command lines keep resolving silently; a new
  `mcpbrain/connector.py` registers the MCP connector on BOTH surfaces with MSIX-aware
  Windows path detection keyed on the PACKAGE DIRECTORY (not a config file, which never
  exists on a fresh box) and writes it while Claude Desktop is DOWN; `install.ps1` drops an
  inert plan layer (100→58 lines); OCR moves off the pre-wizard critical path to a
  once-ever daemon cadence that is OFF by default on a bare `Daemon()` and enabled via the
  cadences config — before that fix any `_run_periodic_passes()` tick, including from seven
  test files, could shell out to a real `brew install`.
  **Every fresh-install command keeps `"mcpbrain[daemon]"` permanently** — the one spelling
  correct against both pre-0.7.119 wheels (fastembed extra-only) and every wheel after;
  `tests/test_install_docs_single_source.py` enforces it across all shipped surfaces.
  **Flag audit (2026-08-26), findings recorded in `config.py` docstrings — read them before
  touching these:** `schema_grounding` is INERT and was DESTRUCTIVE on multi-message threads
  (fixed); `embed_skip_tabular` is the wrong lever and should stay off permanently;
  `recall_excludes_cold` must not be enabled; `incremental_communities` saves 2.66s on a
  daily pass and would not even engage at the live 29.8% new-entity fraction. `drift_monitor`
  was flipped ON locally (author's box only). The accept signal that gates
  `bandit_auto_apply`/`lessons` had produced 12 events ever and none since 2026-06-24; it now
  excludes scheduled-task runs and records score buckets so a threshold can be set from data.
  **The Windows HARDWARE QA GATE remains OPEN** — 0.7.119 changes `install.ps1` and adds MSIX
  detection derived from bug reports, neither validated on real hardware. Do not onboard
  Windows users. Earlier: the **five** version files were at `0.7.113`,
  **released** — source `3731be5`, dist `546ef40`, plugin `2feedd8`; the index serves only
  `mcpbrain-0.7.113-py3-none-any.whl`. **0.7.113 is the `mcp` 2.x migration + backup hardening,
  and it was URGENT:** the published 0.7.112 wheel was built with an unbounded `"mcp>=1.2"`, and
  `update.py` scopes its index override to `mcpbrain=` only — so every machine's daily
  auto-update resolved `mcp` fresh from PyPI with `--upgrade` and could pull **2.0.0**, which
  deleted the 1.x low-level decorator API (`@server.list_tools()` etc.) with no shim and crashed
  the MCP server on every connect (`AttributeError: 'Server' object has no attribute
  'list_resources'`). That happened live on the author box on 2026-08-04.
  **What shipped:** the port to 2.x's `on_*` constructor-kwarg handlers returning full
  `types.*Result` models, pinned `mcp>=2.0,<3` — **plus a re-implementation of the input
  validation 2.x silently drops** (1.x's `call_tool(validate_input=True)` was the default and the
  code relied on it implicitly; 2.x's low-level server validates *nothing*, so `tool_schemas()`
  is now the single source both the advertised list and `_validate_tool_arguments` read, and it
  must never inject defaults or mutate the args dict — `brain_enrich_push` distinguishes an absent
  `extractions` from an empty one). Validation failures return `isError`, **not** a raised
  exception: a bare `ValueError` gets `code=0` plus a ~20-line traceback into the fleet's MCP log.
  2.x is **dual-era**, so this stays wire-compatible with clients negotiating `2025-11-25` (which
  is what Claude Desktop still sends — verified). Surface upgrades: safety annotations on all 26
  tools, `outputSchema` on 13, MCP **prompts** (4 routines + `draft-reply`, whose body is canonical
  at `mcpbrain/prompts/draft-reply.md` and generated into the plugin SKILL.md by
  `bin/sync_agents.py`), `resources/list_changed`, and progress notifications for `brain_graph`
  /`brain_draft_context`. Backup side: resumable upload (the old multipart path flattened a 4.24 GB
  body into one `BytesIO` — **97 failures vs 52 successes** since 2026-06-25), streaming
  encryption, `shutil.disk_usage` instead of POSIX-only `os.statvfs` (**every Windows backup
  previously raised, was swallowed, and silently never ran**), abort-safe close, archive-id frames
  as **v3 with a legacy v2 read path** (the v2 archives already on Drive stay restorable — a
  same-magic header change would have made them *silently misparse*), and `num_retries=0` because
  googleapiclient cannot re-seek a retried chunk. Verified live end-to-end from the **published**
  wheel: real Desktop handshake incl. `prompts/list`, and a full backup cycle on the real 11.92 GB
  store (4.25 GB v3 artifact, byte-exact upload, peak RSS 226 MB, peak temp exactly one store
  copy). Evidence: `docs/superpowers/specs/2026-08-04-release-verification-record.md`.
  **Open:** the **Windows HARDWARE QA GATE remains OPEN** — do not onboard Windows users. Two
  follow-ups are specced, not done: `docs/superpowers/specs/2026-08-04-mcp-server-process-lifecycle.md`
  (a live MCP server runs its **start-time code forever** — nothing signals it on update — so a
  shipped fix reaches each user on their *next client restart*, not when the wheel lands; this also
  staggered the 2026-08-04 outage) and consolidating the now-**four** parallel per-tool mappings
  (`tool_schemas`/`_TOOL_DESCRIPTIONS`/`tool_annotations`/`tool_output_schemas`) into one
  `TOOL_SPECS` record — deliberately deferred so it wouldn't invalidate this release's live
  verification. Earlier: **0.7.110 was a session-context +
  actions-hygiene release.** Three threads, all driven by observed live-store behaviour:
  **(1) SessionStart policy block** — the MCP server's connect-time `instructions` already ask
  Claude to use the brain tools/@-resources, but that text gets lost in a long system prompt and
  in practice the tools were used only when explicitly asked for. `session_hooks._TOOL_REMINDER`
  now restates it at high salience (resources-vs-tools distinction for
  voice/identity/preferences, the ToolSearch select string for the deferred recall tools, and the
  unprompted write triggers + a "never hand-edit daemon-managed records files" guardrail).
  `session_start()` is split so this timeless framing prints on **every** firing **including
  `compact`** (compaction is exactly when early-context instructions are at risk), while the
  hot.md continuity/open-actions **state** stays compact-silent as before.
  **(2) Open-actions selection fix** — `_open_actions` appended every bucket in order then
  truncated to 8 lines, so a long `overdue` list made `due_today`/`upcoming` **structurally
  unreachable**; on the live store that was the normal case (20 overdue, all 2018-2023, vs 3
  genuinely due today) so the whole budget was dead rows and today's work was never injected.
  Same bug class as the 0.7.103 expansion fix (truncating an ordered set after the fact).
  `_select_actions` now reserves per-bucket quota (3/3/2, unused redistributed), de-dupes on
  normalised text, and drops rows past the archive cutoff. **The display cutoff must not be
  stricter than the sweep** — the dashboard hands the hook the 20 **oldest** overdue rows
  (`dashboard.py` sorts ascending then caps), so a tighter filter drops every row it is given and
  starves the bucket; a guard test pins `_STALE_AFTER_DAYS` to
  `archive_stale_actions(overdue_cutoff_days=…)`.
  **(3) Actions kept clean, automatically** — `archive_stale_actions` had **no automatic caller
  at all** (only a manual `bin/consolidate.py` run) and deliberately spared *every* dated action
  ("an overdue task is high-signal"). True for a recent slip, not a 2018 deadline. It gains a
  second rule for **dated but long-dead** rows (default **730** days — far more generous than the
  120-day undated rule, so the high-signal recent-overdue case is still spared and the original
  test contract holds), marked `resolved_by='ttl_overdue'`; new **`archive_duplicate_actions`**
  collapses re-extracted copies keeping `MIN(id)`, marked `'dedup'` (blank fingerprints are
  **never** grouped — many unrelated rows share an empty string). Both are wired into a new daily
  **`action_hygiene`** cadence. Both are status-only and reversible; nothing is deleted and the
  distinct markers make each sweep separately auditable/undoable. Applied to the live store:
  open actions **3,529 → 3,069** (38 long-dead + 422 duplicates), zero long-dead and zero
  duplicate groups left. Also **`prompt_recall` timeouts raised** (`_TIMEOUT_S` 1.2→3.0s,
  `/api/core` 0.5→2.0s): a cold daemon call (first hit after ~45s idle, i.e. the normal gap
  between reading a reply and typing) measured 1.3-2.6s live, so per-prompt recall was **silently
  timing out** on a realistic share of turns. **`recall_max_distance` was investigated and
  deliberately NOT changed** — raising 0.80→0.85 recovers **zero** on-topic queries (both misses
  measured 0.864/0.878, above 0.85) while taking off-topic noise 1/8 → 5/8; note the gold harness
  calls `hybrid_search` directly so it never exercises this gate (same blind spot as the removed
  sufficiency gate). ~~**Known/open:** daemon cadence passes appear **stalled** since
  2026-07-23~~ — **RESOLVED, and this note was stale: do not re-derive it.** Verified on the live
  install 2026-08-04: `_backfill_active` is now checked **per-pass** (ten individual guards) rather
  than as one wholesale early-return in `_run_periodic_passes`, which now iterates
  `_CADENCE_PASSES` with each `_run_X` individually wrapped so one raise cannot block the rest.
  The contention that motivated finding #3 was also addressed: `BULK_LOCK_ACQUIRE_S` bounds the
  bulk-lock acquire so a stuck pass can't park the watchdog that exists to detect it, and
  `BULK_LOCK_YIELD_S` fixes the CPython lock-unfairness that previously starved the gated passes
  ("183 consecutive skip warnings, live"). **Evidence the cadences run:** `action_hygiene` — the
  0.7.110 addition this note claimed was blocked — logged on 2026-07-29, twice on 2026-08-03, and
  2026-08-04 11:06; `decay_pass`/`tier_pass` at 2026-08-04 20:25. Occasional skip lines are
  by-design (a not-due or lock-contended pass stays due and retries), not a stall. The **Windows
  HARDWARE QA GATE from 0.7.97 remains OPEN.** Earlier: **0.7.109** shipped the findings pipeline + closure durability +
  memory keep window; **0.7.108** zero-touch onboarding + Windows install fixes. **0.7.107 replaces enrichment's
  one-subagent-per-unit fan-out with a work-stealing drainer pool** — cutting subagent cold-start
  and coordinator↔subagent comms overhead. Two new MCP tools: **`brain_enrich_claim`** atomically
  leases ONE unit and returns its payload in a single call (folds `units`+`pull`; `O_CREAT|O_EXCL`
  lease so concurrent drainers never double-claim a fresh unit, with stale-lease reclaim after the
  15-min TTL), and **`brain_enrich_pending`** returns a non-claiming `{pending: N}` for the
  coordinator's loop. The `enrich-batch` subagent now **loops `claim → extract → push` up to 5
  units** then exits (bounding a drainer's context growth); the `enrich.md` coordinator routine
  spawns a **pool of 10 Haiku drainers per wave** (`pending` → spawn → `advance` → repeat until
  `pending: 0`, `PARTIAL` on a no-progress wave) instead of dispatching one subagent per unit. Net:
  subagent spawns drop O(units)→~O(units/5) (fewer cold-starts + system-prompt/ToolSearch payments =
  token AND wall-clock), coordinator leaves the per-unit loop. Existing `brain_enrich_units`/`pull`/
  `push`/`advance` are unchanged (retained for the self-contained general-purpose path); a Task-1
  refactor factors shared lease/`_unit_payload` helpers (also closing `units`' latent double-lease
  race). Built subagent-driven + adversarially reviewed (opus final review: READY TO MERGE, no
  Critical/Important); full suite 2424 pass. A planned `MCPBRAIN_ENRICH_UNITS_PER_DRAINER` env
  override was **dropped as inert** (an LLM can't read env from prompt text — K stays the "5" literal
  in the prompt). Spec/plan: `docs/superpowers/specs/2026-07-23-enrich-drainer-pool-design.md`,
  `docs/superpowers/plans/2026-07-23-enrich-drainer-pool.md`. The **Windows HARDWARE QA GATE from
  0.7.97 remains OPEN.** Earlier: **0.7.106 removed the LLM sufficiency gate.** The gate (`sufficiency.py`, `daemon.search`) spawned the `claude` CLI as a subprocess on
  **every** recall (both `brain_search` and UserPromptSubmit auto-injection) to classify each hit
  relevant/irrelevant — **~6s of pure CLI cold-start per recall**. Removed because it (a) duplicated
  the downstream LLM (recalled chunks are injected into a prompt the model reads anyway; a
  permissive "err toward true" pre-filter re-does 6s slower what the consumer does for free), (b)
  was **never in the gold-eval harness** (the recall@10 0.750 / MRR 0.514 numbers were measured
  without it; it defaulted ON in a 0.7.65 batch, not on its own evidence), and (c) is redundant with
  the cheap absolute `recall_max_distance` gate (kept — drops genuinely off-topic queries at zero
  LLM cost). Deleted `sufficiency.py`, `config.sufficiency_gate_enabled`, the `daemon.search` call,
  and `test_sufficiency.py`; regression guard in `test_recall_gate`. Recall latency drops ~6s. The
  **Windows HARDWARE QA GATE from 0.7.97 remains OPEN.** Earlier: **0.7.105 was a chunk-metadata
  indexing perf fix.** Recall (`brain_search`/`brain_actions`/`brain_context`) was timing out because the
  daemon's drain cycle pinned the single process for minutes, starving the control-API threads
  (GIL + DB contention). Root cause: several `store` queries filter chunks on
  `json_extract(metadata, …)` with **no matching index → full `SCAN chunks`** over the ~108k-chunk
  live store. Fixed with four expression indexes created in `init()` (one-time ~7.5s at daemon
  startup) — on `metadata.$.message_id`, `$.file_id`, `$.thread_id`, and the
  `COALESCE(date,date_iso)` expr — plus two query rewrites where an index alone wasn't enough:
  **`doc_ids_for_messages`** `OR`→`UNION` (SQLite won't union expression-indexes across an `OR`, so
  the `OR` form still planned as `SCAN`; each `UNION` arm is single-path and index-backed), and
  **`chunks_for_file`** `doc_id LIKE 'gdrive-<id>-%' ESCAPE`→`metadata.$.file_id` match (`ESCAPE`
  disables the LIKE-to-index optimisation; proven equivalent over 200 live file_ids incl. base64url
  LIKE-metachar ids). Per-call latency on the live store, verified through the real methods:
  `doc_ids_for_messages` 2979ms→0.2ms, `thread_chunks` (on the fleet-wide `retrieval_expand` recall
  path) 4287ms→10ms, `chunks_for_file` 432ms→2.8ms, `inbound_chunks_since` (waiting-on sweep, every
  cycle) 2882ms→42ms; identical results. TDD'd; 230 impacted tests + ruff clean. Left unindexed
  deliberately: `email_mentions` (opt-in salience sub-flag OFF; its `text LIKE` isn't indexable),
  `delete_calendar_chunks_after`/`doc_ids_for_drive` (infrequent maintenance/GC). The **Windows
  HARDWARE QA GATE from 0.7.97 remains OPEN.** Earlier: **0.7.103 was an adversarial-review
  hardening pass over the recall-quality + fleet work** (4 parallel reviewers → 7 findings + a
  simplicity sweep, each fix TDD'd + reviewed; full suite 2424, gold held 0.750/0.514). Fixes:
  **(expansion)** unified to one char budget owned by `expand_hits` that also bounds the first
  parent, and moved ALL truncation/count-capping before `_head_tail` so the injection consumer no
  longer front-truncates an ordered set and drops the 2nd-best parent; span-stitch gap marker.
  **(enrichment)** `drain` now drops `cold` chunks from the Drive file-wide `doc_ids` resolve
  before apply/mark, so a Drive extraction only marks the hot chunks it actually covered (was
  over-marking cold siblings → broke cold-reversibility on 127 live files); shared `_chunk_key`.
  **(contextual BM25)** the `fts_context_version` marker is stamped at write time and encodes
  whether the prefix was actually applied (raw writes stay v0), so a contextual_retrieval OFF→ON
  toggle self-corrects and fresh rows aren't reprocessed; `_fts_text` reads the flag from the
  passed `home`; `embed_doc` flag-gated. **(fleet)** `fleet_flag` coerces values (a string
  `"false"` no longer force-enables) with a local-kill-switch precedence; `read_org_config`
  returns `None` on a transient fetch failure so `merge_org_config` KEEPS the staged overlay
  instead of wiping `org_pin`/`fleet_secret` on a Drive blip, and skips no-op writes; the startup
  merge is gated on a Google token existing (no per-boot Drive I/O / warning on non-authed
  installs). Plan: `docs/superpowers/plans/2026-07-23-review-fixes.md`. The **Windows HARDWARE QA
  GATE from 0.7.97 remains OPEN.**
  **0.7.102 fixes the caller-half of the
  0.7.90 org-config fallback bug:** `daemon._maybe_merge_org_config` guarded on
  `config['fleet']['folder_id']` and early-returned for the common case (not set at setup), so it
  never called `merge_org_config` — defeating that function's own baked-in `FLEET_FOLDER_ID`
  fallback. Net effect: the fleet `org_pin` **and** the 0.7.101 fleet feature flags
  (`retrieval_expand`) **reached nobody** on the common-case install. Now the daemon resolves the
  folder the same way `merge_org_config` does (explicit → `org_defaults.FLEET_FOLDER_ID`) and only
  skips when neither resolves. **This is the release that actually makes the fleet-wide
  `retrieval_expand` enable take effect** — installs pick up the fix via daily wheel auto-update,
  then stage `org_config.flags` and activate injection expansion on next daemon start. (Verified
  end-to-end on the author box: merge staged `flags.retrieval_expand=true`, `org_pin` preserved,
  `retrieval_expand_enabled()` → True.) The **Windows HARDWARE QA GATE from 0.7.97 remains OPEN.**
  **0.7.101 makes `retrieval_expand`
  fleet-flippable** and enables it fleet-wide. New generic mechanism: `org-config.json`'s
  allowlist gains `"flags"`, and `config.fleet_flag(home, name, default)` resolves any feature
  flag by precedence **org overlay (`org_config.flags[name]`, org wins) → top-level config →
  default**; `retrieval_expand_enabled` delegates to it. So enabling org-wide is
  `org-config.json = {"flags": {"retrieval_expand": true}}` (staged into `config['org_config']
  ['flags']` on each install's next daemon start). Any future feature flag is fleet-flippable the
  same way. A **tabular/cold expansion-skip was built and reverted**: the rep-chunk signal was
  unreliable (cold false-positived a prose email → lost hits; untagged tabular missed) and it
  suppressed roster/calendar tables that are often the actual answer; expansion is bounded (4k
  cap) and `brain_search` never expands, so tabular expansion is low-harm — no skip shipped.
  Spec/plan: `docs/superpowers/specs/2026-07-22-expansion-tabular-skip-fleet-flag.md`,
  `docs/superpowers/plans/2026-07-22-expansion-tabular-skip-fleet-flag.md`. The **Windows
  HARDWARE QA GATE from 0.7.97 remains OPEN.**
  **0.7.100 (released) is the recall-quality
  retrieval work.** Two levers shipped, one behind a flag; two others were built, gated on the
  live store, and **reverted** (the gate did its job). What ships:
  **(C) contextual BM25** — `embed.contextual_prefix` is now folded into the **FTS/keyword arm**
  too (not just embeddings), completing the existing default-ON `contextual_retrieval` feature;
  a bounded `store.reindex_fts_batch` backfill (wired into `index_pending`, FTS-only, no re-embed)
  brings existing rows up. Validated: gold holds recall@10 0.750 / MRR 0.514.
  **(A) injection-only small-to-big expansion** (`retrieval_expand`, **default OFF**) — enriches
  ONLY the UserPromptSubmit auto-RAG path (`prompt_recall`), NEVER `brain_search`'s flat candidate
  list. Consumer-split: `daemon.search(…, expand=False)` calls `retrieval_expand.maybe_expand`
  (no-op unless `expand=True` AND the flag is on); `/api/recall` reads `expand` from the body;
  `brain_search` never sets it; `prompt_recall` sets it and uses larger formatting caps
  (1500/4000 vs the flat 200/1200) so stitched context isn't re-truncated. Deterministic gates:
  brain_search gold UNCHANGED (0.750/0.514), injection context 632→2469 avg chars within the
  4000-char cap. **`retrieval_expand` ships OFF** — flip it per-machine to eyeball injected
  context on/off before any fleet-wide enable.
  **REVERTED after gating (do NOT resurrect without new evidence):** a **cross-encoder reranker**
  (fastembed MS-MARCO MiniLM) genuinely ranked this personal email/Drive corpus WORSE than the
  existing three-axis RRF (MRR 0.514→0.354 with a loaded model) — dropped; and a **first
  expansion attempt wired into `daemon.search` for all consumers** cratered `brain_search`
  recall@10 (0.750→0.300) by capping the candidate list — that mis-wiring is what (A)'s
  consumer-split fixes. Specs/plans: `docs/superpowers/specs/2026-07-22-recall-quality-expansion-design.md`,
  `…/2026-07-22-expansion-injection-followup.md`, `docs/superpowers/plans/2026-07-22-expansion-injection-only.md`.
  The **Windows HARDWARE QA GATE from 0.7.97 remains OPEN** — do NOT onboard Windows users until it passes.
  **0.7.99 (released) is the shared-drive
  ingest-cache CENTRALIZATION**: `.mcpbrain-cache/` no longer lands in every team drive's root —
  each source drive's cache is now stored centrally at `<fleet folder>/ingest-cache/<source_drive_id>/.mcpbrain-cache/`
  (inside the MCPBrain Backups shared drive). Achieved WITHOUT touching `ingest_cache.py`: a new
  `DriveFleetStorage(base_path=…)` prefix + `fleet_storage.cache_storage_factory` (rooted at the
  fleet folder via `centralized_cache_storage`) that both call sites (`sync/__init__.py`,
  `onboarding.py`) route through; per-drive scoping (GC/revocation/bootstrap) preserved because each
  drive keeps its own `base_path` subfolder. Flag `ingest_cache_central` (default **ON**,
  org-config-flippable) with automatic in-drive fallback if no fleet folder resolves. One-shot
  cleanup `bin/relocate_ingest_cache.py` (dry-run default, `--delete-legacy`) removes the legacy
  in-drive folders — **run once, only AFTER the fleet has auto-updated to ≥0.7.99** (runbook §1e).
  Spec/plan: `docs/superpowers/specs/2026-07-22-centralize-ingest-cache-design.md` /
  `docs/superpowers/plans/2026-07-22-centralize-ingest-cache.md`. Follow-up (out of scope, flagged):
  the escrow keys live in the all-members-readable fleet folder — worth locking down. The **Windows
  HARDWARE QA GATE from 0.7.97 remains OPEN** (see below) — do NOT onboard Windows users until it passes.
  **0.7.98 (released) bundled two post-0.7.97 fixes from concurrent sessions:**
  **(1) Drive-doc enrichment matching (fix)** — Drive documents were effectively **never enriched
  into the graph** via the thread-enrich drain path: `_group_key` (batching), `reassemble_thread`,
  and `store.doc_ids_for_messages` disagreed on a Drive chunk's identity, so the extraction's
  `message_id` (= `file_id`) matched no chunk and drain skipped **every** Drive apply (95% of 11,782
  "matched no chunk" warnings on the live store; ~85k Drive chunks stuck `enriched=0`, re-queuing and
  burning Haiku). Fixed by aligning all three on **`file_id` as the Drive doc's identity** (whole doc
  = one thread): `_group_key` groups Drive chunks by `file_id`, and `doc_ids_for_messages` resolves
  an id matching a chunk's `metadata.file_id` to every chunk of that file (email/`doc_id` resolution
  unchanged). Verified read-only on the live store (the 2,303-chunk PDF now resolves file_id→all its
  chunks). **Fix-forward — no chunk had hit the give-up cap, so no remediation.** Spec:
  `docs/superpowers/specs/2026-07-21-drive-enrichment-match-design.md`.
  **(2) the two 0.7.97-review deferred Windows Minors, now FIXED** — uninstall removes the
  Startup-folder `.lnk` (shared `_startup_shortcut_path`); `doctor._true_os_arch` detects Rosetta 2
  (`sysctl.proc_translated`) so an x86_64 interpreter on Apple Silicon reads OS arch as arm64 →
  `arch_line = "emulated — expected"`.
  **0.7.97 was the Windows install rework
  (use-the-platform)** — it corrects a misdiagnosis at the root of the 0.7.95/0.7.96 Windows work.
  A real Windows-on-ARM install proved: (a) **native ARM64 is not viable** — `sqlite-vec`,
  `cryptography`, `pymupdf`, `leidenalg` ship **no `win_arm64` wheels** (so the 0.7.95 arch-native
  `install.ps1` failed outright); (b) **uv already installs x86_64 CPython by default on ARM64**
  and Windows runs it transparently under Prism emulation; (c) the original "onnxruntime crashes
  under emulation" was a **missing x64 `MSVCP140_1.dll`** (likely from installing the ARM64 redist
  first → version-skip), NOT an emulation incompatibility. So the installer now **uses the
  platform**: slim `install.ps1` = ensure uv → ensure the **x64** VC++ redist (x64 ONLY, never
  arm64) → `uv tool install --python <x64-pin> "mcpbrain[daemon]"` → `mcpbrain setup` (no
  arch-detection, no Python provisioning). Plus the downstream fixes a real ARM64 install exposed:
  the run-at-logon shim reverted to the **absolute `mcpbrain.exe`** (the 0.7.96 signed-`pythonw`
  shim resolved a bare `pythonw` not on PATH → daemon never started at login); `cli.py` forces
  **UTF-8 stdio** (doctor's `✅/⚠️` glyphs crashed cp1252 Windows consoles); a durable
  **`mcpbrain/vcruntime.py`** safety net (`app_dir()/vcruntime` on the DLL search path via
  `add_search_dir`, populated from an MS-signed x64 copy by a `doctor` repair — survives reinstalls)
  as a fallback if the redist ever leaves onnxruntime unable to load; `doctor.arch_line` now reads
  x64-on-ARM64 as **"emulated — expected"**; the tray gains the Startup-shortcut fallback; the
  `mcpbrain.maintenance` import is optional (no wheel-install warning). Gates green at release
  (full suite passed, ruff clean). **HARDWARE QA GATE STILL OPEN (runbook §5):** 0.7.97 is published
  (safe — existing installs auto-update only the daemon wheel; `install.ps1` is opt-in,
  used only when someone runs a Windows install), but the reworked installer is **not yet validated
  on a real ARM64/x64 Windows box — do NOT onboard Windows users until that QA passes.** (The two
  deferred review Minors that were noted here are now **fixed in 0.7.98**, above.) Earlier:
  **0.7.95/0.7.96 were the (now-superseded) arch-native
  Windows preflight-installer releases** — 0.7.96 also removed the plugin's top-level `bin/` (shims
  + `monitors/`) that **fails claude.ai marketplace validation** (a `test_no_toplevel_bin_dir` guard
  prevents regressions; that removal STANDS). The lazy embedder, wizard-owned model download,
  `[daemon]` optional dep + `update.py` reinstalling `mcpbrain[daemon]` from
  that line **remain** (the `.mcpb` bridge does NOT — removed 2026-08-24, see above); only the native-ARM64 install strategy was replaced. Earlier:
  **0.7.90 was the org-baseline ACTIVATION release**: it fixes `fleet.merge_org_config` to fall back to
  `org_defaults.FLEET_FOLDER_ID` when `fleet.folder_id` is unset (the common case) — the
  prerequisite for the fleet-wide `org_pin` to reach installs at all (it previously early-returned
  and reached nobody) — plus graph-explorer polish (particle/curvature/hover + search-driven ego
  jump). With 0.7.90 deployed, the `org_pin` (fleet_secret + embed_model=bge-small, dim=384,
  chunker_version=v1, enrich_logic_floor=1, default relation allowlist) is distributed via
  `org-config.json` in the fleet folder, activating the org-baseline on each install's next daemon
  start. The real-Drive read+write paths were validated live (16 shared drives enumerated;
  export() confirmed; cache publish/import/apply + curator↔member snapshot + contribution round-trip
  against real Drive, cleaned up). Earlier: **0.7.89 ships the complete
  org-baseline feature** (org shared graph + personal overlay): shared-drive ingest cache
  (subsystem A), curated org graph — contribution edge / curator / consumer import (B),
  onboarding baseline-bootstrap (C), a full hardening pass, real LLM fuzzy-merge adjudication via
  the async enrich-spool, Phase-D convergence tests + `/graph` origin colouring + cache/curator
  `/api/status` metrics + `docs/ORG-BASELINE-ROLLOUT.md`, and A#4 (cache the enrichment payload so
  importers skip Haiku re-enrichment on shared-drive docs). Also pytest-xdist parallel-by-default.
  **Fleet-wide enablement gates on distributing `fleet_secret` via `org-config.json`** — nothing
  content-shaped, no cache, and no contributions move until the pin is present (see
  `docs/ORG-BASELINE-ROLLOUT.md`). Earlier: **0.7.88 fixes the
  `bin/consolidate.py` migration itself**, surfaced by its first attended run on the live
  store: `meeting_source_doc_ids()` and `meeting_series_for_old()` both assumed provenance via
  `email_entities`/`entity_relations.source_doc_id`, which calendar-sourced meetings never
  populate (the calendar-chunk enrichment path writes `attended`/`instance_of`/`involved_in`
  relations with the bare Calendar event id in `evidence` but never threads `source_doc_id` or
  `email_entities` through) — this made `meetings-reset` find 0 of 294 legacy meetings' chunks
  to re-extract, and `meetings-retire` retire 0 of them even after re-extraction produced
  genuine series. Both functions now also match via a shared Calendar event id (base-event-id
  comparison, so a recurring series' per-instance date suffix doesn't block the match), same
  ambiguous-returns-None non-destructive policy. **The live-store run itself: attended, topics
  phase clean (1,508 merged → 1,484 canonical, gold gate held), meetings phase partially run**
  — 28 of 294 legacy meetings retired into 6 genuine re-extracted series so far; the remaining
  266 are non-destructively left (most still draining through re-extraction, a smaller subset
  permanently unrecoverable because their source email chunks were already pruned by the
  routine retention job) — **re-running `bin/consolidate.py meetings-retire` later is safe and
  expected** (idempotent: already-retired ids are skipped, left ones get a fresh chance) to
  sweep further as re-extraction catches up. Gold gate held at recall@10 0.750 / MRR 0.564
  across every checkpoint of the run.
- **0.7.87 ships series/topic
  consolidation** (write-time deterministic keying: meetings→org-scoped `meeting-<org>-<series>`
  entities with append-only `entity_observations` occurrences, driven by LLM `series_name`/
  `occurrence_date`; topics→`normalize_topic` = inflect-singularize + curated synonym map;
  calendar `recurringEventId` capture + opportunistic `calendar_series` annotation; attended,
  backup-gated migration `bin/consolidate.py` — built and shipped, first live run described
  above). Both kill-switches (`meeting_series_enabled`/`topic_consolidation_enabled`) default ON.
  0.7.87 also fixes the gold-eval gate (the `--gold` harness + migration runbook now measure the
  PRODUCTION three-axis path — recall@10 0.750 / MRR 0.564 — not the relevance-only baseline that
  misleadingly reads MRR 0.281), and folds in concurrent-session work (graph stored-XSS escaping +
  search LIKE-escape, radial-layout default, `merge_entities` observation/email repointing + loser-
  alias carry). 0.7.85 added graph
  readability (clustered map + semantic zoom); **0.7.86 fixes issue #4** — `_candidate_pairs`
  now restricts merge-review candidate generation to name-identity types (person/org/project),
  the same allowlist as `_deterministic_merges` (#23) and `apply_duplicate_verdicts`, cutting
  the live pair count 365,895→25,711 and keeping structural entities out of the merge queue.
  Issues #23 and #24 closed (fixed in 0.7.74 / removed in Session 3). 0.7.78–0.7.82 shipped
  Session-4 (brain-review: AI-adjudicated graph hygiene on a daily cadence — reversible/
  capped appliers) + the interactive knowledge graph (Sigma/force-graph explorer at `/graph`);
  0.7.83 added the live force-graph renderer; **0.7.84 hardens the review appliers** —
  they target the finding's own stored `ref_id`/type (via `store.get_finding`) so a
  malformed unattended verdict can't redirect a mutation, skip self-pair merges, and the
  daily `resolve_entities`/`review` cadences are correctly documented as ON-by-default.
  Earlier: 0.7.77 — source, dist index, and plugin manifests are in step. 0.7.76 shipped Session-3
  efficiency (deterministic sender person-entities so Haiku extracts only body-mentioned
  people, trivial-thread short-circuit, `spool_thread_cap` default 500→2000, `parallel_backfill`
  removed, `resolve_entities` wired into a daily cadence). **0.7.77 fixes a CRITICAL bug that
  0.7.76 introduced:** the daily `resolve_entities` cadence + deterministic sender-email stamping
  would have irreversibly merged distinct people who share a role/shared inbox (`office@`/`info@`);
  now `is_role_address()` blocks role-address groups in `_email_equality_merges` and refuses to
  key any person on a role address. Also broadened trivial-thread cues (was dropping short
  commitments). Below the state line: 0.7.72 shipped the Session-1
  enrichment-efficiency work (provenance stamping, message-metadata off the model, bigger
  batches, strict push schema) + the cold-recall decouple. 0.7.73 adds Session-2 graph-depth
  (header `email_addr`, deterministic org default + `works_at`/`mentioned_with` relations,
  reconciled entity/relation vocabulary, temporal `entity_observations`, and write-time
  email/token dedup — `write_time_dedup` now default ON). 0.7.74 fixes the
  `_deterministic_merges` structural-collapse bug (issue #23). 0.7.75 keeps the enrich
  **coordinator on Sonnet** (Claude Code scheduled tasks only offer Auto permission mode on
  Sonnet — a Haiku coordinator stalls unattended; executor subagents stay Haiku) and raises
  throughput caps (units/wave 30, producer window 600, subagent fan-out ~12, hourly wave cap 15).
- **`_deterministic_merges` structural collapse — FIXED in 0.7.74 (issue #23).** It used to group
  by `(type, canonical_key)` across ALL types, so structural nodes (document/thread/topic/…)
  sharing generic titles ("Untitled document") collapsed — ~3,980 merged in one shot on a
  real-corpus copy. Now restricted to name-identity types (`person`/`org`/`project`) via an
  allowlist (fail-safe). Note: `resolve_entities` still has **no live caller** — wiring one in
  remains a separate, deliberate step.
