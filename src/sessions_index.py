import argparse
import sys
import os
import hashlib
from datetime import date as dt_date, datetime, timezone
from pathlib import Path
import psycopg
import re

# Import delegate under ONE module identity ("delegate")
sys.path.insert(0, str(Path(__file__).resolve().parent))
from delegate import load_env, _agent_projects_root  # noqa: E402
from jalaali import translate_digits, normalize_stored_date  # noqa: E402
from rules_index import chunk_markdown, get_model  # noqa: E402
from repo_identity import validate_repo_name, InvalidRepoIdentity

DEFAULT_RECENCY_HALF_LIFE_DAYS = 90.0
DEFAULT_RECENCY_FLOOR = 0.5
RECENCY_DECAY_ENV = "AI_ROUTER_SESSION_DECAY_HALF_LIFE_DAYS"
_ISO_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

def init_db(conn):
    with conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS session_chunks (
                id bigserial PRIMARY KEY,
                repo text,
                path text,
                heading text,
                start_line int,
                chunk text,
                chunk_sha text,
                repo_commit text,
                date text,
                embedding vector(384)
            );
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS session_chunks_embedding_idx 
            ON session_chunks USING hnsw (embedding vector_cosine_ops);
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ingested_files (
                collection text,
                file_path text,
                content_hash text,
                updated_at timestamp DEFAULT current_timestamp,
                PRIMARY KEY (collection, file_path)
            );
        """)
    conn.commit()

def find_session_files(agent_projects: Path) -> list[Path]:
    target_files = []
    if not agent_projects.exists():
        return target_files

    for pdir in agent_projects.iterdir():
        if not pdir.is_dir():
            continue

        if pdir.name == "_memory":
            for f in pdir.rglob("*"):
                if (f.is_file() and f.suffix in (".md", ".txt")
                        and not f.name.startswith(".")):
                    target_files.append(f)
        else:
            ws = pdir / "workspace"
            if ws.exists():
                for f in ws.rglob("*"):
                    if (f.is_file() and f.suffix in (".md", ".txt")
                            and not f.name.startswith(".")):
                        target_files.append(f)

    return sorted(target_files)

def _extract_date(heading: str, text: str, filename: str) -> str | None:
    heading = translate_digits(heading) if heading else heading
    text = translate_digits(text) if text else text
    filename = translate_digits(filename) if filename else filename

    if heading:
        m = re.search(r'(\d{4}-\d{2}-\d{2})', heading)
        if m:
            res = normalize_stored_date(m.group(1))
            if res:
                return res
        m = re.search(r'(\d{4}-\d{2})', heading)
        if m:
            res = normalize_stored_date(m.group(1))
            if res:
                return res
    if text:
        m = re.search(r'(?:date|Date):\s*["\']?(\d{4}-\d{2}-\d{2})["\']?', text)
        if m:
            res = normalize_stored_date(m.group(1))
            if res:
                return res
    if filename:
        m = re.search(r'(\d{4}-\d{2}-\d{2})', filename)
        if m:
            res = normalize_stored_date(m.group(1))
            if res:
                return res
        m = re.search(r'(\d{4}\d{2}\d{2})', filename)
        if m:
            dstr = m.group(1)
            res = normalize_stored_date(f"{dstr[:4]}-{dstr[4:6]}-{dstr[6:8]}")
            if res:
                return res
        m = re.search(r'(\d{4}-\d{2})', filename)
        if m:
            res = normalize_stored_date(m.group(1))
            if res:
                return res
    return None

def ingest(force: bool = False, target_file: Path | None = None) -> dict:
    load_env()
    
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        raise RuntimeError("POSTGRES_DSN not set")
        
    stats = {"files_seen": 0, "chunks_written": 0, "chunks_deleted": 0, "skipped": 0, "invalid_repo": 0}
        
    agent_projects = _agent_projects_root()
    
    if target_file:
        target_files = [target_file] if target_file.exists() else []
        is_single_file_mode = True
    else:
        target_files = find_session_files(agent_projects)
        is_single_file_mode = False
    
    with psycopg.connect(dsn) as conn:
        init_db(conn)
        
        model = None
        all_indexed_paths = []
        
        agent_projects_resolved = agent_projects.resolve()
        for filepath in target_files:
            try:
                rel_path = filepath.resolve().relative_to(agent_projects_resolved).as_posix()
                repo_name = filepath.resolve().relative_to(agent_projects_resolved).parts[0]
            except ValueError:
                rel_path = str(filepath)
                repo_name = filepath.parent.name

            try:
                validate_repo_name(repo_name, roots=[agent_projects_resolved])
            except InvalidRepoIdentity as e:
                print(f"sessions_index: skipping {filepath} — invalid repo identity: {e}", file=sys.stderr)
                stats["invalid_repo"] += 1
                continue

            all_indexed_paths.append(rel_path)

            text = filepath.read_text("utf-8", errors="ignore")
            file_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()

            if not force:
                with conn.cursor() as cur:
                    cur.execute("SELECT content_hash FROM ingested_files WHERE collection = 'sessions' AND file_path = %s", (rel_path,))
                    row = cur.fetchone()
                    if row and row[0] == file_hash:
                        stats["skipped"] += 1
                        continue
                        
            stats["files_seen"] += 1

            chunks = chunk_markdown(text)
            current_shas = []

            for chunk in chunks:
                chunk_text = chunk["text"]
                chunk_sha = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()
                current_shas.append(chunk_sha)
                
                heading = chunk["heading"]
                date_val = _extract_date(heading, text, filepath.name)
                
                # Check if exists
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM session_chunks WHERE repo = %s AND path = %s AND chunk_sha = %s",
                        (repo_name, rel_path, chunk_sha)
                    )
                    row = cur.fetchone()
                    if row:
                        continue
                    
                    if model is None:
                        model = get_model()
                    
                    # Compute embedding
                    emb = model.embed([chunk_text], prefix="passage: ")[0].tolist()
                    
                    cur.execute(
                        "INSERT INTO session_chunks (repo, path, heading, start_line, chunk, chunk_sha, date, embedding) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (repo_name, rel_path, heading, chunk["start_line"], chunk_text, chunk_sha, date_val, str(emb))
                    )
                    stats["chunks_written"] += 1

            # GC: drop chunks this file no longer contains
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM session_chunks WHERE path = %s AND NOT (chunk_sha = ANY(%s)) RETURNING id",
                    (rel_path, current_shas)
                )
                stats["chunks_deleted"] += len(cur.fetchall())
                
                cur.execute(
                    "INSERT INTO ingested_files (collection, file_path, content_hash, updated_at) "
                    "VALUES ('sessions', %s, %s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (collection, file_path) DO UPDATE SET content_hash = EXCLUDED.content_hash, updated_at = CURRENT_TIMESTAMP",
                    (rel_path, file_hash)
                )

        # GC: drop paths that vanished from the corpus entirely (only in full ingest mode)
        if not is_single_file_mode:
            if all_indexed_paths:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM session_chunks WHERE NOT (path = ANY(%s)) RETURNING id",
                        (all_indexed_paths,)
                    )
                    stats["chunks_deleted"] += len(cur.fetchall())
                    
                    cur.execute(
                        "DELETE FROM ingested_files WHERE collection = 'sessions' AND NOT (file_path = ANY(%s))",
                        (all_indexed_paths,)
                    )
            else:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM session_chunks RETURNING id")
                    stats["chunks_deleted"] += len(cur.fetchall())
                    cur.execute("DELETE FROM ingested_files WHERE collection = 'sessions'")

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM session_chunks")
            stats["total_chunks"] = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM ingested_files WHERE collection = 'sessions'")
            stats["total_docs"] = cur.fetchone()[0]

        conn.commit()
    return stats

def cmd_reindex(args):
    try:
        force = getattr(args, "rebuild", False) or getattr(args, "force", False)
        ingest(force=force)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

def resolve_half_life_days(
    cli_value: float | None = None,
    no_decay: bool = False,
) -> float:
    """Resolve effective recency decay half-life in days (0 disables decay)."""
    if no_decay:
        return 0.0
    if cli_value is not None:
        val = float(cli_value)
        return val if val > 0 else 0.0
    raw = os.environ.get(RECENCY_DECAY_ENV)
    if raw is not None and raw.strip() != "":
        try:
            val = float(raw.strip())
            return val if val > 0 else 0.0
        except ValueError:
            print(
                f"sessions_index: ignoring invalid {RECENCY_DECAY_ENV}={raw!r}; "
                f"using default {DEFAULT_RECENCY_HALF_LIFE_DAYS}",
                file=sys.stderr,
            )
    return DEFAULT_RECENCY_HALF_LIFE_DAYS


def _parse_session_date(date_val) -> dt_date | None:
    """Parse a stored ISO date string (YYYY-MM-DD or YYYY-MM) safely."""
    if date_val is None:
        return None
    if isinstance(date_val, datetime):
        return date_val.date()
    if isinstance(date_val, dt_date):
        return date_val
    if not isinstance(date_val, str):
        return None
    s = date_val.strip()
    if not s:
        return None
    m = _ISO_DATE_PREFIX_RE.match(s)
    if m:
        try:
            return dt_date.fromisoformat(m.group(1))
        except ValueError:
            return None
    if _ISO_MONTH_RE.match(s):
        try:
            return dt_date.fromisoformat(f"{s}-01")
        except ValueError:
            return None
    return None


def compute_recency_weight(
    date_val,
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
    floor: float = DEFAULT_RECENCY_FLOOR,
    now: dt_date | datetime | None = None,
) -> float:
    """Compute a bounded multiplicative recency weight in [floor, 1.0].

    Missing or malformed dates receive a neutral fallback midpoint between
    ``floor`` and ``1.0`` (0.75 at the default floor of 0.5). Future dates
    are clamped to age 0 (weight 1.0). ``half_life_days <= 0`` returns 1.0.
    """
    if half_life_days <= 0:
        return 1.0
    parsed = _parse_session_date(date_val)
    if parsed is None:
        return floor + 0.5 * (1.0 - floor)
    if now is None:
        today = datetime.now(timezone.utc).date()
    elif isinstance(now, datetime):
        today = now.date()
    else:
        today = now
    age_days = max(0.0, float((today - parsed).days))
    return floor + (1.0 - floor) * (0.5 ** (age_days / half_life_days))


def rerank_by_recency(
    rows: list[tuple],
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
    floor: float = DEFAULT_RECENCY_FLOOR,
    now: dt_date | datetime | None = None,
) -> list[tuple]:
    """Re-rank session search rows using bounded multiplicative recency decay.

    Each row is expected to be
    ``(repo, path, start_line, heading, chunk, date, distance)``.
    When ``half_life_days <= 0``, rows are sorted by ascending cosine distance.
    """
    if half_life_days <= 0:
        return sorted(rows, key=lambda r: float(r[6]))

    def _sort_key(row: tuple) -> tuple[float, float]:
        distance = float(row[6])
        sim = max(0.0, 1.0 - distance)
        weight = compute_recency_weight(
            row[5],
            half_life_days=half_life_days,
            floor=floor,
            now=now,
        )
        return (-(sim * weight), distance)

    return sorted(rows, key=_sort_key)


def search_sessions(
    query: str,
    k: int = 5,
    repo: str | None = None,
    half_life_days: float | None = None,
    no_decay: bool = False,
    floor: float = DEFAULT_RECENCY_FLOOR,
    now: dt_date | datetime | None = None,
    dsn: str | None = None,
    conn=None,
    model=None,
) -> list[tuple]:
    """Search ``session_chunks`` and optionally re-rank with recency decay."""
    effective_half_life = resolve_half_life_days(
        cli_value=half_life_days,
        no_decay=no_decay,
    )
    fetch_k = max(k * 4, 20) if effective_half_life > 0 else k

    embed_model = model if model is not None else get_model()
    q_emb = embed_model.embed([query], prefix="query: ")[0].tolist()

    def _run_query(active_conn) -> list[tuple]:
        with active_conn.cursor() as cur:
            # HNSW cosine distance (<=>)
            if repo:
                cur.execute("""
                    SELECT repo, path, start_line, heading, chunk, date,
                           embedding <=> %s::vector AS distance
                    FROM session_chunks
                    WHERE repo = %s
                    ORDER BY distance
                    LIMIT %s
                """, (str(q_emb), repo, fetch_k))
            else:
                cur.execute("""
                    SELECT repo, path, start_line, heading, chunk, date,
                           embedding <=> %s::vector AS distance
                    FROM session_chunks
                    ORDER BY distance
                    LIMIT %s
                """, (str(q_emb), fetch_k))
            return cur.fetchall()

    if conn is not None:
        rows = _run_query(conn)
    else:
        resolved_dsn = dsn or os.environ.get("POSTGRES_DSN")
        if not resolved_dsn:
            raise RuntimeError("POSTGRES_DSN not set.")
        with psycopg.connect(resolved_dsn) as active_conn:
            rows = _run_query(active_conn)

    ranked = rerank_by_recency(
        rows,
        half_life_days=effective_half_life,
        floor=floor,
        now=now,
    )
    return ranked[:k]


def cmd_search(args):
    load_env()

    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        print("Error: POSTGRES_DSN not set.", file=sys.stderr)
        sys.exit(1)

    query = args.query
    k = args.k
    repo = getattr(args, "repo", None)
    half_life_days = getattr(args, "half_life_days", None)
    no_decay = bool(getattr(args, "no_decay", False))

    results = search_sessions(
        query=query,
        k=k,
        repo=repo,
        half_life_days=half_life_days,
        no_decay=no_decay,
        dsn=dsn,
    )

    # output cap enforcement ~8000 chars
    out = []
    total_chars = 0
    for row in results:
        repo, path, start_line, heading, chunk, date_val = row[:6]
        h = heading if heading else "No heading"
        d = f" [{date_val}]" if date_val else ""
        prefix = f"{repo}/{path}:{start_line} [{h}]{d}"
        item = f"{prefix}\n{chunk}\n"
        if total_chars + len(item) > 8000:
            break
        out.append(item)
        total_chars += len(item)

    print("\n---\n".join(out))

def cmd_backfill_dates(args):
    load_env()

    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        print("Error: POSTGRES_DSN not set.", file=sys.stderr)
        sys.exit(1)

    repo_counts = {}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, repo, date FROM session_chunks WHERE date IS NOT NULL")
            rows = cur.fetchall()
            for row_id, repo, date_val in rows:
                new_date = normalize_stored_date(date_val)
                if new_date != date_val:
                    cur.execute(
                        "UPDATE session_chunks SET date = %s WHERE id = %s",
                        (new_date, row_id)
                    )
                    repo_counts[repo] = repo_counts.get(repo, 0) + 1
        conn.commit()

    if not repo_counts:
        print("No rows changed.")
    else:
        for repo in sorted(repo_counts.keys()):
            print(f"{repo}: {repo_counts[repo]} rows changed")

def main():
    parser = argparse.ArgumentParser(description="Sessions index and search")
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    
    parser_reindex = subparsers.add_parser("reindex")
    parser_reindex.add_argument("--rebuild", action="store_true", help="Force rebuild")
    parser_reindex.add_argument("--force", action="store_true", help="Force rebuild")
    
    parser_search = subparsers.add_parser("search")
    parser_search.add_argument("query", help="Search query")
    parser_search.add_argument("-k", type=int, default=5, help="Number of results")
    parser_search.add_argument(
        "--half-life-days",
        type=float,
        default=None,
        help=(
            f"Recency decay half-life in days (default: {DEFAULT_RECENCY_HALF_LIFE_DAYS}; "
            f"env: {RECENCY_DECAY_ENV}; 0 disables decay)"
        ),
    )
    parser_search.add_argument(
        "--no-decay",
        action="store_true",
        help="Disable recency decay and rank by pure cosine distance",
    )
    
    subparsers.add_parser("backfill-dates")

    args = parser.parse_args()
    try:
        if args.cmd == "reindex":
            cmd_reindex(args)
        elif args.cmd == "search":
            cmd_search(args)
        elif args.cmd == "backfill-dates":
            cmd_backfill_dates(args)
    except psycopg.OperationalError:
        sys.exit("❌ Postgres not reachable — start it first: colima start")

if __name__ == "__main__":
    main()
