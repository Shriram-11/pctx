from pctx.index import Index


def test_independent_parent_child_and_preamble(tmp_path):
    path = tmp_path / "ranking.md"
    path.write_text("preamble uniqueintro\n\n# Parent\nshared parentanswer\n\n### Child\nshared childanswer\n", encoding="utf-8")
    with Index.for_root(tmp_path) as index:
        index.index_file(path, tmp_path)
        assert {r["address"] for r in index.search("shared")} == {"ranking.md#parent", "ranking.md#parent/child"}
        assert [r["address"] for r in index.search("uniqueintro")] == ["ranking.md"]
        assert [r["address"] for r in index.search("parentanswer")] == ["ranking.md#parent"]
        assert "childanswer" in index.get_section("ranking.md#parent").content


def test_old_schema_is_migrated_without_source(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE documents(id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, root TEXT NOT NULL, content_hash TEXT NOT NULL, summary TEXT, indexed_at TEXT NOT NULL);
        CREATE TABLE sections(id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL, parent_id INTEGER, address TEXT NOT NULL UNIQUE, heading TEXT, slug TEXT NOT NULL, level INTEGER NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, estimated_tokens INTEGER NOT NULL, content TEXT NOT NULL);
        INSERT INTO documents VALUES(1, 'a.md', '.', 'hash', '', 'now');
        INSERT INTO sections VALUES(1, 1, NULL, 'a.md', NULL, '', 0, 0, 3, 10, '# Parent\nanswer\n### Child\nchildword\n');
        INSERT INTO sections VALUES(2, 1, 1, 'a.md#parent', 'Parent', 'parent', 1, 0, 3, 10, '# Parent\nanswer\n### Child\nchildword\n');
        INSERT INTO sections VALUES(3, 1, 2, 'a.md#parent/child', 'Child', 'child', 3, 2, 3, 5, '### Child\nchildword\n');
        CREATE VIRTUAL TABLE sections_fts USING fts5(address UNINDEXED, heading, content);
        INSERT INTO sections_fts(rowid, address, heading, content)
            SELECT id, address, coalesce(heading, ''), content FROM sections;
        CREATE TRIGGER sections_fts_ai AFTER INSERT ON sections BEGIN
            INSERT INTO sections_fts(rowid, address, heading, content)
                VALUES (new.id, new.address, coalesce(new.heading, ''), new.content);
        END;
        CREATE TRIGGER sections_fts_ad AFTER DELETE ON sections BEGIN
            DELETE FROM sections_fts WHERE rowid = old.id;
        END;
        CREATE TRIGGER sections_fts_au AFTER UPDATE ON sections BEGIN
            DELETE FROM sections_fts WHERE rowid = old.id;
            INSERT INTO sections_fts(rowid, address, heading, content)
                VALUES (new.id, new.address, coalesce(new.heading, ''), new.content);
        END;
    """)
    conn.close()
    with Index(db) as index:
        assert [r['address'] for r in index.search('answer')] == ['a.md#parent']
        assert [r['address'] for r in index.search('childword')] == ['a.md#parent/child']
        assert 'childword' in index.get_section('a.md#parent').content
