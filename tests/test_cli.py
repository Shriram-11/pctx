"""Integration tests for the pctx CLI."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pctx.index import Index

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def indexed_env():
    """Create a temporary directory with indexed fixture files."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        for f in FIXTURES_DIR.glob("*.md"):
            shutil.copy(f, tmp_path / f.name)

        # Run pctx index
        res = subprocess.run(
            [sys.executable, "-m", "pctx", "index", str(tmp_path)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0
        yield tmp_path


def run_pctx(*args, cwd=None):
    return subprocess.run(
        [sys.executable, "-m", "pctx"] + list(args),
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def test_help():
    res = run_pctx("--help")
    assert res.returncode == 0
    assert "pctx" in res.stdout
    assert "index" in res.stdout
    assert "ls" in res.stdout
    assert "outline" in res.stdout
    assert "show" in res.stdout
    assert "search" in res.stdout


def test_subcommand_helps():
    for subcmd in ["index", "ls", "outline", "show", "search"]:
        res = run_pctx(subcmd, "--help")
        assert res.returncode == 0


def test_no_index_error():
    with tempfile.TemporaryDirectory() as empty_dir:
        res = run_pctx("ls", cwd=empty_dir)
        assert res.returncode == 1
        assert "Error:" in res.stderr
        assert "No pctx index found" in res.stderr


def test_index_command():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        shutil.copy(FIXTURES_DIR / "basic.md", tmp_path / "basic.md")

        res = run_pctx("index", str(tmp_path), cwd=tmp_path)
        assert res.returncode == 0
        assert (tmp_path / ".pctx" / "index.sqlite").is_file()
        assert "Indexed" in res.stderr


def test_index_json():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        shutil.copy(FIXTURES_DIR / "basic.md", tmp_path / "basic.md")

        res = run_pctx("index", str(tmp_path), "--json", cwd=tmp_path)
        assert res.returncode == 0
        data = json.loads(res.stdout)
        assert data["added"] == 1


def test_ls(indexed_env):
    res = run_pctx("ls", cwd=indexed_env)
    assert res.returncode == 0
    assert "basic.md" in res.stdout
    assert "nested.md" in res.stdout


def test_ls_json(indexed_env):
    res = run_pctx("ls", "--json", cwd=indexed_env)
    assert res.returncode == 0
    data = json.loads(res.stdout)
    assert isinstance(data, list)
    assert any(d["path"] == "basic.md" for d in data)


def test_outline(indexed_env):
    res = run_pctx("outline", "basic.md", cwd=indexed_env)
    assert res.returncode == 0
    assert "Introduction" in res.stdout
    assert "Getting Started" in res.stdout
    assert "basic.md#introduction" in res.stdout


def test_outline_depth(indexed_env):
    res = run_pctx("outline", "basic.md", "--depth", "1", cwd=indexed_env)
    assert res.returncode == 0
    assert "Introduction" in res.stdout
    assert "Getting Started" not in res.stdout


def test_outline_json(indexed_env):
    res = run_pctx("outline", "basic.md", "--json", cwd=indexed_env)
    assert res.returncode == 0
    data = json.loads(res.stdout)
    assert isinstance(data, list)
    assert any(h["heading"] == "Introduction" for h in data)


def test_show_document_root(indexed_env):
    res = run_pctx("show", "basic.md", cwd=indexed_env)
    assert res.returncode == 0
    assert "# Introduction" in res.stdout


def test_show_section(indexed_env):
    res = run_pctx("show", "basic.md#introduction/getting-started", cwd=indexed_env)
    assert res.returncode == 0
    assert "Getting Started" in res.stdout


def test_show_depth_stubs(indexed_env):
    res = run_pctx("show", "basic.md#introduction", "--depth", "1", cwd=indexed_env)
    assert res.returncode == 0
    assert "Sub-sections:" in res.stdout
    assert "basic.md#introduction/getting-started" in res.stdout


def test_show_depth_stubs_with_restricted_output_encoding(indexed_env):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "ascii:strict"
    res = subprocess.run(
        [sys.executable, "-m", "pctx", "show", "basic.md#introduction", "--depth", "1"],
        cwd=indexed_env, capture_output=True, text=True, encoding="ascii", env=env,
    )
    assert res.returncode == 0
    assert "basic.md#introduction/getting-started" in res.stdout
    assert r"\u2192" in res.stdout


def test_show_max_tokens(indexed_env):
    res = run_pctx("show", "large-section.md", "--max-tokens", "30", cwd=indexed_env)
    assert res.returncode == 0
    assert "[TRUNCATED]" in res.stdout


def test_show_json(indexed_env):
    res = run_pctx("show", "basic.md#introduction", "--json", cwd=indexed_env)
    assert res.returncode == 0
    data = json.loads(res.stdout)
    assert data["address"] == "basic.md#introduction"
    assert data["heading"] == "Introduction"
    assert "content" in data


def test_show_nonexistent_section(indexed_env):
    res = run_pctx("show", "basic.md#nonexistent", cwd=indexed_env)
    assert res.returncode == 1
    assert "Error:" in res.stderr


def test_search(indexed_env):
    res = run_pctx("search", "Prerequisites", cwd=indexed_env)
    assert res.returncode == 0
    assert "basic.md" in res.stdout
    assert "Prerequisites" in res.stdout


def test_search_json(indexed_env):
    res = run_pctx("search", "Prerequisites", "--json", cwd=indexed_env)
    assert res.returncode == 0
    data = json.loads(res.stdout)
    assert isinstance(data, list)
    assert len(data) > 0
    assert any("Prerequisites" in r["heading"] for r in data)


def test_read_commands_refresh_from_indexed_root(tmp_path):
    child = tmp_path / "child"
    child.mkdir()
    source = tmp_path / "source.md"
    source.write_text("# Before\n\noriginal\n", encoding="utf-8")
    removed = tmp_path / "removed.md"
    removed.write_text("# Removed\n\nfindme\n", encoding="utf-8")
    res = run_pctx("index", str(tmp_path), cwd=tmp_path)
    assert res.returncode == 0, res.stderr

    added = tmp_path / "added.md"
    added.write_text("# Added\n", encoding="utf-8")
    result = run_pctx("ls", "--compact", "--json", cwd=child)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert json.loads(result.stdout) == ["added.md", "removed.md", "source.md"]

    source.write_text("# After\n\noriginal\n", encoding="utf-8")
    result = run_pctx("outline", "source.md", "--json", cwd=child)
    assert result.returncode == 0, result.stderr
    assert [entry["address"] for entry in json.loads(result.stdout)] == ["source.md#after"]

    previous_stat = source.stat()
    source.write_text("# After\n\nfindmezz\n", encoding="utf-8")
    os.utime(source, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
    result = run_pctx("show", "source.md#after", "--json", cwd=child)
    assert result.returncode == 0, result.stderr
    assert "findmezz" in json.loads(result.stdout)["content"]

    added.write_text("# Related\n\nfindmezz\n", encoding="utf-8")
    result = run_pctx("similar", "source.md#after", "--json", cwd=child)
    assert result.returncode == 0, result.stderr
    assert {hit["address"] for hit in json.loads(result.stdout)} == {"added.md#related"}

    source.write_text("# After\n\nfindme\n", encoding="utf-8")
    source.rename(child / "renamed.md")
    removed.unlink()
    result = run_pctx("search", "findme", "--json", cwd=child)
    assert result.returncode == 0, result.stderr
    assert {hit["address"] for hit in json.loads(result.stdout)} == {"child/renamed.md#after"}
    with Index.find(child) as index:
        assert index.get_section("source.md#after") is None
        assert index.get_section("removed.md#removed") is None


def test_parallel_read_commands_refresh_same_changes(tmp_path):
    changed = tmp_path / "changed.md"
    changed.write_text("# Old\n\nsharedterm\n", encoding="utf-8")
    removed = tmp_path / "removed.md"
    removed.write_text("# Removed\n\nsharedterm\n", encoding="utf-8")
    res = run_pctx("index", str(tmp_path), cwd=tmp_path)
    assert res.returncode == 0, res.stderr

    sections = [f"\n## Section {number}\n\nText.\n" for number in range(300)]
    changed.write_text("# Updated\n\nsharedterm\n" + "".join(sections), encoding="utf-8")
    removed.unlink()

    with ThreadPoolExecutor(max_workers=6) as executor:
        requests = [executor.submit(run_pctx, "search", "sharedterm", "--json", cwd=tmp_path)
                    for _ in range(6)]
        for request in requests:
            result = request.result()
            assert result.returncode == 0, result.stderr
            assert [hit["address"] for hit in json.loads(result.stdout)] == ["changed.md#updated"]


def test_failed_refresh_keeps_previous_index(tmp_path):
    source = tmp_path / "source.md"
    source.write_text("# Before\n\npreviousvalue\n", encoding="utf-8")
    res = run_pctx("index", str(tmp_path), cwd=tmp_path)
    assert res.returncode == 0, res.stderr

    source.write_text("# After\n\nreplacementvalue\n", encoding="utf-8")
    (tmp_path / "z-invalid.md").write_bytes(b"\xff")
    result = run_pctx("ls", "--json", cwd=tmp_path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "Could not refresh pctx index" in result.stderr
    with Index.find(tmp_path) as index:
        assert index.get_section("source.md#before") is not None
        assert index.get_section("source.md#after") is None
        assert [hit["address"] for hit in index.search("previousvalue")] == ["source.md#before"]


def test_refresh_after_moving_indexed_root(tmp_path):
    original_root = tmp_path / "original"
    original_root.mkdir()
    source = original_root / "source.md"
    source.write_text("# Before\n\noriginalvalue\n", encoding="utf-8")
    res = run_pctx("index", str(original_root), cwd=original_root)
    assert res.returncode == 0, res.stderr

    moved_root = original_root.rename(tmp_path / "moved")
    (moved_root / "source.md").write_text("# After\n\nupdatedvalue\n", encoding="utf-8")
    result = run_pctx("search", "updatedvalue", "--json", cwd=moved_root)
    assert result.returncode == 0, result.stderr
    assert [hit["address"] for hit in json.loads(result.stdout)] == ["source.md#after"]
