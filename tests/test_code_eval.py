import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from unittest.mock import MagicMock
import code_eval
import code_index
from code_eval import (
    parse_golden_line,
    validate_golden_entry,
    load_golden_file,
    check_span_overlap,
    compute_line_iou,
    evaluate_query,
    aggregate_metrics,
    aggregate_negative,
    run_eval,
)


def test_compute_line_iou_direct():
    # Exact match: [10, 20] and [10, 20] -> IoU = 1.0
    assert compute_line_iou(10, 20, 10, 20) == pytest.approx(1.0)

    # Partial overlap: [10, 15] and [13, 20]
    # intersection: [13, 15] = 3 lines
    # union: len(10..15)=6 + len(13..20)=8 - 3 = 11 lines
    # IoU = 3 / 11
    assert compute_line_iou(10, 15, 13, 20) == pytest.approx(3 / 11)

    # No overlap: [10, 15] and [16, 20]
    assert compute_line_iou(10, 15, 16, 20) == 0.0

    # Adjacent boundary (1 line overlap): [10, 15] and [15, 20]
    # intersection: [15, 15] = 1 line
    # union: 6 + 6 - 1 = 11 lines
    assert compute_line_iou(10, 15, 15, 20) == pytest.approx(1 / 11)


def test_span_overlap_edge_cases():
    # Adjacent-but-not-overlapping ranges: hit ends at 10, gold starts at 11 -> no overlap
    assert not check_span_overlap("src/a.py", 1, 10, "src/a.py", 11, 20)

    # Single-line overlap at boundary: hit ends at 10, gold starts at 10 -> overlap
    assert check_span_overlap("src/a.py", 1, 10, "src/a.py", 10, 20)

    # Hit span fully containing gold span: hit [5, 25], gold [10, 20] -> overlap
    assert check_span_overlap("src/a.py", 5, 25, "src/a.py", 10, 20)

    # Gold span fully containing hit span: gold [5, 25], hit [10, 20] -> overlap
    assert check_span_overlap("src/a.py", 10, 20, "src/a.py", 5, 25)

    # Different path: must never count as overlap even if line numbers overlap
    assert not check_span_overlap("src/a.py", 10, 20, "src/b.py", 10, 20)


def test_metric_math_synthetic_perfect_hit():
    # Perfect case: hit at rank 1 with exact match
    entry = {
        "id": "q1",
        "category": "symbol",
        "repo": "ai-router",
        "query": "query 1",
        "expected": [{"path": "src/a.py", "start": 10, "end": 20}],
    }
    hits = [
        {"path": "src/a.py", "start_line": 10, "end_line": 20, "distance": 0.1},
        {"path": "src/b.py", "start_line": 1, "end_line": 5, "distance": 0.5},
    ]
    rec = evaluate_query(entry, hits, k=10)
    assert rec["hit_at_1"] == 1
    assert rec["hit_at_5"] == 1
    assert rec["hit_at_10"] == 1
    assert rec["mrr_10"] == pytest.approx(1.0)
    assert rec["line_iou"] == pytest.approx(1.0)

    metrics = aggregate_metrics([rec])
    assert metrics["n_queries"] == 1
    assert metrics["recall@1"] == 1.0
    assert metrics["recall@5"] == 1.0
    assert metrics["recall@10"] == 1.0
    assert metrics["mrr@10"] == 1.0
    assert metrics["mean_line_iou"] == 1.0


def test_metric_math_synthetic_miss():
    # Miss case: no hit in top 10
    entry = {
        "id": "q2",
        "category": "behavior",
        "repo": "ai-router",
        "query": "query 2",
        "expected": [{"path": "src/target.py", "start": 50, "end": 60}],
    }
    hits = [
        {"path": "src/other.py", "start_line": 1, "end_line": 10, "distance": 0.8}
        for _ in range(10)
    ]
    rec = evaluate_query(entry, hits, k=10)
    assert rec["hit_at_1"] == 0
    assert rec["hit_at_5"] == 0
    assert rec["hit_at_10"] == 0
    assert rec["mrr_10"] == 0.0
    assert rec["line_iou"] == 0.0

    metrics = aggregate_metrics([rec])
    assert metrics["recall@1"] == 0.0
    assert metrics["recall@5"] == 0.0
    assert metrics["recall@10"] == 0.0
    assert metrics["mrr@10"] == 0.0
    assert metrics["mean_line_iou"] == 0.0


def test_metric_math_synthetic_rank3_hit():
    # Rank-3 hit case: hits at rank 1 and 2 miss; hit at rank 3 overlaps [10..15] with [13..20]
    entry = {
        "id": "q3",
        "category": "usage",
        "repo": "ai-router",
        "query": "query 3",
        "expected": [{"path": "src/foo.py", "start": 13, "end": 20}],
    }
    hits = [
        {"path": "src/miss1.py", "start_line": 1, "end_line": 5, "distance": 0.2},
        {"path": "src/miss2.py", "start_line": 1, "end_line": 5, "distance": 0.3},
        {"path": "src/foo.py", "start_line": 10, "end_line": 15, "distance": 0.4},
    ]
    rec = evaluate_query(entry, hits, k=10)
    assert rec["hit_at_1"] == 0
    assert rec["hit_at_5"] == 1
    assert rec["hit_at_10"] == 1
    assert rec["mrr_10"] == pytest.approx(1.0 / 3.0)
    # top-1 did not overlap gold span, so line_iou is 0.0
    assert rec["line_iou"] == 0.0


def test_metric_math_synthetic_negative():
    # Negative case: verified excluded from recall/MRR, top1_similarity computed correctly
    entry = {
        "id": "q_neg",
        "category": "negative",
        "repo": "ai-router",
        "query": "unrelated negative query",
        "expected": [],
    }
    hits = [
        {"path": "src/some.py", "start_line": 1, "end_line": 10, "distance": 0.35},
        {"path": "src/other.py", "start_line": 1, "end_line": 10, "distance": 0.8},
    ]
    rec = evaluate_query(entry, hits, k=10)
    assert rec["category"] == "negative"
    assert rec["top1_similarity"] == pytest.approx(1.0 - 0.35)
    assert "hit_at_1" not in rec

    neg_metrics = aggregate_negative([rec])
    assert neg_metrics["n_queries"] == 1
    assert neg_metrics["top1_similarity"]["min"] == pytest.approx(0.65)
    assert neg_metrics["top1_similarity"]["max"] == pytest.approx(0.65)
    assert neg_metrics["top1_similarity"]["mean"] == pytest.approx(0.65)
    assert neg_metrics["top1_similarity"]["median"] == pytest.approx(0.65)


def test_run_eval_synthetic_integration():
    entries = [
        {
            "id": "q1",
            "category": "symbol",
            "repo": "ai-router",
            "query": "query 1",
            "expected": [{"path": "src/a.py", "start": 10, "end": 20}],
        },
        {
            "id": "q2",
            "category": "negative",
            "repo": "ai-router",
            "query": "negative query",
            "expected": [],
        },
    ]

    def mock_search(query: str, k: int, repo: str | None = None):
        if query == "query 1":
            return [{"path": "src/a.py", "start_line": 10, "end_line": 20, "distance": 0.1}]
        return [{"path": "src/random.py", "start_line": 1, "end_line": 5, "distance": 0.4}]

    results, records = run_eval(entries, mock_search, k=10)
    assert results["overall"]["n_queries"] == 1
    assert results["overall"]["recall@1"] == 1.0
    assert results["by_category"]["symbol"]["recall@1"] == 1.0
    assert results["by_category"]["negative"]["n_queries"] == 1
    assert results["by_category"]["negative"]["top1_similarity"]["mean"] == pytest.approx(0.6)
    assert results["by_repo"]["ai-router"]["recall@1"] == 1.0


def test_parse_golden_line_valid():
    line = (
        '{"id": "sym-001", "repo": "ai-router", "category": "symbol", '
        '"query_lang": "en", "query": "test query", '
        '"expected": [{"path": "src/delegate.py", "start": 10, "end": 20}]}'
    )
    obj = parse_golden_line(line)
    assert obj["id"] == "sym-001"
    assert obj["category"] == "symbol"

    neg_line = (
        '{"id": "neg-001", "repo": "ai-router", "category": "negative", '
        '"query_lang": "en", "query": "neg query", "expected": []}'
    )
    neg_obj = parse_golden_line(neg_line)
    assert neg_obj["category"] == "negative"
    assert neg_obj["expected"] == []


def test_validate_golden_entry_invalid_id():
    with pytest.raises(ValueError, match="Field 'id'"):
        validate_golden_entry({"repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 1, "end": 2}]})
    with pytest.raises(ValueError, match="Field 'id'"):
        validate_golden_entry({"id": "", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 1, "end": 2}]})


def test_validate_golden_entry_invalid_repo():
    with pytest.raises(ValueError, match="Field 'repo'"):
        validate_golden_entry({"id": "1", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 1, "end": 2}]})


def test_validate_golden_entry_invalid_category():
    with pytest.raises(ValueError, match="Field 'category'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "invalid_cat", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 1, "end": 2}]})


def test_validate_golden_entry_invalid_negative():
    with pytest.raises(ValueError, match="Field 'expected'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "negative", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 1, "end": 2}]})


def test_validate_golden_entry_invalid_non_negative_empty_expected():
    with pytest.raises(ValueError, match="Field 'expected'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": []})


def test_validate_golden_entry_invalid_query_lang():
    with pytest.raises(ValueError, match="Field 'query_lang'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "", "query": "q", "expected": [{"path": "a", "start": 1, "end": 2}]})


def test_validate_golden_entry_invalid_query():
    with pytest.raises(ValueError, match="Field 'query'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "", "expected": [{"path": "a", "start": 1, "end": 2}]})


def test_validate_golden_entry_invalid_span_start():
    with pytest.raises(ValueError, match="Field 'expected.start'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 0, "end": 2}]})
    with pytest.raises(ValueError, match="Field 'expected.start'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": -5, "end": 2}]})


def test_validate_golden_entry_invalid_span_end():
    with pytest.raises(ValueError, match="Field 'expected.end'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 1, "end": 0}]})


def test_validate_golden_entry_span_start_greater_than_end():
    with pytest.raises(ValueError, match="Field 'expected.start'"):
        validate_golden_entry({"id": "1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q", "expected": [{"path": "a", "start": 10, "end": 5}]})


def test_load_golden_file_duplicate_id(tmp_path):
    f = tmp_path / "dup.jsonl"
    line1 = '{"id": "dup-1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q1", "expected": [{"path": "a", "start": 1, "end": 2}]}'
    line2 = '{"id": "dup-1", "repo": "ai-router", "category": "symbol", "query_lang": "en", "query": "q2", "expected": [{"path": "b", "start": 1, "end": 2}]}'
    f.write_text(f"{line1}\n{line2}\n")
    with pytest.raises(ValueError, match="Duplicate id 'dup-1'"):
        load_golden_file(f)


def test_fixture_file_well_formed():
    fixture_path = Path(__file__).resolve().parent / "fixtures" / "code_eval_golden_fixture.jsonl"
    assert fixture_path.exists()
    entries = load_golden_file(fixture_path)
    assert len(entries) == 10

    categories = {e["category"] for e in entries}
    assert "symbol" in categories
    assert "behavior" in categories
    assert "usage" in categories
    assert "negative" in categories


# ---------------------------------------------------------------------------
# Phase 1 follow-up: mock-cursor SQL parameter order for search_chunks()
# ---------------------------------------------------------------------------

class _FakeVector:
    def __init__(self, vals):
        self._vals = vals

    def tolist(self):
        return list(self._vals)


def _make_fake_pg(rows=None):
    recorded = []
    cur = MagicMock()
    cur.fetchall.return_value = rows if rows is not None else []
    cur.execute.side_effect = lambda sql, params=None: recorded.append((sql, params))
    cur.__enter__.return_value = cur
    cur.__exit__.return_value = False

    conn = MagicMock()
    conn.cursor.return_value = cur
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    return conn, recorded


@pytest.mark.parametrize(
    "all_repos,repo,path_prefix,k,expected_middle",
    [
        (False, "ai-router", None, 5, ["ai-router"]),
        (False, "ai-router", "src/", 10, ["ai-router", "src/%"]),
        (True, None, None, 7, []),
        (True, None, "src/code_", 3, ["src/code_%"]),
    ],
)
def test_search_chunks_dense_param_order(
    monkeypatch, all_repos, repo, path_prefix, k, expected_middle
):
    emb = [0.1, 0.2, 0.3]
    fake_model = MagicMock()
    fake_model.embed.return_value = [_FakeVector(emb)]
    conn, recorded = _make_fake_pg(
        rows=[(1, "src/a.py", 1, 5, "foo", "def foo(): pass", "ai-router", 0.2)]
    )

    monkeypatch.setenv("POSTGRES_DSN", "postgresql://fake/test")
    monkeypatch.setattr(code_index, "load_env", lambda: None)
    monkeypatch.setattr(code_index, "get_model", lambda: fake_model)
    monkeypatch.setattr(code_index.psycopg, "connect", lambda dsn: conn)

    hits = code_index.search_chunks(
        query="find foo",
        k=k,
        repo=repo,
        all_repos=all_repos,
        path_prefix=path_prefix,
        mode="dense",
    )
    assert len(hits) == 1
    assert hits[0]["distance"] == pytest.approx(0.2)
    assert len(recorded) == 1

    sql, params = recorded[0]
    assert sql.count("%s") == len(params)
    # The SELECT distance placeholder precedes WHERE filters and LIMIT.
    assert params[0] == str(emb)
    assert params[1:-1] == expected_middle
    assert params[-1] == k
    assert sql.index("embedding <=> %s::vector") < sql.index("LIMIT %s")
    if not all_repos:
        assert sql.index("embedding <=> %s::vector") < sql.index("repo = %s")
    if path_prefix:
        assert sql.index("embedding <=> %s::vector") < sql.index("path LIKE %s")


def test_search_chunks_invalid_mode_raises():
    with pytest.raises(ValueError, match="Unknown search mode"):
        code_index.search_chunks(query="foo", k=5, mode="bogus")


# ---------------------------------------------------------------------------
# Phase 2: identifier expansion, lexical FTS, RRF fusion, schema idempotency
# ---------------------------------------------------------------------------

def test_expand_identifiers_edge_cases():
    assert code_index.expand_identifiers("") == ""
    assert code_index.expand_identifiers("   ") == ""

    camel = code_index.expand_identifiers("searchChunksByRepo")
    for tok in ("searchChunksByRepo", "search", "Chunks", "By", "Repo"):
        assert tok in camel.split()

    acronym = code_index.expand_identifiers("parseHTTPResponse")
    for tok in ("parseHTTPResponse", "parse", "HTTP", "Response"):
        assert tok in acronym.split()

    snake = code_index.expand_identifiers("check_budget_cap")
    for tok in ("check_budget_cap", "check", "budget", "cap"):
        assert tok in snake.split()

    dotted = code_index.expand_identifiers("src.code_index.search_chunks")
    for tok in ("src.code_index.search_chunks", "src", "code_index", "code", "index", "search_chunks", "search", "chunks"):
        assert tok in dotted.split()

    kebab = code_index.expand_identifiers("ai-router/ns::getValue")
    for tok in ("ai-router/ns::getValue", "ai", "router", "ns", "getValue", "get", "Value"):
        assert tok in kebab.split()

    # Non-ASCII / Persian preserved cleanly
    persian = code_index.expand_identifiers("سقف بودجه budgetCap")
    assert "سقف" in persian.split()
    assert "بودجه" in persian.split()
    assert "budgetCap" in persian.split()
    assert "budget" in persian.split()


def test_build_lexical_tsquery_sanitizes_and_deduplicates():
    assert code_index._build_lexical_tsquery("") == ""
    assert code_index._build_lexical_tsquery("!@#$%&*()") == ""

    tsq = code_index._build_lexical_tsquery("foo_bar & (baz!) foo.bar")
    parts = tsq.split(" | ")
    assert "foo_bar" in parts
    assert "foo" in parts
    assert "bar" in parts
    assert "baz" in parts
    # Deduplicated
    assert len(parts) == len(set(parts))
    # No unsafe operators leaked into tokens
    for p in parts:
        assert "&" not in p and "!" not in p and "(" not in p and ")" not in p


def test_rrf_fuse_math_and_tie_breaking():
    dense = [
        {"id": 1, "path": "a.py", "start_line": 1, "end_line": 5, "distance": 0.1},
        {"id": 2, "path": "b.py", "start_line": 1, "end_line": 5, "distance": 0.2},
    ]
    lexical = [
        {"id": 2, "path": "b.py", "start_line": 1, "end_line": 5, "distance": None, "lex_score": 0.9},
        {"id": 3, "path": "c.py", "start_line": 1, "end_line": 5, "distance": None, "lex_score": 0.5},
    ]

    fused = code_index.rrf_fuse([dense, lexical], k=60, limit=3)
    assert [h["id"] for h in fused] == [2, 1, 3]
    assert fused[0]["rrf_score"] == pytest.approx(1 / 62 + 1 / 61)
    assert fused[0]["distance"] == pytest.approx(0.2)
    assert fused[1]["rrf_score"] == pytest.approx(1 / 61)
    assert fused[2]["rrf_score"] == pytest.approx(1 / 62)
    assert fused[2]["distance"] is None

    # Distance preserved when lexical leg appears first
    fused_rev = code_index.rrf_fuse([lexical, dense], k=60)
    by_id = {h["id"]: h for h in fused_rev}
    assert by_id[2]["distance"] == pytest.approx(0.2)
    assert by_id[1]["distance"] == pytest.approx(0.1)

    # Exact tie-breaking is deterministic
    tied_a = [{"id": 20, "path": "z.py", "start_line": 1, "end_line": 2, "distance": 0.3}]
    tied_b = [{"id": 10, "path": "a.py", "start_line": 1, "end_line": 2, "distance": 0.3}]
    tied_fused = code_index.rrf_fuse([tied_a, tied_b], k=60)
    assert [h["id"] for h in tied_fused] == [10, 20]

    # Limit truncates cleanly
    assert len(code_index.rrf_fuse([dense, lexical], k=60, limit=1)) == 1


@pytest.mark.parametrize(
    "all_repos,repo,path_prefix,k,expected_middle",
    [
        (False, "ai-router", None, 5, ["ai-router"]),
        (False, "ai-router", "src/", 10, ["ai-router", "src/%"]),
        (True, None, None, 7, []),
        (True, None, "src/code_", 3, ["src/code_%"]),
    ],
)
def test_search_chunks_lexical_param_order(
    monkeypatch, all_repos, repo, path_prefix, k, expected_middle
):
    conn, recorded = _make_fake_pg(
        rows=[(9, "src/b.py", 10, 20, "bar_fn", "def bar_fn(): pass", "ai-router", 0.75)]
    )
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://fake/test")
    monkeypatch.setattr(code_index, "load_env", lambda: None)
    monkeypatch.setattr(code_index.psycopg, "connect", lambda dsn: conn)

    hits = code_index.search_chunks_lexical(
        query="bar_fn",
        k=k,
        repo=repo,
        all_repos=all_repos,
        path_prefix=path_prefix,
    )
    assert len(hits) == 1
    assert hits[0]["distance"] is None
    assert hits[0]["lex_score"] == pytest.approx(0.75)
    assert len(recorded) == 1

    sql, params = recorded[0]
    assert sql.count("%s") == len(params)
    assert "to_tsquery('simple', %s)" in sql
    assert "search_tsv @@ q.tsq" in sql
    assert params[0] == "bar_fn | bar | fn"
    assert params[1:-1] == expected_middle
    assert params[-1] == k


def test_search_chunks_lexical_empty_query_skips_db(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("DB should not be called for empty tsquery")

    monkeypatch.setattr(code_index.psycopg, "connect", _boom)
    assert code_index.search_chunks_lexical("!!! ???", k=5) == []


def test_search_chunks_hybrid_fuses_top_50(monkeypatch):
    calls = []

    def fake_dense(query, k, repo=None, all_repos=False, path_prefix=None, graph=False, mode="dense"):
        calls.append(("dense", k, repo, all_repos, path_prefix))
        return [
            {"id": 1, "path": "a.py", "start_line": 1, "end_line": 5, "symbol": "a", "chunk": "", "repo": "ai-router", "distance": 0.1},
            {"id": 2, "path": "b.py", "start_line": 1, "end_line": 5, "symbol": "b", "chunk": "", "repo": "ai-router", "distance": 0.2},
        ]

    def fake_lexical(query, k, repo=None, all_repos=False, path_prefix=None):
        calls.append(("lexical", k, repo, all_repos, path_prefix))
        return [
            {"id": 2, "path": "b.py", "start_line": 1, "end_line": 5, "symbol": "b", "chunk": "", "repo": "ai-router", "distance": None, "lex_score": 0.8},
        ]

    monkeypatch.setattr(code_index, "search_chunks", fake_dense)
    monkeypatch.setattr(code_index, "search_chunks_lexical", fake_lexical)

    hits = code_index.search_chunks_hybrid("query", k=5, repo="ai-router", path_prefix="src/")
    assert calls == [
        ("dense", 50, "ai-router", False, "src/"),
        ("lexical", 50, "ai-router", False, "src/"),
    ]
    # id=2 appears in both legs so RRF promotes it to rank 1
    assert [h["id"] for h in hits] == [2, 1]


def test_init_db_ddl_idempotent():
    conn, recorded = _make_fake_pg()
    code_index.init_db(conn)
    sqls = [sql for sql, _ in recorded]
    assert any("ADD COLUMN IF NOT EXISTS search_tsv tsvector" in s for s in sqls)
    assert any("CREATE INDEX IF NOT EXISTS code_chunks_search_tsv_idx" in s and "using gin" in s.lower() for s in sqls)
    conn.commit.assert_called_once()


def test_code_eval_variants_and_negative_none_distance():
    assert set(code_eval.VARIANTS.keys()) == {"dense", "lexical", "hybrid"}
    assert code_eval.VARIANTS["dense"] is code_index.search_chunks
    assert code_eval.VARIANTS["lexical"] is code_index.search_chunks_lexical
    assert code_eval.VARIANTS["hybrid"] is code_index.search_chunks_hybrid

    neg_entry = {
        "id": "neg-lex",
        "category": "negative",
        "repo": "ai-router",
        "query": "nonexistent feature",
        "expected": [],
    }
    rec = code_eval.evaluate_query(
        neg_entry,
        [{"path": "src/a.py", "start_line": 1, "end_line": 5, "distance": None, "lex_score": 0.4}],
    )
    assert rec["top1_similarity"] == 0.0
