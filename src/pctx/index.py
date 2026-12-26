"""SQLite index management for pctx.

Maintains .pctx/index.sqlite containing document metadata,
section hierarchies, and full-text search index (FTS5).
"""

from __future__ import annotations

import hashlib
import math
import os
import posixpath
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Optional

from pctx.models import Document, Section
from pctx.parser import parse_text

PARSER_VERSION = "2"  # Bump when section addresses or parsing semantics change.


class IndexNotFoundError(Exception):
    """Raised when .pctx/index.sqlite cannot be found."""
    pass


SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    root TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    summary TEXT,
    indexed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY,
    doc_id INTEGER NOT NULL,
    parent_id INTEGER,
    address TEXT NOT NULL UNIQUE,
    heading TEXT,
    slug TEXT NOT NULL,
    level INTEGER NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    estimated_tokens INTEGER NOT NULL,
    content TEXT NOT NULL,
    own_content TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(doc_id) REFERENCES documents(id) ON DELETE CASCADE,
    FOREIGN KEY(parent_id) REFERENCES sections(id) ON DELETE CASCADE
);

CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
    address UNINDEXED,
    heading,
    content
);

CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts_vocab USING fts5vocab(sections_fts, row);


"""


FTS_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS sections_fts_ai AFTER INSERT ON sections BEGIN
    INSERT INTO sections_fts(rowid, address, heading, content)
    VALUES (new.id, new.address, coalesce(new.heading, ''), new.own_content); END;""",
    """CREATE TRIGGER IF NOT EXISTS sections_fts_ad AFTER DELETE ON sections BEGIN
    DELETE FROM sections_fts WHERE rowid = old.id; END;""",
    """CREATE TRIGGER IF NOT EXISTS sections_fts_au AFTER UPDATE ON sections BEGIN
    DELETE FROM sections_fts WHERE rowid = old.id;
    INSERT INTO sections_fts(rowid, address, heading, content)
    VALUES (new.id, new.address, coalesce(new.heading, ''), new.own_content); END;""",
 )


def _sha256(text: str) -> str:
    """Hash text with the parser version to invalidate stale indexes."""
    return hashlib.sha256(f"v{PARSER_VERSION}\n{text}".encode("utf-8")).hexdigest()


def _iter_markdown_files(root: Path) -> Iterator[Path]:
    """Walk visible directories and report failures before pruning index rows."""
    directories = [root]
    while directories:
        directory = directories.pop()
        try:
            # Windows junctions can be reported as ordinary directories.
            if directory != root and directory.resolve() != directory:
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
                    elif fnmatch(entry.name, "*.md") and entry.is_file():
                        path = Path(entry.path)
                        if entry.is_symlink():
                            path = path.resolve()
                            if not fnmatch(path.name, "*.md"):
                                continue
                        yield path
        except (FileNotFoundError, NotADirectoryError):
            if directory == root:
                raise


def _extract_summary(sections: list[Section], raw_content: str, doc_path: str) -> str:
    """Extract L0 document summary using fallback order:
    1. First H1 heading
    2. First heading of any level
    3. First non-empty paragraph of body text (up to 200 chars)
    4. Document path
    """
    for s in sections:
        if s.level == 1 and s.heading:
            return s.heading.strip()
    for s in sections:
        if s.heading:
            return s.heading.strip()
    for line in raw_content.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("---"):
            return line[:200]
    return doc_path


def _edit_distance(a: str, b: str) -> int:
    """Compute Levenshtein edit distance using Wagner-Fischer DP."""
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _fuzzy_candidates(conn: sqlite3.Connection, term: str, limit: int = 8) -> list[str]:
    """Find indexed vocabulary terms within edit distance 1-2 of term."""
    t = term.lower()
    if len(t) < 3:
        return []
    max_edits = 2 if len(t) >= 6 else 1
    first = t[0]
    upper = chr(ord(first) + 1)

    rows = conn.execute(
        "SELECT term, cnt FROM sections_fts_vocab WHERE term >= ? AND term < ?",
        (first, upper),
    ).fetchall()

    scored: list[tuple[int, int, str]] = []
    for row in rows:
        cand = row["term"]
        if abs(len(cand) - len(t)) > max_edits:
            continue
        dist = _edit_distance(t, cand)
        if 0 < dist <= max_edits:
            scored.append((dist, -row["cnt"], cand))

    scored.sort()
    return [cand for _, _, cand in scored[:limit]]


def _tokenize_terms(text: str) -> Counter[str]:
    """Extract lowercase alphanumeric terms (len >= 2) with term frequencies."""
    return Counter(re.findall(r"[a-z0-9_]{2,}", text.lower()))


class Index:
    """Manages SQLite index database at .pctx/index.sqlite."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).resolve()
        self._conn: Optional[sqlite3.Connection] = None

    def __enter__(self) -> "Index":
        self._get_conn()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.executescript(SCHEMA)
            self._migrate_own_content(self._conn)
            for statement in FTS_TRIGGERS:
                self._conn.execute(statement)
        return self._conn

    @staticmethod
    def _migrate_own_content(conn: sqlite3.Connection) -> None:
        """Upgrade old indexes atomically without requiring source files."""
        if "own_content" in {row[1] for row in conn.execute("PRAGMA table_info(sections)")}:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sections)")}
            if "own_content" in columns:
                return
            for name in ("sections_fts_ai", "sections_fts_ad", "sections_fts_au"):
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute("ALTER TABLE sections ADD COLUMN own_content TEXT NOT NULL DEFAULT ''")
            rows = conn.execute(
                "SELECT id, parent_id, start_line, content FROM sections ORDER BY start_line"
            ).fetchall()
            first_child = {}
            for row in rows:
                if row["parent_id"] is not None:
                    first_child.setdefault(row["parent_id"], row["start_line"])
            for row in rows:
                end = first_child.get(row["id"])
                lines = row["content"].splitlines(keepends=True)
                own = (
                    "".join(lines[:max(0, end - row["start_line"])])
                    if end is not None else row["content"]
                )
                conn.execute("UPDATE sections SET own_content = ? WHERE id = ?", (own, row["id"]))
            conn.execute("DELETE FROM sections_fts")
            conn.execute(
                """INSERT INTO sections_fts(rowid, address, heading, content)
                   SELECT id, address, coalesce(heading, ''), own_content FROM sections"""
            )
            for statement in FTS_TRIGGERS:
                conn.execute(statement)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @classmethod
    def for_root(cls, root: str | Path) -> "Index":
        """Create or open Index for specified root directory."""
        root_path = Path(root).resolve()
        pctx_dir = root_path / ".pctx"
        pctx_dir.mkdir(parents=True, exist_ok=True)
        return cls(pctx_dir / "index.sqlite")

    @classmethod
    def find(cls, start_dir: str | Path | None = None, *, refresh: bool = False) -> "Index":
        """Find an ancestor's index and optionally refresh its root before returning."""
        start = Path(start_dir).resolve() if start_dir else Path.cwd().resolve()
        current = start
        while True:
            candidate = current / ".pctx" / "index.sqlite"
            if candidate.is_file():
                index = cls(candidate)
                if refresh:
                    try:
                        index.index_directory(current)
                    except BaseException:
                        index.close()
                        raise
                return index
            parent = current.parent
            if parent == current:
                break
            current = parent
        raise IndexNotFoundError(
            f"No pctx index found starting from '{start}'. Run 'pctx index <root>' first."
        )

    def index_directory(self, root: str | Path) -> dict[str, int]:
        """Index all Markdown files in root directory.

        Skips hidden files and directories (names starting with '.').
        Removes records for files deleted since last indexing.
        Returns a dict of counts: added, updated, unchanged, deleted.
        """
        root_path = Path(root).resolve()
        conn = self._get_conn()
        try:
            return self._index_directory(conn, root_path)
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) != sqlite3.SQLITE_BUSY:
                raise
            # An overlapping writer can invalidate a deferred transaction's
            # snapshot. Rescan under the write lock before applying changes.
            return self._index_directory(conn, root_path, immediate=True)

    def _index_directory(
        self, conn: sqlite3.Connection, root_path: Path, *, immediate: bool = False
    ) -> dict[str, int]:
        stats = {"added": 0, "updated": 0, "unchanged": 0, "deleted": 0}
        found_paths: set[str] = set()

        with conn:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            # Establish the SQLite snapshot before reading the filesystem.
            documents = self._indexed_documents(conn, root_path)
            if not documents and self.db_path == (root_path / ".pctx" / "index.sqlite").resolve():
                if self._relocate_root(conn, root_path):
                    documents = self._indexed_documents(conn, root_path)
            for file_path in sorted(_iter_markdown_files(root_path)):
                try:
                    relative = file_path.relative_to(root_path)
                except ValueError:
                    # Symlinks can point to files outside the indexed root.
                    continue
                rel_path = relative.as_posix()
                if rel_path in found_paths or any(part.startswith(".") for part in relative.parts):
                    continue
                try:
                    result = self._index_file(conn, file_path, root_path, rel_path, documents.get(rel_path))
                except (FileNotFoundError, NotADirectoryError):
                    # The path may have vanished since enumeration.
                    continue
                found_paths.add(rel_path)
                stats[result] += 1

            stats["deleted"] = self._remove_deleted(conn, documents, found_paths)
        return stats

    @staticmethod
    def _relocate_root(conn: sqlite3.Connection, root: Path) -> bool:
        # A repository can move with its index. The document paths are relative,
        # so rebase the stored root without rebuilding unchanged sections.
        roots = conn.execute("SELECT DISTINCT root FROM documents LIMIT 2").fetchall()
        if len(roots) == 1:
            conn.execute("UPDATE documents SET root = ?", (str(root),))
            return True
        return False

    def index_file(self, path: str | Path, root: str | Path) -> str:
        """Index a single Markdown file within root.

        Returns 'unchanged', 'updated', or 'added'.
        Performs upsert in a single transaction so partial updates do not occur.
        """
        file_path = Path(path).resolve()
        root_path = Path(root).resolve()
        rel_path = file_path.relative_to(root_path).as_posix()
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id, content_hash FROM documents WHERE path = ? AND root = ?",
                (rel_path, str(root_path)),
            ).fetchone()
            return self._index_file(conn, file_path, root_path, rel_path, existing)

    def _index_file(
        self, conn: sqlite3.Connection, file_path: Path, root_path: Path, rel_path: str,
        existing: sqlite3.Row | None,
    ) -> str:
        content = file_path.read_text(encoding="utf-8")
        content_hash = _sha256(content)

        if existing and existing["content_hash"] == content_hash:
            return "unchanged"

        sections = parse_text(content, rel_path)
        summary = _extract_summary(sections, content, rel_path)
        now = datetime.now(timezone.utc).isoformat()

        if existing:
            # Delete old document record — CASCADE deletes sections & FTS trigger cleans FTS
            conn.execute("DELETE FROM documents WHERE id = ?", (existing["id"],))

        cur = conn.execute(
            """INSERT INTO documents (path, root, content_hash, summary, indexed_at)
               VALUES (?, ?, ?, ?, ?)""",
            (rel_path, str(root_path), content_hash, summary, now),
        )
        doc_id = cur.lastrowid

        address_to_id: dict[str, int] = {}
        first_children: dict[str, Section] = {}
        ancestors: list[Section] = []
        for item in sections:
            while ancestors and ancestors[-1].level >= item.level:
                ancestors.pop()
            if ancestors:
                first_children.setdefault(ancestors[-1].address, item)
            ancestors.append(item)
        for sec in sections:
            first_child = first_children.get(sec.address)
            own_content = ("".join(sec.content.splitlines(keepends=True)[:max(0, first_child.start_line - sec.start_line)])
                           if first_child else sec.content)
            parent_id: Optional[int] = None
            if sec.level > 0:
                if "#" in sec.address:
                    doc_part, frag = sec.address.split("#", 1)
                    if "/" in frag:
                        parent_frag = frag.rsplit("/", 1)[0]
                        parent_addr = f"{doc_part}#{parent_frag}"
                    else:
                        parent_addr = doc_part
                    parent_id = address_to_id.get(parent_addr)

            cur_sec = conn.execute(
                """INSERT INTO sections
                   (doc_id, parent_id, address, heading, slug, level,
                    start_line, end_line, estimated_tokens, content, own_content)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    doc_id,
                    parent_id,
                    sec.address,
                    sec.heading,
                    sec.slug,
                    sec.level,
                    sec.start_line,
                    sec.end_line,
                    sec.estimated_tokens,
                    sec.content,
                    own_content,
                ),
            )
            sec_id = cur_sec.lastrowid
            address_to_id[sec.address] = sec_id
            sec.id = sec_id
            sec.doc_id = doc_id
            sec.parent_id = parent_id

        return "updated" if existing else "added"

    def remove_deleted(self, root: str | Path, found_paths: set[str]) -> int:
        """Remove document records for files that no longer exist on disk."""
        conn = self._get_conn()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            documents = self._indexed_documents(conn, Path(root).resolve())
            return self._remove_deleted(conn, documents, found_paths)

    @staticmethod
    def _indexed_documents(conn: sqlite3.Connection, root: Path) -> dict[str, sqlite3.Row]:
        rows = conn.execute(
            "SELECT id, path, content_hash FROM documents WHERE root = ?",
            (str(root),),
        )
        return {row["path"]: row for row in rows}

    @staticmethod
    def _remove_deleted(
        conn: sqlite3.Connection, documents: dict[str, sqlite3.Row], found_paths: set[str]
    ) -> int:
        deleted = 0
        for path, row in documents.items():
            if path not in found_paths:
                conn.execute("DELETE FROM documents WHERE id = ?", (row["id"],))
                deleted += 1
        return deleted

    def get_documents(
        self,
        *,
        prefix: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Document]:
        """Return indexed documents sorted by path, optionally scoped and paginated."""
        conn = self._get_conn()
        query = "SELECT id, path, root, content_hash, summary FROM documents"
        params: list[str | int] = []
        if prefix is not None:
            scope = posixpath.normpath(prefix.replace("\\", "/"))
            if scope != ".":
                query += " WHERE path = ? OR instr(path, ?) = 1"
                params.extend([scope, scope + "/"])
        query += " ORDER BY path LIMIT ? OFFSET ?"
        params.extend([limit if limit is not None else -1, offset])
        rows = conn.execute(query, params).fetchall()
        return [
            Document(
                id=r["id"],
                path=r["path"],
                root=r["root"],
                content_hash=r["content_hash"],
                summary=r["summary"],
            )
            for r in rows
        ]

    def get_document(self, path: str) -> Optional[Document]:
        """Return Document by relative path, or None."""
        conn = self._get_conn()
        r = conn.execute(
            "SELECT id, path, root, content_hash, summary FROM documents WHERE path = ?",
            (path,),
        ).fetchone()
        if not r:
            return None
        return Document(
            id=r["id"],
            path=r["path"],
            root=r["root"],
            content_hash=r["content_hash"],
            summary=r["summary"],
        )

    def get_sections(self, doc_path: str) -> list[Section]:
        """Return all sections for a document, ordered by start_line."""
        conn = self._get_conn()
        rows = conn.execute(
            """SELECT s.* FROM sections s
               JOIN documents d ON s.doc_id = d.id
               WHERE d.path = ?
               ORDER BY s.start_line, s.level""",
            (doc_path,),
        ).fetchall()
        return [_row_to_section(r) for r in rows]

    def get_section(self, address: str) -> Optional[Section]:
        """Return single section matching given address, or None."""
        conn = self._get_conn()
        r = conn.execute(
            "SELECT * FROM sections WHERE address = ?",
            (address,),
        ).fetchone()
        if not r:
            return None
        return _row_to_section(r)

    def get_children(self, section_id: int) -> list[Section]:
        """Return immediate children of a section."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM sections WHERE parent_id = ? ORDER BY start_line",
            (section_id,),
        ).fetchall()
        return [_row_to_section(r) for r in rows]

    def _run_fts_query(
        self,
        conn: sqlite3.Connection,
        fts_query: str,
        limit: int,
        offset: int,
        highlight: tuple[str, str],
        doc_scope: Optional[str],
        dedup: bool,
    ) -> tuple[list[sqlite3.Row], int]:
        """Run an FTS5 query with optional doc_scope, dedup, and pagination."""
        hl_start, hl_end = highlight
        where_clauses = ["sections_fts MATCH ?"]
        params: list[object] = [hl_start, hl_end, fts_query]
        join_sql = "JOIN sections s ON s.id = sections_fts.rowid"

        if doc_scope:
            scope = doc_scope.replace("\\", "/")
            if scope.startswith("./"):
                scope = scope[2:]
            escaped = scope.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            join_sql += " JOIN documents d ON d.id = s.doc_id"
            if scope.endswith("/"):
                where_clauses.append("d.path LIKE ? ESCAPE '\\'")
                params.append(f"{escaped}%")
            else:
                where_clauses.append("(d.path = ? OR d.path LIKE ? ESCAPE '\\')")
                params.extend([scope, f"{escaped}/%"])

        # dedup remains accepted for API compatibility: own-body matches are independent.
        fetch_limit = max(offset + limit, 100)
        params.append(fetch_limit)
        where_sql = " AND ".join(where_clauses)

        try:
            rows = conn.execute(
                f"""SELECT sections_fts.address, sections_fts.heading,
                           snippet(sections_fts, -1, ?, ?, '...', 30) AS snippet,
                           bm25(sections_fts, 0.0, 10.0, 1.0) AS score,
                           s.doc_id, s.start_line, s.end_line, s.level
                    FROM sections_fts
                    {join_sql}
                    WHERE {where_sql}
                    ORDER BY score
                    LIMIT ?""",
                tuple(params),
            ).fetchall()
        except sqlite3.OperationalError:
            return [], 0

        total_hits = min(len(rows), 100)
        return rows[offset : offset + limit], total_hits

    def _execute_search(
        self,
        query: str,
        limit: int = 20,
        offset: int = 0,
        highlight: tuple[str, str] = ("<b>", "</b>"),
        doc_scope: Optional[str] = None,
        prefix: bool = False,
        dedup: bool = True,
        fuzzy: bool = False,
    ) -> tuple[list[dict], int]:
        """Execute search and return (page_results, total_hits_capped)."""
        if not query or not query.strip():
            return [], 0

        conn = self._get_conn()

        raw_terms = []
        for term in query.strip().split():
            clean_term = "".join(c for c in term if c.isalnum() or c in (".", "-", "_"))
            if any(c.isalnum() for c in clean_term):
                raw_terms.append(clean_term)

        if not raw_terms:
            return [], 0

        def _fmt_term(t: str) -> str:
            return f'"{t}"*' if prefix else f'"{t}"'

        fts_query = " AND ".join(_fmt_term(t) for t in raw_terms)
        page_rows, total_hits = self._run_fts_query(
            conn, fts_query, limit, offset, highlight, doc_scope, dedup
        )

        if page_rows or not fuzzy:
            match_kind = "prefix" if prefix else "exact"
            results = [
                {
                    "address": r["address"],
                    "heading": r["heading"],
                    "snippet": r["snippet"],
                    "score": r["score"],
                    "match_kind": match_kind,
                }
                for r in page_rows
            ]
            return results, total_hits

        # Fuzzy fallback: replace terms that have no hits with edit-distance candidates
        fuzzy_clauses: list[str] = []
        corrections: list[tuple[str, str]] = []
        for t in raw_terms:
            has_hit = conn.execute(
                "SELECT 1 FROM sections_fts WHERE sections_fts MATCH ? LIMIT 1",
                (_fmt_term(t),),
            ).fetchone()
            if has_hit:
                fuzzy_clauses.append(_fmt_term(t))
            else:
                cands = _fuzzy_candidates(conn, t)
                if not cands:
                    return [], 0
                or_group = " OR ".join(_fmt_term(c) for c in cands)
                fuzzy_clauses.append(f"({or_group})")
                corrections.append((t, cands[0]))

        if not corrections:
            return [], 0

        fuzzy_fts = " AND ".join(fuzzy_clauses)
        page_rows, total_hits = self._run_fts_query(
            conn, fuzzy_fts, limit, offset, highlight, doc_scope, dedup
        )
        matched_term = ", ".join(c for _, c in corrections)
        results = [
            {
                "address": r["address"],
                "heading": r["heading"],
                "snippet": r["snippet"],
                "score": r["score"],
                "match_kind": "fuzzy",
                "matched_term": matched_term,
            }
            for r in page_rows
        ]
        return results, total_hits

    def search(
        self,
        query: str,
        limit: int = 20,
        offset: int = 0,
        highlight: tuple[str, str] = ("<b>", "</b>"),
        doc_scope: Optional[str] = None,
        prefix: bool = False,
        dedup: bool = True,
        fuzzy: bool = False,
    ) -> list[dict]:
        """Full-text search over indexed sections using BM25 ranking.

        Headings are weighted 10x higher than body content.
        """
        results, _ = self._execute_search(
            query,
            limit=limit,
            offset=offset,
            highlight=highlight,
            doc_scope=doc_scope,
            prefix=prefix,
            dedup=dedup,
            fuzzy=fuzzy,
        )
        return results

    def search_paginated(
        self,
        query: str,
        limit: int = 20,
        offset: int = 0,
        highlight: tuple[str, str] = ("<b>", "</b>"),
        doc_scope: Optional[str] = None,
        prefix: bool = False,
        dedup: bool = True,
        fuzzy: bool = False,
    ) -> tuple[list[dict], int]:
        """Full-text search returning (results, total_hits)."""
        return self._execute_search(
            query,
            limit=limit,
            offset=offset,
            highlight=highlight,
            doc_scope=doc_scope,
            prefix=prefix,
            dedup=dedup,
            fuzzy=fuzzy,
        )

    def similar(self, address: str, top: int = 5) -> list[dict]:
        """Find sections most similar to the given address using TF-IDF cosine similarity."""
        target = self.get_section(address)
        if target is None or top <= 0:
            return []

        tf_target = _tokenize_terms(target.content)
        if not tf_target:
            return []

        conn = self._get_conn()
        total_docs_row = conn.execute("SELECT COUNT(*) AS cnt FROM sections").fetchone()
        total_docs = total_docs_row["cnt"] if total_docs_row else 1

        def _fetch_df_map(terms: list[str]) -> dict[str, int]:
            if not terms:
                return {}
            placeholders = ",".join("?" for _ in terms)
            rows = conn.execute(
                f"SELECT term, doc FROM sections_fts_vocab WHERE term IN ({placeholders})",
                tuple(terms),
            ).fetchall()
            return {r["term"]: r["doc"] for r in rows}

        df_map = _fetch_df_map(list(tf_target.keys()))

        def _tfidf_vec(tf: Counter[str], dfs: dict[str, int]) -> dict[str, float]:
            vec: dict[str, float] = {}
            for term, count in tf.items():
                df = dfs.get(term, 1)
                idf = math.log((total_docs + 1) / (df + 1)) + 1.0
                vec[term] = count * idf
            return vec

        v_target = _tfidf_vec(tf_target, df_map)
        norm_target = math.sqrt(sum(w * w for w in v_target.values()))
        if norm_target == 0.0:
            return []

        top_terms = [t for t, _ in sorted(v_target.items(), key=lambda x: -x[1])[:25]]
        fts_query = " OR ".join(f'"{t}"' for t in top_terms)

        exclude_sql = "s.address != ?"
        params: list[object] = [fts_query, target.address]
        if target.level == 0:
            exclude_sql += " AND s.doc_id != ?"
            params.append(target.doc_id)
        else:
            exclude_sql += " AND NOT (s.doc_id = ? AND s.level = 0)"
            params.append(target.doc_id)
        params.append(max(top * 10, 50))

        try:
            cand_rows = conn.execute(
                f"""SELECT s.address, s.heading, s.content, s.estimated_tokens
                    FROM sections_fts
                    JOIN sections s ON s.id = sections_fts.rowid
                    WHERE sections_fts MATCH ? AND {exclude_sql}
                    LIMIT ?""",
                tuple(params),
            ).fetchall()
        except sqlite3.OperationalError:
            return []

        scored: list[dict] = []
        for row in cand_rows:
            tf_cand = _tokenize_terms(row["content"])
            if not tf_cand:
                continue
            missing_terms = [t for t in tf_cand if t not in df_map]
            if missing_terms:
                df_map.update(_fetch_df_map(missing_terms))
            v_cand = _tfidf_vec(tf_cand, df_map)
            norm_cand = math.sqrt(sum(w * w for w in v_cand.values()))
            if norm_cand == 0.0:
                continue

            overlap = {t: v_target[t] * v_cand[t] for t in v_target if t in v_cand}
            if not overlap:
                continue
            dot = sum(overlap.values())
            score = min(1.0, round(dot / (norm_target * norm_cand), 4))
            if score <= 0.0:
                continue

            shared_terms = [t for t, _ in sorted(overlap.items(), key=lambda x: -x[1])[:8]]
            scored.append(
                {
                    "address": row["address"],
                    "heading": row["heading"],
                    "score": score,
                    "shared_terms": shared_terms,
                    "estimated_tokens": row["estimated_tokens"],
                }
            )

        scored.sort(key=lambda r: (-r["score"], r["address"]))
        return scored[:top]


def _row_to_section(row: sqlite3.Row) -> Section:
    return Section(
        id=row["id"],
        doc_id=row["doc_id"],
        parent_id=row["parent_id"],
        address=row["address"],
        heading=row["heading"],
        slug=row["slug"],
        level=row["level"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        estimated_tokens=row["estimated_tokens"],
        content=row["content"],
    )


# ---------------------------------------------------------------------------
# Module-level convenience functions
# ---------------------------------------------------------------------------

def init_db(db_path: str | Path) -> Index:
    """Create or open the SQLite database and apply schema migrations."""
    idx = Index(db_path)
    idx._get_conn()
    return idx


def index_root(root: str | Path, db_path: Optional[str | Path] = None) -> dict[str, int]:
    """Walk root, parse Markdown files, and upsert into the index."""
    idx = Index(db_path) if db_path else Index.for_root(root)
    try:
        return idx.index_directory(root)
    finally:
        idx.close()
