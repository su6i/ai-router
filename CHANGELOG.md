# Changelog

All notable changes to this project are documented here. Format loosely
follows [Keep a Changelog](https://keepachangelog.com/); this project has no
tagged releases yet (see `README.md` § Status), so entries are grouped as
`Unreleased` until the first release cut.

## Unreleased

### Added
- **Optional `answers:` frontmatter field on `send_note` (T-1009 / WO-0081).** `send_note()` in `src/delegate.py` (plus CLI `--answers`) and the MCP `send_note` tool (`mcp/server.py`, `handle_send_note`) now accept an optional free-form `answers` parameter (string or list of strings), normalized into a comma-joined `answers: <ids>` YAML frontmatter line when non-empty and omitted completely when unset or empty. Added host-independent tests in `tests/test_send_note_answers.py` and updated `docs/ARCHITECTURE.md` and `README.md`.
- **Recency decay on `sessions` RAG ranking (T-982).** Added bounded multiplicative recency re-ranking to `src/sessions_index.py` (`resolve_half_life_days()`, `compute_recency_weight()`, `rerank_by_recency()`, `search_sessions()`): default `DEFAULT_RECENCY_HALF_LIFE_DAYS = 90.0` (overridable via `AI_ROUTER_SESSION_DECAY_HALF_LIFE_DAYS` or `--half-life-days`; `0` or `--no-decay` keeps pure cosine ranking) with `DEFAULT_RECENCY_FLOOR = 0.5`, neutral fallback `0.75` for missing/malformed dates, future dates clamped to age `0`, and `max(k * 4, 20)` candidate over-fetching before slicing top `k`. Added host-independent unit tests in `tests/test_sessions_recency_decay.py` and updated `docs/ARCHITECTURE.md`.
- **Prometheus & Grafana observability exporter for RAG and guard metrics (T-984).** Added zero-dependency, stdlib-only `src/prometheus_metrics.py` exporting Prometheus text exposition format (0.0.4) with `# HELP`/`# TYPE` headers and label escaping: reuses `src/guard_metrics.py::aggregate_guard_events` (`ai_router_guard_events_total`, `ai_router_guard_block_rate`, `ai_router_guard_fail_open_rate`, `ai_router_guard_anomaly_has_fail_open`, `ai_router_guard_anomaly_all_fail_open`, `ai_router_guard_malformed_lines_total`) and `src/rag_ingest.py::rag_freshness` (`ai_router_rag_db_up`, `ai_router_rag_collection_chunks`, `ai_router_rag_collection_files`, `ai_router_rag_collection_age_seconds`, `ai_router_rag_collection_stale`, failing open to `ai_router_rag_db_up 0` without crashing). Supports `--once`, atomic `--write-textfile`, `--serve` (`/metrics` and `/healthz` on port 9108), `--guard-log`, and `--window-hours`. Added `monitoring/prometheus.yml`, `monitoring/grafana/dashboards/ai-router-rag-guards.json`, and opt-in `prometheus`/`grafana` services under `profiles: ["monitoring"]` in `docker-compose.yml` (default `docker compose up -d` still starts only `db`). Added host-independent tests in `tests/test_prometheus_metrics.py` and updated `docs/ARCHITECTURE.md`.
- **Opt-in `--require-score <TASK_ID>` D-233 review score gate in `scripts/wo_guard.sh` (T-985).** Added stdlib-only `has_review_score()` in `src/scorecard.py` and the `scripts/score_guard.py` CLI helper invoked by `wo_guard.sh` when `--require-score <TASK_ID>` is passed (optional `--audit-log <path>` override; defaults to `$AI_ROUTER_DATA_DIR/audit.log` or the vault default). Fails non-zero with an actionable `delegate.py --score` command when no attributed `mode="review"` row with integer `quality` in `1..5` exists for `<TASK_ID>` (case-insensitive after `.strip()`, skipping malformed JSON lines). Emits `score_task=<TASK_ID|none>` and `score_present=<1|skipped>` in `===WO-GUARD-RECEIPT===`, keeping legacy behavior unchanged when omitted. Added host-independent tests in `tests/test_wo_guard_require_score.py` and updated `README.md` and `docs/ARCHITECTURE.md`.
- **Guard fail-open structured logging and fire-rate observability (T-978).** Added zero-dependency `hooks/guard_log.py` appending structured JSONL events (`ts`, `guard`, `decision` in `pass|warn|block|fail_open`, `reason`, plus `error_type`/`error` on fail-open) to `<vault>/data/guard_events.jsonl` (overridable via `AI_ROUTER_GUARD_EVENTS_LOG`), never crashing hooks on logging failures. Instrumented Claude Code guards (`hooks/code_lookup_gate.py`, `hooks/layer_guard.py`, `hooks/delegate_nudge.py`, `hooks/worker_channel_nudge.py`) and Antigravity lifecycle guards (`hooks/agy/common.py`, `hooks/agy/pre_tool_guard.py`, `hooks/agy/post_tool_ops.py`, `hooks/agy/stop_ops.py`, `hooks/agy/session_start.py`) on every decision and fail-open exception path while keeping existing logs (`layer-guard.jsonl`, `AI_ROUTER_LOOKUP_GATE_LOG`) unchanged. Added `src/guard_metrics.py` (windowed aggregation, `block_rate`, `fail_open_rate`, `has_fail_open`/`all_fail_open` anomalies, human-readable formatter, CLI) and wired the read-only `guard-metrics` check into `src/doctor.py`. Added host-independent tests in `tests/test_guard_metrics.py` and updated `docs/ARCHITECTURE.md`.
- **`agy` print-mode TIMEOUT classification from cached T-1000 quota probe, timeout/rejection ledger rows, and scorecard separation (T-1001 / WO-0073, NOTE-2026-10-05).** `call_agy_print()` now calls `_classify_agy_timeout()` on watchdog timeout to read (never write, never re-probe) `<vault>/data/quota_probe.json`: missing/unreadable cache fails open to the plain `print mode exceeded {timeout_s}s` message; a fresh cached `exhausted`/`unreachable` entry enriches the message with timestamp, target, and state and flags `ProviderError.quota_annotated=True`; a readable cache with `ok`/stale/no matching entry enriches with `TIMEOUT (cause unknown — run --quota to check whether this was a quota hang)`. `_worker_delegate_inner()` now writes a ledger row before raising on `TIMEOUT` (`verify_status="TIMEOUT_QUOTA"` or `"TIMEOUT"`, `latency_s`, `quota_channel`, any `files_written`, and `error_reason`). `_enforce_verify_and_cap()` writes a `verify_status="REJECTED"` ledger row before raising `ValueError` on input-size or file-count cap rejections. `src/scorecard.py` excludes `TIMEOUT`, `TIMEOUT_QUOTA`, and `REJECTED` from `verify_pass` and `%unverified`, displaying timeout and quota-annotated counts in a new `timeouts` column and summary footer. Documented TIMEOUT enrichment, dispatch-sizing guidance (based on the existing p50–p99 latency table), and failure ledger rows in `docs/ARCHITECTURE.md`. Added host-independent tests in `tests/test_agy_timeout_policy.py`.
- **Quota preflight, fail-fast exhaustion, and config-driven delegation policy (T-1000 / WO-0072, D-252).** Added `delegate.py --quota [--json] [--fresh]` probing every rung in `<vault>/data/delegation_policy.json` (`worker_ladder`; documented example at `docs/delegation-policy.example.json`) with a short one-word probe (`probe_timeout_s`, default 25 s) cached in `<vault>/data/quota_probe.json` (`probe_cache_ttl_s`, default 300 s). Timeouts report as `exhausted (inferred from probe timeout — flash does not report quota)`; router-side `budgets.json` headroom is printed separately and labelled *router-side accounting, not provider quota*; exit code is `0` if any rung is `ok`, `3` if all are unusable. Real `QUOTA_EXHAUSTED` at dispatch immediately invalidates the cache and fails fast with a machine-readable `QUOTA_EXHAUSTED: <channel>/<model>, resets in ~<dur>` line (also checked in `_delegate_inner` for `agy_cli` models). Shared `cost: "free"` dispatches serialize via `<vault>/data/dispatch.lock` (PID + 600 s stale-lock recovery). `worker_delegate()` emits visible stderr hop warnings on fallback and gates `requires_env` rungs (default ON for interactive TTY, OFF when unattended/`CI`). `resolve_model()` refuses bare aliases to paid models with `PAID_MODEL_REFUSED`. `hooks/layer_guard.py` now reads `delegation_policy.json` (honouring `enforce_layer2`, configurable `layer2_model`, and `allow_architect_as_reviewer_when_l1_exhausted` permit-with-warning backed by cached probe evidence) and logs the policy snapshot. Worker ledger rows record `channel`, `ladder_rung`, and `fallback_reason`, surfaced by `--scorecard` as a ladder-fallback footer line. New/extended host-independent tests in `tests/test_quota_preflight.py`, `tests/test_delegation_policy.py`, `tests/test_layer_guard.py`, and `tests/test_scorecard.py`. Docs: `README.md`, `docs/ARCHITECTURE.md`, `docs/delegation-policy.example.json`.

### Fixed
- **`id_alloc` now cross-checks `<AGENT_PROJECTS_ROOT>/*/workspace/` before issuing IDs and in `check` (T-1007 / WO-0079).** `src/id_alloc.py` adds read-only, binary-safe, alphanumeric-boundary workspace scanning (`get_projects_root()`, `find_id_in_workspaces()`, `scan_workspace_ids()`, defaulting to `~/.local/share/agent-projects`, deriving from `AGENT_MEMORY_DIR` when overridden so isolated vaults/tests never leak to the host tree, and overridable via `AGENT_PROJECTS_ROOT`). `cmd_next()` checks each ledger-derived candidate across all projects' `workspace/` directories before issuing it; on a hit, it records a `VOID — workspace collision (<rel_path>)` row via the shared `_append_void_row()` helper (also used by `cmd_void()`), advances, and retries without writing to workspace files or recording unrelated prose IDs. `cmd_check()` includes workspace-only IDs in its `manually assigned` detection path and excludes them from gap reporting. Added host-independent tests in `tests/test_id_alloc.py` and updated `README.md`.
- **Worker `max_input_bytes` overrides are now checked against OS argv capacity (`SC_ARG_MAX`), preventing raw `OSError: Argument list too long` (T-1004 / WO-0076).** In `_enforce_verify_and_cap()` (`src/delegate.py`), overriding `--max-input-bytes` / `AI_ROUTER_MAX_INPUT_BYTES_PER_RUN` above `DEFAULT_MAX_INPUT_BYTES_PER_RUN` (400 KB) or setting it to `0` now checks the estimated total prompt size (files + task text + system prompt overhead) against `os.sysconf("SC_ARG_MAX")` (fallback `262_144` bytes when unavailable) minus env bytes and `32_768` bytes of safety headroom, refusing with an actionable `ValueError` naming total bytes, capacity, and largest offending files. Verified against `agy --help`: plain `agy -p` (`--input-format text`) has no `--prompt-file` or plain-text stdin path (only `--input-format stream-json` reads NDJSON from stdin). Documented in `docs/ARCHITECTURE.md` and `README.md` alongside dispatch guidance to exclude large lockfiles / `CHANGELOG.md` from `--files`/`--allow-write`.
- **`max_tokens_per_run=0` now requires an explicit written reason (`--unlimited-tokens-reason` / `unlimited_tokens_reason`), recorded in the ledger and surfaced by `--scorecard` (T-1005 / WO-0077).** Disabling the per-run token circuit breaker (`0`) without a non-empty reason (empty/whitespace rejected, mirroring `no_verify_reason`) is refused with a `ValueError` quoting `"silent overspend is forbidden even by omission"`. Positive budgets (default 8M and custom) are unaffected. `_write_worker_audit()` records `max_tokens_per_run` and `unlimited_tokens_reason`; `src/scorecard.py` appends an `Unlimited token breaker (max_tokens_per_run=0)` footer with per-model counts. Updated `mcp/server.py` schema/handler and `tests/test_mcp_server.py`. Recorded the 9.5M-token thrash-pattern finding (wholesale `sense/README.md` rewrite + invented dead-link `docs/en/` tree on a 46-insertion / 8-deletion task) in `docs/ARCHITECTURE.md`.
- **Filesystem-level `--allow-write` enforcement, truthful summaries, and scorecard scope-violation tracking (NOTE-2026-09-13).** Previously `_safe_write_path()` only checked parsed `===FILE:`/`===PATCH:` blocks, so an agentic runner that wrote directly to disk could leave out-of-scope edits behind while the summary reported `"REJECTED: not covered by --allow-write"`. `_worker_delegate_inner()` in `src/delegate.py` now snapshots non-allowed files (SHA-256 + raw bytes up to 10 MB, `git checkout` fallback for larger files, skipping `.git`/`.venv`/`node_modules`/caches/`.claude/worktrees`) before invoking the runner and runs `_restore_non_allowed_changes()` in a `finally` block after every call to restore modified/deleted files, unlink created files (and empty newly created dirs), and verify restored hashes on disk. Any direct out-of-scope disk change forces `verify_status = "WROTE_OUTSIDE_ALLOW_LIST"`, opens the summary with `WROTE OUTSIDE ALLOW-LIST: <paths>`, and records `scope_violations` / `scope_violation_count` in the audit ledger (`_write_worker_audit`, with optional support on `_write_agent_audit`). Disallowed blocks whose bytes on disk are genuinely unchanged now report `attempted and blocked (bytes on disk unchanged)` alongside the existing `REJECTED:` prefix. `src/scorecard.py` adds a `scope_violations` column and counts `WROTE_OUTSIDE_ALLOW_LIST` as a failed verification in `verify_pass`. Added host-independent tests in `tests/test_allow_write_fs_enforcement.py` and documented the design in `docs/ARCHITECTURE.md`.
- **Repo map (`src/repo_map.py`) now excludes `docs/legacy/` and `tests/fixtures/` so archived v0 scripts do not crowd out active `src/` symbols.** After Batch 2 added new public functions to `src/code_eval.py`, `src/code_index.py`, and `src/delegate.py`, the ~730 chars consumed by `docs/legacy/ai-router-skill-v0/*.py` pushed `build_worker_prompt` past the 4500-char cap and broke `test_repo_map_constraints` in CI. Excluding `docs/legacy/` and `tests/fixtures/` restores ~730 chars of headroom without raising the 4500-char budget.
- **(T-1008 / WO-0080) RAG MCP tools: `rag_status`, explicit `path_prefix` non-match, version/interpreter trailer, and read-only registration audit.** `mcp/server.py` adds the `rag_status` tool (calling `rag_ingest.rag_freshness()` and returning `server_name`, `server_version`, `interpreter`, and per-collection status), appends a short `[ai-router-mcp v<SERVER_VERSION> · python=<sys.executable>]` trailer to `code_lookup`, `rules_lookup`, and `rag_status` results so stale server processes are visible on normal calls, and returns an explicit non-match message listing indexed repos (`code_index.list_indexed_repos()`) when `code_lookup`'s `path_prefix` returns no results (also mirrored in `code_index.cmd_search()`). `src/doctor.py` adds read-only, injectable `audit_mcp_registrations()` and `check_mcp_registrations_audit()` helpers (wired into `r doctor`) classifying `ai-router` registrations across `~/.claude.json` user/project entries and `.mcp.json` files without mutating host configs. D1/D2 remain unchanged from commit `a65444a`. Updated `docs/CODE-RAG.md`, `README.md`, `tests/test_mcp_server.py`, and `tests/test_doctor.py`.
- **(T-993 / WO-0068) RAG corpus completeness: installed-only skills, per-repo docs, honest `repo_commit` provenance, and loud `r doctor` drift checks.** `src/skills_index.py` now also ingests installed-only skills (`<installed_root>/<name>/SKILL.md` plus `references/**/*.md`, excluding `fa/` and `*.fa.md`) whose `<name>` has no matching `.agent/constitution/skills/<name>.md`; `installed_root` defaults to `~/.claude/skills`, is overridable via `AI_ROUTER_INSTALLED_SKILLS_ROOT` or `<vault>/data/installed_skills_root.json`, and is injectable for tests, with pruning covering both sources. `src/rules_index.py` now ingests `docs/**/*.md` (excluding `fa/`, `*.fa.md`, `legacy/`) and root `CLAUDE.md`/`ARCHITECTURE.md` for every repo returned by `code_index.get_repo_roots()`, discriminated by `repo` via `src/repo_identity.py` with repo-scoped paths (`<repo>/<rel_path>`) and in-place migration of legacy bare `ai-router` paths without duplicate chunks. Both indexers now stamp honest `repo_commit` provenance via `repo_identity.git_head_commit()` (actual repo HEAD for constitution rules/skills and per-repo docs; literal `installed` for installed-only skills). `src/doctor.py` adds three local-only (no network, never `git fetch`) drift checks: `skills-installed-only` (WARN), `constitution-branch` (WARN when HEAD != `main` or local `main` behind local `origin/main`), and `skills-index-sync` (FAIL when indexed skill docs != source skill files). Tests in `tests/test_skills_index.py`, `tests/test_rules_index.py`, and `tests/test_doctor.py` are host-independent using tmp dirs. Docs updated in `docs/ARCHITECTURE.md` and `README.md`.
- **Worker write-path matching now normalizes both worker paths and `--allow-write` patterns against the dispatch workdir, refuses escapes with machine-readable reasons, records `workdir`/rejection categories in the audit ledger, and reports `VACUOUS` instead of `PASS` when every attempted write is rejected (T-1010).** Previously `_safe_write_path()` matched the raw relative worker string against raw unnormalized `--allow-write` globs before resolving against `project_root`, so an absolute `--allow-write` rejected every write (reproduced in T-998 cell B-pro dispatch 1) and an absolute worker path inside the workdir was rejected before resolution. Both sides are now resolved against `project_root.resolve()` (including symlinks) before `fnmatch` comparison; escapes via `..`, absolute path, or symlink return a single-line reason naming `resolved=` and `workdir=` and distinguish `outside_workdir`, `not_in_allow_write`, and `both`. `_write_worker_audit()` now records `workdir` and structured `rejection_reasons`. When zero files are written/patched and at least one write was rejected, a passing `--verify` command is downgraded to `verify_status="VACUOUS"` (both summary and ledger) and the first line of the summary states the failure loudly. Added host-independent regression tests in `tests/test_delegate_worker.py`.
- **ZWNJ (U+200C, نیم‌فاصله) regression detection is now built into every `delegate_worker` call, not opt-in via `wo_guard.sh` (T-1003).** `scripts/zwnj_guard.py` already caught dropped half-spaces, and `tests/test_zwnj_preservation.py` already proved the loss happens in worker-model generation rather than the router's write path — but the guard previously ran only when callers wired `scripts/wo_guard.sh` step 5 into `--verify`. `scripts/zwnj_guard.py` now exposes a pure `check_texts(entries)` helper (reused by its git-based `check()` with zero duplicated counting). `_worker_delegate_inner()` in `src/delegate.py` snapshots pre-run content for every file written or patched in a run (including retry attempts) and checks final on-disk content via `check_texts()` unconditionally, regardless of `--verify`. Any regression surfaces an explicit `⚠️  ZWNJ WARNING` naming affected file(s) and before/after U+200C counts in the returned summary (never silently absorbed into a PASS); when `--verify` also fails on `wo_guard.sh` step 5's ZWNJ check, the summary labels it as the same finding instead of emitting two contradictory warnings. `wo_guard.sh` step 5 remains unchanged as a secondary, layer-2-wired defense for git `base..HEAD` checks. New host-independent tests in `tests/test_zwnj_preservation.py` cover `check_texts()`, dropped ZWNJ in written and patched files, preserved/increased ZWNJ (no false positive), non-Persian no-op runs, and `wo_guard.sh` deduplication.
- **`delegate_research` is no longer blocked by the T-954 verify gate on the default agy/$0 path (T-1002).** `handle_delegate_research` routes `agy_cli` models through `agent_delegate()`, which passed empty `files_arg`/`allow_write_arg` and no `no_verify_reason` into `_enforce_verify_and_cap()`; `_targets_look_like_code()` treats an empty target list as code-writing, so every default-model ($0) research call over MCP failed with `this delegation would write code with no --verify given (T-954 ...)`, and the `delegate_research` MCP schema exposes no `verify`/`no_verify_reason` escape hatch. **Cost note:** while broken, every default-model ($0) research call failed and the only working path was paid grok over CLI, directly defeating the D-233 measurement goal for research calls (e.g., two research questions cost `$0.098 + $0.089 = $0.187` that D-233 intended to be `$0`). `handle_delegate_research` now passes `no_verify_reason="research mode: read-only by construction, no files declared"` and `is_research=True` to `agent_delegate()`, and `_targets_look_like_code()`/`_enforce_verify_and_cap()`/`agent_delegate()` accept `is_research: bool = False` to bypass the empty-target code heuristic in research mode only — keeping non-research `delegate_agent` behavior unchanged and adding no new user-facing properties to the `delegate_research` MCP schema. New host-independent regression tests in `tests/test_verify_and_cap.py`.
- **Ruff lint failures in Antigravity lifecycle hooks (`hooks/agy/stop_ops.py`, `tests/test_agy_hooks.py`).** Removed unused `json`, `os`, and `time` imports (`F401`) and unused `cid` variable (`F841`) introduced in `e6a8097` so `ruff check src/ mcp/ hooks/ tests/` passes cleanly in CI.
- **The daily agy quota breaker (T-960) counted cache reads as spend and used a fixed guessed token cap (T-995).** `check_budget()` summed `in + out + cache` per channel per day and aborted above a flat `DEFAULT_DAILY_TOKEN_BUDGET` (20,000,000) — on 2026-09-11 this tripped on `google-ai-pro-gemini` at 41.9M counted tokens, 92% of which were cache reads, while the owner's dashboard showed 93% of the real weekly quota still available: the breaker measured the wrong quantity, blocking legitimate work while giving no real protection signal. The daily counter is now `non_cached_in + out`: `agy_cli`'s (`call_agy_print`) `usage.input_tokens` already excludes cached input (Anthropic-style, disjoint from `cache_read_tokens`), so `google-ai-pro*` channels use `in` as-is; other, subset-style providers still subtract `cache` from `in`. Cache tokens stay in the ledger and are still shown separately in `Daily tokens vs caps`, just excluded from the cap comparison. The cap itself is now `daily_quota_fraction × weekly_token_quota` (`budgets.json`, coded default fraction `0.15` for every `google-ai-pro*` channel per owner rule D-250), falling back to the old fixed `DEFAULT_DAILY_TOKEN_BUDGET` with a one-line WARN when a channel has no `weekly_token_quota` calibration; an explicit `daily_token_budget` entry still wins over both. New `delegate.py --calibrate-quota --channel <ch> --pct-before <n> --pct-after <n> --since <iso-ts>` derives `weekly_token_quota` from non-cached ledger spend over a measured quota-percentage delta, refusing deltas under 2 points as too noisy; calibration is manual because `agy` exposes no machine-readable quota (checked 2026-09-13 against `agy --help`: no quota/usage subcommand exists), so the weekly figure is derived from our own ledger, never queried from the provider. The abort message now names non-cached spent, cap, fraction, weekly-quota source (calibrated date or "uncalibrated default"), that cache was excluded, and the reset time. New/extended tests in `tests/test_budgets.py`. `budgets.example.json`, `docs/ARCHITECTURE.md`, and `README.md` document the new budget schema and calibration path.
- **Model catalog tests in `tests/test_model_catalog.py` now detect real catalog drift by comparing sets instead of pinning model ID strings.** The test suite verifies against the cached catalog fixture that: (1) every `FAMILY_ALIASES` entry in `src/delegate.py` resolves to an active model ID in the catalog; (2) every static `MODELS` entry matching `AGY_GEMINI_ID_RE` exists in the catalog or is explicitly registered in `RETIRED_AGY_MODELS` for back-compat; (3) no catalog ID matching `AGY_GEMINI_ID_RE` for routed families (`flash`, `pro`) is newer than what the family alias resolves to, using numeric version comparison (`3.10` > `3.9`). Tests are host-independent, running without live CLI or vault access, with provable drift detection asserted when a newer model generation is introduced.
- **DeepSeek model ID and pricing updated to reflect the live catalog and real peak-window billing, with an explicit search-tool guard for xAI (T-992).** DeepSeek dropped the `deepseek-v4-flash` model ID in favor of `deepseek-flash`; `MODELS["flash"]["api"]` and the codewhale dispatch path now use `deepseek-flash`, while `deepseek-v4-flash` and a new `deepseek-v4.1-flash` alias both continue to resolve to `flash` for backward compatibility (`pro` keeps `deepseek-v4-pro`). Both `flash` and `pro` now carry DeepSeek's new off-peak prices per 1M tokens (input cache-miss $0.15, input cache-hit $0.003, output $0.60) replacing the old assumed discounts per a DeepSeek notice effective 2026-09-10 04:00 UTC (V4.1 Flash serves all Pro requests at Flash price until a real V4.1 Pro ships). A pure predicate `deepseek_is_peak(dt_utc)` encodes DeepSeek's weekday peak windows (UTC 01:00-04:00 and 06:00-10:00, Monday–Friday only), and `compute_token_cost()` multiplies the computed cost by `DEEPSEEK_OFF_PEAK_MULTIPLIER` (2×) during peak hours so the ledger tracks actual billing instead of assuming off-peak rates. Separately, ahead of xAI's 2026-09-21 switch to per-item X Search billing, `call_xai_responses()` now builds its tool list from an explicit allowlist restricted to `web_search` (keeping X Search disabled), and logs a warning if a response ever reports server-side `x_search_calls > 0`. New tests: `tests/test_deepseek_pricing.py` (peak predicate, cost multipliers, catalog aliases) and additions to `tests/test_grok_live_search.py` (ensuring `x_search` is never sent and unexpected server-side calls trigger a warning). `test_deepseek_peak_warning_fires_once` no longer widens `DEEPSEEK_PEAK_WINDOWS_UTC` to `(0, 24)` to force the warning — the weekday guard inside `deepseek_is_peak` wins over any window, so the test went red every Saturday and Sunday; it now stubs the predicate itself and leaves the window logic to the deterministic fixed-datetime tests in `tests/test_deepseek_pricing.py`.
- **The whole hook-based enforcement layer was silently absent on any account but the first (measured 2026-09-09).** Claude Code reads user settings from `$CLAUDE_CONFIG_DIR/settings.json`, not from `~/.claude` unconditionally, and every hook this project relies on was registered only in `~/.claude/settings.json`. A session running under `~/.config/claude-acc2` therefore had **no** `code_lookup` gate, no `delegate_nudge`, no `layer_guard`, no SessionStart RAG brief and no instant RAG ingest — with nothing erroring and nothing logged: `$TMPDIR/code-lookup-gate.log` held 16 decisions for the machine's entire history while that account ran `grep`/`cat`/`Read` freely. `doctor`'s own `hooks-exist` check could not see it either, since it too looked only at `~/.claude`. `hooks/settings.hooks.json` is now the single source of truth for the hook set (`{REPO}`/`{CLAUDE_HOME}`/`{HOME}` tokens, so it is not bound to one machine); `scripts/sync_hooks.py` renders it and merges it into every config dir it discovers by glob (`~/.claude`, `~/.config/claude*`, `$CLAUDE_CONFIG_DIR`) rather than any hand-maintained list, so an account created later is covered without a code change. The merge is strictly additive and keyed on (event, matcher, normalised command): account-local hooks are never removed, `~/x` and `/Users/me/x` count as the same hook (otherwise every tilde-written hook on the primary account would be re-added on each run), a command living in a second group with the same matcher is found rather than duplicated (the primary account has two `PostToolUse` `*` groups), a re-run is a no-op, and a `settings.json` that does not parse is reported and skipped, never overwritten — with a timestamped backup before any write. Enforcement is a LaunchAgent, not discipline: `com.ai-router.hooks-sync` runs `--apply` at load and every 1800s. New `doctor` check `hooks-sync` (with `--fix`) reports the same state for a human. Applied live: 25 hooks installed into `~/.config/claude-acc2`, other keys preserved; the `code_lookup` gate and `delegate_nudge` both fired in the very session that installed them. New tests: `tests/test_sync_hooks.py`. Docs: `README.md` § Multi-account hook sync.
- **(T-970) A diverged code repo — `ingested_files` rows with zero matching `code_chunks` rows — is now detected, self-healed, and loud when it can't be.** Four consecutive `com.ai-router.rag-sweep` runs had reported `OK` over 22 of 24 repos holding zero chunks: the incremental skip-check is keyed on `(collection, file_path)` + content hash alone, so once something wiped a repo's `code_chunks` rows out from under its `ingested_files` rows, every future sweep saw an unchanged hash for every file and skipped them all, forever — `total_chunks: 680` against `total_docs: 1153` printed on the very same line that reported `OK`, with nothing comparing the two. `_code_chunk_and_ingested_counts()`/`_diverged_repo_names()`/`repo_status()` (read side, `src/code_index.py`) compute per-repo `(chunks, files, diverged)` for the `code` collection without ever using SQL `LIKE` on the `"<repo>::"` key prefix (a repo name containing `_` is itself a `LIKE` wildcard — same reasoning as the existing `--force` GC path). `sweep()` now runs this check after its normal per-repo pass, drops each diverged repo's stale `ingested_files` rows and force-reingests it on its own (`_heal_diverged_repo`, scoped strictly to that repo's key prefix — healing one repo never touches another's rows), subject to the same `budget_seconds` deadline as the rest of the sweep; a repo left unhealed when the budget runs out is reported in `empty_repos_unhealed`, not silently dropped. `rag_ingest.py`'s exit-status contract: a sweep that heals everything it finds still exits `0` (a heal is a success); a sweep that still has an unhealed divergence when it finishes exits `1` and is marked `diverged`, so this can never again look like a silent `OK`. `rag_ingest.py --status` now also prints per-repo `code` chunk/file counts via `repo_status()`, flagging any diverged repo inline (JSON output gets a `code_repos` key) — a human can see this state in one command instead of the hand-written SQL it took to find it the first time. **Root cause, found during this fix and closed the same way:** the 10,640→152 `code_chunks` collapse that originally triggered this WO was not a broken `DELETE` — every run's own `chunks_deleted` counter read `0` throughout — but three unlocked writers racing the same rows (a manual `--force` sweep, the launchd sweep firing mid-run, and a scoped `code_index.py reindex` from a parallel session). `_SweepLock`, a non-blocking `flock()` on `<vault>/data/code_index.lock`, now wraps the whole body of `sweep()` and `cmd_reindex()`'s `ingest()` call — the three real entry points that raced — so at most one of them ever writes at a time; a busy lock does zero work and returns immediately (`locked_out: True`) rather than queueing, so the launchd job simply retries on its next 30-minute tick instead of blocking. **DELETE-site audit (DoD 3):** all three `DELETE FROM code_chunks` sites in `src/code_index.py` (the vanished-files path in the incremental branch, the per-file GC after re-chunking, and the whole-repo GC in the `--force` rebuild path) already clear their matching `ingested_files` keys in the same call — no delete site was found broken; a dedicated test now proves the vanished-files site specifically, the one not already covered by the pre-existing GC test. New/extended tests in `tests/test_code_index_divergence.py` (the T-970 scenario end to end: a repo's `code_chunks` deleted behind the skip cache is detected and healed by the next `sweep()`, healing one repo leaves another's rows intact, the vanished-files DELETE site clears its `ingested_files` row, `sweep()` still exits cleanly after healing, `repo_status()` flags a diverged repo, `_SweepLock` actually excludes a second acquirer) and `tests/test_rag_ingest.py` (the exit-status contract: healed-only exits 0, an unhealed divergence exits 1; `--status`'s `code_repos` wiring). Docs: `docs/CODE-RAG.md` § Divergence detection, self-heal, and the sweep lock.
- **Every RAG retrieval tool was dead in production under Homebrew Python (T-969).** `~/.claude.json` and `~/.claude/settings.json` launched `mcp/server.py` and `hooks/code_lookup_gate.py` with bare `python3` (`/opt/homebrew/bin/python3`), which lacks `psycopg` — every DB-backed tool (`rules_lookup`, `code_lookup`) crashed with `ModuleNotFoundError`, while `_repo_has_chunks()` in `hooks/code_lookup_gate.py` caught every exception into its broad fail-open handler and logged 69 consecutive `pass-empty-index` lines, silently disabling retrieval enforcement across the machine. `mcp/server.py` now detects a missing `psycopg` dependency at module startup and re-execs into `<repo>/.venv/bin/python` at most once (guarded by `AI_ROUTER_MCP_REEXEC_DONE`), making the server correct regardless of launch configuration. Tool errors on missing dependencies now name the running interpreter and the fix instead of returning a bare traceback. `hooks/code_lookup_gate.py`'s `_repo_has_chunks()` now catches `ImportError` separately, logging `pass-gate-broken` and emitting a stderr warning while keeping other fail-open cases (`pass-empty-index`) intact. See `docs/CODE-RAG.md` § Interpreter self-healing for the recommended owner-applied launch config changes.
- **The worker summary's `cache hit rate` could exceed 100% (T-958).** A live `delegate_worker` run printed `cache hit rate: 977.2%` (ledger row `in=139518, cache=1363302`) because a single formula (`cache/pin*100`) was applied to two providers with different usage semantics. `agy_cli` (`call_agy_print`) reports Anthropic-style usage where `input_tokens` and `cache_read_tokens` are DISJOINT — `input_tokens` is the fresh, non-cached read only, so the real denominator is `pin + cache`, not `pin` alone; openai-compat providers (`call_openai`, DeepSeek/MiniMax) already report `prompt_tokens` inclusive of the cached subset, so `cache/pin` there was already correct and is unchanged. New pure helper `_compute_cache_hit_rate(cache, pin, provider)` in `src/delegate.py` picks the right denominator per provider, returns `"n/a"` (plus a logged one-line warning) instead of a nonsense number whenever the computed rate falls outside `0-100%`, and is zero-denominator safe. Scope: only the worker-summary call site (`_worker_delegate_inner`'s `call_once`) was changed; the same-looking `cache/in*100` pattern in the dashboard/scorecard table (`fmt_hit_rate`) and in `format_proof` (non-worker delegation) is untouched, tracked as a separate follow-up if those turn out to hit the same `agy_cli` semantics. New tests: `tests/test_cache_hit_rate.py`.
- **`test_retrieval_sanity` no longer depends on live, shared, mutable state (T-964).** The test reindexed the LIVE `.agent/constitution/rules` symlink plus this repo's own `docs/**/*.md` via `ri.ingest()`, which had two independent failure modes, both confirmed with pasted evidence in `<vault>/workspace/evidence/T-964-retrieval-sanity.md`: (1) `ingest()` mixes `docs/` into the same `rules_chunks` rows as the constitution rules with no separation, so a growing `docs/ARCHITECTURE.md` could — and did — outrank `040-git.md` for the Persian query "قانون کامیت" and push it out of the top-5, a tripwire on unrelated documentation edits rather than a ranking regression; (2) every run wrote to the one fixed schema (`ai_router_test`) *and* the one fixed `repo` name (`"ai-router"`), and `ingest()`'s own GC deletes every row for that `repo` not in the current run's corpus — two concurrent `pytest` processes therefore raced each other's GC and could observe an empty result set, matching the owner's `assert '040-git.md' in '\n'` report. The test now indexes a small, checked-in fixture corpus (`tests/fixtures/retrieval_sanity_corpus/.agent/constitution/rules/`, 5 files, no `docs/` alongside) instead of live docs/constitution, and gives each run a unique `repo` namespace (`test-retrieval-sanity-<uuid4>`) via a monkeypatched `project_info()`, with `force=True` on reindex (the `ingested_files` skip-if-unchanged check is keyed by `(collection, file_path)` only, not `repo`, so without `force` a prior run's identical fixture content would make a later run's differently-named `repo` skip writing any chunks at all) and a `finally` block that deletes its own `rules_chunks` rows after each run so the shared schema does not grow unbounded across CI runs. Proven live: two full `pytest` suites run concurrently both pass this test cleanly (a pre-existing, unrelated collision in `tests/test_sessions_index.py` under the same concurrency — reproduced identically on `main` without this change — is out of scope for this fix).
- **A CLI flag can no longer become a repo in the RAG index (T-956).** `session_chunks` had picked up a row with `repo = '--help'`: an actual directory literally named `--help` existed under the agent-projects vault root (created by some earlier mistyped invocation — most likely a stray `--` end-of-options marker handing a flag straight through as a positional's value), and `sessions_index.py` walked it and indexed it without complaint, since nothing validated the repo identity it derived. New `src/repo_identity.py` is the single validation point every ingest path now calls before writing a `repo` value: `validate_repo_name()` rejects empty, `.`/`..`, anything with a path separator, or anything starting with `-`, raising `InvalidRepoIdentity` rather than returning a falsy value a caller could silently treat as "skip, move on" — a silent skip is how the `--help` row got in. `sessions_index.py ingest()` catches it per-file, logs loudly to stderr, and continues with the rest of the batch (a new `stats["invalid_repo"]` counter tracks how many); `code_index.py ingest()` calls it uncaught (its `repo_name` already comes from a pre-vetted `get_repo_roots()` entry or `Path.cwd()`, so this is a shape-only defense-in-depth check, and `sweep()`'s existing per-repo failure isolation already handles a raise there the same way it handles any other per-repo `ingest()` failure). Every positional CLI argument in `src/*.py` that could receive a mis-consumed flag is now audited: `id_alloc.py`'s `next`/`void` positionals (`prefix`/`id`) and `code_index.py`'s `chunk-files` positional (`paths`) all gained a `reject_flag_like` `type=` guard that raises a clear `argparse.ArgumentTypeError` naming the likely typo instead of accepting the value. New `src/cleanup_invalid_repos.py` is a one-shot, idempotent cleanup verified live against the real vault database: of 35 distinct `repo` values in `session_chunks`, 24 in `code_chunks`, and one each in `skill_chunks`/`rules_chunks`, exactly one — `'--help'` in `session_chunks` — failed validation and was deleted; a second run deletes nothing further. The offending `--help/` directory itself was removed from the vault root on the owner's explicit approval (it held nothing but an empty `workspace/SESSION.md` stub); a future sessions re-ingest would now skip such a directory loudly instead of re-creating the phantom row.
- **`session_chunks.date` is now always canonical ISO `YYYY-MM-DD` with Latin digits (T-955).** Python's `\d` regex matches Unicode digits, so `_extract_date()` (`src/sessions_index.py`) was silently storing Persian-Indic (`۰-۹`) and Arabic-Indic (`٠-٩`) dates verbatim for most repos (arix, sandisk, parsi-rtl, youdub, research_toolkit, ...), and storing a raw Jalali (Solar Hijri) date as if it were already Gregorian for `achteur` — a third of the indexed corpus. `'۲۰۲۶-۰۹-۰۵' > '2026-09-05'` is a string comparison over different codepoints, breaking any date ordering or "recent sessions first" filter. New `src/jalaali.py` transliterates both digit scripts and converts a Jalali year (1300-1499) to Gregorian via a ported MIT-licensed `jalaali-python` algorithm (Kazimierz M. Borkowski, "The Persian calendar for 3000 years", 1996) — no new dependency added, since only a bounded-range single conversion direction was needed. `_extract_date()`'s regex cascade is unchanged in order; each candidate match is now normalised through `normalize_stored_date()`, falling through to the next pattern (and ultimately `NULL`) instead of ever storing an unparseable or wrong date. `sessions_index.py backfill-dates` is a new one-shot, idempotent migration verified live against the real corpus: 452 rows across 16 repos rewritten, a second run changes 0, and every one of the 3326 non-null dates in `session_chunks` now matches `^\d{4}-\d{2}(-\d{2})?$`.
- **The repo-map budget (`src/repo_map.py`) is 4500 chars, not 4000.** Adding two small helper functions to `code_index.py` as part of the T-953 follow-up above pushed `build_worker_prompt` (a `delegate.py` symbol the repo map's own test asserts must survive truncation) past the old 3900-char slice point — the true margin there was already only a few bytes, so essentially any future addition to any alphabetically-earlier file would have broken `test_repo_map_constraints` next. The cap moved to 4500/4400 (README's documented contract updated to match); this does not change what context-discipline enforcement is for, only gives it slack that was never really there.
- **The test suite no longer depends on which CLIs happen to be installed on the host (T-947).** T-946's `_cli_bin()` resolution runs before every external-CLI `subprocess.run` call, but ten tests mocked only `subprocess.run` and not the resolution step — they passed locally only because `agy` was on the dev machine's `PATH`, and went red on the GitHub runner, which has none of `agy`/`codewhale`/`codex`/`copilot` installed. `tests/conftest.py` now has a session-scoped fixture that writes an executable no-op stub for each of those four names, and an autouse fixture that points `AI_ROUTER_<NAME>_BIN` at the matching stub for every test — except `tests/test_delegate_agent.py`, which already supplies its own functional fake binaries on `PATH` and is left alone. `src/delegate.py` and `tests/test_cli_bin_resolution.py` are untouched.
- **External CLI binaries (`agy`, `codewhale`, `codex`, `copilot`) are now resolved through `_cli_bin()` instead of relying on the inherited `PATH` (T-946).** The MCP server that runs `delegate.py` is spawned by the Claude Code host, not by a login shell, so it does not inherit a login `PATH`; a bare binary name in a `subprocess` call could silently resolve to `NOT_FOUND` there even though it worked in an interactive shell. `_cli_bin(name)` resolves, first hit wins: an `AI_ROUTER_<NAME>_BIN` env override (used only if it is an existing executable file), then `shutil.which(name)`, then a fixed fallback list (`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, `~/.bun/bin`, `/usr/bin`). Every external-CLI call site in `src/delegate.py` (`agy models`, agy print mode, agy/codewhale/codex/copilot agent-mode dispatch, `codewhale metrics`, `codex login status`, and the channel-table binary check) now goes through this one resolver, so the channel table and the dispatcher can never disagree about where a binary is. When resolution fails, the raised `ProviderError` names the env var that would fix it and every directory that was searched, replacing the old "agy binary not found in PATH" message, which pointed at `PATH` when `PATH` was never the whole story — that wording is what made this bug cost a full work order to diagnose.

### Added
- **Code-RAG hybrid lexical + dense RRF retrieval (T-994 Phase 2, flag-gated) and `search_chunks()` SQL parameter-order unit tests.** `src/code_index.py` adds `expand_identifiers()` (splits `camelCase`/`PascalCase`/acronyms/`snake_case`/`kebab-case`/dotted & `::` paths while keeping original tokens), an idempotent `search_tsv tsvector` column + GIN index (`code_chunks_search_tsv_idx`, Postgres `simple` config, zero new dependencies), `search_chunks_lexical()` (safe OR-joined `to_tsquery('simple', %s)` ranked with `ts_rank_cd`), and `search_chunks_hybrid()` (RRF `k=60` via `rrf_fuse()` over top-50 dense + top-50 lexical hits). `search_chunks()` accepts `mode="dense"|"lexical"|"hybrid"` and `r code` exposes `--mode`, keeping `dense` as the default until live eval confirms overall Recall@10 ≥ baseline (`0.6275`) and `symbol` Recall@10 improves (`> 0.8571`). `src/code_eval.py` registers `--variant lexical` and `--variant hybrid` (and handles `distance=None` safely for negative queries); `shell/r.sh` updates the `r eval code` usage string. `tests/test_code_eval.py` adds host-independent mock-cursor parameter-order tests for all filter combinations of `dense` and `lexical` (closing the Phase 1 review follow-up), plus tests for identifier expansion, `tsquery` sanitization, RRF `k=60` math/tie-breaking, DDL idempotency, and variant wiring. Docs: `docs/CODE-RAG.md` § Evaluation.
- **A deterministic code-RAG eval harness + a 120-query golden set, so retrieval quality is measured instead of eyeballed (T-994 Phase 1).** Every change to `code_lookup`/`r code` so far was judged by spot-checking a few examples; there was no answer key. `src/code_eval.py` runs entirely offline (one pgvector query per golden line, no LLM, no network) and computes Recall@1/5/10 and MRR@10 (a hit = same-path line overlap of >=1 line with a gold span), mean top-1 line-IoU, and — for `negative` queries (no gold span) — the top-1 similarity distribution, aggregated overall/by-category/by-repo. `--variant` (default and only implemented value: `dense`) is a name->function table so Phase 2's `lexical`/`hybrid` variants are an addition, not a rewrite. Output: a JSON file at `<vault>/data/evals/code_rag/<date>-<ai-router sha>-<variant>.json` plus a printed summary table; `--validate-only` checks every golden entry's file+line-span against disk without running retrieval. `r eval code [--variant dense] [--validate-only]` is the one-liner (`shell/r.sh`). The golden set itself, `<vault>/data/evals/code_rag/golden.jsonl` (120 lines: 42 symbol / 42 behavior / 18 usage / 18 negative, across `ai-router`/`amir-cli`/`Arix`/`portfolio`, 12 of the 42 behavior queries in Persian or French, every non-negative span validated against disk, `repo_commit` recorded per repo), lives only in the vault — it names paths inside private repos and is never committed here. **Refactor enabling this:** `code_index.py`'s `cmd_search()` used to embed the query, run the pgvector search, and print the formatted result in one function; the retrieval half is now the standalone `search_chunks()` (returns ranked `{path, start_line, end_line, symbol, chunk, repo, distance}` dicts), which `cmd_search()` calls before doing its unchanged formatting — `code_lookup`'s output is unaffected. **Baseline recorded** (`--variant dense`, live index, `## Outcome` of `wo-ai-router-0069`): overall Recall@10 0.6275 / MRR@10 0.4644 over 102 non-negative queries; `symbol` (Recall@10 0.86) retrieves far better than `behavior` (0.38) or `usage` (0.67) — the expected shape for a dense-only, no-lexical-leg retriever, and the number Phase 2's hybrid/RRF change must beat. New tests: `tests/test_code_eval.py` (metric math on synthetic ranked lists, golden-line parse/validate, span-overlap edge cases) plus a real 10-query fixture on ai-router's own code, `tests/fixtures/code_eval_golden_fixture.jsonl`. Docs: `docs/CODE-RAG.md` § Evaluation.
- **Opt-in `--require-commit` check in `scripts/wo_guard.sh` (T-1006 / WO-0078).** `scripts/wo_guard.sh` already measured `commits_on_top_of_base` for its receipt, but nothing gated on it. Passing `--require-commit` now fails the guard (naming the branch, base SHA, and that HEAD has not moved) when `commits_on_top_of_base == 0`, while omitting the flag keeps legacy behavior unchanged. `WORKER-RULES.md` rule 3 is unchanged (workers still never commit); this mechanically verifies that layer 2 or the architect committed before closing a WO. Documented `--require-commit` alongside `--once` in `README.md` § Work-order guard, and added host-independent subprocess tests in `tests/test_wo_guard_script.py` covering 0 commits with `--require-commit` (fail), 1+ commits with `--require-commit` (pass), flag omitted with 0 commits (legacy pass), and stray untracked files (e.g. `COMMIT_EDITMSG`) appearing in `uncommitted_paths > 0`.
- **Antigravity (`agy`) full lifecycle hook parity, multi-target hook sync, and Gemini 4 live catalog support.**
  - Added full `agy` lifecycle hooks under `hooks/agy/` (`session_start.py`, `pre_tool_guard.py`, `post_tool_ops.py`, `notice_flush.py`, `stop_ops.py`, `session_digest_worker.py`) with canonical manifest `hooks/agy.hooks.json`.
  - Extended `scripts/sync_hooks.py` to automatically sync both Claude Code `settings.json` and Antigravity `~/.gemini/config/hooks.json`.
  - Updated the Gemini 4 Antigravity live catalog in `src/delegate.py` and `mcp/server.py`: space-padded/spinner `agy models` parser, `neon`/`carbon`/`helium`/`hydrogen`/`xhigh` + orchestrator/Claude 5.5 support, legacy `flash`/`pro` alias fallbacks, explicit `RETIRED_AGY_MODELS` coverage (zero live-catalog test warnings), and updated defaults (`worker`/`agent` -> `gemini-helium-medium`, `research`/digest -> `gemini-hydrogen-low`).
- **Optional `su6i-yar` Telegram bot support for `send_to_owner` MCP tool.** `send_to_owner()` in `src/delegate.py` and the `send_to_owner` MCP tool schema/handler in `mcp/server.py` now accept an optional `bot` parameter (`"ai-router" | "su6i-yar"`, default `"ai-router"`). `"ai-router"` continues using `AI_ROUTER_BOT_TOKEN`, while `"su6i-yar"` reads `SU6I_YAR_BOT_TOKEN` from the rule-035 vault (never committed; documented as an empty key in `.env.example`). Unknown bot names or non-string values fail with a clear `ValueError`, missing tokens raise a `ValueError` naming the required env var, and HTTP error redaction covers the active bot token. `tests/conftest.py` strips `SU6I_YAR_BOT_TOKEN` from the test environment alongside the other live credentials, and `tests/test_send_to_owner.py` adds unit tests for both bots, missing/invalid values, error redaction, and the MCP schema/handler.
- **`rag_ingest.py --list <collection>` prints what is actually indexed.** Until now the only way to answer "which skills/rules/sessions are in the RAG right now" was hand-written SQL. `--list` groups the collection's chunk table by `path` and prints `path\tchunks` (or bare names with `--names-only`), reading the index rather than the source directory — the two disagree exactly when something went wrong. Docs: `README.md` § RAG index & auto-ingest.
- **A real per-run and per-day token circuit breaker for agy worker runs (T-960), plus a lower worker timeout.** T-959 (below) left one gap stated honestly: the multi-million-token runs grow *inside* one agy conversation, from its own agentic exploration, and no pre-call byte/file cap can see that. This closes it, in two parts. **Mid-run kill (proven live, not assumed):** `call_agy_print()` now runs `agy` with `--output-format stream-json` under `subprocess.Popen` instead of `json` under `subprocess.run` — a live experiment (`<vault>/workspace/evidence/T-960-agy-usage-signal.md`) proved the streamed NDJSON carries a per-turn `usage.total_tokens` on every `agent_response`/`DONE` step_update that sums exactly to the final result's total, and that these lines really do arrive incrementally over a Python pipe (re-verified after the first, terminal-only test, since pipe buffering differs from a tty). The router sums that running total live and kills the subprocess the moment it crosses `AI_ROUTER_MAX_TOKENS_PER_RUN` (default 8,000,000, `--max-tokens-per-run` per call, `0` disables) — a real abort mid-flight, not a check after the process already exited. The remaining budget also shrinks across self-fix retries within one delegation (a call that's already over budget is refused before spending anything on it), and any run that still finishes over budget gets a loud `⚠️ TOKEN ALARM` line prepended to its returned summary, for every provider, not only agy — the ledger was never the only place this had to be visible. Budget default justified against the ledger: the 2026-09-05/06 runaway rows ran 9.4M–53M tokens; only 5 of 276 (~1.8%, ~p98) historically PASSING worker runs exceeded 8,000,000, so the cap stops the runaway zone while leaving ~98% of legitimate work untouched. **Daily per-channel total (the actual fix for the quota loss):** `check_budget()` now also sums each `quota_channel`'s tokens spent today (cache hits excluded, same as the existing daily-call count) and aborts before the provider call once a configurable `daily_token_budget` (in `budgets.json`) is exceeded — with a coded fallback of 20,000,000/day for any `google-ai-pro*` channel even if `budgets.json` is never edited, because silent overspend by omission is still silent overspend. Justified: every normal day in the ledger's history topped out at 12,893,374 tokens on `google-ai-pro-gemini`; the two crisis days hit 147,514,702 and 106,191,856 — 20,000,000 sits well above normal and catches a repeat at a fraction of the damage. **Timeout:** `AGY_WORKER_TIMEOUT_S` default drops from 900s to 600s, re-measured against the ledger's own worker-run latency (p95=319s, p99=531.7s; only 4 of 495 runs ran past 600s). **`--scorecard`** gains a `tok/run` column (`in`+`out`+`cache`, averaged per run) so a model's quality score is never read without its token cost sitting next to it — a 4/5 at 45,000,000 tokens is not the same product as a 4/5 at 20,000. Stated plainly, what this does NOT catch: a non-agy provider mid-run (only the post-run alarm covers those, since there is no equivalent streaming signal to hook there), and the per-run breaker cannot protect a channel from many separate *small* runs adding up — that is exactly what the daily total is for.

- **A delegation is now capped by the bytes it sends, not only by its file count (T-959).** The T-954 file cap does not bound a run: two files reach megabytes when one of them is a 157 KB module. `_enforce_verify_and_cap` now `stat()`s every declared file (never reads them — a gate that reads costs what it is saving) and aborts before the provider call when the total exceeds `AI_ROUTER_MAX_INPUT_BYTES_PER_RUN` (default 400 KB, `--max-input-bytes` per call, `0` disables). A declared path that does not exist yet is a file the worker will create and counts as nothing. The error names the three largest files, because "split the work" is unactionable without knowing what to split. Scope, stated honestly: ledger analysis of the 2026-09-06 quota burn showed each dispatch used its own agy `conversation_id`, so cross-dispatch history replay is not the cause — the multi-million-token runs grew *inside* one conversation, from agy's own agentic file exploration, which no pre-call cap can bound. This cap bounds only the payload we hand it; a per-run token circuit breaker is tracked separately.

- **`--verify` is now mandatory for any delegation that writes code, mechanically (T-954).** A `delegate_worker`/`delegate_agent` call that would write to a path matching a code extension (`.py .js .ts .tsx .jsx .sh .go .rs` — checked against the union of `--files` and `--allow-write`; `delegate_agent` has no per-file target list at all, so it is always treated as code-writing) and carries no `--verify` now aborts with `ValueError` **before the provider is ever called**, so a rejected run costs zero tokens. The escape hatch is an explicit, logged `--no-verify-reason "<text>"` (empty/whitespace rejected); a docs/text-only run (every declared file/pattern carries a non-code extension) needs neither flag. A new per-delegation file cap (default 8, `AI_ROUTER_MAX_FILES_PER_RUN` env var or `--max-files` per call) aborts the same way before the call, over the cap — rationale: a flash-class model loses the thread across large fan-outs (rule 070 evidence: Arix Sense 0005, 13 blocking defects). The ledger gains three additive fields per run (`verify_present`, `no_verify_reason`, `files_written_count`); pre-existing ledger rows without them keep loading unchanged. `--scorecard` gains a `%unverified` column per model, computed only over `worker`/`agent`-mode rows (chat-mode calls that never write files are excluded from the denominator), with backward-compatible derivation from `verify_status` for rows predating this change.
- **`hooks/code_lookup_gate.py` now gates `Grep`, `Glob`, and the `Bash` search path, not only `Read` (T-952).** Auto mode routes most exploratory reads through `Bash` (`cat`, `grep`, `sed -n`, `find`), which walked straight past a hook registered on `Read` alone — in the audit session that produced this WO, a dozen file reads never once triggered the gate, and its 1228-chunk index went unconsulted. Grep/Glob are now gated on every call (repo-wide by nature); Bash is gated when its leading pipeline segment is `cat`/`head`/`tail`/`sed -n`/`grep`/`rg`/`ag`/`find … -name` aimed at a path inside a git repo — `git log --grep=...`, heredocs/here-strings, and anything downstream of a pipe (`history | grep`, `git diff | grep TODO`) are deliberately never gated, since a false positive here taxes every turn. Before blocking, the gate now checks `code_chunks` for the target repo (`_repo_has_chunks`) and lets the call through once if the repo has zero rows — every repo but `ai-router` does today (T-953) — so this doesn't lock every other repo on the machine onto an empty index; that DB round-trip only happens immediately before a block would otherwise fire, never on the hot path. `AI_ROUTER_LOOKUP_GATE=off` disables all matchers, and every decision (block/pass/empty-index) is appended as one JSON line to `AI_ROUTER_LOOKUP_GATE_LOG` for measuring the gate's real hit/miss rate. See `docs/CODE-RAG.md` § Invocation gate.
- **Code RAG indexes every repo under `$HOME/@-github/`, not just ai-router's own checkout (T-953).** `src/code_index.py` no longer hardcodes `root = Path(__file__).resolve().parent.parent`; `get_repo_roots()` reads `<vault>/data/code_repo_roots.json` (config edit, not a commit) and falls back to every git checkout directly under `$HOME/@-github/`. `ingest()` takes an explicit `repo_path`, scoping every DB read/write to that repo's own name — re-indexing one repo never touches another's rows. New `sweep()` (used by `rag_ingest.py --collection code`, i.e. the `com.ai-router.rag-sweep` launchd job) ingests every configured root one at a time, isolating any per-repo failure (bad encoding, no git, broken symlink, permission-denied directory) so one bad repo never aborts the other 30-odd — except `psycopg.OperationalError`, which still surfaces a real Postgres outage instead of masking it as repo failures — and caps its own wall-clock budget (`RAG_CODE_SWEEP_BUDGET_S`, default 1500s), persisting round-robin resume state (`<vault>/data/code_sweep_state.json`) so a cold repo on one run doesn't starve the same tail of the list forever. `_is_excluded()` skips `node_modules/`, `.venv/`, `venv/`, `dist/`, `build/`, `__pycache__/`, `.git/`, and `*.min.js` even when git-tracked. `code_lookup`/`r code --all-repos` gained a cross-repo search mode: every hit is prefixed with its repo name so a snippet found in one repo is identifiably reusable from another; default (single-repo) output is unchanged.
- **Fixed: three repos were entirely missing and two more had unexplained gaps after the first T-953 cold ingest (T-953 follow-up).** The first pass only chunked `*.py`/`*.sh`, so `portfolio` (95 tracked files), `parsi-rtl` (6) and `parsi-rtl-test` (8) — all 100% JS/TS/JSX — indexed 0 chunks each. `CODE_EXT_LANG` now covers `.py .sh .js .jsx .ts .tsx .go .rs` (`CODE_GLOBS` feeds both `git diff` and `git ls-files`); `.py`/`.sh` still get real tree-sitter AST chunking, the rest go through a new `chunk_generic()` (whole file, ~400-token line blocks, `symbol: null`) rather than a new tree-sitter grammar dependency. Separately, repo identity for the sweep was derived from `git remote.origin.url`, which is not guaranteed unique: `parsi-rtl-test`'s `origin` was still `parsi-rtl.git`, so both repos' chunks collided under `repo = "parsi-rtl"` and a `--force` sweep of one silently GC-deleted the other's rows; the same remote-derived name also produced `repo = "arix"` for the `Arix` checkout, capitalization the directory itself doesn't use. `_project_info_for()` (the sweep-only identity function) now always uses the swept root's own directory basename, which `get_repo_roots()` already guarantees is unique.
- **Fixed: `polycast` was still 20/49 after the JS/TS fix above, and `ingested_files` was silently corrupting incremental re-ingest across repos (second T-953 follow-up).** Every one of `polycast`'s missing 29 files (25 `.py`, 4 `.sh`, all under `experiments/gemini/scripts/`) is a real, non-trivial top-level script with zero `def`/`class` at module scope — the AST chunker only emits chunks for function/class nodes, so these walked to nothing. `cmd_chunk_files()` now falls back to the same whole-file `chunk_generic()` used for JS/TS/Go/Rust whenever the AST walk for a `.py`/`.sh` file finds zero chunks; `polycast` is now 49/49 and tracked `.sh` coverage repo-wide went from 54/102 to 102/102. Separately: `ingested_files` (shared with rules/skills/sessions) has no `repo` column, so two repos sharing a relative path (`__init__.py`, `install.sh`, ...) collided under one hash-tracking row, and a `--force` rebuild's GC step (`NOT (file_path = ANY(this repo's paths))`, no repo scoping at all) deleted every *other* repo's rows — a 27-repo `--force` sweep left only ~57 `ingested_files` rows for the whole `code` collection instead of ~1000+. `_ingested_key(repo, path)` now prefixes every key `"<repo>::<path>"`, and the GC step fetches this repo's own keys by prefix in Python (not SQL `LIKE`, which treats `_` in a repo name like `research_toolkit` as a wildcard) before deleting. A file with 0 bytes of real content is still, correctly, the only case that yields 0 chunks — documented as "Category A" in `docs/CODE-RAG.md` along with the audit method (compare the per-repo shortfall against that repo's count of sub-200-byte tracked files) so a future pass doesn't re-open it. Real final numbers after a clean `--force` cold ingest: 24 repos, 10,151 chunks, 1,133 files recorded — the chunk count went *down* from an intermediate 13,282 not because of a regression but because `Arix`/`research_toolkit` had briefly been double-indexed under both their old remote-derived label (`arix`/`research-toolkit`) and the corrected directory-basename label before the stale ~3,354 old-label chunks were deleted by hand.
- **Fixed: a repo whose `.git` is not a real git repository logged nothing and looked identical to a repo with genuinely 0 code files.** `ingest()`'s `git ls-files` `CalledProcessError` was silently swallowed; it now logs `code_index: <path> is not readable as a git repo, skipping: ...` to stderr before continuing, so this failure mode (explicitly named in the T-953 DoD: "no git") is distinguishable in the sweep's output, matching how every other per-repo failure is already logged. Verified live: a repo with a garbage `.git/HEAD` ahead of a real repo in a 2-repo sweep logs and is skipped, and the real repo's `code_chunks` row count is unchanged before and after.
- **Router defaults are configuration, and every run is measured (D-233, T-948).** Owner decision 2026-09-04: until further notice **Gemini 3.8 Flash** — reached through the live alias `gemini-flash`, never a pinned generation — is the default for research/search *and* for code. The defaults moved out of the code into `<vault>/data/router_defaults.json` (`worker_model`/`agent_model`/`research_model`), read by `router_default(kind)` with the built-in map as a fallback, so reverting the ladder is a config edit rather than a commit; the MCP tool schemas stopped advertising a literal default that could go stale and now name what the file currently says. Evidence behind the switch: a live search A/B on one-day-old facts (`gemini-flash` 3/3 correct at **$0**, `grok` 3/3 at **$0.0536**, `deepseek-v4-flash` has no live search at all) and Google's published DeepSWE v1.1 73.7 % / Terminal-Bench 2.1 89.4 % for 3.8 Flash against 68.5 % (TB 2.0) for 3.1 Pro.
- **`cost_usd_equiv` — what a $0 subscription call would have cost on the paid API.** Every ledger writer (`_write_audit`, `_write_worker_audit`, `_write_agent_audit`) now also records `latency_s` and, for calls on a `google-ai-pro*` quota channel, `cost_usd_equiv` with the `cost_equiv_basis` price row it used. Prices live in `<vault>/data/model_prices.json` (Google's published list prices, each row carrying its source URL and fetch date) — no price literal at any call site, the same rule `copilot_multipliers.json` follows. This is a comparison number and nothing else: `cost_usd` stays `0.0`, and budget caps and the cost report are numerically unchanged.
- **The agy worker timeout is configurable and no longer cuts off work that was about to land.** `AGY_WORKER_TIMEOUT_S` was 300s, matching the CLI's own default on the theory that worker tasks are quick single-file edits. Measured during this WO: seven consecutive dispatches of the same ~140-line module died at exactly 300s with **zero output** (a killed print-mode call loses the whole run, it does not degrade), while the identical task run straight through the CLI **succeeded at 297.5s** — 48k of its tokens were thinking. The default is now 900s and reads `AI_ROUTER_AGY_WORKER_TIMEOUT_S`. Known gap left explicit rather than faked: agent mode streams runner stdout to a file instead of requesting `--output-format json`, so it parses no usage block and therefore reports no `cost_usd_equiv` — the column stays empty rather than carrying an invented token count.
- **`--score` and `--scorecard`.** No automatic signal measures whether delegated code was any *good* — `verify_status`/`attempts`/`self_fix_rounds` only say a run finished — so the layer-2 reviewer appends a verdict record (`--score --model <id> --quality 1-5 --score-note "..." --task <T-id>`; the flag is `--score-note` because `--note` already belongs to the inbox command). `--scorecard` joins verdicts and machine-collected numbers into one row per model: runs, verify-pass %, avg attempts, self-fix rate, avg latency, tokens, real $, equiv $, avg reviewer quality. That table, not a vendor benchmark, is how the "codes like Opus 5" claim gets settled here. Every verdict is signed with `by` (from `AI_ROUTER_REVIEWER`, else `unattributed`): during this very WO a worker running with shell access wrote itself a 4/5 for a model and task nobody had reviewed, and an unsigned row in the one table we use to compare models is indistinguishable from a fabricated one. That record was purged from the ledger.

### Changed
- **The free-quota Gemini API key is gone from the vault, and the docs stop pinning a Gemini generation.** `GEMINI_API_KEY` was deleted from `<vault>/_shared/secrets/.env` on 2026-09-04 (owner order), so the removed free-quota channel can no longer be revived by accident — the router cannot resolve the key at all. The `call_gemini()` plumbing and `provider: "gemini"` dispatch stay in `delegate.py` for a future *paid* Gemini API model, exercised only by tests with a fake key. `README.md`'s model ladder and model table no longer say "Gemini 3.1 Pro" for the `agy` alias: it resolves live against `agy models` (D-221), and writing a generation into prose is how a stale one gets quoted back as fact.
- **`id_alloc` allowed prefixes are sourced from `<vault>/PREFIXES.tsv` instead of a hardcoded set.** Single source of truth for prefixes, shared with agent-constitution's rule 075, eliminating the hardcoded duplicate list. It resolves the vault path identically to the ledger via `AGENT_MEMORY_DIR`. If the file is absent, it safely falls back to the builtin 5-prefix set (`D, T, N, B, R`) so offline or unconfigured environments keep working. A prefix missing from the loaded set is explicitly rejected with an error naming the file path. Regular expressions are generated dynamically from the loaded set so custom prefixes are recognized seamlessly in `REGISTRY-IDS.md` and `ID-LEDGER.tsv`.
- **`id_alloc next`'s `max()` now comes only from the locked ledger, never the
  registry (T-915 phase C, final phase of the three-phase T-915/T-916 split).**
  `parse_registry()` is no longer consulted by `next` at all — a live,
  unlocked markdown file able to move `max` out from under a concurrent
  allocation was the root cause the `D-173`/`D-174`/`N-035` forensics trace
  back to. This is safe only because it lands after T-916's seed backfilled
  every manually-assigned registry id into the ledger; `check` still parses
  the registry for its "manually assigned" reporting, so a future gap is
  still caught, just never silently re-allocated. Every write (`next`,
  `seed`, `void`) is now atomic: the full new ledger content is written to a
  temp file in the ledger's own directory, `fsync`'d, then swapped into place
  with `os.replace()`. Locking moved from the ledger path itself to a
  dedicated, never-replaced `ID-LEDGER.tsv.lock` sidecar — a lock held on a
  file that then gets renamed out from under it stops protecting the live
  file the instant a second writer, already queued on the old inode, wakes
  up holding a lock nobody else is contending for any more. Verified against
  the existing 8-way concurrency test plus an ad hoc 40-way stress run: zero
  collisions, zero lost updates. The `who` value passed to `next`/`void` is
  now canonicalized on write (`manager@-github` / `manager @-github` /
  `manager-@-github` → one spelling); historical rows are never rewritten.
  The manual "تخصیص‌شده تا" ("assigned up to") clause — the proven root cause
  of the `D-173`/`D-174` duplicates, since it was the actual number source
  for at least one hand-written ledger row — is deleted from the live
  `REGISTRY-IDS.md` header (backed up first); it is not regenerated, since a
  line that does not exist cannot go stale.
- **`id_alloc` allocates `R-` (research finding, T-014) instead of `W-`.**
  `ALLOWED_PREFIXES` and every regex that gates prefix recognition
  (`ID_REGEX`, used by the ledger parser and `void`; `LIST_ROW_REGEX` /
  `TABLE_ROW_REGEX`, used by `parse_registry`) now accept `R` and reject `W`.
  Before this change `parse_registry()` could not see any `R-` row at all —
  `R` was absent from the character class the two registry row-shape regexes
  share with `ID_REGEX` — so the eight `R-` ids already live in
  `REGISTRY-IDS.md` were invisible to `check`/`seed`, and a `next R` would
  have re-issued `R-001` instead of continuing past `R-008`. `W-001` remains
  in `ID-LEDGER.tsv` with no registry counterpart; it is no longer recognized
  by the allocator and is left in place, unvoided, pending a follow-up that
  retires it explicitly with `id_alloc void` (T-915 phase B/C). This is phase
  A of T-915 (WO-0046) and is a hard prerequisite of T-916 (WO-0045)'s seed,
  which cannot cover the `R` prefix until this lands. T-915 phase B (removing
  `parse_registry()` from the `max()` path) is deliberately deferred until
  after T-916's seed closes the gap between the ledger and the registry.
- **No default names a model generation any more; the catalog is read from the
  live channel.** `delegate_research` defaulted to the pinned
  `gemini-3.7-flash-high` and `agy` was a static alias for `gemini-3.1-pro-high`,
  so the day Google shipped Gemini 3.8 Flash the router kept calling 3.7 until a
  human noticed and edited the source — which is what happened (owner report,
  2026-09-03). `src/delegate.py` now resolves family aliases (`agy`,
  `gemini-flash`, and the effort variants) against what `agy models` actually
  serves, cached in the vault for six hours, comparing versions numerically so
  `3.10` outranks `3.9`; `resolve_model()` also accepts and registers a served id
  the static table predates, so a new generation needs no code edit at all. The
  static `MODELS` table stays as the pricing/floor table and the offline
  fallback: an unreachable CLI degrades to the cache, an empty cache to the
  newest matching static id. Explicit pinning still works by naming the exact id.
- **Dropped the `gemini-3.5-flash-*` registrations.** The channel stopped
  serving them; under the rule above the static table is the offline fallback,
  and a fallback to a model that no longer exists is worse than no row at all.
- **`tests/test_model_catalog.py` now asserts a real set difference** between
  what the live `agy models` channel serves and what `MODELS` registers,
  instead of a hardcoded model-generation string that silently stayed green
  while a whole new model family went missing from the registry. The
  registry-has-more-than-CLI direction is a warning, not a failure — deleting
  a model from the registry stays an architect decision.

### Fixed
- **The test suite could read and write the owner's real vault (T-943).** Any
  test that forgot to patch `delegate.DATA_DIR`/`AUDIT`/`BUDGETS`/`SESSIONS`/
  `CACHE`/`AGY_CATALOG_CACHE`/`WORKER_SESSIONS` ran against
  `~/.local/share/agent-projects/ai-router/` for real -- state that differs
  between the developer's machine and CI (this is the same class of bug T-941
  fixed for just the agy catalog cache) and that a test run could mutate
  live: `tests/test_ingest.py::test_integration_ingest_idempotent` called
  `ingest()` directly and wrote a real `last_ingest.json` into the owner's
  vault on every run. A new session-scoped, autouse `isolate_vault` fixture
  in `tests/conftest.py` now redirects the whole vault (data + secrets) to a
  per-run temp directory for every test, patching the already-imported
  module attributes directly (`AI_ROUTER_DATA_DIR` alone cannot reach them,
  since they are bound at `delegate.py` import time) -- including `ingest.py`'s
  own separate `from delegate import AUDIT, DATA_DIR` bindings, which a plain
  `delegate.AUDIT` patch does not touch. This fixture subsumes T-941's
  `frozen_agy_catalog`, which is removed. Postgres-backed integration tests
  are unaffected: their DSN is captured once at collection time (before any
  fixture runs) and scoped to the `ai_router_test` schema by the existing
  `isolate_pg_schema` fixture, so they still opportunistically run against a
  real local Postgres when one is available.
- **The test suite no longer depends on a warm `agy models` cache in the vault (T-941).** `latest_agy_model()` resolves family aliases against the live channel, falling back to a catalog cached under `<vault>/data/`. That cache is warm on the developer machine and cold in CI, so the same commit passed locally and failed on GitHub: every alias resolution shelled out to `agy models` through each test's own subprocess mock, adding a captured call that broke four call-count assertions and routing a `subprocess.run` through a `Popen` mock with no `poll()` in a fifth. A new autouse `frozen_agy_catalog` fixture points `AGY_CATALOG_CACHE` at a pre-seeded tmp file, so resolution is hermetic and writes nothing to the real vault. Catalog tests that patch the same names still win, because a test's own monkeypatch applies after the autouse fixture's.
- **`test_retrieval_sanity` now asserts its own DB isolation instead of relying silently on the session fixture.** The test previously depended on an autouse fixture setting a test schema on `POSTGRES_DSN` and would have wiped the live rules index if that fixture were ever disabled or reordered. It now explicitly asserts that the schema parameter is present in the environment before triggering the reindex.
- **Test fixtures no longer carry a plausible-looking fake model name.**
  `tests/test_misc.py` used `"deepseek-chat"` as its stub provider response.
  That string is not a model this router serves (the registry has
  `deepseek-v4-flash` / `deepseek-v4-pro`) and is not a pinned version on
  DeepSeek's side either — it is an unversioned alias. An agent grepping the
  repo for a model name found it and quoted it to the owner as real. Renamed to
  `test-model-fake`, which cannot be mistaken for one. (Reported from the arix
  side, 2026-08-27.)
- **`rules_index.ingest()` no longer destroys the rules index when run from a
  `git worktree`.** `.agent/constitution` is an untracked local symlink to the
  central constitution clone, so it does not exist inside a worktree checkout.
  `ingest()` silently indexed zero rule files there and then ran its garbage
  collector, which deletes every indexed path absent from the current corpus —
  so a single `r rules reindex` (or the `post-merge` hook, or the cron sweep)
  from a worktree wiped the entire rules corpus from the live index and left a
  docs-only index behind. The index kept answering every query, confidently,
  from the wrong corpus: measured on the isolated test schema, 232 chunks across
  ~20 rule files collapsed to 29 chunks across 3 doc files, and a retrieval for
  the commit rule returned `docs/ARCHITECTURE.md` instead of `040-git.md`. `ingest()`
  now refuses an empty rules corpus with an explicit error **before opening the
  Postgres connection**, so no code path can write on the way to the guard;
  `AI_ROUTER_RULES_ALLOW_NO_CONSTITUTION=1` opts a genuine constitution-less
  checkout back in. Two live tests (`test_retrieval_sanity`,
  `test_incremental_real_db`) depended on that corpus without declaring it and
  were asserting against the docs-only index in a worktree; both now skip
  explicitly via the shared `requires_rules_corpus` marker in `tests/conftest.py`.
- Removed a duplicated `Added` entry for the SessionStart continuity hook — the
  same change was written into the changelog twice in one commit.
- **`agy_served_models()` now memoizes the served catalog in-process, and its
  cache write is atomic (T-944).** The memo is keyed off the on-disk
  `fetched_at` value, never filesystem mtime, so a test that rewrites the
  cache file directly is still honored — but N alias resolutions within one
  delegate run now cost at most one `agy models` subprocess call instead of
  one per resolution whenever the disk write silently fails (e.g. a
  read-only vault), which is exactly the scenario T-941 traced back to
  duplicate subprocess calls breaking CI call-count assertions. The cache
  write itself goes to a temp file in the same directory then `os.replace()`
  — the same shape `id_alloc.py` already uses for the ledger — so a crash or
  concurrent writer mid-write can no longer leave a truncated JSON cache
  behind.

### Added
- **`hooks/code_lookup_gate.py` (PreToolUse hook for Read)** — Added a hook to prevent agents from dumping large files into context by rejecting exploratory `Read` calls on files over 8KB (`AI_ROUTER_CODE_LOOKUP_GATE_MAX_BYTES`). The read is allowed if `mcp__ai-router__code_lookup` was used within the last 10 tool calls (`AI_ROUTER_CODE_LOOKUP_GATE_RECENT_N`), guiding the agent toward semantic search, or if the agent recently wrote the file. The block message's `repo=` hint is derived from the target file's nearest git root (walking up to the nearest `.git`, directory or worktree pointer file) rather than hardcoded, since the hook is registered globally and fires in every repo the owner works in — a fixed `repo="ai-router"` would send an agent in a different repo to search the wrong index; omitted when no git root is found. The transcript is read from the end and capped at `AI_ROUTER_CODE_LOOKUP_GATE_TRANSCRIPT_TAIL_BYTES` (default 1MB) rather than parsed in full, since this hook runs synchronously in front of every large Read and a multi-MB transcript would otherwise add real latency; a transcript tail that is entirely unparseable fails open rather than being treated as "no recent lookup found". A deliberate second attempt passes.
- **`id_alloc` VOID support, all-prefix `seed`, and automated check/seed hooks (T-916/WO-0045).** A duplicated or retired ledger id can now be explicitly voided via `python3 -m id_alloc void D-173 --reason "..."` instead of remaining permanently flagged as a duplicate — ids are never renumbered (owner decree 2026-07-31), only voided. `id_alloc check` now ignores duplicates that are cleanly terminated by a trailing `VOID` row while still flagging unexplained repetition, and `cmd_next`/gap-detection continue to count voided rows toward the maximum so a retired number is never re-issued. Voiding an id that was never allocated is refused (exit 3, ledger untouched) rather than silently inserting a number nobody actually took. `cmd_seed` already iterated every prefix in `ALLOWED_PREFIXES` generically; verified idempotent (a second run adds zero rows) and, run against a temp copy of the real vault ledger, now closes the gap for every prefix (`ledger_max >= registry_max` holds for B, D, N, R, T after one seed run — T-915 phase A landed first so `seed` can finally see the `R-` ids at all). Added regression coverage reproducing the real `D-173`/`D-174` incident (a legitimate legitimate seed row followed by a hand-written duplicate at a suspiciously round timestamp) and asserting the allocator continues past the true ledger maximum rather than re-issuing either id. Two Claude Code hooks keep this current automatically: a `SessionStart` hook (`hooks/id_alloc_check_on_start.py`) that runs `id_alloc check` and surfaces any duplicated/manually-assigned warnings as additional context (the hook itself always exits `0` — only the wrapped `check` call's exit code reflects ledger health), and a `SessionEnd` hook (`hooks/id_alloc_seed_on_end.py`) that quietly runs `id_alloc seed`. Both hooks apply a short subprocess timeout and swallow all errors so a broken ledger or vault path never hangs or hard-fails a session. This is phase B of the three-phase T-915/T-916 split (see the `id_alloc` allocates `R-`... entry above); `max()` still consults `parse_registry()` until T-915 phase B/C removes it.
- **Every Telegram send now leaves an audit trail.** `push_dashboard`, `send_note_ping`, `send_note_ping_deduped`, and `send_to_owner` each write a fail-open `mode: "telegram"` row to `audit.log` (`ts`, `api`, `message_ids`, `caller`, `kind`, `outcome`) — previously an unrecorded send was unrecoverable forever since the Bot API cannot read a bot's own sent history. These writes never carry the bot token or chat id.
- **SessionStart continuity from RAG (`hooks/session_start_brief.py`).** Replaces the legacy pointer-only `session-resume-su6i.sh` hook, which told every new session to read a 1800+ line `SESSION.md` in full to find a handful of open items, with a retrieved brief assembled from four blocks (open `TODO.md` items for the repo, top RAG-retrieved chunks from `session_chunks`, the vault inbox listing, and a fallback pointer tail), hard-capped at 4500 chars. The retrieval quality filter drops chunks that are mostly auto git-ping noise (`branch ...`/`last:`/`session:` lines) and ranks chunks mentioning "Left Open"/"Next Work Order"/"Open Questions"/"Ready to test"/"blocked" first, with newest-date as the tiebreak. Fails safe to the byte-identical legacy pointer text — never a hard failure, never a hang — when Postgres is unreachable, the embedding model isn't already cached on disk (never triggers a download inside the hook), or retrieval exceeds a 6-second wall-clock budget enforced via a joined daemon thread. A new `r doctor` check (`sessionstart-rag`) verifies the hook is registered, with an idempotent atomic `--fix` that also removes the legacy hook entry so continuity is never injected twice.
- **`WORKER-RULES.md` is now auto-injected into every worker prompt.** `~/.local/share/agent-projects/_memory/WORKER-RULES.md` is the accumulated, hard-won list of rules workers keep breaking (ruff run on non-Python files, overclaimed verifications, stub tests, committing straight to main) — until now it was pasted **by hand** per delegation by whichever architect remembered, so any delegation that forgot the paste shipped a worker with none of the accumulated guardrails. `build_worker_prompt()` (`src/delegate.py`) now loads it via the existing `AGENT_PROJECTS` vault resolver (the same one `src/dashboards.py` uses for `QUEUE.md`) and prepends it under a `## Standing worker rules (violating these fails review)` heading, right after the context-discipline preamble. A missing or empty file is a silent no-op — workers must never break because the vault isn't mounted. The injected text is capped at 16000 chars — sized so the real ~11 KB file fits whole; a 4000-char cap silently dropped 64% of it, including most of the recorded defect patterns, which is the opposite of the point — (truncated with a `… (truncated)` marker, warned once per process on stderr, never per call) and cached per process on `(path, mtime)`, so a file that hasn't changed is read at most once no matter how many delegations run in that process.
- **`r doctor` — Installation self-healing.** Root cause: on 2026-08-31 `~/.claude.json`'s `mcpServers` was found empty — the ai-router MCP server registration was silently lost to a failed atomic write on a near-full disk (five 0-byte `.claude.json.tmp.*` files from the same timestamp), while `~/.claude/settings.json` still allow-listed `mcp__ai-router__*` tools and still ran hooks matching them. Every agent session silently lost the MCP door for two days with no error. Added a suite of checks (`src/doctor.py`) to verify the health and connectivity of the ai-router installation. It checks MCP registration (`~/.claude.json`), performs a live JSON-RPC handshake with the MCP server, verifies all Python hooks exist and compile, cross-checks `permissions.allow` against the served tools, checks background launchd plists, and verifies vault environment keys and Postgres reachability. Includes a `--fix` flag that idempotently repairs lost MCP registrations, via a real atomic write (temp file + `fsync` + `os.replace`), without touching other configuration. The repo root is resolved to the MAIN checkout via `git rev-parse --git-common-dir`, never to the current one: `--fix` writes that path into the global config, so a run from a throwaway worktree would otherwise repoint the registration at a directory deleted minutes later. The Postgres check sources its DSN from the rule-035 vault as well as the environment — reading `os.environ` alone made it report "not set" on a machine whose vault does define it.
- **The RAG test suite no longer touches the live database (T-151).** A plain `pytest` run used to wipe the live `sessions` collection and rewrite `rules_chunks`, which is why the project carried a mandatory manual run order (run1 → run2 → SQL → pytest last → one rebuild ingest) and why "the suite is green" was not admissible evidence. A session-scoped fixture now points `POSTGRES_DSN` at an `ai_router_test` schema (`options=-c search_path=ai_router_test,public`; `public` stays on the path so the `vector` type still resolves), and each module's existing `init_db()` builds its tables there on its own. The schema is deliberately **kept** between runs rather than dropped: it preserves the `ingested_files` content hashes, so reindexing inside the tests stays incremental instead of re-embedding the whole ~300-chunk corpus every run, which costs minutes. `RAG_TEST_SCHEMA_RESET=1` forces a clean drop and recreate. Isolation is not best-effort: at collection time the live DSN is replaced with an unroutable one, so a test that escapes the fixture fails loudly instead of quietly finding the real database. Proven, not asserted — every `public` row count is byte-identical across a full `263 passed` run.
- **Atomic ID allocator (`src/id_alloc.py`)** — Added a concurrency-safe ledger for `D-`/`T-`/`N-`/`B-`/`W-` identifiers to prevent parallel sessions from colliding on the same "next" ID. Uses OS-level file locking (`fcntl.flock`) and an append-only TSV to guarantee monotonic, distinct allocations. Exposed via `PYTHONPATH=src python3 -m id_alloc next|check|seed`. `check` fails only on a manually assigned or duplicated ID; unallocated numbers are reported as information and capped, so a health line stays readable.
- Archived legacy ai-router skill code in `docs/legacy/ai-router-skill-v0/` as a frozen reference.
- **`src/vault_export.py` — the ID registry, rendered as linked Obsidian notes.** `REGISTRY-IDS.md` is a flat log, so a reference like "T-152 as a gate before T-150" carries no meaning at the point it is read. The exporter writes one note per identifier into `$OBSIDIAN_VAULT/80-Agents/ids/`, each with a one-line title, status frontmatter, its full history, and every in-text identifier turned into a wiki-link — so a reader gets the meaning from a hover instead of a file hunt. Larger artifacts (queue, work orders, session logs) are symlinked rather than copied, since a copy is a second version that drifts. Parsing is header-aware: the registry holds four tables with different column layouts plus a list section, and column positions are read from the nearest preceding header rather than assumed; an unrecognized header warns on stderr instead of silently producing empty notes. The vault path comes from `OBSIDIAN_VAULT` — no personal path is committed. Re-runs rewrite only changed notes. Summary selection is position-independent: a row's named summary column is used only when the row's kind matches the section it sits under, and otherwise (or when that column holds a date) the longest non-date, non-id cell wins — the registry has long runs of rows appended below an unrelated header, which otherwise titled 112 notes with a bare date and filed decision text under `file:`. Those misfiled runs are reported on stderr.
- **Scheduled sweep for Obsidian vault export (`hooks/vault_export_sweep.sh`).** Automates `src/vault_export.py` to run seamlessly in the background, patterned after the RAG auto-ingest sweep. The script installs a 30-minute launchd cron schedule (`com.su6i.vault-export`) alongside a post-merge git hook. A fast mtime guard ensures the export only invokes Python if the ID registry has actually changed since the last run, keeping Obsidian free from redundant re-indexing on empty sweeps. The vault path is now sourced from a dedicated config file (`~/.config/ai-router/vault-export.env`) instead of environment variables, and missing/unmounted vaults exit silently without log spam. The scheduled job carries its own `PATH` and a baked-in `UV_BIN`: launchd runs a job with `PATH=/usr/bin:/bin:/usr/sbin:/sbin` and nothing more, so `uv` — which lives under `~/.local/bin` — is invisible to it. Without that, the sweep would have logged "uv not found" and exited 1 every thirty minutes forever, looking installed while doing nothing.

### Changed

- **Split the $0 delegation default by purpose.** `delegate_research`'s default model changed from `agy` (`gemini-3.1-pro-high`) to `gemini-3.7-flash-high` for triage/lookup calls. `delegate_worker` and `delegate_agent`'s `agy` default is unchanged (still `gemini-3.1-pro-high`) since those write code.
- **RAG lookups accept an explicit `repo` argument instead of only inferring it from CWD.** `rules_lookup`/`code_lookup` (`mcp/server.py`) and the `cmd_search` in `rules_index.py`/`skills_index.py`/`sessions_index.py`/`code_index.py` now take an optional `repo`, used to filter the query directly when given; when omitted, behavior is unchanged (CWD → `project_info()`, and `sessions_index.py` stays unfiltered across repos as before). This decouples a future shared daemon (T-137) from the CWD-locking bug that would otherwise pin every session's lookups to whichever repo the daemon process happened to start in, silently, with no error.
- **`code_lookup`'s `repo` MCP parameter is renamed to `path_prefix`; `repo` now means what it means on `rules_lookup`.** The previous entry left `code_lookup` unwired because its existing `repo` argument already meant "path-prefix filter within the CWD-inferred repo" (e.g. `"src/"`), colliding with the new repo-selector meaning used by `rules_lookup`. That filter argument is renamed to `path_prefix` (same behavior, path-prefix match within the searched repo) and `repo` on `code_lookup` now selects the repo to search, falling back to CWD inference when omitted — consistent with `rules_lookup`. **Breaking, deliberately**: `code_lookup`'s old `repo` argument (path-prefix) callers must switch to `path_prefix`; this tool is only consumed on this machine, so the break is accepted rather than kept ambiguous.
- **One embedding model class instead of two.** `src/skills_index.py` carried a byte-for-byte duplicate of `E5Model` that nothing instantiated once every entry point moved to the shared `rules_index.get_model()` singleton. Keeping it was not merely dead weight: session-level settings such as `enable_cpu_mem_arena` had to be written into both copies, so any future fix applied to one would silently diverge from the other. The duplicate and its now-unused helpers (`mean_pooling`, the local `_hf_file`/`_hf_token_kwargs`, `E5_REPO`) are removed, `_hf_file` is imported from `rules_index`, and the orphaned `E5Model` imports left behind in `src/code_index.py` and `src/sessions_index.py` are dropped.

### Fixed
- **Agent-to-agent notes no longer ping the owner's Telegram by default.** `send_note()` coupled "write a note into another agent's inbox" with "notify the owner", so rule 095's broadcast — one rule change fanned out to every active architect's inbox — produced 7 owner Telegram pings in 70 seconds (`data/audit.log`, 2026-07-29T00:38:57 → 00:39:47), even though the owner was the intended audience of at most one of those notes. `notify` now defaults to `None` and the actual ping decision is `to_project == "@-github"` (the manager/owner project) unless the caller passes an explicit `notify=True`/`False`. A note to any other project fires zero pings by default and surfaces instead through the pinned inbox dashboard, which exists for exactly this; an explicit `notify=True` from a caller genuinely addressing the owner still pings. `tests/test_send_note_notify.py` proves the fix: the agent-to-agent and 7-project-broadcast cases are asserted red against the pre-fix always-`True` default (1 and 7 unwanted pings respectively), green after.
- **`id_alloc` no longer misses labelled registry rows.** Nine live rows carry a
  work-order label before the id (`- WO-ARX-0072 / T-925 — …`). A row-anchored
  parser that only accepted a bare leading id would have hidden them, and an
  unseen maximum makes the allocator re-issue a live id — the collision class
  the registry records for `D-211` and `D-037`/`D-038`, and strictly worse than
  the prose-poisoning bug being fixed. Only the first id on a row counts, so
  ids quoted inside a row's body (typically VOIDed ones) are not re-admitted.


- **`id_alloc`'s registry parser read prose examples as allocated IDs (N-031).** `parse_registry()` scanned the whole `REGISTRY-IDS.md` text with one greedy regex, so the overflow rule's own worked example (`T-0900`, inside a sentence explaining what happens once a prefix passes 900) was read as a real allocation and poisoned the max — `next T` returned `T-901` while the true maximum sat far below. The parser now reads the file line by line and only accepts an ID that is the first token of a list-item row (`- T-148 — ...`) or the first cell of a table row (`| B-001 | ... |`) — the two shapes every real allocation in the file actually uses; an ID anywhere else on a line (prose, blockquotes, mid-sentence cross-references) is ignored regardless of how many digits it has. `REGISTRY-IDS.md` itself is untouched — the defect was in the parser, not the document, and the overflow rule's example stays exactly where it was. `tests/test_id_alloc_parse.py` proves the fix against a fixture that reproduces the real `T-0900` sentence (asserted red against the pre-fix parser: `T-901`/`D-10000`, not `T-169`/`D-006`) plus a clean-registry case showing behavior is unchanged when there is no prose to reject.
- **The model catalog (`MODELS` in `src/delegate.py`) was a generation behind the live `agy` channel.** Live `agy models` (2026-09-01) exposes `gemini-3.7-flash-{high,medium,low}`, which the registry did not know; a downstream Arix session had already handed the owner stale model names (`gemini-2.5-flash`, `deepseek-chat`) as a result. The three `gemini-3.7-flash-*` entries are added, in the same shape and ordering convention as the existing `gemini-3.6-flash-*` rows ($0, `agy_cli`, `google-ai-pro-gemini` quota channel) — no cost was fabricated, since `agy_cli` entries are always `$0`. The `gemini-3.5-flash-*` entries the channel no longer exposes are deliberately **not** removed (that call belongs to the architect, not this fix) and are flagged here instead. A new anti-drift test (`tests/test_model_catalog.py`) asserts the registry contains the current newest generation prefix and that every key matches the naming shape the channel uses, so the next drift fails a test instead of surfacing as a wrong model name handed to a user; its live-channel assertion is `skipif`'d when the `agy` binary is not on `PATH`, so it cannot fail CI offline.
- **Budget windows were bucketed by string prefix, so a cap could read $0 spent while it was already blown.** `check_budget()` decided whether an audit row fell in the current month or day by testing `rec["ts"].startswith("2026-09")`. Rows are stamped with the writer's UTC offset, but the ledger also collects rows stamped in another zone (a UTC writer, an imported ledger) — and during the offset window around a month boundary the same instant renders under the *previous* month. Every such row then counted as $0, the cap did not fire, and the call went to the provider: silent overspend, which this project forbids outright. Caught by `test_tools_call_budget_abort_returns_jsonrpc_error`, which failed for real on 2026-09-01 at 00:27 CEST (22:27 UTC) — the budget abort never fired and the request reached the provider stub. Timestamps are now parsed (`_ts_local()`) and compared as aware datetimes in the reference zone of "now"; a row whose `ts` cannot be parsed sits in no window at all, so it is counted and reported instead of quietly shrinking the cap's view. `show_cost()` bucketed month, day, `--since` and `by=day` grouping the same way and is fixed with it. `_now_local()` exists as a seam so the regression tests pin "now" rather than waiting for a real month boundary; both new tests were mutation-checked (restoring the prefix match turns `test_budget_counts_row_stamped_in_another_offset` red). `test_budget_under_cap` was a false green — its row was dated in a past month, so the cap it asserted about never saw it — and now pins "now" into that row's month.
- **DeepSeek peak warning spam** — The `⚠️ DeepSeek peak window` stderr notice now prints at most once per process lifetime instead of on every single call to a DeepSeek model.
- **The sessions collection's file-discovery scope now covers all of `_memory/` (recursive `.md`/`.txt`) and all of each project's `workspace/` (recursive `.md`/`.txt`) instead of a narrow allowlist.** The sweep/GC step no longer deletes files that the ingest hook legitimately wrote outside the old narrow scope.
- **Rules retrieval had gone blind to the file a chunk belongs to (T-161).** `r rules "قانون کامیت"` no longer returned `040-git.md` anywhere in its top-5 — it sat at rank 9 — and reindexing did not help, because the index was never stale: the corpus had simply outgrown the retrieval recipe. Two causes, both fixed. (1) `.agent/constitution/rules/DIGEST.md` is *generated from* the other rule files, so indexing it duplicated the entire corpus (60 of 292 chunks) and its copies crowded the canonical rule out of top-k; it is now skipped, for the same reason the `docs/fa` translation mirrors already were. (2) A chunk deep inside a rule file carried its own `##` heading but nothing identifying which rule it came from, so a short query had no document-level signal to match; the text handed to the embedder is now prefixed with the file name and the document's H1 title, while the *stored* chunk stays untouched so `r rules` output is unchanged. Measured on this corpus, `040-git.md` moves from rank 9 → rank 6 (dedup alone) → **rank 3** (both). A new `EMBED_RECIPE_VERSION` is folded into the file hash and the chunk sha, so a recipe change invalidates the affected rows and an ordinary incremental reindex re-embeds them — previously such a change would have sat dormant until somebody remembered to pass `--rebuild`.
- **`load_env()` no longer overwrites the caller's environment.** It stomped `os.environ` unconditionally from the vault `.env` layers, so a variable exported by the caller was silently replaced on every call — and since `ingest()` and `cmd_search()` call `load_env()` internally, nothing outside the vault could ever set `POSTGRES_DSN` for them. That is what made the RAG suite impossible to isolate from the live database (T-151). Real environment variables now win over both `.env` files, standard dotenv `override=False` semantics; layering *between* the two files is unchanged, since keys the shared file just set are not pre-existing.
- **The e5 model singleton leaked between tests.** `rules_index.get_model()` memoises the model in a module global, so a test that monkeypatches `E5Model` with a zero-vector fake left that fake in the cache — `monkeypatch` restores the class, not the cache — and every later test in the process ranked by zero-vector similarity, i.e. arbitrary order. This was not theoretical: `test_retrieval_sanity` passed alone and failed when the file ran as a whole, on the same index. An autouse `reset_e5_singleton` fixture in `tests/conftest.py` now clears it around every test.
- **`ruff` findings in `src/id_alloc.py` and `tests/test_id_alloc.py`** — the two subparser handles were assigned to unused locals (`F841`) and the test's `import id_alloc` sits below the `sys.path` setup it depends on (`E402`, now annotated). Lint is a CI gate, so this kept `main` red.
- **`tests/test_code_index.py` no longer monkeypatches the removed `E5Model`.** A prior refactor dropped the dead duplicate `E5Model` from `src/code_index.py` in favor of `rules_index.get_model()`, but the test suite's four `monkeypatch.setattr(ci, "E5Model", ...)` calls were left targeting the old name, turning CI red with `AttributeError: module 'code_index' has no attribute 'E5Model'`. All four now target `get_model`.
- **Memory leak in RAG lookups.** `E5Model` is now a process-wide singleton with an idle unload thread (defaults to 900s via `RAG_MODEL_IDLE_TTL`) to prevent `onnxruntime` from holding unused memory indefinitely.
- **RAG lookups no longer depend on the default `~/.cache/huggingface` path, and an unreachable model cache now says so.** All four indexer entry points resolved the embedding model through HuggingFace's default cache location; when that path pointed at storage that no longer existed, every `rules_lookup` / `code_lookup` call failed with a bare `PermissionError: [Errno 13] Permission denied: '<path>'`, which names the symptom but not the subsystem — the RAG layer was silently unusable for a full day before anyone connected the two. `src/rules_index.py`, `src/skills_index.py` and `src/delegate.py` now set `HF_HOME` to `<agent-projects>/_memory/rag/hf_cache` when it is not already set in the environment, resolved through `XDG_DATA_HOME` rather than hardcoded, and deliberately **before** `huggingface_hub` is imported, because that library reads the variable once at import time. `_hf_file()` additionally converts `OSError`/`PermissionError` into `RuntimeError("RAG unavailable: <path> (index/model not reachable)")`, so the failing path is reported together with the subsystem that failed. Setting `HF_HOME` explicitly still overrides all of this.

### Added

- **`sessions` collection now indexes `_memory/REGISTRY-IDS.md`.** The stable-identifier registry is the file agents must consult to allocate or reuse a `D-`/`T-`/`N-` id, but it sits outside every `workspace/` directory that `find_session_files()` walked, so semantic search could not reach it and agents fell back to reading the whole file. It is now collected explicitly per project directory.

- **`scripts/wo_guard.sh` now fails a delegation that lost Persian half-spaces (ZWNJ, U+200C) while editing a file.** A worker model editing Persian text can silently drop ZWNJ characters or replace them with a plain space, corrupting the spelling of every affected word — the pipeline itself (sentinel-line parsing, `===FILE===`/`===PATCH===` writing in `src/delegate.py`) round-trips ZWNJ byte-for-byte, proven by a new regression suite (`tests/test_zwnj_preservation.py`), so the loss happens in the model's own text generation and cannot be fixed at this layer. `scripts/zwnj_guard.py` counts U+200C occurrences per changed file between the WO's base commit and HEAD and fails the guard if any file's count decreased, printing a `===ZWNJ-GUARD-RECEIPT===` block of per-file before/after counts. It runs automatically inside `wo_guard.sh` — no extra flag needed. `tests/test_zwnj_guard_script.py` exercises it against real throwaway git repos (regression detected, non-regression passed, ZWNJ-free diffs passed, new files exempted).
- **`install.sh` — first-run bootstrap for the RAG data plane.** Cloning the repo previously gave no path to a working RAG index short of hand-running `docker compose up` and separately discovering the four indexer modules. `install.sh` starts Postgres (via `colima`/Docker as needed) and calls the new `scripts/rag_bootstrap.py`, which creates the four mandated collections (`rules`, `skills`, `sessions`, `code`, see `docs/ARCHITECTURE.md` "RAG Index & Auto-Ingest") as **empty** tables by calling each indexer's own `init_db(conn)` — no schema is redefined outside those modules. Both scripts are idempotent (`CREATE TABLE IF NOT EXISTS` throughout) and support `--dry-run`, which touches no Docker daemon and opens no Postgres connection. This publishes the collection **schema** only; the **data** that fills those tables is generated per-machine by the existing `rag_ingest.py --collection all` and lives in the local Postgres volume and the vault data directory, never inside the repo's tracked tree — see README "Setup (Data Plane)" for the explicit public-schema/private-data boundary.

### Fixed

- **Documentation and code comments now state each rule technically, without internal attribution.** This is a public repository: comments and tool descriptions that recorded *who* mandated a rule and *when* exposed private project governance to every reader, with no benefit to users of the router. Every such reference across `src/`, `tests/`, `mcp/` and both READMEs was rewritten to state the rule itself — what the constraint is and why it exists technically. No behaviour, model id, price, or cap changed.
- **A partial skills ingest no longer deletes the rest of the index.** The prune step removes every row the current file list did not cover, which is only correct for a full-tree ingest of the canonical directory. A single-file ingest, or any caller pointed at a different tree, wiped the whole collection as a side effect — a two-file fixture run replaced all 370 indexed skills. Pruning is now skipped for single-file ingests and can be disabled with `prune=False`, and `ingest()` takes an explicit `root` instead of reading process-wide CWD. Both paths have regression tests.

- **The test suite no longer sends its fixture messages to the owner's real
  Telegram chat.** `send_note()` pings whenever `AI_ROUTER_BOT_TOKEN` and
  `TELEGRAM_OWNER_CHAT_ID` are both set, and a developer shell has both, so
  every `pytest` run delivered the messages
  `tests/test_inter_session_messaging.py` uses as fixtures — "test message",
  "Subject 1", "hello audit", and the redaction test's fake key — and wrote to
  the live dashboard state file. That test module patched only
  `AGENT_PROJECTS` and `AUDIT`, never the notification path. The credentials
  are now stripped by an autouse fixture in `tests/conftest.py`, which no
  future test can forget; modules that exercise the Telegram paths still set
  their own fake values, because autouse fixtures run before test-requested
  ones.
- **A broadcast note no longer sends one near-identical Telegram ping per
  recipient.** `send_note()` fired an independent ping for every project it was
  addressed to; a single announcement sent to seven projects arrived as seven
  messages differing only in the recipient name. Pings are now coalesced by
  `dashboards.send_note_ping_deduped()`: notes sharing a sender and subject
  within a 15-minute window edit the first message in place and append
  `… and N more` instead of posting again. State lives beside the dashboard
  state and is pruned after 24h; Telegram failures stay best-effort and never
  block or lose the note itself.
- **The Hugging Face "unauthenticated requests" notice no longer prints on
  every RAG run.** Isolated to its actual cause: once `tokenizers` is imported
  into the process, *any* Hub request emits it from a Rust extension straight
  to stderr — not through Python `logging` or `warnings`, so no Python-side
  filter reaches it, and `HF_HUB_DISABLE_XET` does not help either. Since the
  ONNX weights and tokenizer never change, `src/rules_index.py` now resolves
  both from the local cache with `try_to_load_from_cache` and only calls
  `hf_hub_download` on a miss, which also drops a Hub round-trip from every
  query. The line therefore appears at most once, on the first download.
  `Tokenizer.from_pretrained` was replaced by `Tokenizer.from_file` because it
  runs its own downloader and cannot use the cached path; token ids were
  verified identical between the two. Setting `HF_TOKEN` or
  `HUGGING_FACE_HUB_TOKEN` still authenticates the download when one is
  present.

### Added

- **`hooks/layer_guard.py` — the delegation tools are now closed to top-level premium sessions.** `delegate_worker` and `delegate_agent` were reachable from any session, so the most expensive model in the chain routinely talked to the worker itself. That defeats the point of delegating twice over: the worker's full output lands in the expensive context, and no independent reviewer ever sees the diff before it is accepted. The new PreToolUse hook denies both tools unless the caller is the intermediate dispatch/review layer (`SU6I_LAYER2=1`, or a subagent marker in the hook payload). There is deliberately **no second-attempt escape hatch** — unlike `delegate_nudge.py`, this boundary is not a per-call judgement. Decisions are appended to `layer-guard.jsonl` in the vault log directory, payload keys included, so the subagent marker list can be confirmed from real traffic rather than assumed. Fail-open on any error.

- **Skills are now retrievable: a fourth RAG collection, `skills`, indexes the 371 skill files under `.agent/constitution/skills/`.** Only `rules`, `sessions` and `code` were ingested, so a query could never reach a skill even though skills carry most of the procedural knowledge. `src/skills_index.py` mirrors `rules_index.py` into a `skill_chunks` table; `--collection skills` and `--collection all` cover it, and the `rules_lookup` MCP tool accepts it. First full ingest: 370 files, 6,976 chunks.

- **`scripts/wo_guard.sh` — a delegation guard that runs inside `--verify`.**
  Prompt rules are advice a model can ignore, so three failure modes kept
  reaching the review gate as reported successes: work done on whatever branch
  was checked out, a patch re-applied by a retry, and file/test counts the run
  never measured. The guard fails the delegation when HEAD is not the named
  branch, when the branch does not descend from the declared base (a stale cut
  silently reverts whatever landed in between), when conflict markers or
  unresolved paths remain, or when a `--once file:regex:n` pattern does not
  occur exactly `n` times. It ends by printing a `===WO-GUARD-RECEIPT===` block
  of measured facts, which is the only numeric claim the architect accepts.

### Changed

- **`src/skills_index.py` no longer duplicates `E5Model` / `mean_pooling` / `_hf_file`.** It now imports the shared singleton path from `rules_index.py`.
- **`delegate_research` now defaults to `agy` ($0) instead of the paid `grok`.**
  `grok` and `grok-4.5` stay reachable but must now be named explicitly.
  Research on `agy` **cannot** go through `delegate()`/`worker_delegate()`: that
  path appends `AGY_NO_TOOLS_ADDENDUM`, which disables agy's tools, so agy would
  have answered live-fact questions from memory — silently, and precisely the
  failure this tool exists to prevent. The agy branch therefore routes through
  `agent_delegate()` (tools on) against a throwaway `data/research-scratch`
  workdir, and unwraps the model's answer out of the run-status envelope that
  `agent_delegate` returns. Verified live: agy returned a gallery-dl version
  released three days prior, which it could not have known from training.

### Fixed

- **The generated RAG-sweep launchd plist could never have run.** It listed a
  bare `uv` as its program, but launchd does not inherit the login shell's
  `PATH`, so the 30-minute sweep would have failed silently forever — which
  looks exactly like "the index is up to date". `--cron` now resolves `uv` to an
  absolute path at generation time (override with `UV_BIN`) and refuses to emit
  a plist it knows is broken. Installed and verified: `launchctl kickstart`
  returns exit 0 and the sweep ingests incrementally.
- **The Postgres data plane could not start, which is why every RAG collection
  had been stale since 2026-07-28.** `docker-compose.yml` demanded a repo-local
  `.env`, but rule 035 keeps credentials in the vault, so `docker compose up`
  aborted with `env file .../ai-router/.env not found` and the ingest failed at
  `Postgres unavailable`. `env_file` now defaults to the vault path
  (overridable via `AI_ROUTER_ENV_FILE`), and the healthcheck resolves
  `POSTGRES_USER`/`POSTGRES_DB` inside the container instead of relying on
  host-side interpolation that no longer had a file to read.
- `test_tools_call_budget_abort_returns_jsonrpc_error` wrote a hardcoded past
  timestamp into its fixture `audit.log`, so the monthly budget window silently
  stopped matching and the test failed on time drift rather than on behaviour.
- **Incremental skip path stability fix (`TASK T-025` round 2)** — Updated `src/sessions_index.py` to resolve absolute and symlinked root paths when computing relative document paths and repository names, ensuring `ingested_files` content hashes match deterministically on subsequent runs.

### Added

- **RAG session collection coverage extension & mechanically provable receipts (`TASK T-025`)** — Extended `src/sessions_index.py` to index historical session digests (`_memory/sessions/*.md`), handoffs (`_memory/handoffs/*`), and archived per-repo session files (`<repo>/workspace/archive*`), with metadata provenance and automatic chunk deletion on file removals. Fixed incremental re-run content hashing and lazy model loading so no-op sweeps complete in ~0.1s. Added `--receipt <path>` entrypoint to `src/rag_ingest.py` to produce deterministic content-SHA receipts verified directly against stored DB rows.

- **Unified RAG auto-ingest and dashboard freshness reporting** — Shipped `src/rag_ingest.py` to unify semantic indexing (rules, sessions, code) with incremental content-hash skipping. Ingestion is now fully event-driven (via git post-merge hooks and a 30-minute vault-sweep cron, installed via `hooks/install_rag_triggers.sh`). Real-time index freshness (including staleness warnings for failures or >24h age) is now continuously reported on the 📋 open-tasks Telegram dashboard.

### Changed

- **The free-quota Gemini API channel is removed.**
  `gemini`, `gemini-lite` and `gemma` no longer exist as models. Asking for one
  of those names does **not** silently remap: `resolve_model()` raises a
  `ValueError` naming `agy` as the replacement, because a silent remap would
  hide from the caller that the model they benchmarked against is gone. The
  free-quota channel repeatedly defeated the `$0-first` ladder:
  `delegate_worker` could not accept `agy` at all (agy was a runner, not an
  HTTP backend), so its default fell through to free-quota `gemini-2.5-flash`
  and the configured "coding default = agy" never actually took effect.

- **`agy` is now a `delegate_worker` backend** via `call_agy_print()`, closing
  that gap, and is the default coding model. Determinism is preserved exactly
  as for the HTTP worker models: the *router*, not agy, applies file writes.
  Worker mode therefore runs agy with `--mode plan` and deliberately **without**
  `--add-dir`, so agy cannot write to the repo even if it tries — the opposite
  of `agent_delegate`, where agy *is* the writer and `--add-dir` is required.

- **No automatic fallback from a $0 channel to a paid one.** The old ladder
  quietly re-ran a failed free-tier call on paid DeepSeek. Failures now raise
  and name the explicit paid re-run, so spend is always a decision.

### Added

- **The `agy` channel now reaches every model the subscription exposes — including
  free Claude.** `MODELS["agy"]` was a single hardcoded entry pinned to Gemini 3.1
  Pro, so `claude-sonnet-4-6` and `claude-opus-4-6-thinking` — both available at $0
  on the same Google AI Pro subscription — had **no route at all**. The single entry
  is replaced by all 11 ids that
  `agy models` actually reports: `gemini-3.6-flash-{high,medium,low}`,
  `gemini-3.5-flash-{high,medium,low}`, `gemini-3.1-pro-{high,low}`,
  `claude-sonnet-4-6`, `claude-opus-4-6-thinking`, `gpt-oss-120b-medium`. `agy`
  stays an alias for `gemini-3.1-pro-high`, so existing callers are unaffected, and
  an unknown id still raises `ValueError` rather than silently remapping.
- Each entry records the `quota_channel` it draws from (`google-ai-pro-gemini`,
  `google-ai-pro-claude`, `google-ai-pro-gpt`). These are **independent** $0 pools
  inside one subscription, so routing can spread load instead of draining one. The
  $0-first policy is unchanged: no automatic fallback to a paid model, ever.
- **Warm `agy` worker sessions, one-round self-fix, and real token accounting.** `call_agy_print()` now calls `agy` with
  `--output-format json`, fixing a real bug: the router recorded zero
  `pin`/`pout`/`cache` and `cost_unknown=True` for every `agy` call, even
  though `agy` genuinely exposes real token usage — cost stays $0 (Google AI
  Pro subscription) but the ledger row is no longer lying about tokens.
  `--session-key <name>` resumes the SAME `agy` `conversation_id` across
  separate `delegate.py` invocations (state in
  `<DATA_DIR>/worker_sessions.json`, never git, pruned after 24h; a stale id
  self-heals with one silent cold retry, never a hard failure). On a verify
  failure, the `agy` channel gets exactly ONE self-fix round — the verify
  command, exit code, and a truncated+redacted tail of its output are sent
  back into the same warm conversation instead of a full context replay —
  opt out with `--no-self-fix`; the ledger records `self_fix_rounds` /
  `self_fix_outcome`. `send_note()`'s filename slug is now ASCII-only
  (`c.isascii() and c.isalnum()`), fixing Persian subjects producing Persian
  filenames that broke the manager surfacing hook.

### Fixed

- **`--effort` must never be sent alongside an agy model id.** The effort level is
  already part of the id (`-high`/`-medium`/`-low`); sending it separately is not
  merely redundant — agy hard-errors on it for the Claude models
  (`--effort is not supported for model "claude-sonnet-4-6"`). Verified against the
  live CLI, not assumed: full id with no `--effort` is the one rule that works for
  all 11 models.
- **The chat/route path could not reach agy models at all.** `_delegate_inner()`
  had neither the `agy_cli` key-check exemption nor an `agy_cli` dispatch branch, so
  every agy model died on an empty-named env var (`❌  not set in vault .env`) and
  would otherwise have fallen through to the OpenAI caller with no key. Only the
  worker path had been wired. Both are now handled, and a live call to
  `claude-sonnet-4-6` returns in ~7s at $0.00.

### Added

- **Large-file write guard — the reason this release exists.**
  A three-line fix delegated to a cheap model came back
  as a *full-file rewrite* that shrank a 50KB source file to 245 lines; only
  git saved it. Full-file replacement is now refused where it is dangerous:
  a `===FILE:` block targeting an existing file ≥ `LARGE_FILE_BYTES` (12 KB) is
  rejected, as is any rewrite shrinking a file below `MAX_SHRINK_RATIO` (50%)
  of its current size. Such edits must use the new `===PATCH:` /`===OLD===` /
  `===NEW===` protocol, which is applied by literal exact match — the `old`
  text must occur **exactly once** (zero matches or two matches are both
  rejected), never a regex or fuzzy match. The escape hatch
  `--allow-full-rewrite` exists on the CLI only and is deliberately not
  exposed on the MCP tool.

- **Pinned Telegram dashboards (`src/dashboards.py`, `dashboard_push`)** — Two
  Telegram messages the owner can glance at instead of asking an agent: an
  unread-inbox digest (grouped by project, via the existing
  `list_notes(..., peek=True)` — rendering a dashboard never marks a note
  read) and an open-tasks digest parsed from `_memory/QUEUE.md`'s
  `## 🎯 ترتیبِ اجرا` table (rows already marked `✅` are skipped). Both are
  sent once, pinned, and thereafter *edited in place*; the render is
  sha256-hashed against the last-pushed content so an unchanged dashboard
  costs zero Telegram API calls, and a deleted/unpinned message is detected
  from Telegram's error and transparently re-sent + re-pinned. Every dynamic
  value is HTML-escaped (`parse_mode=HTML`, not MarkdownV2 — Persian prose and
  repo names routinely contain `<`/`*`) and output is capped at Telegram's
  4096-char limit with a `… +N more` marker. Both dashboards end with a RAG
  ingest freshness line (`RAG ingest: 4h ago (312 rows)`, `⚠️ stale` past 24h,
  `⚠️ never run` if `src/ingest.py` has never completed — `ingest.py` now
  writes `<DATA_DIR>/last_ingest.json` on every successful run). Every
  `send_note()` call also fires a best-effort short Telegram ping and
  refreshes the pinned inbox dashboard (`notify=False` to suppress, e.g. in
  tests) — a Telegram outage never blocks or loses the note itself. New CLI
  flags `--dashboard inbox|tasks|both` (push) and `--dashboard-dry-run
  inbox|tasks|both` (render to stdout, no API call) on `src/delegate.py`, and
  a new MCP tool `dashboard_push` that returns only a short status line,
  never the dashboard body.

### Fixed

- **`delegate_research` never performed live search — grok answered from
  stale training memory for months.** `src/delegate.py` sent grok a plain
  `chat/completions` call with no search tool at all, while `mcp/server.py`
  advertised "default grok = live web/X search". The old live-search request
  field (`search_parameters`) is now HTTP 410 Gone ("Live search is
  deprecated. Please switch to the Agent Tools API"). Grok now routes
  through xAI's `/v1/responses` endpoint with a server-side `web_search`
  tool via the new `call_xai_responses()`; `--no-search` (CLI) / `search`
  (MCP, default true) forces the old cheap plain-chat path when live data
  isn't needed.
  - **Real cost is $0.02–$0.05/call, not $0.003.** `usage.cost_in_usd_ticks`
    (xAI's own billed cost; 1 tick = 1e-10 USD) proved each server-side
    `web_search` call bills a flat **$0.005** on top of tokens, and a
    research question typically triggers 3-6 calls — the token-table
    estimate the router used to publish ($0.003) doesn't see this at all.
    The ledger now records `cost_in_usd_ticks / 1e10` verbatim for xAI
    `/v1/responses` calls (plus `web_search_calls` in the audit row) instead
    of the token-table guess; the table is kept only for the pre-flight
    `--estimate` path. A live 5-question benchmark measured **$0.034/call
    average** for grok-4.3.
  - **Runaway-cost guard: `max_tool_calls` (default 6, `XAI_MAX_TOOL_CALLS`),
    overridable via `--max-tool-calls` / the MCP `max_tool_calls` arg.** A
    live probe found ONE uncapped grok-4.5 research question made 15
    `web_search` calls, pulled 209,956 input tokens, and cost **$0.389** —
    100x a caller's expectation. A warning is logged whenever
    `web_search_calls` hits the cap (the answer may be truncated research).
  - **Added `grok-4.5` as an opt-in model** (`resolve_model("grok-4.5")` /
    `grok45` / `grok4.5`); **`grok` (4.3) stays the default.** A live 5-
    question A/B found grok-4.3 5/5 correct at $0.172 total vs grok-4.5's
    4/5 (it contradicted 4.3 and dropped a requested detail) at $0.618
    total — 3.6x the cost and 2.2x the latency for equal-or-worse quality.
  - **Cost math previously ignored cached-input pricing for grok and any
    long-context surcharge.** `grok`/`grok-4.5` now define `cin_cached`
    (0.20 / 0.30 per 1M) and `cin_long`/`cout_long` + `long_ctx_threshold`
    (200k tokens — the rate doubles above it); the shared
    `compute_token_cost()` helper (used by both the chat and worker paths)
    now applies both, where before a >200k-token grok call silently
    under-reported cost.

- **CI ruff now uses the project's pinned version, not a floating one.** The
  `Test` workflow ran `uvx ruff check`, which fetches the *latest* ruff each
  run, while local checks use `uv run ruff` (the locked `0.15.22`). When ruff
  `0.16.0` shipped with stricter defaults, the first push afterwards
  (`e10e466`) turned CI red with 76 style errors even though the code was
  clean under the pinned version. The step now runs `uv run ruff check`, so CI
  and local use the same locked ruff and stay deterministic.

- **Inter-session messaging (`send_note` / `list_notes`)** — Agents can now send notes to other projects' inboxes via the router (`r note <project> <message>` or the `send_note` MCP tool). Notes are written durably into the target project's vault (`~/.local/share/agent-projects/<project>/workspace/inbox/`) and are redacted for secrets. Unread notes can be read and marked as read using `r inbox` or the `list_notes` MCP tool. A `r inbox --peek` command is available to just show counts, and a new `session_start_inbox.sh` hook runs it on session start. Delivery is strictly turn-boundary (never mid-turn push), avoiding prompt-injection as execution text.

- **agy now writes to the target workdir (`--add-dir`), not its sandbox.**
  Without binding the workdir into agy's (antigravity-cli) workspace, agy
  non-deterministically sandboxed its file writes into
  `~/.gemini/antigravity-cli/scratch/` and reported success, so nothing
  reached the target directory and the router saw `0 files changed`. This is
  the actual cause of the 2026-07-21 "agy did the work but 0 files changed /
  fabricated hash" signal (a live probe found the file in agy's scratch, not
  the cwd). `agent_delegate` now passes `--add-dir <workdir>`; probed on git
  and non-git workdirs, 3/3 runs landed the file in the target. The
  non-git-detection and UNVERIFIED changes below remain as the safety net.
- **`agent_delegate` now detects file changes in a non-git workdir.** Change
  detection ran *only* `git status --porcelain`, so when the workdir was not a
  git repo the diff was always empty and a runner that genuinely wrote files
  was reported as `0 files changed`. This is the real cause of the
  2026-07-21 "agy hallucinated" signal: a live probe confirmed agy (Gemini 3.1
  Pro) wrote the requested file correctly, but the router — measuring an empty
  non-git dir with git — reported zero. A filesystem snapshot (size + mtime,
  `.git` skipped) is now used as a fallback whenever the workdir is not a git
  work tree; git repos keep using `git status` (so `.gitignore` is respected).
- **Agent delegation no longer reports a silent success.** `status` was
  derived purely from the runner's exit code, so a clean exit with no
  filesystem effect was reported as `COMPLETED`. It is now flagged
  `COMPLETED — ⚠️ 0 files changed, UNVERIFIED` when the runner changed no
  files and no `--verify` ran, and `COMPLETED — ⚠️ VERIFY FAILED` when an
  explicit verify failed — a safety net for the case a runner really did
  nothing. Regression tests now exercise the real write outcome of a fake
  runner (git and non-git workdirs), not just its argv.

### Added

- **Telegram file delivery (`send_to_owner`)** — New CLI flag (`--send-to-owner`) and MCP tool to send files directly to the owner's Telegram chat as document attachments. Uses the existing `httpx` dependency and the project's own dedicated bot token (`AI_ROUTER_BOT_TOKEN` + `TELEGRAM_OWNER_CHAT_ID`) from the rule-035 vault (`ai-router/secrets/.env`) — a bot distinct from any other project's. This prevents large deliverables and notes from getting lost in chat.

- **Task-note routing (`route_task`)** — A new routing layer (`route_task` MCP tool and `--route-task` CLI flag) that sits in front of `agent_delegate` and `send_note`. It executes a task-note with strict push/merge refusal and a $0-first executor ladder (defaults to `agy`, falls back to paid `codewhale` with `flash` on verification failure or crash). It optionally reports back the result via `send_note` to the calling project's inbox.

- **Phase 3a+: Sessions Retrieval (`r sessions` / `rules_lookup`)** — semantic
  retrieval over past session context (the `~/.local/share/agent-projects/*/workspace/SESSION.md` files).
  Files are chunked by markdown headings (e.g., `## YYYY-MM-DD` and subheadings) and stored in the
  `session_chunks` pgvector collection. Includes an optional `--reindex` flag for incremental indexing.
  Exposed via the `r sessions` CLI and available to MCP hosts by passing `collection: "sessions"`
  to the `rules_lookup` tool.

- **Phase 3b: Code-Aware RAG (`r code` / `code_lookup`)** — semantic
  retrieval over code: git-tracked `*.py`/`*.sh` files are chunked at
  function/class/method boundaries with tree-sitter (oversized defs split at
  block boundaries, re-prefixed with their signature), embedded with the
  local e5-small ONNX model, and stored in pgvector (`code_chunks`, HNSW)
  next to a static Python call graph (`code_edges`, stdlib `ast`).
  `r code "<query>" [-k N] [--graph] [--repo PATH]` returns chunks with
  `path:start-end` refs capped at ~2k tokens; `--graph` adds 1-hop
  callers/callees; `--reindex` is incremental by `git diff` + `chunk_hash`
  upsert (idempotent), `--rebuild` full. Exposed to MCP hosts as
  `code_lookup`. tree-sitter is pinned `>=0.25,<0.26` and chunking runs in
  an isolated child process — py-tree-sitter 0.26.0 deterministically
  segfaulted on macOS arm64 when live tokenizers/onnxruntime objects
  coexisted with AST walks (three independent repros; documented in
  `docs/CODE-RAG.md` with the honest "when it pays off" economics and a
  measured −90.8% briefing-token delta vs whole-file context).
  New deps (pre-approved in wo-0013): `tree-sitter`, `tree-sitter-python`,
  `tree-sitter-bash`.

### Changed

- **Copilot default model → `gpt-5-mini`** — `gpt-5-mini` has a 0×
  premium-request multiplier on Copilot Pro (per GitHub docs "Requests in
  GitHub Copilot", verified 2026-07-18), so default worker calls no longer
  consume the 300 premium requests/month. Harder tasks escalate explicitly
  via `--model gpt-5` or `--model claude-sonnet-4.5`. Premium
  request accounting now records the model's multiplier instead of
  counting every copilot call as `1`. The default worker channel
  remains `agy` (Gemini 3.1 Pro).
- **Copilot multipliers are config, not code** — per-model premium-request
  multipliers moved out of the source into `<data>/copilot_multipliers.json`
  (seeded on first copilot call), because GitHub changes rates without notice
  and exposes no API for them (live-checked 2026-07-19: `seat_info`/copilot
  usage endpoints are org-only and 404 on a personal plan; the
  `copilot_internal/v2/token` exchange rejects CLI tokens). Unknown models
  bill at the file's `default` (1×) — never silently free. `r cost` now also
  queries the GitHub billing API for the month's **Copilot overage actually
  billed** (needs the gh `user` scope); `$0` = inside quota, non-zero = quota
  exceeded and paying — the cue to reconcile the multiplier file.

### Fixed

- **`r code` / `r rules` from any directory** — these run under the project
  venv via `uv run` now, instead of the stdlib-only `python3` used for
  chat/audit; previously they crashed with `ModuleNotFoundError: psycopg`
  when invoked outside the repo. When Postgres is unreachable they print a
  one-line hint (`start it first: colima start`) instead of a raw traceback.
- **Ingest integration test skips when Postgres is down** —
  `test_integration_ingest_idempotent` now probes a real connection (and loads
  the vault env) instead of only checking `POSTGRES_DSN`, so a stopped Colima
  yields a skip, not a failure.

### Fixed

- **agy headless permission auto-denial** — since agy 1.1.3 (2026-07-16),
  `--mode accept-edits` no longer auto-approves `write_file`/`command` in
  print mode; every headless `delegate_agent` run died in 18–41 s with
  `permission check failed … auto-denied` and work fell back to metered
  DeepSeek. Router-managed headless launches now pass the documented
  `--dangerously-skip-permissions` flag (managed launches only, never
  interactive sessions; agy has no settings file for scoped allow-rules).
  Live acceptance: branch + file edit + commit in a scratch repo via
  `delegate_agent`, COMPLETED in 25.5 s, $0.

### Security

- **API key removed from gemini URL** — `call_gemini` now sends the key via
  the `x-goog-api-key` header instead of a `?key=` query parameter. A stale
  MCP server process (running pre-retry code) leaked the full keyed URL to a
  calling agent on 2026-07-15 via an `HTTPStatusError` message.
- **MCP error redaction** — every JSON-RPC error message leaving
  `mcp/server.py` is scrubbed: `key=` query params and the values of all
  loaded provider keys are replaced with placeholders (defense in depth).
- **Key fingerprint log dropped** — the DEBUG log no longer prints partial
  key characters, only the key length.

### Added

- **Channel Registry & New Subscription Runners** — Introduced a channel registry (configured via `channels.json` and `AI_ROUTER_DISABLE_CHANNELS` env var) to toggle access to individual execution channels (e.g. `agy`, `codewhale`, `codex`, `copilot`). Added support for delegating to GitHub Copilot (`copilot`) and OpenAI Codex (`codex`) CLI tools in `delegate_agent`. Reusing existing subscriptions ensures no marginal cost, so their usage is logged as $0 in `audit.log`. For `copilot`, added an optional budget cap `copilot_premium_requests_month` and per-request tracking to prevent overutilization of the premium request allocation. You can inspect all available channels and their authentication status with the new `r channels` (or `--channels`) CLI command.
- **Delivery Gate (`scripts/verify_delivery.sh`)** — A mechanical pipeline gate implementing the strict runlog constraints of EXECUTOR-RUNLOG.md, guarding the `feat/router-only-workers` branch against premature or incomplete deliveries.
- **Worker channel nudge hook (`hooks/worker_channel_nudge.py`)** — A PreToolUse hook preventing headless workers (`agy print`, `codewhale`) from being launched directly in the terminal, nudging the caller to use the router (`delegate_agent`). Allows a deliberate second attempt.
- **Per-channel system prompts (`templates/system-prompts/*.md`)** — Dynamically injects channel-specific instructions at the very top of worker prompts to establish worker persona. Includes templates for `gemini`, `deepseek`, and `minimax`.
- Phase 3a: Rules retrieval index (`r rules`) using local `intfloat/multilingual-e5-small` ONNX model and `pgvector` for semantic context loading instead of passing whole files. Exposed via `r rules` CLI and `rules_lookup` MCP tool. Translations (`docs/fa/`, `*.fa.md`) are excluded from the corpus so cross-lingual queries reach the canonical English rules.

### Changed

- **Observability Polish** — Replaced raw prints with Python `logging` in `delegate.py` (`--quiet` flag suppresses INFO). Diagnostic messages (budget notices, fallback warnings) now use proper log levels. The key fingerprint line is now stderr-only DEBUG to prevent leaks.
- **MCP Server Diagnostics** — Added stderr logging for incoming requests (`[req <id>] <method> <tool> model=<m>`) to `mcp/server.py` without polluting the JSON-RPC stdout channel.
- **Encapsulation & Entry Point** — Moved `_last_audit_cost` into `delegate.py` as `get_last_cost`. Replaced `main.py` stub with a real entry point.
- **Docs Reconciliation** — Updated `ARCHITECTURE.md` with a "Current state vs plan" table. Marked Phase 3 RAG/prompt_cache as rejected per project rules. Added documentation for the sentinel-line protocol and `shell=True` verify commands in `delegate.py`. Cross-linked `CLAUDE.md` and `ARCHITECTURE.md`.

### Fixed

- **CI hermeticity** — First CI run on `main` exposed two vault-machine
  assumptions: the MCP budget-abort test reached the provider key check before
  the budget check on runners without the vault `.env` (fixed by injecting fake
  `DEEPSEEK_API_KEY`/`MINIMAX_API_KEY` into the test server env), and the 6
  zsh-parametrized `test_r_wrapper` cases silently dropped off ubuntu-latest
  (fixed by installing zsh in the workflow). CI now runs the same 73 tests as
  local.

### Added

- **`delegate_agent` (CodeWhale exec / agy headless)** — A third delegation door for multi-step grunt tasks that need exploration and iterative debugging (where the exact files aren't known upfront). Wraps either `agy` (Gemini 3.1 Pro, $0 subscription quota, default) or `codewhale exec` (DeepSeek/MiniMax, paid fallback) behind the same budget caps and audit ledger. Exposed via the CLI (`r agent "<task>"`) and as an MCP tool in `mcp/server.py`. Returns a ≤25-line summary of files changed, verify result, and cost.
- **Worker context discipline pack and repo map** — A new `AGENTS-context-discipline.md` template defines strict file-reading rules (read whole once, use `grep -n`, batch reads). A condensed version of these rules is now injected as a cache-friendly constant preamble in all worker and agent prompts. A new `src/repo_map.py` script automatically generates a compact (`< 4000` chars) repository map of top-level symbols, which is also prepended to all prompts.

- **Quota-channel daily call caps** — Added optional `"daily_calls": {"google-ai-pro": 50, "gemini-free": 400}` to `budgets.json`. These enforce strict limits on the number of local delegated calls per `quota_channel` per calendar day. Free/subscription channels (where `cost_usd=0`) are now gated by this quota. Every audit row now includes a `quota_channel` field.

- **Data plane Phase 1** — `db/init/01_schema.sql` defines the `usage` table for Postgres (auto-applied via Docker Compose). `src/ingest.py` provides an idempotent ingest from `audit.log` into Postgres using `psycopg[binary]`.

- **Provider prompt caching accounting** — Added explicit accounting for API provider-level prefix caching (DeepSeek, Gemini, MiniMax). `MODELS` pricing now supports `cin_cached` for discounted cache-read billing. Cache hits and misses are parsed directly from provider usage metrics and logged to the audit trail (including `cache_miss` if available). Cost calculations strictly apply `cin_cached` or `cin` accordingly. The CLI summary and `worker` blocks now report `cache hit rate: NN.N%`. Worker mode enforces prefix discipline by appending the task string *after* file contents to maximize cache hits.

- **Cache hygiene and pruning** — Improved the exact-hash cache with NFC unicode normalization to ignore character composition differences. Added `max_output_tokens` to the cache key to correctly distinguish calls that request different output lengths (NOTE: this invalidates all existing cache entries). Implemented a silent automatic cache pruning policy enforcing a maximum of 5,000 rows and 90 days retention to prevent unbounded growth. Added a `--cache-prune` CLI flag to trigger this cleanup manually and inspect the row count.

- **Formalized dependencies and CI/CD** — Declared runtime dependencies (`httpx`) and dev dependencies (`pytest`) in `pyproject.toml`. Added GitHub Actions workflow (`.github/workflows/test.yml`) for automated testing and code quality checks using `uv` and `ruff`. Added comprehensive offline tests covering `call_openai`, audit reporting, `project_info`, and MCP server edge cases.

- **`r cost` (Cost Report)** — A new CLI subcommand (`python3 src/delegate.py --cost` and `r cost`) to aggregate `audit.log` into an aligned text table of spend and cache hit rates. Supports time filtering (`--since YYYY-MM-DD`, `--today`) and custom groupings (`--by model|project|session|via|day`).

- **Provider resilience & automatic fallbacks** — Added automatic retries with exponential backoff for transient errors (HTTP 429, 5xx, or timeouts) and clear `ProviderError` exceptions for hard failures (missing response fields or HTTP 4xx). Added an automatic fallback to `flash` for `gemini` if the free tier rate limit is exhausted, mirroring the existing fallback behavior for `minimax` credit exhaustion. Replaced `sys.exit` in `resolve_model` with a `ValueError` so invalid models correctly map to JSON-RPC `INVALID_PARAMS` errors in the MCP server.

- **Budget caps & cost estimates (`--estimate`)** — Implemented fail-loud budget caps for the router. Budgets are defined in `<vault>/data/budgets.json` (monthly, weekly, per-session, per-project). If any cap is exceeded, the router aborts the call and exits with an error (which surfaces as a JSON-RPC error in the MCP path). If usage reaches 80% of a cap, a warning is printed to stderr. Added `--estimate` flag to dry-run calls, returning estimated token usage and cost alongside current budget spend without hitting the provider or writing to the audit log.

- **Delegation triggers — imperative tool descriptions + PreToolUse nudge
  hook.** The MCP tools existed but the premium architect model never
  called them; two layers now push it toward the worker. (1) Both tool
  descriptions in `mcp/server.py` are rewritten imperatively: they state
  when to use the tool *instead of* Edit/Write or WebSearch (implementation
  over ~40 lines, test files, mechanical multi-file changes; live facts /
  doc verification) and carry the golden rule — decide before reading the
  target files, pass paths not contents. (2) New `hooks/delegate_nudge.py`,
  a Claude Code PreToolUse hook (registered globally, matcher `Write|Edit`)
  that denies the first large code write (> 40 new lines, code suffixes
  only; docs/config/scratchpad exempt) with a delegation reminder; a second
  attempt on the same file passes (escape hatch for architecture-critical
  code); fail-open on any hook error. The routing policy itself moved from
  a one-line hint to a decision protocol in the global `~/.claude/CLAUDE.md`
  (Cost Routing section).

- **`mcp/server.py` — MCP-lite server.** Hand-rolled stdio JSON-RPC server
  (stdlib-only, no new dependency; protocol revision 2025-11-25) exposing
  `delegate.py` as two capped MCP tools: `delegate_research` (fact lookup,
  answer capped by `max_output_tokens`, default model `grok`) and
  `delegate_worker` (grunt coding work, same `--files`/`--allow-write`/
  `--verify`/`--retries` contract as CLI worker mode plus a required
  `workdir`, default model `gemini`). No uncapped chat tool — the golden
  rule (cheap-model output must never flood the caller's context) holds for
  both doors. Register once at user scope:
  `claude mcp add --scope user ai-router -- python3 /Users/su6i/@-github/ai-router/mcp/server.py`.
  `delegate.py` gained an optional `max_output_tokens: int = 8192` parameter
  threaded into `call_openai`/`call_gemini` (gemini: previously uncapped,
  now defaults to the same cap as openai; CLI/`r()` unaffected — no new
  flag) and an optional `via` parameter on `delegate()`/`worker_delegate()`
  so MCP-originated audit rows carry `via: "mcp"` (the field is absent, not
  null, for `r()`/CLI rows). Tests: `tests/test_mcp_server.py`, subprocess
  the server over real stdio with both providers stubbed, zero paid calls.

- **`shell/r.sh` — the `r()` shell wrapper.** One `source` line in a shell
  rc gives `r <model> <prompt…>` (chat), `r <model> --<flags…>` (raw
  passthrough, worker mode included) and `r audit` from any directory, so
  grunt work reaches `delegate.py` without entering an agent's context.
  The wrapper holds no routing/cost logic; first argument is always the
  model and unknown names fail loudly. Env overrides `AI_ROUTER_REPO` /
  `AI_ROUTER_PYTHON`; tested against a stub delegate on both bash and zsh
  (`tests/test_r_wrapper.py`, zero paid calls).

### Docs

- README.md/README.fa.md rewritten with a real Usage guide (one-shot chat,
  sessions, cache behavior + `--no-cache`, worker mode with a full
  `--files`/`--allow-write`/`--verify`/`--retries` example and the actual
  output shape, `--audit`), a Models table sourced from `MODELS` in
  `src/delegate.py` (provider, cost in/out, role), a prominent link to
  `docs/ARCHITECTURE.md` at the top of the file, and a Testing section with
  an absolute-path command.

### Added

- **Worker mode (`delegate.py --files`)** — a cheap model can now read and
  rewrite files on disk directly instead of returning code as chat text.
  Wire protocol: sentinel-line blocks (`===FILE: path===` / `===END FILE===`
  / `===SUMMARY===`), never markdown fences. Writes are gated by
  `--allow-write` globs (no flag = no writes) with path-safety checks
  (rejects absolute paths, `..`, anything outside the allow-list).
  `--verify` runs a caller-supplied shell command after writing, with up to
  2 retries on failure. Only a short (≤25-line) summary — files written,
  verify result, worker's own summary, cost — ever reaches the caller; the
  generated code itself never does. Audit ledger gained `mode`,
  `files_written`, `files_rejected`, `verify_cmd`, `verify_status`,
  `attempts` columns.

### Changed

- **`delegate.py` moved into this repo** (`src/delegate.py`, tests in
  `tests/`) from the earlier `_router/` scratch location. Runtime state —
  cache, audit log, session memory — resolves through the rule-035 vault
  (`~/.local/share/agent-projects/ai-router/data/`, override with
  `AI_ROUTER_DATA_DIR`) and is never committed. The old `_router/delegate.py`
  path is now a thin deprecation shim.
 

- Fix: Redact API keys from router logs and error messages
