"""Follow show continuations through the CLI, including the final page."""

import json
import sys

import pytest

from pctx.cli import main
from pctx.index import Index
from pctx.parser import estimate_tokens


@pytest.fixture
def show(tmp_path, monkeypatch, capsys):
    files = {
        "plain.md": "    indented  \n\n" + "🙂猫éabc" * 12 + "\n\nlast line",
        "doc.md": (
            "# Parent\n\nIntro paragraph.\n\n"
            "## First\nFirst body.\n### Hidden\nsecret\n"
            "## Second\nSecond body.\n### Deep\nalso secret\n"
            "# Outside\nOther content.\n"
        ),
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    idx = Index.for_root(tmp_path)
    try:
        idx.index_directory(tmp_path)
    finally:
        idx.close()
    monkeypatch.chdir(tmp_path)

    def run(address, *options):
        monkeypatch.setattr(sys, "argv", ["pctx", "show", address, *options])
        main()
        return capsys.readouterr().out

    return run


@pytest.mark.parametrize(("address", "budget", "options"), [
    ("plain.md", 1, ()),
    ("doc.md", 4, ()),
    ("doc.md#parent", 7, ()),  # First child fits next, but a sibling follows.
    ("doc.md#parent/first", 2, ()),
    ("doc.md#parent", 3, ("--depth", "1")),
    ("doc.md#parent", 2, ("--depth", "0")),
])
def test_follow_every_page(show, address, budget, options):
    expected = json.loads(show(address, *options, "--json"))["content"]
    seen = set()
    chunks = []
    while address is not None:
        assert address not in seen
        seen.add(address)
        page = json.loads(show(address, *options, "--max-tokens", str(budget), "--json"))
        options = ()  # A continuation must carry its original depth.
        assert page["content"]
        assert estimate_tokens(page["content"]) == page["estimated_tokens"] <= budget
        chunks.append(page["content"])
        address = page["continuation_address"]
        assert page["truncated"] == (address is not None)
    assert len(chunks) > 1
    assert "".join(chunks) == expected


def test_text_marker_resumes_in_json_with_a_different_budget(show):
    address = "doc.md#parent"
    text = show(address, "--depth", "1", "--max-tokens", "7")
    prefix, marker = text.split("\n\n[TRUNCATED]\nContinue from: ")
    cursor = marker.splitlines()[0]
    rest = json.loads(show(cursor, "--max-tokens", "100", "--json"))
    assert not rest["truncated"]
    assert "secret" not in rest["content"]
    assert "Second body." in rest["content"]
    assert prefix + rest["content"] == json.loads(show(address, "--depth", "1", "--json"))["content"]


@pytest.mark.parametrize("args", [
    ("plain.md", "--max-tokens", "0"),
    ("plain.md", "--max-tokens", "-1"),
    ("plain.md", "--depth", "-1"),
    ("plain.md::offset=0",),
    ("plain.md::offset=-1",),
    ("plain.md::offset=bad",),
    ("plain.md::offset=999999",),
    ("doc.md#parent::offset=3:depth=0", "--depth", "1"),
])
def test_invalid_show_request_exits_cleanly(show, capsys, args):
    with pytest.raises(SystemExit) as exc:
        show(*args)
    assert exc.value.code != 0
    output = capsys.readouterr()
    assert not output.out
    assert "error" in output.err.lower()
