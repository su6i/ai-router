# AI-Router — Architecture

> **Status: Executing & Evolving.** (See [CLAUDE.md](../CLAUDE.md) for overarching project rules and conventions).

## Current state vs plan

| Feature | Status | Notes |
|---------|--------|-------|
| Gateway & Worker | **Done** | `delegate.py` single entry point |
| MCP Server | **Done** | `mcp/server.py` exposing capped tools |
| Exact-hash Cache | **Done** | Local SQLite exact-hash deduplication |
| Schema & Ingest | **Done** | Postgres ledger per WO 0007 |
| Cost Report | **Done** | SQL aggregations per WO 0002 |
| Budget Caps | **Done** | Enforced per WO 0003 |
| Prometheus Exporter | **Done (T-984)** | Stdlib-only `src/prometheus_metrics.py` + `monitoring/` configs (`--profile monitoring`) |
| Semantic Cache / RAG | **Rejected/Shipped** | Phase 3a (rules retrieval) and Phase 3b (code retrieval, `r code` — see [CODE-RAG.md](CODE-RAG.md)) shipped; semantic response caching (Phase 3c) stays rejected |

## 1. Why this exists

Three goals, in priority order:

1. **Cost reduction** — stop burning the premium Claude (Opus) budget on grunt work.
   Route light/mechanical tasks to cheap or free models; keep the expensive brain
   for judgment, architecture, and review.
2. **Observability** — know exactly what every model costs, per run / session /
   commit / project / day, with an operational metrics stack (Prometheus + Grafana).
3. **Reuse (RAG / semantic cache)** — never pay twice for the same answer; inject
   relevant prior work as context so the premium model does less.

Secondary goal: this is a **DevOps portfolio piece** (Docker, Postgres, pgvector,
Prometheus, Grafana, migrations, 12-factor config, headless runtime).

## 2. High-level architecture

```
                         ┌─────────────────────────────────────────────┐
                         │  Opus 4.8 (orchestrator / pre-router brain)  │
                         │  classify → delegate down → review up        │
                         └───────────────┬─────────────────────────────┘
                                         │  prefix override wins; else auto-classify
              ┌──────────────────────────┼───────────────────────────────┐
              ▼                          ▼                                ▼
      ┌───────────────┐        ┌──────────────────┐            ┌──────────────────┐
      │ FREE tier     │        │ CHEAP coders     │            │ QUALITY / HEAVY  │
      │ agy (sub)     │        │ deepseek flash/  │            │ sonnet5, grok,   │
      │               │        │ pro, minimax     │            │ fable5           │
      └───────────────┘        └──────────────────┘            └──────────────────┘
                                         │
                       src/delegate.py (single gateway, provider-echoed proof)
                                         │  appends one JSON line per call
                                         ▼
                    ~/.local/share/.../ai-router/data/audit.log   (source ledger)
                                         │  ingest (idempotent, keyed by response_id)
                                         ▼
        ┌──────────────────────────────────────────────────────────────────────┐
        │  Postgres 17 + pgvector   (system of record, in Docker/Colima)         │
        │   • usage         — every call, full detail  → SQL dashboard + exporter │
        │   • prompt_cache  — prompt/response + embedding → semantic cache / RAG  │
        └──────────────────────────────────────────────────────────────────────┘
              │                         │                              │
              ▼                         ▼                              ▼
      amir router cost           prometheus-exporter            semantic cache / RAG
      (CLI, ad-hoc SQL)          (/metrics from usage)          (pre-router interception)
                                         │
                                         ▼
                               Prometheus  →  Grafana
                               (time-series)  (dashboards-as-code)
```

## 3. Components

| Component | Tech | Responsibility |
|---|---|---|
| **delegate.py** | Python + httpx | Single LLM gateway, lives at `src/delegate.py` in this repo (state — cache/audit/sessions — stays in the vault, never in git). Provider-echoed proof, cost calc, session memory, worker mode (`--files`: cheap model reads/writes files on disk directly, verified via a caller-supplied command, only a short summary returns to the caller — see private `DELEGATE-TOOL-DESIGN.md`), agent mode (`--agent`: an agentic CLI — `agy`/`codewhale` — performs its own tool-calls in the workdir; the launch binds `--add-dir <workdir>` so `agy` writes to the target rather than its sandbox scratch, and change detection falls back to a filesystem snapshot outside a git repo — a 0-change/verify-fail run is surfaced as `UNVERIFIED`, never a silent `COMPLETED`), audit ledger. Claude models reachable only in the *quality/heavy* tier (see §5). The `agy` worker channel invokes `agy` with `--output-format stream-json` (T-960; was `json`, see §5), which exposes a stable `conversation_id` and REAL `usage.input_tokens`/`output_tokens`/`cache_read_tokens` — the router previously recorded zeros and marked cost "unknown" here; that was a router bug, not a limitation of the `agy` CLI, and is now fixed (cost stays $0-by-subscription, but the token counts are real). `--session-key` resumes that same `conversation_id` across separate invocations, persisted in `<DATA_DIR>/worker_sessions.json` (never git), pruned after 24h, self-healing on a stale/unknown id (one silent cold retry, never a hard failure). On a verify failure the `agy` channel gets exactly ONE self-fix round: the verify command, exit code, and a truncated+redacted tail of its output are sent back into the SAME warm conversation (not a full context replay) so the model pays for the delta, not a re-read — opt out with `--no-self-fix`; the ledger records `self_fix_rounds`/`self_fix_outcome`. |
| **Channel Registry** | JSON file | Controls access to the available channels (`agy`, `codewhale`, `codex`, `copilot`). Checked at runtime before delegating via `delegate_agent`. Enforced by `channels.json` and the `AI_ROUTER_DISABLE_CHANNELS` env var. |
| **src/doctor.py** | Python, stdlib-only | `r doctor` self-healing checks (MCP registration, handshake, hooks, permissions, launchd, vault env, database, guard fail-open metrics). Exposes `--fix` for MCP registration idempotently. |
| **Guard observability (`hooks/guard_log.py`, `src/guard_metrics.py`)** | Python, stdlib-only | Structured JSONL logging of every guard decision (`pass`, `warn`, `block`) and fail-open exception (`fail_open`, with `error_type` and truncated `error`) across Claude Code (`hooks/*.py`) and Antigravity (`hooks/agy/*.py`) guard hooks to `<vault>/data/guard_events.jsonl` (overridable via `AI_ROUTER_GUARD_EVENTS_LOG`). `src/guard_metrics.py` aggregates per-guard counts, `block_rate`, `fail_open_rate`, and anomaly flags (`has_fail_open`, `all_fail_open`) over a configurable window; surfaced read-only by `r doctor` (`guard-metrics` check, T-978). |
| **SessionStart continuity hook** | `hooks/session_start_brief.py`, stdlib-only | Claude Code `SessionStart` hook. Replaces the legacy pointer-only bash hook with a retrieved brief (raw JSONL transcript path for this and the previous session, open `TODO.md` items, RAG-retrieved `session_chunks` filtered for ping-noise and boosted for resolution-bearing headings, vault inbox listing, fallback pointer tail), hard-capped at 4500 chars. Fails safe to the legacy pointer text (never a hang, never a nonzero exit) when Postgres is unreachable, the embedding model isn't already cached on disk, or retrieval exceeds a 6s wall-clock budget. Registered via `r doctor --fix` (`sessionstart-rag` check). |
| **mcp/server.py** | Python, stdlib-only | Hand-rolled stdio JSON-RPC MCP server (protocol revision 2025-11-25) exposing the same `delegate.py` as two capped MCP tools (`delegate_research`, `delegate_worker`) — see private `MCP-SERVER-DESIGN.md`. Registered once at user scope so every MCP host (Claude Code first) can discover cheap delegation without a CLI call. No uncapped chat tool; ledger rows tag `via: "mcp"`. |
| **Postgres + pgvector** | `pgvector/pgvector:pg17` | System of record. `usage` (ledger) + `prompt_cache` (RAG). |
| **ingest** | Python + psycopg | Idempotent load of `audit.log` → `usage` (INSERT … ON CONFLICT DO NOTHING on `response_id`). |
| **cost dashboard** | Python + psycopg | `amir router cost` — ad-hoc SQL aggregations (run/session/commit/project/model × day/week/month/year). |
| **exporter** | `src/prometheus_metrics.py` (stdlib-only) | Zero-dependency Prometheus 0.0.4 text exposition exporter for guard decision/fail-open metrics (`src/guard_metrics.py::aggregate_guard_events`) and RAG collection freshness (`src/rag_ingest.py::rag_freshness`, fail-open to `ai_router_rag_db_up 0`). Supports `--once`, atomic `--write-textfile`, and `--serve` (`/metrics`, `/healthz` on port 9108). |
| **Prometheus** | `prom/prometheus` | Scrapes the exporter; stores time-series. |
| **Grafana** | `grafana/grafana` | Dashboards provisioned as code. Two data sources: Prometheus (graphs) + Postgres (detail tables). |
| **semantic cache / RAG** | pgvector + local embeddings | Pre-router interception (see §6). |
| **local embedder** | `intfloat/multilingual-e5-small` (384-d, ONNX/CPU, offline, free) | Multilingual (fa/en/fr) prompt embeddings for the cache. Chosen for CPU/offline/free; dim 384 is wired into the schema. |
| **sessions index** | `src/sessions_index.py` | Indexes agent session histories (`workspace/SESSION.md`) by date/heading → `session_chunks` (pgvector HNSW). Exposes `r sessions` and `collection: "sessions"` in the MCP `rules_lookup` tool. `_extract_date()` normalises every extracted date to canonical ISO `YYYY-MM-DD` (Latin digits only) via `src/jalaali.py`: Persian-Indic/Arabic-Indic digits are transliterated, and a Jalali (Solar Hijri) year (1300-1499) is converted to Gregorian; a candidate that doesn't form a valid date under either calendar falls through to the next extraction pattern and ultimately stores `NULL` rather than a wrong date. `sessions_index.py backfill-dates` is a one-shot, idempotent migration that rewrites existing non-canonical rows (T-955). `search_sessions()` / `cmd_search()` apply bounded multiplicative recency decay (`weight = floor + (1 - floor) * 0.5 ** (age_days / half_life_days)`, default `half_life_days=90.0`, `floor=0.5`, neutral `0.75` for missing/malformed dates, over-fetching `max(k * 4, 20)` candidates; override via `AI_ROUTER_SESSION_DECAY_HALF_LIFE_DAYS`, `--half-life-days`, or disable via `0`/`--no-decay`, T-982). |
| **inter-session messaging** | `send_note` MCP / `r note` | Turn-boundary asynchronous message bus between isolated sessions. Notes are durably stored in `<vault>/agent-projects/<project>/workspace/inbox/` with YAML frontmatter (`from`, `to`, `created`, `priority`, `read`, optional `subject`, optional free-form comma-joined `answers` omitted when unset/empty). Not real-time interruptible. |
| **task-note routing** | `route_task` / CLI | Inter-session routing layer. Executes a task-note from another agent with strict push/merge refusal and a $0-first executor ladder (`agy` → `codewhale`/`flash`). Optionally reports back via `send_note`. |
| **telegram file delivery** | `send_to_owner` | CLI and MCP tool delivering files directly to the owner's Telegram chat as document attachments (bypassing model context). |
| **telegram dashboards** | `src/dashboards.py` / `dashboard_push` | Two pinned, edit-in-place Telegram messages (unread-inbox digest via `list_notes(..., peek=True)`; open-tasks digest parsed from `_memory/QUEUE.md`'s `## 🎯 ترتیبِ اجرا` table), both footed with a RAG-ingest-freshness line read from `<DATA_DIR>/last_ingest.json`. Content is hashed so an unchanged render makes zero Telegram calls; edits fall back to a fresh send+pin if the pinned message was deleted. `send_note()` fires a best-effort short ping plus an inbox-dashboard refresh on every note (never blocks or loses the note on a Telegram outage). |
| **code index** | `src/code_index.py` (tree-sitter `>=0.25,<0.26` + stdlib `ast`) | Phase 3b: AST function/class chunks of tracked `*.py`/`*.sh` → `code_chunks` (pgvector HNSW) + static call graph `code_edges`. Chunking runs in an isolated child process (native-lib segfault guard, see [CODE-RAG.md](CODE-RAG.md)). Query-only API: `r code` / MCP `code_lookup`; nothing in `delegate.py` imports it. |

**Worker Context Discipline**: To prevent worker/agent models from wasting tokens on large files, a context discipline pack now ships. It includes a strict reading-rules template (`AGENTS-context-discipline.md`) injected as a cache-friendly constant preamble in all prompts, and an auto-generated compact repo map (`src/repo_map.py`) to guide initial symbol discovery.

**Standing worker rules injection**: `build_worker_prompt()` (`src/delegate.py`) also auto-injects `<agent-projects>/_memory/WORKER-RULES.md` — the accumulated, hard-won list of recorded worker defect patterns — under a `## Standing worker rules` heading, right after the context-discipline preamble. Path resolution reuses the existing `AGENT_PROJECTS` module constant (same resolver `src/dashboards.py` uses for `QUEUE.md`); a missing or empty file is silently a no-op, never an error. The injected text is capped at 16000 chars — sized so the real ~11 KB file fits whole; a 4000-char cap silently dropped 64% of it, including most of the recorded defect patterns, which is the opposite of the point — (truncated with a `… (truncated)` marker, warned once per process on stderr) and cached per process on `(path, mtime)` so an unchanged file is read at most once regardless of how many delegations run.

**RAG Index & Auto-Ingest**: The RAG index is exclusively owned and managed by the `ai-router` architect (nobody ingests by hand). Incremental auto-ingestion is orchestrated by event triggers: a git `post-merge` hook updates `rules`, while a 30-minute cron sweep and inbox-note delivery update `sessions`. The index freshness state is durably tracked in `<vault>/data/rag_state.json` (schema: per-collection dict containing `last_ingest`, `status`, `docs`, `chunks`, `stale`). A collection is strictly considered `stale` if its last ingest is more than 24h old or if the last run failed. The `rules` collection ingests `.agent/constitution/rules/*.md` (excluding `DIGEST.md`) plus per-repo docs (`docs/**/*.md` excluding `fa/`, `*.fa.md`, `legacy/`, and root `CLAUDE.md`/`ARCHITECTURE.md`) for every repo returned by `code_index.get_repo_roots()`, stored with repo-scoped paths (`<repo>/<rel_path>`) and discriminated by `repo` via `src/repo_identity.py`. Legacy bare `ai-router` doc paths are migrated in place without duplicate chunks. `skills` (`src/skills_index.py`) ingests both `.agent/constitution/skills/*.md` and installed-only skills from `<installed_root>/<name>/SKILL.md` (plus `references/**/*.md`, excluding `fa/` and `*.fa.md`), where `installed_root` defaults to `~/.claude/skills` and is overridable via `AI_ROUTER_INSTALLED_SKILLS_ROOT` or `<vault>/data/installed_skills_root.json`. Every chunk records honest `repo_commit` provenance from the repository the file actually lives in (`git -C <dir> rev-parse HEAD` via `repo_identity.git_head_commit()`, or literal `installed` for installed-only skills). The `rules` ingest reads its constitution corpus from the current working directory, and `.agent/constitution` is an untracked local symlink to the central clone — absent inside a `git worktree` checkout. Because the ingest ends with a garbage collector that deletes every indexed path missing from the current corpus, a reindex from a worktree used to wipe the whole rules corpus and leave a docs-only index that still answered queries. `ingest()` therefore refuses an empty rules corpus before it opens the Postgres connection; `AI_ROUTER_RULES_ALLOW_NO_CONSTITUTION=1` is the explicit opt-in for a checkout that genuinely has no constitution. Every `repo` value written by any ingest path is validated first through `src/repo_identity.py` (T-956) — a name that is empty, `.`/`..`, contains a path separator, or starts with `-` raises `InvalidRepoIdentity` rather than being silently indexed, which is how a mistyped CLI invocation once left a `repo = '--help'` row in `session_chunks`; `src/cleanup_invalid_repos.py` is the one-shot, idempotent cleanup for rows written before this check existed.

**Bootstrap vs. content**: `install.sh` + `scripts/rag_bootstrap.py` (repo root / `scripts/`) create the four collections listed above as empty Postgres tables by calling each indexer's `init_db(conn)` — the schema is public and reproducible from a clean clone. Populating them (`rag_ingest.py --collection all`) is a separate, per-machine step whose output — the ingested rows themselves, plus `<vault>/data/` (cache, audit log, session memory) — never lives inside this repo's tracked tree, so there is nothing to `.gitignore`: the boundary is structural (vault directory vs. repo directory), not a filter applied after the fact.

## 4. Data model

```sql
-- one row per LLM call
usage(
  response_id PK, ts timestamptz, project, commit_sha, session_id,
  model_asked, model, input_tokens, output_tokens, cache_tokens,
  cost_usd numeric(12,6), latency_s numeric)

-- semantic cache / RAG store
-- NOTE: prompt_cache and RAG phase 3 are out of scope by design (exact-hash caching only).
-- Kept here for historical context only.
prompt_cache(
  id, created, project,
  repo_commit,          -- code-state key: NEVER serve an answer from a different code state
  prompt, prompt_hash,  -- prompt_hash = exact-match fast path (sha256)
  response, model,
  embedding vector(384))-- cosine HNSW index
```

`repo_commit` on the cache is the safety valve: for coding, the same prompt against
a changed codebase needs a different answer, so a hit requires matching code state.

`worker_sessions.json` (vault `<DATA_DIR>/worker_sessions.json`, plain JSON, not
Postgres) is separate, process-local CLI state: `{session_key: {conversation_id, ts}}`,
mapping a caller-supplied `session_key` to the live `agy` `conversation_id` for
`--session-key` resume (see §3). It is pruned on write (24h TTL) and never committed —
this is resumable-session bookkeeping, not billing data, so it deliberately does not
live in the `usage` ledger table.

## 5. Model fleet & task-division policy

Principle (per `cost-aware-llm-pipeline`): **start at the cheapest tier that can
plausibly do the task; escalate only on failure.** An explicit prefix from the user
always overrides the classifier.

| Tier | Models | Assigned work |
|---|---|---|
| **FREE** | `gemini-flash` — **the default for research AND code since D-233 (2026-09-04)**, resolved at call time against the live `agy models` catalog (today Gemini 3.8 Flash), so no generation is pinned in code; `agy` remains the pro-family alias. Resolution compares catalog versions numerically (`3.10` > `3.9`) and tests enforce that no catalog model for routed families is newer than alias resolution (detecting drift). The defaults themselves are config, not code: `<data>/router_defaults.json`. | Everything mechanical: classification, factual lookup, format/JSON conversion, tests, boilerplate, first-draft prose, commit-message drafts. Google's published DeepSWE v1.1 (73.7 %) and Terminal-Bench 2.1 (89.4 %) put 3.8 Flash level with Opus 5 — a claim this repo *measures* rather than believes, via the per-run telemetry below. |
| **SUBSCRIPTION** | codex, copilot | Paid via existing subscriptions, effectively $0 marginal cost. Used via local CLIs (`codex exec`, `copilot`). Tracked in audit.log with premium request counters to prevent quota abuse. Copilot default model is `gpt-5-mini` (0× premium-request multiplier); harder tasks escalate explicitly to `gpt-5` / `claude-sonnet-4.5`. Multipliers are config, not code: `<data>/copilot_multipliers.json`, unknown models bill at `default` (1×); `r cost` cross-checks the ledger against GitHub's billed Copilot **overage** (billing API, `user` scope) — `$0` while inside quota, non-zero once the premium quota is exceeded. |
| **CHEAP code** | deepseek-flash (default), deepseek-pro | flash: boilerplate, refactors, unit tests, docstrings, SQL, regex. pro: multi-file logic, debugging flash fails at. |
| **CHEAP reason (prepaid)** | minimax-m3 | Long-form reasoning/analysis, planning drafts, non-code writeups. **Not** clean codegen (verbose `<think>`). Spend prepaid credit first. |
| **QUALITY** | sonnet-5, grok-4.3 | sonnet-5: production code needing care, reviews of delegated output. grok (4.3, default — `grok-4.5` is opt-in and 3.6x the cost for no better quality on a live A/B): needs current knowledge or an independent second opinion, via xAI's `/v1/responses` + server-side `web_search` (the old `chat/completions` live-search field is 410 Gone) — real cost is ~$0.02-$0.05/call (`usage.cost_in_usd_ticks` is the true billed cost, not the per-token table), capped at `max_tool_calls` (default 6) search calls per question. |
| **ORCHESTRATOR** | **opus-4.8 (me)** | Architecture, task decomposition, delegation decisions, reviewing/​integrating cheap-model output, final judgment. The conductor — not a grunt. |
| **HEAVY** | fable-5 | Only the hardest reasoning / long-horizon problems where Opus 4.8 is insufficient. More expensive than Opus → used rarely and deliberately. |
| **EMBEDDINGS** | e5-small (local) | Cache vectors only. Never used for chat. |

**Every run is measured (D-233).** The ledger carries, per call: tokens in/out/cache,
`latency_s`, `verify_status`, `attempts`, `self_fix_rounds` — plus `cost_usd_equiv`,
what the call would have cost on the paid API while riding a $0 subscription channel
(priced from `<data>/model_prices.json`, source URL and fetch date included). That
number exists for cross-model comparison only: `cost_usd` stays 0.0 for subscription
channels, and budget caps and the cost report never see the equivalent. Code *quality*
has no automatic signal, so the layer-2 reviewer appends its own verdict record
(`--score`, quality 1-5 plus a one-line note), and `--scorecard` joins all of it into
one row per model.

**Worker write-path sandbox & `--allow-write` (T-1010).** Every worker write
(`===FILE:` and `===PATCH:`) passes through `_safe_write_path()` in `src/delegate.py`.
Both the worker-reported path and every `--allow-write` pattern are normalized
against the **resolved dispatch workdir** (`project_root.resolve()`, never process
CWD or the router module's own repo) before `fnmatch` comparison, so relative and
absolute spellings of the same location behave identically. Symlinks are resolved
before containment is checked; any escape via `..`, an absolute path outside the
workdir, or a symlink pointing outside is rejected with a single-line reason naming
both `resolved=<path>` and `workdir=<path>`. The audit ledger records `workdir`
and structured `rejection_reasons` (`outside_workdir` / `not_in_allow_write` /
`both` / `other`) on every worker row. When every attempted write is rejected (zero
files written/patched, `>=1` rejected), the summary opens with an `ALL BLOCKS
REJECTED` failure line and a passing `--verify` command is reported as `VACUOUS`,
never `PASS`, in both the summary and the ledger.

**Filesystem-level `--allow-write` enforcement (NOTE-2026-09-13).**
`_worker_delegate_inner()` does not trust the runner to honor tool restrictions
or `--allow-write` on its own. Before invoking the runner,
`_snapshot_non_allowed_files()` snapshots SHA-256 hashes (and raw bytes up to
10 MB, with `git checkout -- <path>` fallback for larger files) of every file
outside the resolved `--allow-write` set, skipping noisy dirs (`.git`, `.venv`,
`node_modules`, `__pycache__`, caches, `.claude/worktrees`). After every runner
call (in a `finally` block, so even a crashed runner is cleaned up),
`_restore_non_allowed_changes()` detects any created, modified, or deleted
non-allowed file, restores exact pre-run bytes (or unlinks newly created files
and empty dirs), and verifies the restored hash on disk. Any filesystem scope
violation fails loudly as `verify_status = "WROTE_OUTSIDE_ALLOW_LIST"` with a
`WROTE OUTSIDE ALLOW-LIST: <paths>` summary line (even if `--verify` passed)
and records `scope_violations` / `scope_violation_count` in the ledger;
`--scorecard` aggregates those per model in the `scope_violations` column.
Rejected `===FILE:`/`===PATCH:` blocks whose bytes on disk are genuinely
unchanged are labelled `attempted and blocked (bytes on disk unchanged)`.

**T-954: verify is mandatory, mechanically.** A `delegate_worker`/`delegate_agent`
call that would write a code file (`.py .js .ts .tsx .jsx .sh .go .rs`) and carries
no `--verify` aborts BEFORE the provider is ever called — a rejected run costs zero
tokens. The one escape hatch is an explicit, logged `--no-verify-reason "<text>"`
(empty/whitespace rejected); docs/text-only runs need neither. When a delegation
declares no target at all, the default is "assume code" (so open-ended
`delegate_agent` runs must pass `--verify` or `--no-verify-reason`), except in
research mode (`is_research=True`, set by `handle_delegate_research` on its
agy-routed path alongside an implicit `no_verify_reason="research mode: read-only
by construction, no files declared"`), since research calls write no files (T-1002).
A per-delegation file
cap (default 8, `AI_ROUTER_MAX_FILES_PER_RUN` / `--max-files`) aborts the same way
before the call — a flash-class model loses the thread across large fan-outs (rule
070 evidence: Arix Sense 0005, 13 blocking defects). A second cap bounds the
*bytes* those files carry (default 400 KB, `AI_ROUTER_MAX_INPUT_BYTES_PER_RUN` /
`--max-input-bytes`), because a file count is not a size — T-959.
**Override capacity guard & CLI stdin verification (T-1004 / WO-0076):**
When `max_input_bytes` is overridden above the 400 KB default (or set to `0`),
`_enforce_verify_and_cap()` validates the estimated total prompt size (declared
files + task text + system prompt overhead) against the OS argv limit
(`os.sysconf("SC_ARG_MAX")`, falling back to `DEFAULT_ARGV_CAPACITY_BYTES = 262_144`
when unavailable, minus env bytes and `ARGV_SAFETY_HEADROOM_BYTES = 32_768`).
If exceeded, it refuses with an actionable `ValueError` naming total bytes,
capacity, and the three largest files — preventing raw `OSError: Argument list too long`
in `subprocess.Popen`. Verified directly against `agy --help`: plain `agy -p`
(`--input-format text`) has no `--prompt-file` flag and does not read a plain-text
prompt from stdin (only `--input-format stream-json` reads NDJSON from stdin, which
also requires `--output-format stream-json`). Because worker/plan mode intentionally
omits `--add-dir` so the router stays the sole trusted writer, the `SC_ARG_MAX`
guard is the durable fix. **Dispatch guidance:** exclude large lockfiles (e.g.
`uv.lock`) and `CHANGELOG.md` from `--files` / `--allow-write` and hand-edit them in
layer 2 instead; size file lists up front against the 400 KB default cap.
What the byte cap
does NOT bound, stated plainly: ledger analysis of the 2026-09-06 agy quota burn
found each dispatch on its own `conversation_id`, so the multi-million-token runs
grew inside a single conversation from agy's own agentic file exploration, not
from the payload we hand it. That breaker now exists (T-960): a live experiment
proved `agy --output-format stream-json` streams a per-turn `usage.total_tokens`
that reconstructs the running total *before* the process exits, so `call_agy_print()`
(via `subprocess.Popen`, not `subprocess.run`) kills the subprocess the moment the
running sum crosses `AI_ROUTER_MAX_TOKENS_PER_RUN` (default 8,000,000, ~p98 of
historically successful worker runs — only 5 of 276 exceeded it) — a real abort
mid-flight, and the remaining budget shrinks across self-fix retries so a delegation
can't dodge it by staying under budget per call while going over in total. Stated
honestly, this is NOT the whole fix: it bounds one run, not many small ones adding
up, and it has no equivalent for non-agy providers (`gemini`/`openai`), which get
only a post-run `⚠️ TOKEN ALARM` in the returned summary once the total is already
known. The actual defense against a repeat of the 2026-09-05/06 quota loss is a
second, independent breaker in `check_budget()`: a rolling daily total per
`quota_channel` counted strictly on non-cached tokens (`non_cached_in + out`;
cache reads stay in the ledger and status output but are excluded from the comparison;
T-995). The cap is derived as `daily_quota_fraction × weekly_token_quota` (coded default
fraction `0.15` for any `google-ai-pro*` channel, pacing spend across 7 days per
owner rule D-250), falling back to 20,000,000/day with a logged warning when uncalibrated;
an explicit `daily_token_budget` entry overrides both. `--calibrate-quota` derives
`weekly_token_quota` from non-cached ledger spend over a known quota-percentage delta.
Calibration is manual by necessity: **`agy` exposes no machine-readable quota**
(checked 2026-09-13 against `agy --help` — the subcommands are
`agent(s)/changelog/help/install/mcp/mic-serve/plugin(s)/remote-control/update`, with no
quota or usage command), so the owner supplies the observed percentage delta and the
router derives the weekly figure from its own ledger rather than querying the provider.
Every normal day in the ledger topped out at 12,893,374 tokens on that channel; the
two crisis days hit 147,514,702 and 106,191,856. `AGY_WORKER_TIMEOUT_S`
also dropped 900s → 600s, re-measured against the ledger's own latency distribution
(p95=319s, p99=531.7s). The ledger records
`verify_present`, `no_verify_reason`, and `files_written_count` per run, and
`--scorecard` surfaces a `%unverified` column per model so an unverified run stays
visible in the comparison D-233 exists to produce.

**T-1005 (WO-0077): `max_tokens_per_run=0` requires an explicit reason.**
Disabling the per-run token circuit breaker (`--max-tokens-per-run 0` or MCP
`delegate_worker(max_tokens_per_run=0)`) is no longer a bare override: callers
must also supply a non-empty written `--unlimited-tokens-reason` /
`unlimited_tokens_reason` (empty/whitespace rejected, mirroring `no_verify_reason`),
or the call is refused with a `ValueError` quoting *"silent overspend is forbidden
even by omission"*. Positive budgets (including the 8M default) are unaffected.
`_write_worker_audit()` records both `max_tokens_per_run` and
`unlimited_tokens_reason`, and `--scorecard` prints an
`Unlimited token breaker (max_tokens_per_run=0)` footer with per-model counts.
*Recorded thrash-loop data point (out of scope for a code fix here):* a single
`gemini-3.8-flash-high` delegation burned 9.5M tokens on a 4-file change that
ended up as 46 insertions / 8 deletions (hitting the 8M breaker) after rewriting
the top of `sense/README.md` wholesale and inventing a fake `docs/en/` tree with
dead links in place of real ones — the breaker worked correctly; the follow-up
belongs on the worker's retry/self-fix loop itself.

**T-1003: ZWNJ (U+200C) regression detection is built into `delegate_worker`.**
`scripts/zwnj_guard.py` (git `base..HEAD`) previously ran only when a caller
wired `scripts/wo_guard.sh` step 5 into `--verify`, leaving runs without
`wo_guard.sh` silently unprotected against worker models stripping Persian
half-spaces (proven by `tests/test_zwnj_preservation.py` to originate in model
generation, not the router write path). `_worker_delegate_inner()` now snapshots
every written/patched file before the run's first write (and on retries) and
reuses `zwnj_guard.check_texts()` unconditionally at the end of every
`delegate_worker` call — independent of `--verify`. Any drop in U+200C count
surfaces an explicit `⚠️  ZWNJ WARNING` line naming the file(s) and
before/after counts in the returned summary (superseding manual "keep agy away
from Persian files" workarounds). When `--verify` also routes through
`wo_guard.sh` step 5 and fails on ZWNJ, the summary consolidates the signal as
a single finding (`same finding as wo_guard.sh step 5 in verify output below`).
`wo_guard.sh` step 5 remains intact as a secondary, layer-2-wired defense for
git commits.

**T-985: Opt-in D-233 review score gate in `scripts/wo_guard.sh`.**
`src/scorecard.py` exposes the stdlib-only `has_review_score(audit_path, task_id)`
helper, wrapped by `scripts/score_guard.py` and wired into `wo_guard.sh` step 7
via `--require-score <TASK_ID>` (optional `--audit-log <path>` override). When
passed, closing fails non-zero with an actionable `delegate.py --score` command
unless `audit.log` contains an attributed `mode="review"` row with integer
`quality` in `1..5` matching `<TASK_ID>` (case-insensitive). The guard receipt
reports `score_task=<TASK_ID|none>` and `score_present=<1|skipped>`.

Escalation ladder for a coding task:
`agy (default) → deepseek-flash → deepseek-pro → sonnet-5 → opus-4.8 (me) → fable-5`.
Each step only if the previous output fails review.

### Config-driven delegation policy & quota preflight (T-1000 / D-252)

The worker ladder and layer-2 guard rules live in
`<vault>/data/delegation_policy.json` (example:
`docs/delegation-policy.example.json`), not hardcoded in source or hooks:

- `enforce_layer2` / `layer2_model`: controls `hooks/layer_guard.py` and names
  the layer-2 dispatcher/reviewer model (changing it is a one-line config edit).
- `allow_architect_as_reviewer_when_l1_exhausted`: when `true` and the cached
  preflight (`<vault>/data/quota_probe.json`) reports every `cost: "free"` rung
  as `exhausted`/`unreachable`, `layer_guard.py` permits the top-level session
  with a warning naming the down rungs and probe timestamp.
- `worker_ladder`: ordered fallback rungs (`channel`, `model`, `cost`, optional
  `requires_env`). `requires_env` defaults ON for interactive TTY sessions and
  OFF when unattended (`CI` or non-TTY). Each hop emits a visible warning line
  to stderr, and entries matching `never_auto` are never entered automatically.
- `probe_timeout_s` / `probe_cache_ttl_s`: tune `delegate.py --quota` probing.
  A probe timeout is inferred as `exhausted`, not `unreachable`.
- **Advisory cache & dispatch lock:** cached `ok` never suppresses a real
  `QUOTA_EXHAUSTED` at dispatch time; real exhaustion invalidates the cache
  immediately. Dispatches to shared `cost: "free"` channels serialize on
  `<vault>/data/dispatch.lock` (stale-lock detection via PID check + 600 s age).
- **Ledger & scorecard:** worker runs record `channel`, `ladder_rung`, and
  `fallback_reason`; `--scorecard` prints a footer showing how often runs fell
  back off the primary `$0` rung.

### `agy` print-mode TIMEOUT classification, dispatch sizing & failure ledger rows (T-1001)

- **Read-only quota-cache enrichment:** when `call_agy_print()` hits its
  watchdog timeout and raises `ProviderError("agy", "TIMEOUT", ...)`,
  `_classify_agy_timeout()` **reads, never writes**, T-1000's cached
  `<vault>/data/quota_probe.json` file and never invokes `agy` to probe:
  - Missing or unreadable cache file: fails open to the plain unenriched
    message (`print mode exceeded {timeout_s}s`).
  - Fresh cached probe (within `probe_cache_ttl_s`) showing the channel as
    `exhausted` or `unreachable`: enriches the message to
    `TIMEOUT (likely QUOTA — cached probe at <ts> showed agy/<model> <state>): print mode exceeded {timeout_s}s`
    and sets `quota_annotated=True` on the `ProviderError`.
  - Readable cache showing `ok` (or stale / no matching fresh
    `exhausted`/`unreachable` entry): enriches the message to
    `TIMEOUT (cause unknown — run --quota to check whether this was a quota hang): print mode exceeded {timeout_s}s`.
- **Dispatch sizing (rule of thumb, not auto-scaled):** `AGY_WORKER_TIMEOUT_S`
  defaults to `600s` (measured 2026-09-06 across 495 worker runs:
  `p50=67.7s`, `p75=139s`, `p90=248.1s`, `p95=319s`, `p99=531.7s`,
  `max=1068.1s`). Rather than auto-scaling timeouts by file count, layer-2
  dispatchers should keep `agy` dispatches to a single file whenever possible,
  or raise `AI_ROUTER_AGY_WORKER_TIMEOUT_S` / `timeout_s` and
  `--max-tokens-per-run` up front for known multi-file dispatches instead of
  discovering the cap by hitting a silent timeout.
- **Audit ledger & scorecard separation:** `_worker_delegate_inner()` now
  writes an audit row before re-raising on any `TIMEOUT`
  (`verify_status="TIMEOUT_QUOTA"` when quota-annotated, `"TIMEOUT"` otherwise,
  including `latency_s`, `quota_channel`, `files_written`, and `error_reason`).
  `_enforce_verify_and_cap()` writes a row with `verify_status="REJECTED"`,
  `latency_s`, `files_written=[]`, and `error_reason` before raising
  `ValueError` on input-size or file-count cap rejections. `src/scorecard.py`
  keeps `TIMEOUT`, `TIMEOUT_QUOTA`, and `REJECTED` distinct from `FAIL` and
  excludes them from `verify_pass` and `%unverified`, surfacing timeout and
  quota-annotated timeout counts visibly in the `timeouts` column and footer.

## 6. Pre-router (mechanical delegation)

Two mechanisms so grunt work leaves Opus *without* being asked each time:

1. **Prefix hook (explicit, highest priority).** A `UserPromptSubmit` hook: if the
   prompt starts with a route tag (e.g. `r:` / `r!flash:`), the hook calls
   delegate.py, prints the cheap model's answer, and `exit 2` — Opus is skipped
   entirely (zero premium cost). *Cannot* replace the prompt, so exit-2 is the clean path.
2. **Worker Nudge Hook (`worker_channel_nudge.py`).** A PreToolUse hook preventing the 
   architect from directly spawning headless workers via bash (`agy print`, `codewhale`), 
   nudging them toward `delegate_agent` for full accounting and budget control. A 
   deliberate second attempt acts as an escape hatch.
3. **Semantic interception (RAG) [REJECTED].** (Rejected by owner: "exact-hash only").
   Originally planned: On each prompt the hook computes a local embedding and queries `prompt_cache`:
   - **exact hash hit + same repo_commit** → print stored answer, `exit 2` (zero cost).
   - **≥0.95 cosine + same repo_commit** → (opt-in / gated) serve cached answer.
   - **0.75–0.90 cosine** → inject the related prior prompt/answer as `additionalContext`
     (RAG) so Opus answers faster/cheaper without re-searching. No blocking.

Risk note: pure semantic auto-answer for coding is gated behind `repo_commit` match
because near-identical prompts can need different answers as code changes.

## 7. Deployment

- **Runtime:** headless, no Docker Desktop GUI. **Colima** (`brew install colima`,
  `colima start`) — the `docker` CLI + `docker compose` bind to it unchanged. Podman
  is the rootless alternative. Avoids Docker Desktop's org licensing too.
- **Compose profiles:** `db` starts by default; `--profile monitoring` adds
  prometheus + grafana + exporter (Phase 2).
- **12-factor:** all config via `.env` (git-ignored); `DATABASE_URL` is the contract.
- **Persistence:** named volume `pgdata`; healthcheck via `pg_isready`.
- **Schema:** `db/init/*.sql` runs on first cluster init; later changes go through
  numbered migrations.

## 8. Phased roadmap

- **Phase 1 — data plane:** Postgres+pgvector (Docker/Colima) + schema + ingest +
  `amir router cost` (SQL). Everything else depends on this.
- **Phase 2 — observability:** stdlib-only exporter (`src/prometheus_metrics.py`) + Prometheus + Grafana configs under `monitoring/` (`docker compose --profile monitoring up -d`). **(Shipped — RAG & guard metrics, T-984)**
- **Phase 3a — Retrieval context loading:** local embedder (intfloat/multilingual-e5-small) + pgvector rules/sessions index. **(Shipped)**
- **Phase 3b — Code retrieval:** AST-chunked code index (`src/code_index.py`, tree-sitter) + static call graph in the same pgvector store; `r code` CLI + `code_lookup` MCP tool. Design/economics: [CODE-RAG.md](CODE-RAG.md). **(Shipped)**
- **Phase 3c — Semantic response cache:** semantic matching for exact-hash fallback. **(Rejected)**

## 9. Open decisions (to finalize before executing)

1. **Do Sonnet 5 / Fable 5 enter delegate.py** (via pay-per-token API keys), or do
   they stay as "me (Opus) escalating manually"? Adding them to the router spends
   real money per call — is that wanted, or keep the router cheap/free-only and let
   the Claude tier be me?
2. **Runtime:** Colima (recommended, headless) vs keep the already-running Docker
   Desktop for now?
3. **Embedding model / dim:** e5-small (384, lighter) vs bge-m3 (1024, stronger
   multilingual, heavier). Changing later means a schema migration.
4. **Repo home & name:** `~/@-github/ai-router` (current) — good, or rename?
5. **Semantic auto-answer at ≥0.95:** enable, or keep it opt-in / context-injection
   only (safer for live coding)?
