import json
import re
import shutil
import subprocess
import sys
import time
import warnings
from pathlib import Path

import pytest

# Match existing tests/ sys.path conventions
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

try:
    import delegate  # noqa: E402
except ImportError:
    from src import delegate  # noqa: E402


_SAMPLE_AGY_MODELS_STDOUT = """Fetching available models...
gemini-3.7-flash-high\tGemini 3.7 Flash (High)
gemini-3.7-flash-medium\tGemini 3.7 Flash (Medium)
gemini-3.7-flash-low\tGemini 3.7 Flash (Low)
gemini-3.6-flash-high\tGemini 3.6 Flash (High)
gemini-3.6-flash-medium\tGemini 3.6 Flash (Medium)
gemini-3.6-flash-low\tGemini 3.6 Flash (Low)
gemini-3.1-pro-high\tGemini 3.1 Pro (High)
gemini-3.1-pro-low\tGemini 3.1 Pro (Low)
claude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)
claude-opus-4-6-thinking\tClaude Opus 4.6 (Thinking)
gpt-oss-120b-medium\tGPT-OSS 120B (Medium)
"""


_SAMPLE_AGY_MODELS_SPACE_PADDED_STDOUT = (
    "\rFetching available models...\r⠋ Loading\r"
    "gemini-4-neon-high            Gemini 4 Neon (High)\n"
    "gemini-helium-medium          Gemini Helium (Medium)\n"
    "gemini-4-hydrogen-low         Gemini 4 Hydrogen (Low)\n"
    "gemini-pro-orchestrator-neon  Gemini Pro Orchestrator (Neon)\n"
    "claude-sonnet-5-5-medium      Claude Sonnet 5.5 (Medium)\n"
)


def test_parse_agy_models_stdout():
    ids = set(delegate.parse_agy_models(_SAMPLE_AGY_MODELS_STDOUT))
    assert ids == {
        "gemini-3.7-flash-high", "gemini-3.7-flash-medium", "gemini-3.7-flash-low",
        "gemini-3.6-flash-high", "gemini-3.6-flash-medium", "gemini-3.6-flash-low",
        "gemini-3.1-pro-high", "gemini-3.1-pro-low",
        "claude-sonnet-4-6", "claude-opus-4-6-thinking", "gpt-oss-120b-medium",
    }
    assert "Fetching" not in "".join(ids)


def test_parse_agy_models_space_padded_with_spinner():
    ids = set(delegate.parse_agy_models(_SAMPLE_AGY_MODELS_SPACE_PADDED_STDOUT))
    assert ids == {
        "gemini-4-neon-high",
        "gemini-helium-medium",
        "gemini-4-hydrogen-low",
        "gemini-pro-orchestrator-neon",
        "claude-sonnet-5-5-medium",
    }


def test_registry_keys_match_shape():
    valid_patterns = [
        r"minimax",
        r"flash",
        r"pro",
        r"grok",
        r"grok-4\.5",
        r"gemini-3\.\d+-(flash|pro)-(xhigh|high|medium|low)",
        r"gemini-(?:4-)?(neon|carbon|helium|hydrogen)-(xhigh|high|medium|low)",
        r"gemini-pro-orchestrator(?:-[\w-]+)?",
        r"claude-[\w-]+",
        r"gpt-oss-[\w-]+",
    ]
    combined_pattern = re.compile("^(?:" + "|".join(valid_patterns) + ")$")

    mismatched = [k for k in delegate.MODELS if not combined_pattern.fullmatch(k)]
    assert not mismatched, f"Keys do not match expected shape: {mismatched}"


@pytest.mark.skipif(shutil.which("agy") is None, reason="agy CLI not installed/offline")
def test_live_channel_agy_models(monkeypatch):
    # resolve_model() registers a served-but-unregistered id, so keep that
    # mutation inside this test.
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    r = subprocess.run(["agy", "models"], capture_output=True, text=True, check=False)
    assert r.returncode == 0, f"agy models failed: {r.stderr}"
    served_agy = set(delegate.parse_agy_models(r.stdout))
    registered_agy = {k for k, v in delegate.MODELS.items() if v["provider"] == "agy_cli"}
    # Owner decree 2026-09-03 (see delegate.py): the static MODELS table is a
    # pricing/floor table, not the source of truth for "which generation is
    # current". A live id the static table predates is the DESIGNED state, not
    # drift -- register_agy_model() picks it up on first use -- so it is
    # neither asserted nor warned about here; warning on it would fire on every
    # release Google ships, which is noise that trains the eye to ignore it.
    # The real promise, and what stays a hard assertion, is the README's: every
    # id the channel prints is routable by that exact name. That catches what
    # the old served-subset-of-registry assert stood in for -- an id whose shape
    # resolve_model() cannot recognise (a new family, a renamed effort suffix).
    for mid in sorted(served_agy):
        assert delegate.resolve_model(mid) == mid, f"live-served id not routable by name: {mid}"
    retired = getattr(delegate, "RETIRED_AGY_MODELS", set())
    extra = registered_agy - served_agy - retired
    if extra:
        warnings.warn(f"MODELS registers agy ids the live CLI no longer serves (registry deletion is an architect decision, not asserted here): {sorted(extra)}")


def test_newest_wins_by_numeric_version(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    monkeypatch.setattr(delegate, "agy_served_models", lambda *a, **kw: ["gemini-3.9-flash-high", "gemini-3.10-flash-high"])
    assert delegate.latest_agy_model("flash", "high") == "gemini-3.10-flash-high"


def test_family_effort_selectivity(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    catalog = ["gemini-3.10-flash-high", "gemini-3.11-flash-low", "gemini-3.2-pro-high"]
    monkeypatch.setattr(delegate, "agy_served_models", lambda *a, **kw: catalog)
    assert delegate.latest_agy_model("flash", "low") == "gemini-3.11-flash-low"
    assert delegate.latest_agy_model("pro", "high") == "gemini-3.2-pro-high"


def test_register_agy_model(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    new_id = "gemini-9.9-flash-high"
    assert new_id not in delegate.MODELS

    returned_id = delegate.register_agy_model(new_id)
    assert returned_id == new_id
    assert new_id in delegate.MODELS
    spec = delegate.MODELS[new_id]
    assert spec["provider"] == "agy_cli"
    assert spec["cin"] == 0.0
    assert spec["cout"] == 0.0
    assert spec["quota_channel"] == delegate.agy_quota_channel(new_id)

    # Check idempotence
    spec_id = id(spec)
    delegate.register_agy_model(new_id)
    assert id(delegate.MODELS[new_id]) == spec_id


def test_agy_served_models_cache_behavior(monkeypatch, tmp_path):
    cache_file = tmp_path / "agy_models.json"
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)

    # 1. Fresh cache: returns cached list without spawning subprocess
    cache_file.write_text(json.dumps({"fetched_at": time.time(), "models": ["cached-model"]}))
    def fail_if_called(*a, **kw):
        raise AssertionError("subprocess.run should not be called when cache is fresh")
    monkeypatch.setattr(subprocess, "run", fail_if_called)
    assert delegate.agy_served_models() == ["cached-model"]

    # 2. Stale cache: refetches and updates cache
    stale_time = time.time() - delegate.AGY_CATALOG_TTL_S - 10
    cache_file.write_text(json.dumps({"fetched_at": stale_time, "models": ["old-model"]}))

    class FakeResult:
        returncode = 0
        stdout = "gemini-3.9-flash-high\tFake Model"

    def fake_run(*a, **kw):
        return FakeResult()
    monkeypatch.setattr(subprocess, "run", fake_run)

    fresh_models = delegate.agy_served_models()
    assert fresh_models == ["gemini-3.9-flash-high"]
    new_cache = json.loads(cache_file.read_text())
    assert new_cache["models"] == ["gemini-3.9-flash-high"]
    assert new_cache["fetched_at"] > stale_time

    # 3. Subprocess fails: returns stale cache
    cache_file.write_text(json.dumps({"fetched_at": stale_time, "models": ["fallback-model"]}))
    def failing_run(*a, **kw):
        raise OSError("simulate subprocess failure")
    monkeypatch.setattr(subprocess, "run", failing_run)

    assert delegate.agy_served_models() == ["fallback-model"]


def test_latest_agy_model_fallback_to_static(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    monkeypatch.setattr(delegate, "agy_served_models", lambda *a, **kw: [])
    # Should fall back to static catalog (delegate.MODELS)
    # The newest static 'pro' 'high' is gemini-3.1-pro-high
    assert delegate.latest_agy_model("pro", "high") == "gemini-3.1-pro-high"


def test_resolve_model_live_and_missing(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    fake_catalog = ["gemini-3.9-flash-high"]
    monkeypatch.setattr(delegate, "agy_served_models", lambda *a, **kw: fake_catalog)

    # Resolves successfully and registers
    assert delegate.resolve_model("gemini-3.9-flash-high") == "gemini-3.9-flash-high"
    assert "gemini-3.9-flash-high" in delegate.MODELS

    # Fails for unknown model
    with pytest.raises(ValueError, match="unknown model"):
        delegate.resolve_model("gemini-3.10-flash-high")


def test_agy_served_models_one_subprocess_per_process(monkeypatch, tmp_path):
    # T-944: two consecutive resolutions against a cold cache must shell out
    # to `agy models` exactly once -- the second call is served from the
    # in-process memo, not a second subprocess.
    cache_file = tmp_path / "agy_models.json"
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)
    monkeypatch.setattr(delegate.agy_served_models, "_memo",
                         {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None},
                         raising=False)

    call_count = {"n": 0}

    class FakeResult:
        returncode = 0
        stdout = "gemini-3.9-flash-high\tFake Model\n"

    def counting_run(*a, **kw):
        call_count["n"] += 1
        return FakeResult()

    monkeypatch.setattr(subprocess, "run", counting_run)

    first = delegate.agy_served_models()
    second = delegate.agy_served_models()

    assert first == ["gemini-3.9-flash-high"]
    assert second == ["gemini-3.9-flash-high"]
    assert call_count["n"] == 1, f"expected exactly one ['agy', 'models'] subprocess call, got {call_count['n']}"


def test_agy_catalog_write_failure_falls_back_without_raising(monkeypatch, tmp_path):
    # T-944: a failed atomic write (temp file + os.replace) must never raise
    # and must never leave a corrupt/partial cache file or a stray temp file
    # behind -- resolution still succeeds off the freshly-fetched, in-memory
    # value even though persistence to disk failed.
    cache_file = tmp_path / "agy_models.json"
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)
    monkeypatch.setattr(delegate.agy_served_models, "_memo",
                         {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None},
                         raising=False)

    class FakeResult:
        returncode = 0
        stdout = "gemini-3.9-flash-high\tFake Model\n"

    def fake_run(*a, **kw):
        return FakeResult()

    monkeypatch.setattr(subprocess, "run", fake_run)

    def failing_replace(*a, **kw):
        raise OSError("simulated failure")

    monkeypatch.setattr(delegate.os, "replace", failing_replace)

    result = delegate.agy_served_models()

    assert result == ["gemini-3.9-flash-high"]
    assert not cache_file.exists(), "a failed os.replace must never leave a partial cache file in place"
    leftover_tmp = list(tmp_path.glob(".agy-catalog-*.tmp"))
    assert leftover_tmp == [], f"leftover temp file(s) after failed write: {leftover_tmp}"


def test_router_default_absent_creates_file_and_returns_defaults(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(delegate, "DATA_DIR", data_dir)
    defaults_file = data_dir / "router_defaults.json"
    assert not defaults_file.exists()

    assert delegate.router_default("worker") == "gemini-helium-medium"
    assert delegate.router_default("agent") == "gemini-helium-medium"
    assert delegate.router_default("research") == "gemini-hydrogen-low"

    assert defaults_file.exists()
    content = json.loads(defaults_file.read_text())
    assert content == {
        "worker_model": "gemini-helium-medium",
        "agent_model": "gemini-helium-medium",
        "research_model": "gemini-hydrogen-low",
    }


def test_router_default_corrupt_or_wrong_shape_falls_back(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(delegate, "DATA_DIR", data_dir)
    defaults_file = data_dir / "router_defaults.json"

    # Corrupt JSON
    defaults_file.write_text("{corrupt json")
    assert delegate.router_default("worker") == "gemini-helium-medium"
    assert delegate.router_default("agent") == "gemini-helium-medium"
    assert delegate.router_default("research") == "gemini-hydrogen-low"

    # Wrong shape: array
    defaults_file.write_text("[]")
    assert delegate.router_default("worker") == "gemini-helium-medium"

    # Wrong shape: non-dict primitive
    defaults_file.write_text('"invalid"')
    assert delegate.router_default("worker") == "gemini-helium-medium"

    # Wrong value type
    defaults_file.write_text(json.dumps({"worker_model": 123}))
    assert delegate.router_default("worker") == "gemini-helium-medium"

    # Missing key
    defaults_file.write_text(json.dumps({"other_key": "val"}))
    assert delegate.router_default("worker") == "gemini-helium-medium"


def test_worker_mcp_and_agent_default_resolve_to_gemini4_defaults(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    sys.path.insert(0, str(Path(__file__).parent.parent / "mcp"))
    import server

    expected_worker = delegate.latest_agy_model("helium", "medium")
    assert "helium" in expected_worker

    # 1. Agent-mode default resolves to newest helium-medium
    agent_default = delegate.resolve_model(delegate.router_default("agent"))
    assert agent_default == expected_worker

    # 2. Worker MCP handler when model argument is omitted resolves to newest helium-medium
    worker_calls = []

    def fake_worker_delegate(prompt, model, *args, **kwargs):
        worker_calls.append(model)
        return "summary"

    monkeypatch.setattr(delegate, "worker_delegate", fake_worker_delegate)
    server.handle_delegate_worker({"prompt": "test prompt", "workdir": "/tmp"})
    assert worker_calls == [expected_worker]


def test_legacy_alias_fallback_on_gemini4_only_catalog(monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    gemini4_catalog = [
        "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low",
        "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low",
        "gemini-helium-medium", "gemini-helium-high", "gemini-helium-low",
        "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high",
    ]
    monkeypatch.setattr(delegate, "agy_served_models", lambda *a, **kw: gemini4_catalog)

    assert delegate.resolve_model("gemini-flash") == "gemini-helium-medium"
    assert delegate.resolve_model("agy") == "gemini-4-neon-high"


def _parse_version(version_str: str | None) -> tuple[int, ...]:
    if not version_str:
        return (0,)
    return tuple(int(p) for p in version_str.split("."))


def assert_catalog_drift_free(catalog: list[str], resolved_aliases: dict[str, str] | None = None):
    """Assert that a model catalog does not drift ahead of alias resolution or leave models orphaned.

    1. Every FAMILY_ALIASES entry whose target family (or legacy fallback) is served by
       the catalog resolves to an id that exists in the catalog.
    2. Every static MODELS entry matching AGY_GEMINI_ID_RE for a family served by the
       catalog still exists in the catalog, or is explicitly listed in RETIRED_AGY_MODELS.
    3. No catalog id matching AGY_GEMINI_ID_RE for a routed family (flash, pro) is newer
       than what the family alias resolves to (the real drift case).
    """
    catalog_set = set(catalog)
    catalog_families = {
        m.group(2)
        for cid in catalog
        if (m := delegate.AGY_GEMINI_ID_RE.match(cid))
    }

    # 1. Relevant FAMILY_ALIASES entries resolve to an id that exists in the catalog
    if resolved_aliases is None:
        resolved_aliases = {
            alias: delegate.resolve_model(alias)
            for alias, (fam, _eff) in delegate.FAMILY_ALIASES.items()
            if fam in catalog_families or any(
                fb_fam in catalog_families
                for fb_fam, _ in getattr(delegate, "_LEGACY_FAMILY_FALLBACKS", {}).get(fam, ())
            )
        }
    for alias, resolved in resolved_aliases.items():
        if alias not in delegate.FAMILY_ALIASES:
            continue
        fam, _eff = delegate.FAMILY_ALIASES[alias]
        if fam not in catalog_families and not any(
            fb_fam in catalog_families
            for fb_fam, _ in getattr(delegate, "_LEGACY_FAMILY_FALLBACKS", {}).get(fam, ())
        ):
            continue
        assert resolved in catalog_set, (
            f"FAMILY_ALIASES[{alias!r}] resolves to {resolved!r}, which does not exist in the catalog"
        )

    # 2. Static MODELS entries matching AGY_GEMINI_ID_RE for families served by the catalog
    # still exist in the catalog, or are explicitly listed in RETIRED_AGY_MODELS.
    retired = getattr(delegate, "RETIRED_AGY_MODELS", set())
    for model_id in delegate.MODELS:
        m = delegate.AGY_GEMINI_ID_RE.match(model_id)
        if m and m.group(2) in catalog_families:
            assert model_id in catalog_set or model_id in retired, (
                f"Static MODELS entry {model_id!r} not found in catalog and not listed in RETIRED_AGY_MODELS"
            )

    # 3. No catalog id matching AGY_GEMINI_ID_RE for a routed family (flash, pro) is newer
    # than what the family alias resolves to.
    for cat_id in catalog:
        m = delegate.AGY_GEMINI_ID_RE.match(cat_id)
        if not m:
            continue
        cat_ver = _parse_version(m.group(1))
        family, effort = m.group(2), m.group(3)
        if family not in ("flash", "pro"):
            continue

        matching_aliases = sorted(
            [alias for alias, (f, e) in delegate.FAMILY_ALIASES.items() if f == family and e == effort],
            key=lambda a: (0 if a.startswith("gemini-") else 1, a),
        )
        assert matching_aliases, f"No family alias routes ({family}, {effort}) for catalog model {cat_id!r}"

        for alias in matching_aliases:
            if alias not in resolved_aliases:
                continue
            resolved = resolved_aliases[alias]
            res_m = delegate.AGY_GEMINI_ID_RE.match(resolved)
            assert res_m, f"Alias {alias!r} resolved to non-gemini id {resolved!r}"
            res_ver = _parse_version(res_m.group(1))
            assert cat_ver <= res_ver, (
                f"Model catalog drift detected: catalog id '{cat_id}' is newer than what "
                f"alias '{alias}' resolves to ('{resolved}')"
            )


# Frozen snapshot in the same shape as the real `<vault>/data/agy_models.json`
# cache file. Checked into the repo so this test never touches the real vault
# and stays green on a laptop where the vault does not exist.
_FROZEN_CACHED_CATALOG = {
    "fetched_at": 1789214096.765909,
    "models": [
        "gemini-3.8-flash-high",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
        "gemini-3.7-flash-high",
        "gemini-3.7-flash-medium",
        "gemini-3.7-flash-low",
        "gemini-3.6-flash-high",
        "gemini-3.6-flash-medium",
        "gemini-3.6-flash-low",
        "gemini-3.1-pro-high",
        "gemini-3.1-pro-low",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "gpt-oss-120b-medium",
    ],
}


def test_model_catalog_drift_free_on_cached_catalog(tmp_path, monkeypatch):
    """DoD 1: compares sets, not strings. Using a catalog fixture shaped exactly
    like the real cached-catalog file (never the real vault path itself, per
    DoD 2), asserts no drift, all aliases resolve to catalog models, and static
    entries are accounted for.
    """
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    cache_file = tmp_path / "agy_models.json"
    cache_file.write_text(json.dumps(_FROZEN_CACHED_CATALOG))
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)
    monkeypatch.setattr(delegate.agy_served_models, "_memo",
                         {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None},
                         raising=False)

    assert delegate.AGY_CATALOG_CACHE.exists(), "Cached catalog fixture missing"
    data = json.loads(delegate.AGY_CATALOG_CACHE.read_text())
    assert_catalog_drift_free(data["models"])


def test_model_catalog_host_independent_synthetic_catalog(tmp_path, monkeypatch):
    """DoD 2: Host-independent. Feeds a synthetic catalog through the same parsing path
    pointing the loader at a tmp_path file without external CLI or vault calls.
    """
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    cache_file = tmp_path / "agy_models.json"
    synthetic_models = [
        "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
        "gemini-3.1-pro-high", "gemini-3.1-pro-low",
        "claude-sonnet-4-6", "gpt-oss-120b-medium",
    ]
    cache_file.write_text(json.dumps({"fetched_at": time.time(), "models": synthetic_models}))
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)
    monkeypatch.setattr(delegate.agy_served_models, "_memo",
                         {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None},
                         raising=False)

    loaded = delegate.agy_served_models()
    assert loaded == synthetic_models
    assert_catalog_drift_free(loaded)


def test_model_catalog_drift_detects_newer_generation_loudly(tmp_path, monkeypatch):
    """DoD 3: Drift is provable. Feeds a catalog containing a newer generation
    than the alias currently resolves to and asserts the test fails loudly,
    naming the newer id and the alias that missed it.
    """
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    base_catalog = [
        "gemini-3.8-flash-high", "gemini-3.8-flash-medium", "gemini-3.8-flash-low",
        "gemini-3.1-pro-high", "gemini-3.1-pro-low",
    ]
    cache_file = tmp_path / "agy_models.json"
    cache_file.write_text(json.dumps({"fetched_at": time.time(), "models": base_catalog}))
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)
    monkeypatch.setattr(delegate.agy_served_models, "_memo",
                         {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None},
                         raising=False)

    current_resolved = {
        alias: delegate.resolve_model(alias)
        for alias in delegate.FAMILY_ALIASES
    }
    # Feed catalog with newer flash generation
    newer_catalog = base_catalog + ["gemini-3.9-flash-high"]

    with pytest.raises(AssertionError) as exc_info:
        assert_catalog_drift_free(newer_catalog, resolved_aliases=current_resolved)

    msg = str(exc_info.value)
    assert "gemini-3.9-flash-high" in msg
    assert "gemini-flash" in msg

    # Also prove drift detection for pro family
    newer_pro_catalog = base_catalog + ["gemini-3.2-pro-high"]
    with pytest.raises(AssertionError) as exc_info_pro:
        assert_catalog_drift_free(newer_pro_catalog, resolved_aliases=current_resolved)

    msg_pro = str(exc_info_pro.value)
    assert "gemini-3.2-pro-high" in msg_pro
    assert any(a in msg_pro for a in ("gemini-pro", "gemini-3-pro", "agy", "antigravity"))


def test_model_catalog_drift_free_on_gemini4_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate, "MODELS", delegate.MODELS.copy())
    gemini4_models = [
        "gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low",
        "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low",
        "gemini-helium-xhigh", "gemini-helium-high", "gemini-helium-medium", "gemini-helium-low",
        "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low",
        "gemini-pro-orchestrator", "gemini-pro-orchestrator-neon",
        "claude-sonnet-5-5-medium", "claude-opus-5-5-high",
    ]
    cache_file = tmp_path / "agy_models.json"
    cache_file.write_text(json.dumps({"fetched_at": time.time(), "models": gemini4_models}))
    monkeypatch.setattr(delegate, "AGY_CATALOG_CACHE", cache_file)
    monkeypatch.setattr(delegate.agy_served_models, "_memo",
                         {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None},
                         raising=False)

    loaded = delegate.agy_served_models()
    assert loaded == gemini4_models
    assert_catalog_drift_free(loaded)


def test_version_comparison_is_numeric_not_lexical():
    """DoD 4: gemini-3.10-flash-high must sort above gemini-3.9-flash-high."""
    assert _parse_version("3.10") > _parse_version("3.9")
    assert _parse_version("3.10.1") > _parse_version("3.9.9")
    assert _parse_version("3.2") > _parse_version("3.1.9")
