"""Tests for scoped and compact document discovery."""

import json
import subprocess
import sys

import pytest

from pctx.index import Index
from pctx.cli import main


PATHS = sorted([
    "docs/a.md",
    "docs/b.md",
    "docs/guides/setup.md",
    "docs/guides-old/setup.md",
    "docs-old/a.md",
    "docs.md",
    "literal%_/guide.md",
    "literalXX/guide.md",
])


@pytest.fixture
def discovery_env(tmp_path):
    for i, doc_path in enumerate(PATHS):
        path = tmp_path / doc_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Guide {i}\n\nAuthentication details.\n", encoding="utf-8")

    with Index.for_root(tmp_path) as idx:
        idx.index_directory(tmp_path)
    return tmp_path


def run_cli(root, *args):
    return subprocess.run(
        [sys.executable, "-m", "pctx", *args],
        cwd=root,
        capture_output=True,
        text=True,
    )


def test_ls_default_json_shape(discovery_env):
    result = run_cli(discovery_env, "ls", "--json")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert [item["path"] for item in data] == PATHS
    assert all(set(item) == {"path", "summary", "estimated_tokens"} for item in data)


def test_ls_scoped_pages(discovery_env):
    result = run_cli(discovery_env, "ls", "--prefix", "docs", "--limit", "2", "--compact")
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["docs/a.md", "docs/b.md"]

    result = run_cli(
        discovery_env, "ls", "--prefix", ".\\docs\\", "--limit", "2", "--offset", "2",
        "--compact", "--json",
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == ["docs/guides-old/setup.md", "docs/guides/setup.md"]

    result = run_cli(discovery_env, "ls", "--prefix", "docs\\guides\\setup.md", "--json")
    assert result.returncode == 0
    items = json.loads(result.stdout)
    assert len(items) == 1
    assert items[0]["path"] == "docs/guides/setup.md"
    assert items[0]["summary"].startswith("Guide")
    assert items[0]["estimated_tokens"] > 0


def test_ls_prefix_literal_and_directory_boundary(discovery_env):
    result = run_cli(discovery_env, "ls", "--prefix", "docs/guides", "--compact", "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout) == ["docs/guides/setup.md"]

    result = run_cli(discovery_env, "ls", "--prefix", "literal%_", "--compact", "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout) == ["literal%_/guide.md"]


def test_ls_compact_empty_and_offset_only(discovery_env):
    result = run_cli(discovery_env, "ls", "--prefix", "missing", "--compact")
    assert result.returncode == 0
    assert result.stdout == ""

    result = run_cli(discovery_env, "ls", "--compact", "--offset", str(len(PATHS)), "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout) == []

    result = run_cli(discovery_env, "ls", "--compact", "--offset", "1", "--json")
    assert result.returncode == 0
    assert json.loads(result.stdout) == PATHS[1:]


@pytest.mark.parametrize("flag,value", [("--limit", "0"), ("--limit", "-1"), ("--offset", "-1")])
def test_ls_invalid_pagination(flag, value, tmp_path):
    result = run_cli(tmp_path, "ls", flag, value)
    assert result.returncode == 2
    assert flag in result.stderr
    assert "integer" in result.stderr


@pytest.mark.parametrize("compact", [False, True])
def test_ls_section_lookups_only_for_selected_noncompact_docs(discovery_env, monkeypatch, capsys, compact):
    looked_up = []
    original = Index.get_section

    def get_section(idx, address):
        looked_up.append(address)
        return original(idx, address)

    monkeypatch.setattr(Index, "get_section", get_section)
    monkeypatch.chdir(discovery_env)
    args = ["pctx", "ls", "--prefix", "docs", "--limit", "1", "--offset", "1"]
    if compact:
        args.append("--compact")
    monkeypatch.setattr(sys, "argv", args)

    main()

    assert capsys.readouterr().out.startswith("docs/b.md")
    assert looked_up == ([] if compact else ["docs/b.md"])


def test_default_search_limit_and_pagination_shape(discovery_env):
    result = run_cli(discovery_env, "search", "Authentication", "--json")
    assert result.returncode == 0
    assert len(json.loads(result.stdout)) == 5

    result = run_cli(discovery_env, "search", "Authentication", "--limit", "7", "--json")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["offset"] == 0
    assert data["total_hits"] == len(PATHS)
    assert len(data["results"]) == 7

    with Index.for_root(discovery_env) as idx:
        assert len(idx.search("Authentication")) == len(PATHS)
