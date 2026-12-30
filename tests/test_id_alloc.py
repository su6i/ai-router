import os
import subprocess
import sys
from pathlib import Path

import pytest

src_dir = str(Path(__file__).resolve().parent.parent / "src")
sys.path.insert(0, src_dir)

import id_alloc  # noqa: E402  (sys.path is set above so the src module resolves)

@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MEMORY_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    yield tmp_path

def test_concurrency(isolated_paths):
    # Test case 1: spawn 8 concurrent processes to request next D
    num_processes = 8
    tmp_path_str = str(isolated_paths)
    
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = tmp_path_str
    env["PYTHONPATH"] = src_dir
    
    procs = []
    for i in range(num_processes):
        cmd = [sys.executable, "-m", "id_alloc", "next", "D", "--intent", f"worker_{i}"]
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True)
        procs.append(p)
        
    results = []
    for p in procs:
        p.wait()
        results.append(p.stdout.read().strip())
        
    unique_ids = set(results)
    assert len(unique_ids) == num_processes, f"Expected {num_processes} unique IDs, got {len(unique_ids)}: {results}"
    for i in range(1, num_processes + 1):
        assert f"D-{i:03d}" in unique_ids

def test_registry_offset_and_check(isolated_paths):
    # T-915 phase B/C: next's max() comes only from the locked ledger, never
    # from the registry (that coupling was the D-173/D-174/N-035 root cause).
    # Registry has D-200, ledger empty -> next D is D-001, NOT D-201: a manual
    # registry entry that never made it into the ledger no longer moves max.
    # check still uses parse_registry() for reporting, so it still flags
    # D-200 as manually assigned -- that's the signal an operator (or the
    # SessionStart hook) uses to run `seed` and close the gap before it can
    # ever collide.
    registry_path = isolated_paths / "REGISTRY-IDS.md"
    registry_path.write_text("- D-200 — manually added\n", encoding="utf-8")

    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    # 2. next D ignores the registry-only entry and returns D-001
    cmd_next = [sys.executable, "-m", "id_alloc", "next", "D", "--intent", "test_offset"]
    res_next = subprocess.run(cmd_next, env=env, capture_output=True, text=True, check=True)
    assert res_next.stdout.strip() == "D-001"

    # 3. check should exit 1 and report D-200 as manually assigned
    cmd_check = [sys.executable, "-m", "id_alloc", "check"]
    res_check = subprocess.run(cmd_check, env=env, capture_output=True, text=True)
    assert res_check.returncode == 1
    assert "manually assigned: D-200" in res_check.stdout

def test_seed_deduplication(isolated_paths):
    # Test case 4: fake registry with 3 occurrences of T-162 -> seed -> exactly 1 line
    registry_path = isolated_paths / "REGISTRY-IDS.md"
    registry_path.write_text("- T-162 — first\n- T-162 — second\n- T-162 — third\n", encoding="utf-8")
    
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    cmd_seed = [sys.executable, "-m", "id_alloc", "seed"]
    subprocess.run(cmd_seed, env=env, check=True)
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("T-162\t")

def test_invalid_prefix(isolated_paths):
    # Test case 5: unknown/disallowed prefix -> exit code 2
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    cmd_invalid = [sys.executable, "-m", "id_alloc", "next", "BOGUS", "--intent", "x"]
    res = subprocess.run(cmd_invalid, env=env, capture_output=True, text=True)
    assert res.returncode == 2
    assert "not in allowed set loaded from" in res.stderr

def test_registry_only_ids_are_not_also_reported_as_gaps(isolated_paths, capsys):
    # A number that lives in the registry is taken, not free. Counting it as a gap
    # once made a fresh ledger print one "gap" line per historical ID, drowning the
    # two findings that actually mean something.
    (isolated_paths / "REGISTRY-IDS.md").write_text(
        "- D-001 — one\n- D-002 — two\n- D-004 — four\n", encoding="utf-8"
    )
    with pytest.raises(SystemExit) as exc:
        id_alloc.cmd_check(None)
    out = capsys.readouterr().out
    assert exc.value.code == 1  # three manually assigned IDs
    assert out.count("gap in sequence") == 1
    assert "gap in sequence: D-003" in out
    for taken in ("gap in sequence: D-001", "gap in sequence: D-002", "gap in sequence: D-004"):
        assert taken not in out

def test_seed_idempotent(isolated_paths):
    # Idempotency guarantee: seed run twice adds no new lines on second run
    registry_path = isolated_paths / "REGISTRY-IDS.md"
    registry_path.write_text("- T-162 — first\n", encoding="utf-8")
    
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    subprocess.run([sys.executable, "-m", "id_alloc", "seed"], env=env, check=True)
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    bytes_first = ledger_path.read_bytes()
    
    subprocess.run([sys.executable, "-m", "id_alloc", "seed"], env=env, check=True)
    bytes_second = ledger_path.read_bytes()
    
    assert bytes_first == bytes_second

def test_void_id_is_not_reissued(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("D-173\t2026-09-03T00:00:00Z\ttest\tfirst issue\n", encoding="utf-8")
    
    subprocess.run([sys.executable, "-m", "id_alloc", "void", "D-173", "--reason", "duplicate test"], env=env, check=True)
    
    res = subprocess.run([sys.executable, "-m", "id_alloc", "next", "D", "--intent", "next test"], env=env, capture_output=True, text=True, check=True)
    
    assert res.stdout.strip() == "D-174"

def test_void_unknown_id_is_refused(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("D-173\t2026-09-03T00:00:00Z\ttest\tfirst issue\n", encoding="utf-8")

    res = subprocess.run([sys.executable, "-m", "id_alloc", "void", "D-999", "--reason", "typo"],
                         env=env, capture_output=True, text=True)
    assert res.returncode != 0
    # the ledger must be untouched: a refused void may not move `max`
    assert ledger_path.read_text(encoding="utf-8").count("D-999") == 0
    nxt = subprocess.run([sys.executable, "-m", "id_alloc", "next", "D", "--intent", "after refused void"],
                         env=env, capture_output=True, text=True, check=True)
    assert nxt.stdout.strip() == "D-174"

def test_check_clean_ledger(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("D-001\t2026-09-03T00:00:00Z\ttest\ttest intent\n", encoding="utf-8")
    
    res = subprocess.run([sys.executable, "-m", "id_alloc", "check"], env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert "duplicated" in res.stdout
    assert "0 duplicated" in res.stdout

def test_check_genuine_duplicate(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text(
        "D-001\t2026-09-03T00:00:00Z\ttest\ttest intent 1\n"
        "D-001\t2026-09-03T00:01:00Z\ttest\ttest intent 2\n",
        encoding="utf-8"
    )
    
    res = subprocess.run([sys.executable, "-m", "id_alloc", "check"], env=env, capture_output=True, text=True)
    assert res.returncode == 1
    assert "duplicate in ledger: D-001" in res.stdout

def test_void_resolves_duplicate(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text(
        "D-173\t2026-09-03T00:00:00Z\tseed\tseeded from registry\n"
        "D-173\t2026-09-03T00:01:00Z\tuser\tmanual assignment\n",
        encoding="utf-8"
    )
    
    res_before = subprocess.run([sys.executable, "-m", "id_alloc", "check"], env=env, capture_output=True, text=True)
    assert res_before.returncode == 1
    assert "duplicate in ledger: D-173" in res_before.stdout
    
    # Void the duplicate
    subprocess.run([sys.executable, "-m", "id_alloc", "void", "D-173", "--reason", "duplicate of T-999"], env=env, check=True)
    
    res_after = subprocess.run([sys.executable, "-m", "id_alloc", "check"], env=env, capture_output=True, text=True)
    assert res_after.returncode == 0
    assert "duplicate in ledger: D-173" not in res_after.stdout
    
    # Still counted for max
    res_next = subprocess.run([sys.executable, "-m", "id_alloc", "next", "D", "--intent", "next test"], env=env, capture_output=True, text=True, check=True)
    assert res_next.stdout.strip() == "D-174"

def test_d173_d174_hand_written_duplicate_not_reissued(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text(
        "D-173\t2026-08-20T14:32:11Z\tseed\tseeded from registry\n"
        "D-174\t2026-08-20T14:32:11Z\tseed\tseeded from registry\n"
        "D-173\t2026-08-21T03:10:00Z\tuser\tmanual assignment\n"
        "D-174\t2026-08-22T01:15:00Z\tuser\tmanual assignment\n",
        encoding="utf-8"
    )
    
    res_check = subprocess.run([sys.executable, "-m", "id_alloc", "check"], env=env, capture_output=True, text=True)
    assert res_check.returncode == 1
    assert "duplicate in ledger: D-173" in res_check.stdout
    assert "duplicate in ledger: D-174" in res_check.stdout
    
    res_next = subprocess.run([sys.executable, "-m", "id_alloc", "next", "D", "--intent", "next test"], env=env, capture_output=True, text=True, check=True)
    assert res_next.stdout.strip() == "D-175"

def test_seed_covers_all_allowed_prefixes(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir
    
    prefixes = {"D", "T", "N", "B", "R"}
    prefixes_path = isolated_paths / "PREFIXES.tsv"
    prefixes_path.write_text("prefix\tname\tscope\n" + "\n".join(f"{p}\tTest\tTest" for p in prefixes), encoding="utf-8")

    registry_path = isolated_paths / "REGISTRY-IDS.md"
    registry_lines = [f"- {prefix}-501 — test\n" for prefix in prefixes]
    registry_path.write_text("".join(registry_lines), encoding="utf-8")
    
    subprocess.run([sys.executable, "-m", "id_alloc", "seed"], env=env, check=True)
    
    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_content = ledger_path.read_text(encoding="utf-8")
    for prefix in prefixes:
        assert f"{prefix}-501" in ledger_content

    bytes_first = ledger_path.read_bytes()

    subprocess.run([sys.executable, "-m", "id_alloc", "seed"], env=env, check=True)
    bytes_second = ledger_path.read_bytes()

    assert bytes_first == bytes_second

def test_who_column_is_canonicalized(isolated_paths):
    # manager@-github / manager @-github / manager-@-github are three
    # spellings of one actor (T-915 phase C). New writes canonicalize; old
    # ledger rows are never rewritten (ids/rows locked forever).
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    variants = ["manager@-github", "manager @-github", "manager-@-github"]
    for who in variants:
        subprocess.run(
            [sys.executable, "-m", "id_alloc", "next", "D", "--intent", "who test", "--who", who],
            env=env, check=True,
        )

    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for line in lines:
        who_field = line.split("\t")[2]
        assert who_field == "manager@-github"

def test_atomic_write_survives_a_ledger_that_already_exists(isolated_paths):
    # Regression for the temp+os.replace() rewrite (T-915 phase C): the
    # atomic write must preserve every prior row, not just append blindly to
    # whatever the fd happened to be positioned at.
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("D-001\t2026-09-03T00:00:00Z\ttest\tpre-existing row\n", encoding="utf-8")

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "D", "--intent", "second row"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert res.stdout.strip() == "D-002"

    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("D-001\t")
    assert lines[1].startswith("D-002\t")


def test_prefix_from_source_file_becomes_allocatable(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    prefixes_path = isolated_paths / "PREFIXES.tsv"
    prefixes_path.write_text("prefix\tname\tscope\nX\tExample\tExample scope\n", encoding="utf-8")

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "X", "--intent", "test custom prefix"],
        env=env, capture_output=True, text=True, check=True
    )
    assert res.stdout.strip() == "X-001"


def test_prefix_absent_from_source_file_rejected(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    prefixes_path = isolated_paths / "PREFIXES.tsv"
    prefixes_path.write_text("prefix\tname\tscope\nT\tTest\tTest scope\n", encoding="utf-8")

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "D", "--intent", "test missing prefix"],
        env=env, capture_output=True, text=True
    )
    assert res.returncode == 2
    assert "not in allowed set loaded from" in res.stderr
    assert "PREFIXES.tsv" in res.stderr


def test_no_prefixes_tsv_falls_back_to_builtin(isolated_paths):
    env = os.environ.copy()
    env["AGENT_MEMORY_DIR"] = str(isolated_paths)
    env["PYTHONPATH"] = src_dir

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "D", "--intent", "test builtin fallback"],
        env=env, capture_output=True, text=True, check=True
    )
    assert res.stdout.strip() == "D-001"
    assert "falling back to builtin default prefixes" in res.stderr


def test_next_rejects_flag_like_prefix(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["id_alloc", "next", "--", "--help", "--intent", "x"])
    with pytest.raises(SystemExit) as exc:
        id_alloc.main()
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "--help" in captured.err


def test_void_rejects_flag_like_id(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["id_alloc", "void", "--", "--oops", "--reason", "x"])
    with pytest.raises(SystemExit) as exc:
        id_alloc.main()
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "--oops" in captured.err


def test_next_clean_candidate_ignores_unrelated_prose_ids(isolated_paths):
    ws = isolated_paths / "projects" / "other-proj" / "workspace"
    ws.mkdir(parents=True)
    note = ws / "note.md"
    note_text = "Mentioning T-950 in prose does not allocate it.\n"
    note.write_text(note_text, encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = src_dir

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "T", "--intent", "clean candidate"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert res.stdout.strip() == "T-001"
    ledger_lines = (isolated_paths / "ID-LEDGER.tsv").read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 1
    assert ledger_lines[0].startswith("T-001\t")
    assert "T-950" not in "\n".join(ledger_lines)
    assert note.read_text(encoding="utf-8") == note_text


def test_next_skips_and_voids_workspace_collision_in_other_project(isolated_paths):
    other_ws = isolated_paths / "projects" / "arix" / "workspace" / "notes"
    other_ws.mkdir(parents=True)
    collision_file = other_ws / "collision.md"
    original_content = "Already used N-039 and N-040 here.\n"
    collision_file.write_text(original_content, encoding="utf-8")

    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("N-038\t2026-09-09T00:00:00Z\ttest\tprior\n", encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = src_dir

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "N", "--intent", "after collision"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert res.stdout.strip() == "N-041"

    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert lines[1].startswith("N-039\t")
    assert "\tVOID \u2014 workspace collision (" in lines[1]
    assert "arix/workspace/notes/collision.md" in lines[1]
    assert lines[2].startswith("N-040\t")
    assert "\tVOID \u2014 workspace collision (" in lines[2]
    assert lines[3].startswith("N-041\t")
    # Workspace file must remain completely untouched (read-only scan).
    assert collision_file.read_text(encoding="utf-8") == original_content


def test_next_respects_id_boundaries_in_workspace_scan(isolated_paths):
    ws = isolated_paths / "projects" / "other" / "workspace"
    ws.mkdir(parents=True)
    (ws / "longer.md").write_text("Tokens T-10070 and AT-1007 are not T-1007.\n".replace("are not T-1007", "are distinct"), encoding="utf-8")
    (ws / "binary.dat").write_bytes(b"\x00\x01T-1007\x02\x00")

    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("T-1006\t2026-09-09T00:00:00Z\ttest\tprior\n", encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = src_dir

    res = subprocess.run(
        [sys.executable, "-m", "id_alloc", "next", "T", "--intent", "boundary check"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert res.stdout.strip() == "T-1007"
    ledger_lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 2
    assert "VOID" not in "\n".join(ledger_lines)


def test_find_id_in_workspaces_matches_hyphen_suffix(isolated_paths):
    ws = isolated_paths / "projects" / "proj" / "workspace" / "wo"
    ws.mkdir(parents=True)
    target = ws / "spec.md"
    target.write_text("Ref: T-1007-fix and nothing else.\n", encoding="utf-8")

    assert id_alloc.find_id_in_workspaces("T-1007", str(isolated_paths / "projects")) == str(target)
    assert id_alloc.find_id_in_workspaces("T-100", str(isolated_paths / "projects")) is None


def test_check_surfaces_workspace_only_ids(isolated_paths, capsys):
    ws = isolated_paths / "projects" / "arix" / "workspace"
    ws.mkdir(parents=True)
    (ws / "note.md").write_text("Used T-002 and T-10070 here.\n", encoding="utf-8")
    (ws / "bin.dat").write_bytes(b"\x00T-003\x00")

    ledger_path = isolated_paths / "ID-LEDGER.tsv"
    ledger_path.write_text("T-001\t2026-09-09T00:00:00Z\ttest\tissued\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        id_alloc.cmd_check(None)
    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "manually assigned: T-002" in out
    assert "manually assigned: T-10070" in out
    assert "manually assigned: T-1007\n" not in out
    assert "manually assigned: T-003" not in out
    assert "gap in sequence: T-002" not in out


def test_get_projects_root_derives_from_agent_memory_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_PROJECTS_ROOT", raising=False)

    vault_mem = tmp_path / "vault" / "_memory"
    monkeypatch.setenv("AGENT_MEMORY_DIR", str(vault_mem))
    assert id_alloc.get_projects_root() == str(tmp_path / "vault")

    bare_mem = tmp_path / "isolated_only"
    monkeypatch.setenv("AGENT_MEMORY_DIR", str(bare_mem))
    assert id_alloc.get_projects_root() == str(bare_mem)

    explicit = tmp_path / "explicit_projects"
    monkeypatch.setenv("AGENT_PROJECTS_ROOT", str(explicit))
    assert id_alloc.get_projects_root() == str(explicit)

