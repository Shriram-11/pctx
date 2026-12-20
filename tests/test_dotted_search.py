"""Regression coverage for dotted search terms."""

import pytest

from pctx.index import Index


@pytest.mark.parametrize("query", ["0.100.0", "app.mount", "main.py"])
def test_dotted_terms_match_token_phrases(tmp_path, query):
    (tmp_path / "guide.md").write_text(
        "# Guide\n\nUse 0.100.0 with app.mount in main.py.\n", encoding="utf-8"
    )
    with Index.for_root(tmp_path) as index:
        index.index_directory(tmp_path)
        assert [r["address"] for r in index.search(query)] == ["guide.md#guide"]
        assert [r["address"] for r in index.search(query, prefix=True)] == ["guide.md#guide"]
        assert not index.search("0.999.0")
        assert not index.search("...", fuzzy=True)


@pytest.mark.parametrize("content", ["0 extra 100 0", "100 0 0"])
def test_dotted_phrase_requires_adjacent_ordered_tokens(tmp_path, content):
    (tmp_path / "guide.md").write_text(f"# Guide\n\n{content}\n", encoding="utf-8")
    with Index.for_root(tmp_path) as index:
        index.index_directory(tmp_path)
        assert not index.search("0.100.0")
