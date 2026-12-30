"""ZWNJ (U+200C, نیم‌فاصله) diagnostic — WO-ZWNJ-0001.

Owner-reported symptom: when the agy worker edits Persian text, half-spaces
disappear or get replaced with a plain space (real incident: branch
fix/du-naming-and-interim-track in ApplyForge, restored by hand). The
mandate was "root-cause, not just cure": is U+200C lost in the model's OWN
output, or in OUR normalization/encoding layer (the delegate_worker pipe,
patch apply, file write)?

This file answers that question mechanically. It feeds ZWNJ-bearing text
through the exact functions the worker pipeline calls after the model
responds — parse_worker_response() (sentinel-line parser), _write_files()
(===FILE=== writer), _apply_patches() (===PATCH=== writer) — and asserts the
U+200C count survives byte-for-byte. `_norm()` (NFC-normalize + whitespace
collapse) is checked separately: it exists ONLY for cache-key hashing, never
touches a file on disk, and is exercised here to prove it doesn't leak into
the write path either.

If every test in this file passes, the loss is NOT in src/delegate.py — it
happens upstream, in the worker model's own text generation, and the only
defence available at this layer is detection: scripts/zwnj_guard.py (see
tests/test_zwnj_guard_script.py for its own live proof).
"""
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import delegate as d  # noqa: E402

ZWNJ = "‌"

# Real Persian words that rely on ZWNJ for correct spelling — each has 1 ZWNJ.
SAMPLE_TEXT = (
    f"این کامنت فارسی است و می{ZWNJ}خواهد نشان دهد که نیم{ZWNJ}فاصله حفظ "
    f"می{ZWNJ}شود، نه این{ZWNJ}که به فاصله{ZWNJ}ی معمولی تبدیل شود یا حذف شود."
)
SAMPLE_ZWNJ_COUNT = SAMPLE_TEXT.count(ZWNJ)


def test_sample_text_actually_contains_zwnj():
    # Guard against a typo silently making the rest of this file vacuous.
    assert SAMPLE_ZWNJ_COUNT == 5


def test_parse_worker_response_preserves_zwnj_in_file_block():
    worker_output = (
        "===FILE: fa_comment.py===\n"
        f"# {SAMPLE_TEXT}\n"
        "===END FILE===\n"
        "===SUMMARY===\n"
        "added a Persian comment\n"
        "===END SUMMARY===\n"
    )
    files, patches, summary = d.parse_worker_response(worker_output)
    assert patches == []
    assert len(files) == 1
    path, content = files[0]
    assert path == "fa_comment.py"
    assert content.count(ZWNJ) == SAMPLE_ZWNJ_COUNT
    assert SAMPLE_TEXT in content


def test_parse_worker_response_preserves_zwnj_in_patch_block():
    worker_output = (
        "===PATCH: fa_comment.py===\n"
        "===OLD===\n"
        "# placeholder\n"
        "===NEW===\n"
        f"# {SAMPLE_TEXT}\n"
        "===END PATCH===\n"
    )
    files, patches, summary = d.parse_worker_response(worker_output)
    assert files == []
    assert len(patches) == 1
    path, old, new = patches[0]
    assert new.count(ZWNJ) == SAMPLE_ZWNJ_COUNT
    assert SAMPLE_TEXT in new


def test_write_files_byte_identical_zwnj(tmp_path):
    content = f"# {SAMPLE_TEXT}\n"
    written, rejected = d._write_files(
        [("fa_comment.py", content)], tmp_path, ["*.py"],
    )
    assert rejected == []
    assert len(written) == 1
    on_disk = (tmp_path / "fa_comment.py").read_text()
    assert on_disk == content  # byte-identical, not just "same count"
    assert on_disk.count(ZWNJ) == SAMPLE_ZWNJ_COUNT


def test_apply_patches_byte_identical_zwnj(tmp_path):
    target = tmp_path / "fa_comment.py"
    target.write_text("# placeholder\n")
    new_line = f"# {SAMPLE_TEXT}\n"
    applied, rejected = d._apply_patches(
        [("fa_comment.py", "# placeholder\n", new_line)], tmp_path, ["*.py"],
    )
    assert rejected == []
    assert len(applied) == 1
    on_disk = target.read_text()
    assert on_disk == new_line
    assert on_disk.count(ZWNJ) == SAMPLE_ZWNJ_COUNT


def test_full_pipeline_round_trip_byte_identical(tmp_path):
    """End-to-end: fake worker text -> parse -> write -> read back, no model call."""
    worker_output = (
        "===FILE: fa_comment.py===\n"
        f"# {SAMPLE_TEXT}\n"
        "===END FILE===\n"
        "===SUMMARY===\n"
        "s\n"
        "===END SUMMARY===\n"
    )
    files, patches, _summary = d.parse_worker_response(worker_output)
    written, rejected = d._write_files(files, tmp_path, ["*.py"])
    assert rejected == []
    on_disk = (tmp_path / "fa_comment.py").read_text()
    assert on_disk.count(ZWNJ) == SAMPLE_ZWNJ_COUNT
    assert f"# {SAMPLE_TEXT}\n" == on_disk


def test_norm_used_only_for_cache_key_does_not_strip_zwnj():
    # _norm() NFC-normalizes + collapses whitespace for cache-key hashing.
    # U+200C is not whitespace and is NFC-stable, so it must survive too —
    # but more importantly this function is never called on the write path
    # (grep-verified below: only cache_make_key() calls it), so even if it
    # DID strip ZWNJ it could not be this bug's cause.
    normalized = d._norm(SAMPLE_TEXT)
    assert normalized.count(ZWNJ) == SAMPLE_ZWNJ_COUNT


def test_norm_is_not_referenced_by_any_write_path_function():
    """Static proof _norm() cannot be the leak: it's wired only to cache
    hashing, never to parse_worker_response/_write_files/_apply_patches."""
    src = (Path(__file__).resolve().parent.parent / "src" / "delegate.py").read_text()
    calls = re.findall(r"(?<!def )_norm\(", src)  # exclude the "def _norm(" definition itself
    # cache_make_key() calls _norm() twice (system, prompt); that's the ONLY caller.
    fn_start = src.index("def cache_make_key")
    fn_end = src.index("\n\n\n", fn_start)
    calls_inside_cache_make_key = src[fn_start:fn_end].count("_norm(")
    assert len(calls) == calls_inside_cache_make_key


def test_zwnj_guard_script_importable_as_module():
    """scripts/zwnj_guard.py is imported directly (not just subprocessed) by
    test_zwnj_guard_script.py — a quick sanity import here keeps the failure
    local to this file if the module itself is broken (syntax error etc.),
    rather than surfacing as an opaque subprocess non-zero exit elsewhere."""
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    result = subprocess.run(  # noqa: PLW1510
        [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import zwnj_guard",
         str(scripts_dir)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def _setup_worker_env(tmp_path, monkeypatch):
    """Configure isolated audit/models/env for host-independent worker_delegate tests."""
    audit = tmp_path / "audit.log"
    monkeypatch.setattr(d, "AUDIT", audit)
    monkeypatch.setattr(d, "check_budget", lambda *a, **kw: None)
    monkeypatch.setattr(d, "project_info", lambda: ("test-proj", "deadbeef"))
    monkeypatch.setenv("TEST_ZWNJ_KEY", "fake-key")
    monkeypatch.setitem(d.MODELS, "test-zwnj-gemini", {
        "provider": "gemini",
        "api": "gemini-test",
        "key": "TEST_ZWNJ_KEY",
        "cin": 0.0,
        "cout": 0.0,
        "quota_channel": "test-zwnj",
    })


def _fake_caller(responses):
    it = iter(responses)

    def _call(_spec, _key, _history, _system, max_output_tokens=8192):
        return next(it), "gemini-test", "req-1", 10, 10, 0, 0

    return _call


def test_check_texts_reused_directly():
    zwnj_guard = d._load_zwnj_guard()
    rc, receipt, regs = zwnj_guard.check_texts([
        ("dropped.py", SAMPLE_TEXT, SAMPLE_TEXT.replace(ZWNJ, " ")),
        ("kept.py", SAMPLE_TEXT, SAMPLE_TEXT + f" می{ZWNJ}رود"),
        ("english.py", "hello world\n", "hello again\n"),
        ("new_file.py", None, SAMPLE_TEXT),
        ("deleted.py", SAMPLE_TEXT, None),
    ])
    assert rc == 1
    assert regs == [("dropped.py", SAMPLE_ZWNJ_COUNT, 0)]
    assert receipt == [
        ("dropped.py", SAMPLE_ZWNJ_COUNT, 0),
        ("kept.py", SAMPLE_ZWNJ_COUNT, SAMPLE_ZWNJ_COUNT + 1),
    ]


def test_builtin_zwnj_guard_flags_dropped_zwnj_in_written_file(tmp_path, monkeypatch):
    """Built-in check catches ZWNJ loss on a written file even without wo_guard.sh."""
    _setup_worker_env(tmp_path, monkeypatch)
    target = tmp_path / "fa_comment.py"
    target.write_text(f"# {SAMPLE_TEXT}\n")

    dropped = SAMPLE_TEXT.replace(ZWNJ, " ")
    response = (
        "===FILE: fa_comment.py===\n"
        f"# {dropped}\n"
        "===END FILE===\n"
        "===SUMMARY===\n"
        "updated comment\n"
        "===END SUMMARY===\n"
    )
    monkeypatch.setattr(d, "call_gemini", _fake_caller([response]))

    out = d.worker_delegate(
        "tweak comment", "test-zwnj-gemini",
        files_arg="fa_comment.py", allow_write_arg="*.py",
        verify_cmd="true", retries=0, project_root=tmp_path,
    )
    assert "ZWNJ WARNING" in out
    assert f"fa_comment.py ({SAMPLE_ZWNJ_COUNT} -> 0, -{SAMPLE_ZWNJ_COUNT})" in out
    assert "verify        : true → PASS" in out  # surfaced even when --verify passed


def test_builtin_zwnj_guard_flags_dropped_zwnj_in_patched_file(tmp_path, monkeypatch):
    """Built-in check catches ZWNJ loss on a patched file without wo_guard.sh."""
    _setup_worker_env(tmp_path, monkeypatch)
    target = tmp_path / "fa_patch.py"
    old_line = f"# می{ZWNJ}خواهم نیم{ZWNJ}فاصله حفظ شود\n"
    new_line = "# می خواهم نیم فاصله حفظ شود\n"
    target.write_text(old_line)

    response = (
        "===PATCH: fa_patch.py===\n"
        "===OLD===\n"
        f"{old_line}"
        "===NEW===\n"
        f"{new_line}"
        "===END PATCH===\n"
        "===SUMMARY===\n"
        "patched comment\n"
        "===END SUMMARY===\n"
    )
    monkeypatch.setattr(d, "call_gemini", _fake_caller([response]))

    out = d.worker_delegate(
        "edit comment", "test-zwnj-gemini",
        files_arg="fa_patch.py", allow_write_arg="*.py",
        verify_cmd="true", retries=0, project_root=tmp_path,
    )
    assert "ZWNJ WARNING" in out
    assert "fa_patch.py (2 -> 0, -2)" in out


def test_builtin_zwnj_guard_no_false_positive_when_preserved(tmp_path, monkeypatch):
    """Unchanged or increased ZWNJ counts must NOT trigger a warning."""
    _setup_worker_env(tmp_path, monkeypatch)
    target = tmp_path / "fa_ok.py"
    original = f"# {SAMPLE_TEXT}\n"
    target.write_text(original)

    response = (
        "===PATCH: fa_ok.py===\n"
        "===OLD===\n"
        f"{original}"
        "===NEW===\n"
        f"{original}# اضافه{ZWNJ}شده\n"
        "===END PATCH===\n"
        "===SUMMARY===\n"
        "appended line\n"
        "===END SUMMARY===\n"
    )
    monkeypatch.setattr(d, "call_gemini", _fake_caller([response]))

    out = d.worker_delegate(
        "append line", "test-zwnj-gemini",
        files_arg="fa_ok.py", allow_write_arg="*.py",
        verify_cmd="true", retries=0, project_root=tmp_path,
    )
    assert "ZWNJ WARNING" not in out
    assert "ZWNJ REGRESSION" not in out


def test_builtin_zwnj_guard_noop_for_non_persian_file(tmp_path, monkeypatch):
    """Non-Persian files (0 ZWNJ before and after) must produce no warning."""
    _setup_worker_env(tmp_path, monkeypatch)
    target = tmp_path / "en_only.py"
    target.write_text("x = 1\n")

    response = (
        "===FILE: en_only.py===\n"
        "x = 2\n"
        "===END FILE===\n"
        "===SUMMARY===\n"
        "bumped x\n"
        "===END SUMMARY===\n"
    )
    monkeypatch.setattr(d, "call_gemini", _fake_caller([response]))

    out = d.worker_delegate(
        "bump x", "test-zwnj-gemini",
        files_arg="en_only.py", allow_write_arg="*.py",
        verify_cmd="true", retries=0, project_root=tmp_path,
    )
    assert "ZWNJ" not in out


def test_format_summary_deduplicates_wo_guard_step_5_finding():
    """When wo_guard.sh step 5 already failed on ZWNJ, report as one unified finding."""
    wo_guard_fail = (
        "===ZWNJ-GUARD-RECEIPT===\n"
        "regressions=1\n"
        "===END-ZWNJ-GUARD-RECEIPT===\n"
        "❌ WO-GUARD FAILED: ZWNJ half-spaces were lost by this delegation\n"
    )
    out = d._format_worker_summary(
        [("fa.py", 100)], [], "scripts/wo_guard.sh ...", "FAIL", 1, 1, 0.2,
        "edited", 1, 0.0, "gemini-test", wo_guard_fail, [],
        zwnj_regressions=[("fa.py", 3, 1)],
    )
    assert "ZWNJ WARNING" not in out
    assert "ZWNJ REGRESSION" in out
    assert "fa.py (3 -> 1, -2)" in out
    assert "same finding as wo_guard.sh step 5" in out
