# Code-Aware RAG (Phase 3b)

Semantic retrieval over **code** (function/class chunks), the way `r rules`
(Phase 3a) retrieves rule/doc text. Same Postgres + pgvector store, same local
embedder, plus a static call graph. Exposed as `r code` (CLI) and
`code_lookup` (MCP).

## Architecture

```mermaid
graph TD
    A[Tracked source files<br/>git ls-files *.py *.sh *.js *.ts *.tsx *.jsx *.go *.rs] -->|"chunk-files child process<br/>(tree-sitter for .py/.sh,<br/>generic whole-file for the rest)"| B(AST chunks: function/class/method<br/>+ generic ~400-tok blocks for other langs)
    B -->|JSON over stdout| C[Parent process]
    C -->|"synthetic header + passage:"| D[E5 ONNX embedder<br/>intfloat/multilingual-e5-small]
    C -->|stdlib ast| G[code_edges<br/>caller → callee]
    D --> E[(Postgres<br/>code_chunks + pgvector HNSW)]
    G --> E
    F[Query] -->|"query:"| D2[E5 embedder]
    D2 -->|cosine top-k| E
    E -->|"--graph: +1-hop callers/callees"| H[chunks with path:start-end refs<br/>capped ~2k tokens]
```

## Design decisions

- **tree-sitter for chunk boundaries, stdlib `ast` for call edges.**
  tree-sitter gives byte-exact function/class/method boundaries for both
  Python and Bash through one API (the language registry is a table — adding
  a grammar later is one entry). Call-edge extraction only needs Python and
  is much simpler over `ast.NodeVisitor` than over tree-sitter queries.
- **pgvector over LanceDB/Faiss** — the Postgres+pgvector store is already
  running for Phase 3a; one store, one backup path, one HNSW index pattern
  (`rules_chunks` and `code_chunks` are siblings).
- **e5-small ONNX on CPU** — same embedder as Phase 3a: local, free,
  multilingual (fa/en/fr queries hit English code identifiers), 384-d.
- **Synthetic header before embedding** — each chunk is embedded as
  `"<lang> <symbol> in <path>"` + body, which lifts recall on symbol-name
  queries for near-zero cost.
- **Static-only call graph** — `code_edges(caller_id, callee_symbol,
  resolved_id)` from intra-repo `ast` analysis; `--graph` expands top-k hits
  with 1-hop callers/callees. No dynamic analysis, no cross-repo edges:
  retrieval expansion doesn't need them and they'd cost far more than they
  return.
- **Oversized definitions** (> ~400 est. tokens) are split at inner block
  boundaries; every sub-chunk is re-prefixed with the enclosing signature
  line so it stays self-describing. Token counts use a chars/3 estimate —
  chunk-size control doesn't need tokenizer precision.
- **Process isolation + version pin for tree-sitter (empirical).**
  py-tree-sitter **0.26.0** deterministically segfaulted on macOS arm64 in
  this workload — three independent repros: (1) walking real-size files with
  a live HF `tokenizers` object in the process, (2) interleaving parses with
  onnxruntime embedding calls, (3) reusing one `Parser` across files. The
  dependency is therefore pinned to `>=0.25,<0.26` (0.25.2 passes all
  repros 3/3), **and** chunking runs in a dedicated `chunk-files` child
  process that never creates tokenizer/ONNX objects while the parent
  (embedding + DB) never parses — defense in depth against a known-flaky
  native binding.
- **Iterative AST walk** — the chunker walks materialized `node.children`
  lists with an explicit stack; recursive cursor traversal was part of the
  0.26.0 crash surface and is avoided.
- **Clean module boundary** — `src/code_index.py` + its two tables are
  reachable only through the CLI/MCP query API; nothing inside
  `delegate.py` imports it. The whole feature is extractable as a
  standalone tool.

## Model lifetime

The `intfloat/multilingual-e5-small` model is loaded via ONNX Runtime as a process-wide singleton (`get_model()`). An idle-unload thread automatically frees the model after a period of inactivity to return memory to the OS, governed by the `RAG_MODEL_IDLE_TTL` environment variable (defaults to 900 seconds; set to 0 to disable unloading).

## Incremental reindex

`r code --reindex` diffs `indexed_commit..HEAD` (`git diff --name-only`),
re-chunks only changed files, upserts by `chunk_hash` (unchanged chunks are
re-stamped, not re-embedded), deletes chunks of vanished files/symbols, then
stamps the new `repo_commit`. `--rebuild` re-discovers everything via
`git ls-files -- '*.py' '*.sh' '*.js' '*.jsx' '*.ts' '*.tsx' '*.go' '*.rs'`
(`CODE_GLOBS` — tracked files only, vendored/venv paths can never enter the
index). Both paths are idempotent; a second run is a no-op. Queries print a
one-line stale-index warning when `repo_commit != HEAD`.

## Divergence detection, self-heal, and the sweep lock (T-970)

**The failure this closes.** `ingested_files`' incremental skip-check is
keyed only on `(collection, file_path)` and a content hash -- it has no way
to know whether the `code_chunks` rows that hash was supposed to protect
still exist. If something outside `ingest()`'s own guarded delete paths (or,
as measured live during this fix, three unlocked concurrent writers racing
each other) wipes a repo's `code_chunks` rows while leaving its
`ingested_files` rows in place, every future incremental sweep sees an
unchanged hash for every file, skips all of them, and reports
`chunks_deleted: 0` forever -- a repo can sit at 0 indexed chunks
indefinitely while every sweep still prints `OK`.

**Detection.** `_code_chunk_and_ingested_counts()` returns per-repo
`(code_chunks rows, ingested_files rows)` for the `code` collection (never
via SQL `LIKE` on the `"<repo>::"` prefix -- a repo name containing `_` is
itself a wildcard). `_diverged_repo_names(cur, roots)` names every
configured repo with `> 0` `ingested_files` rows and `== 0` `code_chunks`
rows. `repo_status()` exposes the same counts as `{repo: {chunks, files,
diverged}}` for `rag_ingest.py --status` (below); it returns `{}` -- never a
false "nothing is diverged" -- whenever Postgres itself is unreachable.

**Self-heal.** `sweep()` runs this check after its normal per-repo pass.
Each diverged repo has its stale `ingested_files` rows dropped
(`_heal_diverged_repo`, scoped strictly to that repo's own key prefix) and
is then force-reingested on its own -- a full rebuild is correct here
because the repo's `code_chunks` are already empty, and healing one repo's
rows never touches another repo's. Healing respects the same
`budget_seconds` deadline as the main pass: a repo left unhealed when time
runs out is reported in `empty_repos_unhealed`, not silently dropped, and
the next sweep tries again from a fresh divergence scan (no separate resume
state needed -- an unhealed repo is still diverged, so it's found again).

**Exit-status contract.** A sweep that heals every divergence it finds is a
success: `rag_ingest.py --collection code` exits `0`, same as any clean
run. A sweep that still has an unhealed divergence when it finishes is what
must be loud: `rag_ingest.py` sets that collection's status to `diverged`
and exits `1`, so `com.ai-router.rag-sweep`'s own log (and any monitoring
watching its exit code) surfaces the failure instead of a fourth
consecutive silent `OK` over an empty repo.

**The sweep lock -- the actual root cause.** The corruption that motivated
this WO was not a broken delete: 10,640 `code_chunks` rows collapsed to 152
while every run's own `chunks_deleted` counter still read `0`, which fits
three unlocked writers racing the same rows (a manual `--force` sweep, the
launchd `com.ai-router.rag-sweep` timer firing mid-run, and a scoped
`code_index.py reindex` from a parallel session) far better than any single
counted `DELETE`. `_SweepLock` is a non-blocking `flock()` on
`<vault>/data/code_index.lock`, held for the whole body of `sweep()` and
around `cmd_reindex()`'s `ingest()` call -- the three real-world entry
points that raced. Non-blocking on purpose: a busy lock means "another run
is already doing this," so the caller does zero work and returns
immediately (`locked_out: True` in `sweep()`'s stats) rather than queuing
behind a possibly-long cold ingest; the launchd job simply retries on its
next 30-minute tick.

**Forcing a full rebuild / checking status.**
- `uv run --directory /Users/su6i/@-github/ai-router python src/code_index.py reindex --force` --
  full rebuild of the current directory's repo.
- `RAG_CODE_SWEEP_BUDGET_S=5400 uv run --directory /Users/su6i/@-github/ai-router python src/rag_ingest.py --collection code --force` --
  full rebuild of every configured repo root.
- `uv run --directory /Users/su6i/@-github/ai-router python src/rag_ingest.py --status` --
  per-repo chunk/file counts for the `code` collection, with any diverged
  repo flagged inline -- the one-command replacement for the hand-written
  SQL it used to take to find this state.

## Invocation gate (T-952)

Indexing content nobody consults is wasted work, and consulting was in fact
close to zero: `hooks/code_lookup_gate.py` used to register only on `Read`,
so `Grep`, `Glob`, and any `Bash` invocation of `cat`/`grep`/`sed -n`/`find`
walked straight past it — auto mode routes most exploratory reads through
`Bash`, so the gate almost never fired.

**Gated tools**: `Read` (unchanged: files over
`AI_ROUTER_CODE_LOOKUP_GATE_MAX_BYTES`, default 8192 bytes), `Grep`, `Glob`
(every call — these are inherently repo-wide), and `Bash` when its leading
utility is `cat`, `head`, `tail`, `sed -n`, `grep`, `rg`, `ag`, or
`find … -name`/`-iname`, and only when the first pipeline segment (not
something downstream of a `|`) targets a path inside a git repo.

**Not gated, by design** — under-matching is intentional, since a false
positive here taxes every turn in every repo:
- `git log --grep=...` (and any other command whose leading utility isn't
  itself one of the gated ones — a later flag spelling "grep" never counts)
- a heredoc or here-string (`<<`, `<<<`) — the utility reads inline text
  handed to it by the shell, not a file on disk
- anything downstream of a pipe whose source isn't the filesystem
  (`history | grep foo`)
- `grep`/etc. run over another command's output (`git diff | grep TODO`)
- `Write`/`Edit`, MCP tool calls, and files the agent itself wrote or
  edited earlier in the same session (scanned from the transcript tail)

**Empty-index pass-through**: before blocking, the gate checks whether the
target repo actually has rows in `code_chunks` (`_repo_has_chunks`) and
lets the call through, once, if it does not — sending an agent to an empty
index is worse than not gating at all. This check only runs immediately
before a block would otherwise be issued (never on the cheap/free paths),
and fails toward "let it through" on any DB problem (missing
`POSTGRES_DSN`, connection error, timeout) rather than blocking on an
unproven index.

**Broken-installation pass-through (T-969).** `_repo_has_chunks()` used to catch every exception (including `ModuleNotFoundError` when this hook ran under an interpreter missing `psycopg`) into the same fail-open path as a genuinely empty index, so a broken installation was silently indistinguishable from "nothing to find here" -- the gate never blocked anything for days and nobody could tell why from the log alone. A missing DB dependency now logs a distinct decision, `pass-gate-broken`, and prints a one-line warning to stderr naming the interpreter that ran and pointing at this section; every other existing fail-open reason (missing `POSTGRES_DSN`, a connection error, a timeout, no repo name) still logs `pass-empty-index` exactly as before -- those are genuine "nothing to prove" cases, not installation defects.

**Bypass**: a deliberate second attempt on the exact same call always
passes — the gate marks each `(session, tool, target)` it has already
warned about and never blocks it twice. Set `AI_ROUTER_LOOKUP_GATE=off` to
disable every matcher outright (kill switch, checked before anything else
runs). Every decision (block, pass, empty-index, kill-switch-skipped calls
excepted) is appended as one JSON line to
`$AI_ROUTER_LOOKUP_GATE_LOG` (default: `<tempdir>/code-lookup-gate.log`) —
`{"repo", "tool", "target", "decision"}` — so the gate's real hit/miss rate
is measurable instead of assumed.

Registered in `~/.claude/settings.json` as two `PreToolUse` hook entries
(matchers `Read|Grep|Glob` and `Bash`, both invoking this same script) —
that file is owner-owned and not edited by this repo's tooling.

## Interpreter self-healing (T-969)

Both `mcp/server.py` and `hooks/code_lookup_gate.py` are launched by whatever `python3` the owner's `~/.claude.json` / `~/.claude/settings.json` happen to spell, which resolved to Homebrew's `python3` (no project deps) -- every DB-backed tool (`rules_lookup`, `code_lookup`) failed with `ModuleNotFoundError: No module named 'psycopg'`, and the gate's own broad exception handling silently absorbed the same failure (see the paragraph above).

`mcp/server.py` now re-execs itself through `<repo>/.venv/bin/python` on startup, at most once (env marker `AI_ROUTER_MCP_REEXEC_DONE`), whenever the running interpreter cannot import `psycopg` and that venv interpreter exists -- so the server is correct regardless of what the launch config says. `hooks/code_lookup_gate.py` is a stateless per-invocation script (no long-lived process to re-exec) -- it stays interpreter-agnostic instead by logging `pass-gate-broken` + a stderr warning rather than crashing or silently misbehaving when it's the one running under the wrong interpreter.

### Owner action (not applied by this repo)

The in-repo fix above makes the system correct either way, but pointing both launch configs at the project's own interpreter removes the extra re-exec hop and is recommended. Exact changes (the owner applies these by hand, never this repo's tooling):
- `~/.claude.json`, `mcpServers.ai-router.command`: change `"python3"` to `"/Users/su6i/@-github/ai-router/.venv/bin/python"` (args unchanged: `["/Users/su6i/@-github/ai-router/mcp/server.py"]`).
- `~/.claude/settings.json`, both `PreToolUse` hook entries running `code_lookup_gate.py` (matchers `Read|Grep|Glob` and `Bash`): change `python3 "$f"` to `/Users/su6i/@-github/ai-router/.venv/bin/python "$f"` inside the existing `command` string (keep the `if [ -f "$f" ]; then ... ; else exit 0; fi` guard exactly as-is, only the interpreter changes).

### RAG health, non-match feedback, version trailer, and registration audit (T-1008 / WO-0080)

- **`rag_status` MCP tool (D3):** Calls `rag_ingest.rag_freshness()` and returns per-collection ingest counts, timestamps, staleness, and last errors alongside `server_name`, `server_version`, and `interpreter` (`sys.executable`), so one call reports both store health and process health.
- **Explicit `path_prefix` non-match (D4):** When `code_lookup` (or `code_index.cmd_search`) receives a non-empty `path_prefix` that returns zero matches, it returns `"No matches: path_prefix '<prefix>' matches no indexed repo; indexed repos are: ..."` using `code_index.list_indexed_repos()` instead of an ambiguous empty result.
- **Interpreter/version trailer (D5):** `code_lookup`, `rules_lookup`, and `rag_status` append `[ai-router-mcp v<SERVER_VERSION> · python=<sys.executable>]` to normal tool results so a stale server process is detectable without crashing or running `ps`.
- **Read-only registration audit:** `src/doctor.py` exposes `audit_mcp_registrations(claude_json_path=..., mcp_json_paths=...)` and `check_mcp_registrations_audit(...)` to inspect user-level `mcpServers.ai-router`, per-project `projects.<path>.mcpServers.ai-router`, and any project `.mcp.json` files without mutating host configs. Entries are classified as `ok-pinned`, `ok-reexec`, `broken-missing-venv`, `broken-wrong-path`, `broken-relative`, or `invalid-json`.

## When it pays off

Honest economics (carried over from the wo-0012 appendix): code retrieval
starts paying for itself on repos **>50 kLOC**, or when **>30% of worker
turns are exploratory reads** despite the repo map. ai-router itself is
~6 kLOC — at this size the repo map alone already answers most "where is X"
questions and the win below is real but modest. The build is justified as
groundwork + portfolio, not by this repo's size.

## Measurement (2026-07-18, live index of this repo)

Task: *"explain how budget caps abort a delegation"*. Three briefings,
character counts measured, token counts = chars/4 (ESTIMATE):

| Briefing | Chars | Est. tokens | vs (a) |
| --- | --- | --- | --- |
| (a) whole relevant files (`delegate.py` + `test_budgets.py`) | 70,837 | ~17,709 | — |
| (b) repo map only | 3,947 | ~986 | −94.4% |
| (c) repo map + `r code` top-5 | 6,526 | ~1,631 | −90.8% |

(b) is cheapest but only names symbols; (c) additionally carries the actual
`check_budget._check` implementation the task asks about, at ~9% of the
whole-file cost. Extrapolation: on a 50 kLOC repo the "whole relevant files"
baseline grows roughly linearly with module size while (c) stays capped at
~2k tokens by construction.

Retrieval quality spot-checks (live):
`r code "where is the budget cap checked"` → top-1
`src/delegate.py:338-346 [check_budget._check]`; `--graph` additionally
pulls the true callers `check_budget` and `test_budget_abort`.

## Multi-repo ingestion (T-953)

Before this, `code_index.py` hardcoded `root = Path(__file__).resolve().parent.parent`
— it only ever indexed ai-router's own checkout, so an agent working in any
other repo had no code memory at all. Every repo under `$HOME/@-github/` is
now indexed into the same `code_chunks` table, discriminated by `repo`.

**Repo roots come from config, not from a path constant.** `get_repo_roots()`
reads `<vault>/data/code_repo_roots.json` (`{"roots": ["/abs/path", ...]}`, a
bare JSON list is also accepted). Adding or removing a repo from the sweep is
a config edit, never a commit. A missing, unreadable, or invalid config falls
back to `_default_repo_roots()` — every directory directly under
`$HOME/@-github/` that contains a `.git` — which is the default with no
config file present at all.

**Exclusions.** `_is_excluded()` skips `node_modules/`, `.venv/`, `venv/`,
`dist/`, `build/`, `__pycache__/`, `.git/`, and `*.min.js` even if a repo
happens to have committed one of those paths — defense in depth on top of
`git ls-files` only ever seeing tracked files in the first place.

**Multi-language chunking.** `CODE_EXT_LANG` maps every extension this
indexer treats as code: `.py .sh .js .jsx .ts .tsx .go .rs`. Only `.py` and
`.sh` get real AST-based chunking through the tree-sitter grammars vendored
in this repo (`tree_sitter_python`, `tree_sitter_bash`) — function/class
boundaries, symbol names, the oversized-def splitter. Grammars for the rest
(`tree-sitter-javascript`/`-typescript`/`-go`/`-rust`) are new dependencies
that need explicit owner approval and were out of scope for this fix, so
those extensions go through `chunk_generic()` instead: the whole file is
split into ~400-token line-blocks with no symbol/parent extraction
(`symbol: null`). Coarser than the AST path, but it makes the file
searchable at all — before this fix a 100%-JS/TS repo (`portfolio`,
`parsi-rtl`, `parsi-rtl-test`) contributed exactly 0 chunks (T-953 defects
#1/#2), which is worse than coarse chunking.

**The only file that legitimately yields 0 chunks is one with 0 bytes of
real (non-whitespace) content — Category A below.** The AST chunker only
emits a chunk for a `function_definition`/`class_definition` node, so a
pure top-level `.py`/`.sh` script (imports + calls, no functions) used to
walk to nothing — this is what was silently swallowing all 29 of
`polycast`'s `experiments/gemini/scripts/*.py` and 4 `.sh` scripts
elsewhere (T-953 Category B, a real bug — see below).
`cmd_chunk_files()` now falls back to `chunk_generic()` (the same
whole-file/~400-token-block chunker used for js/ts/go/rust) whenever the
AST walk for a `.py`/`.sh` file finds zero `def`/`class` nodes, so real
top-level code is searchable at whole-file granularity instead of being
invisible. A file whose content is entirely empty or pure whitespace
still — correctly — produces 0 chunks: confirmed against several 0-byte
`__init__.py` files in `Arix` and `cisco-manager`, there is nothing to
embed. The file is always hashed and recorded in `ingested_files`
regardless of chunk count, so a 0-chunk file is not silently skipped — it
is chunked with a genuinely empty result and never re-chunked until its
content changes.

**Per-repo file counts will always trail `git ls-files` by some amount —
this is Category A, correct by design, not a gap to keep chasing.** The
T-953 follow-up audit found `Arix` at 196/201 tracked files and
`research_toolkit` at 78/90, and traced every missing file by hand: each
one is empty or near-empty (0–~200 bytes — a version string, a one-line
docstring comment, or truly 0 bytes), overwhelmingly `__init__.py`. There
is no content to chunk (see the paragraph above) and, below a couple
hundred bytes, no file has room for a real function or class definition
either. **Audit method for a future re-check:** for a given repo, compare
`(tracked files) − (files with ≥1 code_chunks row)` against
`find <repo> -type f \( -name '*.py' -o -name '*.sh' \) -size -200c | wc -l`
(adjust the glob to whatever extensions that repo uses) run through
`git check-ignore`/`git ls-files` to keep it to tracked files. If the
shortfall is less than or equal to that sub-200-byte count, it is Category
A and does not need investigating further; if it exceeds it, that is
Category B — a real bug — and the first thing to check is whether the
excess files actually have `def`/`class` nodes that the chunker is
somehow still missing (they should not, after the fallback above, but this
is the fast way to notice if that regresses).

**Cross-repo bookkeeping collisions (`ingested_files`) — a second real bug
found in the same follow-up audit.** `ingested_files`'s primary key is
`(collection, file_path)` with no `repo` column at all: fine for
`rules`/`skills`/`sessions`, each a single fixed corpus, but multiple code
repos share plenty of identical relative paths (`__init__.py`,
`install.sh`, `main.py`, ...). Before the fix, two repos with the same
relative path silently shared one hash row — breaking the incremental
skip-check for one of them — and a `--force` rebuild's GC step
(`DELETE ... WHERE collection='code' AND NOT (file_path = ANY(this_repo's
paths))`) deleted every *other* repo's `ingested_files` rows outright,
since none of their paths were in "this repo's paths" either (this is why
a 27-repo `--force` sweep left `ingested_files` holding ~57 rows for the
`code` collection instead of ~1000+). `_ingested_key(repo, path)` now
prefixes every key with `"<repo>::"`; the GC step fetches this repo's own
keys by prefix in Python (not SQL `LIKE` — a repo name containing `_`,
e.g. `research_toolkit`, is a wildcard to `LIKE`) and deletes only the
ones that actually vanished from that repo. This bug never corrupted
`code_chunks` itself (already correctly scoped by its own `repo` column)
— it only corrupted the incremental skip-check and GC bookkeeping in
`ingested_files`. The separate reason an early T-953 measurement showed
13,282 chunks and the final count is 10,151 (see "Final numbers" below) is
the **repo-identity fix** two sections up: before it, `Arix`'s and
`research_toolkit`'s directories were indexed twice each, once under the
old git-remote-derived label (`arix`, `research-toolkit`, 3,354 chunks
combined) and once under the corrected directory-basename label (`Arix`,
`research_toolkit`). The stale old-label rows were deleted by hand
(`DELETE FROM code_chunks WHERE repo = ANY('{arix,research-toolkit}')`)
once the corrected labels were confirmed to hold the real, current data —
a one-time cleanup, not something `ingest()`/`sweep()` do automatically,
since a repo's own GC step only ever touches its own `repo` value and by
design never reaches across to a differently-labeled duplicate of itself.

**Per-repo isolation and failure isolation.** `ingest(force, repo_path=...)`
now takes an explicit repo root instead of always using `Path.cwd()`; every
DB read/write it does is scoped to that repo's name, which for the sweep
path is **the root directory's own basename** — never the git remote URL.
Two different checkouts can share (or be misconfigured to share) one git
remote (T-953 defect: `parsi-rtl-test`'s `origin` was still `parsi-rtl.git`),
and remote-derived identity let them collide under one `code_chunks.repo`
value, with a `--force` sweep of one silently GC-deleting the other's rows.
`get_repo_roots()` already guarantees each swept root is a distinct sibling
directory, so its basename is both unique and matches the casing everyone
actually uses (previously "arix" from the lowercase remote vs. the real
`Arix` directory on disk). The single-repo `project_info()` used by `r code`
when run from inside a checkout is unchanged (still remote-derived, matching
the rest of the ledger's project tagging) — only the multi-repo sweep's
`_project_info_for()` changed. `sweep()` calls
`ingest()` once per configured root and catches any exception per repo
(bad encoding, broken symlink, permission-denied directory, ...), logging
and moving on to the next repo — one bad repo never aborts the sweep. A
repo whose `.git` is not a real git repository at all is caught one level
lower, inside `ingest()`'s own `git ls-files` call (`CalledProcessError`),
logged (`code_index: <path> is not readable as a git repo, skipping: ...`)
the same way, and treated as 0 files rather than propagating — verified
directly: a repo whose `.git/HEAD` is garbage sits ahead of a real repo in
a 2-repo sweep, the broken one logs and is skipped, and the real repo's
row count in `code_chunks` is unchanged before and after. The one
exception that is deliberately NOT swallowed is `psycopg.OperationalError`:
Postgres being down is not a per-repo problem, so it propagates so the
caller reports the real outage instead of it looking like 30-odd unrelated
repo failures. A single unreadable file inside an otherwise-good repo is
isolated at an even finer grain — `ingest()` skips just that file (logged,
`files_failed` counted) and keeps indexing the rest of the repo.

**Sweep budget and resume.** `sweep(budget_seconds=...)` (env
`RAG_CODE_SWEEP_BUDGET_S`, default 1500s) stops starting new repos once the
budget is spent — a repo already in progress finishes, but the next one is
deferred. Which repo to resume from is persisted round-robin in
`<vault>/data/code_sweep_state.json` (`{"next_index": N}`), so a cold repo
that eats the whole 30-minute launchd window on one run does not starve the
same tail of the repo list on every subsequent run — the next sweep picks up
where the last one left off. `src/rag_ingest.py --collection code` calls
`sweep()` (not the single-repo `ingest()`) precisely so the launchd job
`com.ai-router.rag-sweep` gets this behavior; `r code --reindex`/`--rebuild`
(and `--receipt`'s single-file ingest) still call `ingest()` directly,
scoped to the cwd's own repo, unchanged.

**Cross-repo search.** `r code --all-repos "<query>"` (and the `code_lookup`
MCP tool's `all_repos: true` argument) searches every repo's chunks instead
of just the cwd-inferred one, and prefixes each hit with its repo name
(`[repo] path:start-end [symbol]`) — this labelling is what makes a snippet
written in one repo findable and reusable from another. Default behavior
(no `--all-repos`) is unchanged: one repo, no prefix, same output format as
before this change.

**Final numbers (real cold `--force` ingest, all fixes applied, measured
against the live DB, not estimated):** 24 repos, 10,151 chunks, 1,133 files
recorded in `ingested_files` (of which 1,080 have ≥1 chunk — the rest are
Category A above). Per-repo file coverage against `git ls-files`:
`polycast` 49/49 (was 20/49 pre-fix), `portfolio` 95/95 (was 0/95),
`parsi-rtl` 6/6 and `parsi-rtl-test` 8/8 (both were 0/6, 0/8),
`agent-constitution` 31/31, `Arix` 196/201 and `research_toolkit` 78/90
(both Category A — see the audit-method paragraph above). No repo in the
sweep has an unexplained gap.

## Evaluation (T-994)

Every change to retrieval before this was judged by spot-checking a handful
of queries by hand (see "Retrieval quality spot-checks" above). `src/code_eval.py`
replaces that with a deterministic, offline harness — one pgvector query per
golden line, no LLM call, no network — so a retrieval change is judged
against a fixed answer key instead of a few examples chosen on the day.

**Golden set.** `<vault>/data/evals/code_rag/golden.jsonl` (120 lines, one
JSON object per line): `{"id", "repo", "repo_commit", "category", "query_lang",
"query", "expected": [{"path", "start", "end"}]}`. `category` is one of
`symbol` (35%, 42 queries — the identifier is the obvious answer), `behavior`
(35%, 42 — a conceptual "what does this do" question, deliberately never
naming the target identifier), `usage` (15%, 18 — "where is X called"),
`negative` (15%, 18 — a plausible capability genuinely absent from that repo;
`expected` is always `[]`). 12 of the 42 `behavior` queries are phrased in
Persian or French (the embedder is multilingual and the owner queries this
tool in Persian). Spans cover `ai-router`, `amir-cli`, `Arix`, `portfolio`
(chosen for `.py`/`.sh`/`.ts`/`.tsx`/`.js` coverage) and are validated against
each repo's file on disk at the recorded `repo_commit`. This file lives only
in the vault, never in this repo — it names paths inside private repos.

**Metrics.** For every non-negative query, `search_chunks()` (the same
function `code_lookup`/`cmd_search` calls) is queried, scoped to that
entry's `repo`, and the top `max(k, 10)` hits are checked against `expected`.
A **hit** at rank *r* is a retrieved chunk with the *same path* as some gold
span and at least 1 line of overlap (`max(hit.start, exp.start) <=
min(hit.end, exp.end)`). From that: **Recall@1/5/10** (fraction of queries
with a hit at rank <= 1/5/10) and **MRR@10** (mean of `1/rank of first hit`,
0 if none in the top 10), plus **mean line-IoU** of the top-1 hit against its
best-matching gold span (0 if the top-1 doesn't overlap any gold span).
`negative` queries have no gold span, so recall/MRR are undefined for them;
instead the harness reports the **top-1 similarity distribution**
(`1 - distance`, min/max/mean/median) — a dense-only retriever always returns
something, so this distribution is the honest signal for "how confidently
would it hallucinate a hit here". Every bucket is reported **overall**, **by
category**, and **by repo**.

**Running it.**
```
r eval code                              # --variant dense, default golden set, prints the summary table
r eval code --variant lexical            # Postgres FTS (simple config, identifier-expanded tsvector)
r eval code --variant hybrid             # RRF k=60 over top-50 dense + top-50 lexical
r eval code --validate-only              # checks every golden span against disk, no retrieval
uv run --directory /Users/su6i/@-github/ai-router python -m src.code_eval --variant dense
```
Output JSON: `<vault>/data/evals/code_rag/<YYYY-MM-DD>-<ai-router short sha>-<variant>.json`.
`--variant` is a name→function table (`VARIANTS` in `code_eval.py`) supporting
`dense`, `lexical`, and `hybrid`.

**Phase 2: Hybrid lexical + dense (RRF, flag-gated).**
No new dependencies are added — the lexical leg uses Postgres built-in
full-text search:
- `expand_identifiers()` splits `camelCase`, `PascalCase`, acronym boundaries,
  `snake_case`, `kebab-case`, and dotted/colon/slash paths while keeping the
  original tokens.
- `code_chunks.search_tsv` (`tsvector`, `simple` config) is populated on insert
  (and backfilled via `COALESCE` on reindex when `NULL`) and indexed with a GIN
  index (`code_chunks_search_tsv_idx`). Migration in `init_db()` is idempotent
  (`ADD COLUMN IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`).
- `search_chunks_lexical()` converts the query via safe OR-joined
  `to_tsquery('simple', %s)` tokens and ranks by `ts_rank_cd`.
- `search_chunks_hybrid()` fuses the top-50 dense and top-50 lexical hits with
  Reciprocal Rank Fusion (`rrf_fuse`, `k=60`, deterministic tie-breaking).
- **Default stays `dense` (flag-gated)** via `search_chunks(..., mode="dense")`
  and `r code --mode dense|lexical|hybrid` until live evaluation against the
  120-query golden set confirms overall Recall@10 ≥ baseline (`0.6275`) **and**
  `symbol` Recall@10 improves (`> 0.8571`).

**Refactor this required.** `cmd_search()` used to embed the query, run the
pgvector search, and print the formatted result all in one function.
Retrieval is now the standalone `search_chunks(query, k, repo, all_repos,
path_prefix, graph) -> list[dict]` (ranked `{path, start_line, end_line,
symbol, chunk, repo, distance}`), and `cmd_search()` calls it and does only
the pre-existing formatting/printing — `code_lookup`'s output is unchanged.

**Baseline (`--variant dense`, live index, 2026-09-26, ai-router `472371a`):**

| Bucket | Queries | Recall@1 | Recall@5 | Recall@10 | MRR@10 | Line-IoU |
| --- | --- | --- | --- | --- | --- | --- |
| overall | 102 | 0.3725 | 0.5882 | 0.6275 | 0.4644 | 0.2327 |
| symbol | 42 | 0.6905 | 0.8571 | 0.8571 | 0.7579 | 0.4567 |
| behavior | 42 | 0.1667 | 0.3333 | 0.3810 | 0.2457 | 0.0948 |
| usage | 18 | 0.1111 | 0.5556 | 0.6667 | 0.2898 | 0.0321 |

`negative` (18 queries, top-1 similarity): min 0.0000, max 0.8636, mean
0.6095, median 0.8382 — a dense-only retriever routinely returns a
fairly-similar chunk even for queries about capabilities the repo does not
have at all, which is exactly the failure mode a lexical/hybrid leg (Phase 2)
and a reranker (Phase 3) are meant to catch. `symbol` retrieves far better
than `behavior`/`usage`, the expected shape for a dense-only retriever with
no lexical leg — this is the number Phase 2's hybrid/RRF change is gated
against (WO wo-ai-router-0069: becomes default only if overall Recall@10 and
symbol-category Recall@10 both improve on it).
