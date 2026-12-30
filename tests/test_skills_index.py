import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import skills_index

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import has_pg


def test_missing_skills_dir_returns_zero_stats(tmp_path):
    stats = skills_index.ingest(root=tmp_path)
    assert stats["files_seen"] == 0
    assert stats["chunks_written"] == 0
    assert stats["chunks_deleted"] == 0
    assert stats["skipped"] == 0
    assert stats["total_chunks"] == 0
    assert stats["total_docs"] == 0


@pytest.mark.skipif(not has_pg, reason="Missing Postgres")
def test_skills_ingest_and_skip(tmp_path):
    # `file_path` is stored relative to the ingest root, so fixture files named
    # like real skills would share a key with them. Unique names keep this test
    # in its own corner of the shared table, and prune=False stops a two-file
    # fixture run from deleting the real index as "no longer present".
    skills_dir = tmp_path / ".agent" / "constitution" / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:12]

    (skills_dir / f"zz-test-{tag}-one.md").write_text(
        f"# Skill One {tag}\nThis is the first skill definition."
    )
    (skills_dir / f"zz-test-{tag}-two.md").write_text(
        f"# Skill Two {tag}\nThis is the second skill definition."
    )

    stats1 = skills_index.ingest(force=False, root=tmp_path, prune=False)
    assert stats1["files_seen"] == 2
    assert stats1["chunks_written"] >= 2

    stats2 = skills_index.ingest(force=False, root=tmp_path, prune=False)
    assert stats2["files_seen"] == 0
    assert stats2["skipped"] == 2


@pytest.mark.skipif(not has_pg, reason="Missing Postgres")
def test_single_target_file_ingest_does_not_prune_the_rest(tmp_path):
    """A single-file ingest must not delete every other indexed skill."""
    skills_dir = tmp_path / ".agent" / "constitution" / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:12]

    a = skills_dir / f"zz-target-{tag}-a.md"
    b = skills_dir / f"zz-target-{tag}-b.md"
    a.write_text(f"# A {tag}\nfirst")
    b.write_text(f"# B {tag}\nsecond")

    skills_index.ingest(force=True, root=tmp_path, prune=False)
    before = skills_index.ingest(force=False, root=tmp_path, prune=False)["total_docs"]

    # Re-ingesting only one file must leave the other one indexed.
    skills_index.ingest(force=True, root=tmp_path, target_file=a)
    after = skills_index.ingest(force=False, root=tmp_path, prune=False)["total_docs"]
    assert after == before


def test_get_installed_only_skills(tmp_path):
    installed_root = tmp_path / "installed"
    constitution_dir = tmp_path / "constitution"
    installed_root.mkdir()
    constitution_dir.mkdir()

    # Skill with SKILL.md and no constitution match -> included
    skill_a = installed_root / "skill-a"
    skill_a.mkdir()
    skill_a_md = skill_a / "SKILL.md"
    skill_a_md.write_text("# Skill A")

    # Skill with SKILL.md AND constitution match -> excluded
    skill_b = installed_root / "skill-b"
    skill_b.mkdir()
    (skill_b / "SKILL.md").write_text("# Skill B")
    (constitution_dir / "skill-b.md").write_text("# Const B")

    # Subdirectory with no SKILL.md -> excluded
    skill_c = installed_root / "skill-c"
    skill_c.mkdir()
    (skill_c / "other.txt").write_text("not skill")

    res = skills_index.get_installed_only_skills(installed_root, constitution_dir)
    assert res == [skill_a_md]

    # Nonexistent installed_root -> returns []
    non_existent = tmp_path / "does_not_exist"
    assert skills_index.get_installed_only_skills(non_existent, constitution_dir) == []


def test_get_installed_skills_root(tmp_path, monkeypatch):
    import json
    import delegate

    # 1. Default fallback when neither env nor config file exists
    monkeypatch.delenv("AI_ROUTER_INSTALLED_SKILLS_ROOT", raising=False)
    empty_data_dir = tmp_path / "empty_data"
    empty_data_dir.mkdir()
    monkeypatch.setattr(delegate, "DATA_DIR", empty_data_dir)
    monkeypatch.setattr(skills_index, "DATA_DIR", empty_data_dir)

    default_root = skills_index.get_installed_skills_root()
    assert default_root == Path.home() / ".claude" / "skills"

    # 2. Config file override in DATA_DIR
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    custom_root = tmp_path / "custom_installed"
    (data_dir / "installed_skills_root.json").write_text(
        json.dumps({"root": str(custom_root)})
    )
    monkeypatch.setattr(delegate, "DATA_DIR", data_dir)
    monkeypatch.setattr(skills_index, "DATA_DIR", data_dir)

    assert skills_index.get_installed_skills_root() == custom_root

    # Also test bare string JSON in config file
    (data_dir / "installed_skills_root.json").write_text(json.dumps(str(custom_root)))
    assert skills_index.get_installed_skills_root() == custom_root

    # 3. Env var override wins over config file
    env_root = tmp_path / "env_installed"
    monkeypatch.setenv("AI_ROUTER_INSTALLED_SKILLS_ROOT", str(env_root))
    assert skills_index.get_installed_skills_root() == env_root


@pytest.mark.skipif(not has_pg, reason="Missing Postgres")
def test_installed_only_skills_ingest(tmp_path):
    import os
    import psycopg

    tag = uuid.uuid4().hex[:12]
    skills_dir = tmp_path / ".agent" / "constitution" / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    # Constitution skill: zz-const-<tag>
    const_md = skills_dir / f"zz-const-{tag}.md"
    const_md.write_text(f"# Const Skill {tag}\nConstitution skill text.")

    # Installed skills root
    installed_root = tmp_path / "installed_skills"
    installed_root.mkdir(parents=True, exist_ok=True)

    # 1. Installed-only skill: zz-installed-<tag> with SKILL.md and references/doc.md
    inst_dir = installed_root / f"zz-installed-{tag}"
    inst_dir.mkdir()
    (inst_dir / "SKILL.md").write_text(f"# Installed Skill {tag}\nInstalled skill text.")
    ref_dir = inst_dir / "references"
    ref_dir.mkdir()
    (ref_dir / "guide.md").write_text(f"# Ref Guide {tag}\nReference text.")
    (ref_dir / "guide.fa.md").write_text("# Persian Guide\nShould be skipped.")

    # 2. Skill that has a constitution counterpart (name matches const_md.stem)
    dup_dir = installed_root / f"zz-const-{tag}"
    dup_dir.mkdir()
    (dup_dir / "SKILL.md").write_text("# Duplicate Skill\nShould NOT be ingested as installed.")

    stats = skills_index.ingest(
        force=True, root=tmp_path, installed_root=installed_root, prune=False
    )
    assert stats["files_seen"] >= 3

    dsn = os.environ.get("POSTGRES_DSN")
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, repo_commit FROM skill_chunks WHERE path LIKE %s ORDER BY path",
                (f"%{tag}%",),
            )
            rows = cur.fetchall()

    paths_commits = {row[0]: row[1] for row in rows}

    # Installed-only SKILL.md and reference guide.md should be ingested
    expected_inst_path = f"installed/zz-installed-{tag}/SKILL.md"
    expected_ref_path = f"installed/zz-installed-{tag}/references/guide.md"
    assert expected_inst_path in paths_commits
    assert paths_commits[expected_inst_path] == "installed"
    assert expected_ref_path in paths_commits
    assert paths_commits[expected_ref_path] == "installed"

    # Persian ref guide should not be ingested
    assert f"installed/zz-installed-{tag}/references/guide.fa.md" not in paths_commits

    # Duplicate skill from installed_root should NOT exist as installed/zz-const-<tag>/...
    assert not any(p.startswith(f"installed/zz-const-{tag}") for p in paths_commits)


def test_git_head_commit(tmp_path):
    import string
    from repo_identity import git_head_commit

    # Real ai-router repo dir -> 40-char hex string
    repo_root = Path(__file__).resolve().parent.parent
    commit = git_head_commit(repo_root)
    assert len(commit) == 40
    assert all(c in string.hexdigits for c in commit)

    # Tmp path with no .git -> "unknown"
    empty_dir = tmp_path / "not_a_git_repo"
    empty_dir.mkdir()
    assert git_head_commit(empty_dir) == "unknown"
