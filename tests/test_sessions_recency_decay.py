from datetime import date, datetime, timezone
from pathlib import Path
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import sessions_index as si  # noqa: E402


NOW = date(2026, 12, 30)


def _row(name: str, date_val, distance: float, repo: str = "demo") -> tuple:
    return (repo, f"{name}.md", 1, f"## {name}", f"content {name}", date_val, distance)


def test_resolve_half_life_days_precedence(monkeypatch, capsys):
    monkeypatch.delenv(si.RECENCY_DECAY_ENV, raising=False)
    assert si.resolve_half_life_days() == si.DEFAULT_RECENCY_HALF_LIFE_DAYS

    monkeypatch.setenv(si.RECENCY_DECAY_ENV, "45")
    assert si.resolve_half_life_days() == 45.0

    # CLI overrides env
    assert si.resolve_half_life_days(cli_value=30.0) == 30.0
    assert si.resolve_half_life_days(cli_value=0.0) == 0.0
    assert si.resolve_half_life_days(cli_value=-10.0) == 0.0

    # --no-decay overrides CLI and env
    assert si.resolve_half_life_days(cli_value=30.0, no_decay=True) == 0.0

    # Invalid env falls back to default with stderr warning
    monkeypatch.setenv(si.RECENCY_DECAY_ENV, "not-a-number")
    assert si.resolve_half_life_days() == si.DEFAULT_RECENCY_HALF_LIFE_DAYS
    assert si.RECENCY_DECAY_ENV in capsys.readouterr().err

    # Non-positive env disables decay
    monkeypatch.setenv(si.RECENCY_DECAY_ENV, "0")
    assert si.resolve_half_life_days() == 0.0


def test_compute_recency_weight_values():
    # Today -> 1.0
    assert si.compute_recency_weight("2026-12-30", half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(1.0)
    # Exactly one half-life ago -> 0.5 + 0.5 * 0.5 = 0.75
    assert si.compute_recency_weight("2026-10-01", half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(0.75)
    # Very old -> approaches floor (0.5), never drops below floor
    very_old = si.compute_recency_weight("2000-01-01", half_life_days=90.0, floor=0.5, now=NOW)
    assert very_old >= 0.5
    assert very_old == pytest.approx(0.5, abs=1e-6)
    # Future date clamped to age 0 -> 1.0
    assert si.compute_recency_weight("2027-06-15", half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(1.0)
    # Missing / malformed date -> neutral midpoint fallback (0.75)
    assert si.compute_recency_weight(None, half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(0.75)
    assert si.compute_recency_weight("not-a-date", half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(0.75)
    assert si.compute_recency_weight("2026-99-99", half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(0.75)
    assert si.compute_recency_weight("", half_life_days=90.0, floor=0.5, now=NOW) == pytest.approx(0.75)
    # YYYY-MM format parses cleanly as first of month
    ym_weight = si.compute_recency_weight("2026-12", half_life_days=90.0, floor=0.5, now=NOW)
    assert 0.85 < ym_weight < 1.0
    # datetime input for now also works
    now_dt = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    assert si.compute_recency_weight("2026-12-30", now=now_dt) == pytest.approx(1.0)
    # Disabled decay -> 1.0 regardless of age or date validity
    assert si.compute_recency_weight("2000-01-01", half_life_days=0.0, now=NOW) == 1.0
    assert si.compute_recency_weight(None, half_life_days=0.0, now=NOW) == 1.0


def test_recent_outranks_equally_similar_stale():
    stale = _row("stale", "2025-01-01", 0.2)
    recent = _row("recent", "2026-12-29", 0.2)
    ranked = si.rerank_by_recency([stale, recent], half_life_days=90.0, floor=0.5, now=NOW)
    assert [r[1] for r in ranked] == ["recent.md", "stale.md"]


def test_high_similarity_old_outranks_low_similarity_recent():
    # Old chunk: sim = 0.90, weight ~ 0.50 -> score ~ 0.45
    old_exact = _row("old_exact", "2020-01-01", 0.10)
    # Recent chunk: sim = 0.30, weight = 1.00 -> score = 0.30
    recent_weak = _row("recent_weak", "2026-12-30", 0.70)
    ranked = si.rerank_by_recency([recent_weak, old_exact], half_life_days=90.0, floor=0.5, now=NOW)
    assert [r[1] for r in ranked] == ["old_exact.md", "recent_weak.md"]


def test_bad_and_future_dates_handled_safely():
    rows = [
        _row("missing", None, 0.2),
        _row("garbage", "bad-date", 0.2),
        _row("future", "2030-01-01", 0.2),
        _row("old", "2022-01-01", 0.2),
    ]
    ranked = si.rerank_by_recency(rows, half_life_days=90.0, floor=0.5, now=NOW)
    names = [r[1] for r in ranked]
    assert names[0] == "future.md"
    assert names[-1] == "old.md"
    assert set(names[1:3]) == {"missing.md", "garbage.md"}


def test_zero_half_life_preserves_pure_cosine_order():
    old_best = _row("old_best", "2020-01-01", 0.10)
    recent_mid = _row("recent_mid", "2026-12-30", 0.25)
    mid_worst = _row("mid_worst", "2026-06-01", 0.40)
    ranked = si.rerank_by_recency([mid_worst, recent_mid, old_best], half_life_days=0.0, now=NOW)
    assert [r[1] for r in ranked] == ["old_best.md", "recent_mid.md", "mid_worst.md"]


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, rows):
        self.cur = _FakeCursor(rows)

    def cursor(self):
        return self.cur


def _fake_model():
    m = MagicMock()
    m.embed.return_value = [np.array([0.1, 0.2, 0.3], dtype=np.float32)]
    return m


def test_search_sessions_overfetches_reranks_and_slices():
    rows = [
        _row("stale_slightly_closer", "2024-01-01", 0.18),
        _row("recent_match", "2026-12-29", 0.20),
        _row("mid_match", "2026-11-01", 0.22),
    ]
    conn = _FakeConn(rows)
    res = si.search_sessions(
        query="test query",
        k=2,
        repo="demo",
        half_life_days=90.0,
        now=NOW,
        conn=conn,
        model=_fake_model(),
    )
    assert len(res) == 2
    assert [r[1] for r in res] == ["recent_match.md", "mid_match.md"]

    sql, params = conn.cur.calls[0]
    assert "embedding <=> %s::vector AS distance" in sql
    assert "WHERE repo = %s" in sql
    assert params[1] == "demo"
    # Over-fetch limit for k=2 -> max(2 * 4, 20) == 20
    assert params[2] == 20


def test_search_sessions_no_decay_uses_exact_k():
    rows = [
        _row("stale_closest", "2024-01-01", 0.18),
        _row("recent_match", "2026-12-29", 0.20),
    ]
    conn = _FakeConn(rows)
    res = si.search_sessions(
        query="test query",
        k=2,
        no_decay=True,
        now=NOW,
        conn=conn,
        model=_fake_model(),
    )
    assert [r[1] for r in res] == ["stale_closest.md", "recent_match.md"]
    sql, params = conn.cur.calls[0]
    assert "WHERE repo = %s" not in sql
    assert params[1] == 2


def test_cmd_search_wires_flags_and_formats_output(monkeypatch, capsys):
    captured = {}

    def _fake_search_sessions(**kwargs):
        captured.update(kwargs)
        return [_row("recent", "2026-12-29", 0.15)]

    monkeypatch.setattr(si, "load_env", lambda: None)
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://fake/test")
    monkeypatch.setattr(si, "search_sessions", _fake_search_sessions)

    class Args:
        query = "hello"
        k = 3
        repo = "ai-router"
        half_life_days = 60.0
        no_decay = False

    si.cmd_search(Args())
    assert captured["query"] == "hello"
    assert captured["k"] == 3
    assert captured["repo"] == "ai-router"
    assert captured["half_life_days"] == 60.0
    assert captured["no_decay"] is False
    out = capsys.readouterr().out
    assert "demo/recent.md:1 [## recent] [2026-12-29]" in out
    assert "content recent" in out
