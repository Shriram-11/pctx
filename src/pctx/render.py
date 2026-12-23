"""Text and JSON rendering for pctx output.

Implements formatting for ls, outline, and show commands,
including token estimation, depth-limited child stubs,
and hierarchical truncation.
"""

from __future__ import annotations

import json
import re
from typing import Optional

from pctx.models import Document, Section
from pctx.parser import estimate_tokens


# ---------------------------------------------------------------------------
# Truncation helpers
# ---------------------------------------------------------------------------

def truncate_content(
    content: str, max_tokens: int
) -> tuple[str, bool]:
    """Return an exact prefix, preferring paragraph and then line boundaries."""
    if max_tokens < 1:
        raise ValueError("max_tokens must be positive")

    # estimate_tokens floors the byte count divided by four. Decode only
    # complete characters so even a one-token page advances by at least one.
    limit = max_tokens * 4 + 3
    raw = content[:limit + 1].encode("utf-8")
    if len(raw) <= limit:
        return content, False
    prefix = raw[:limit].decode("utf-8", errors="ignore")
    for separator in ("\n\n", "\n"):
        # Include separators as far as they fit. Never strip source text,
        # because the length of this prefix is also the cursor advance.
        boundary = content.rfind(separator, 0, len(prefix) + len(separator))
        if boundary > 0 and prefix[:boundary].strip():
            return prefix[:boundary + len(separator)], True
    return prefix, True


# ---------------------------------------------------------------------------
# LS rendering
# ---------------------------------------------------------------------------

def render_ls_text(
    documents: list[Document],
    token_counts: Optional[dict[str, int]] = None,
    *,
    compact: bool = False,
) -> str:
    """Render documents list as clean compact text."""
    if compact:
        return "\n".join(doc.path for doc in documents)
    if not documents:
        return "No documents indexed."

    token_counts = token_counts or {}
    lines = []
    for doc in documents:
        tokens_str = f" (~{token_counts[doc.path]} tokens)" if doc.path in token_counts else ""
        summary_str = f"  {doc.summary}" if doc.summary else ""
        lines.append(f"{doc.path}{tokens_str}{summary_str}")

    return "\n".join(lines)


def render_ls_json(
    documents: list[Document],
    token_counts: Optional[dict[str, int]] = None,
    *,
    compact: bool = False,
) -> str:
    """Render documents list as JSON."""
    if compact:
        return json.dumps([doc.path for doc in documents])
    token_counts = token_counts or {}
    items = []
    for doc in documents:
        item = {
            "path": doc.path,
            "summary": doc.summary,
        }
        if doc.path in token_counts:
            item["estimated_tokens"] = token_counts[doc.path]
        items.append(item)
    return json.dumps(items, indent=2)


# ---------------------------------------------------------------------------
# OUTLINE rendering
# ---------------------------------------------------------------------------

def render_outline_text(
    sections: list[Section],
    depth: Optional[int] = None,
) -> str:
    """Render heading hierarchy with addresses and token estimates."""
    lines = []
    # Filter out L0 root
    headings = [s for s in sections if s.level > 0]
    if depth is not None:
        headings = [s for s in headings if s.level <= depth]

    if not headings:
        return "No headings found."

    for s in headings:
        indent = "  " * (s.level - 1)
        prefix = "#" * s.level
        heading_text = s.heading or "(untitled)"
        lines.append(f"{indent}{prefix} {heading_text}  [{s.address}]  (~{s.estimated_tokens} tokens)")

    return "\n".join(lines)


def render_outline_json(
    sections: list[Section],
    depth: Optional[int] = None,
) -> str:
    """Render heading hierarchy as JSON."""
    headings = [s for s in sections if s.level > 0]
    if depth is not None:
        headings = [s for s in headings if s.level <= depth]

    items = [
        {
            "address": s.address,
            "heading": s.heading,
            "level": s.level,
            "estimated_tokens": s.estimated_tokens,
            "start_line": s.start_line,
            "end_line": s.end_line,
        }
        for s in headings
    ]
    return json.dumps(items, indent=2)


# ---------------------------------------------------------------------------
# SHOW rendering
# ---------------------------------------------------------------------------

def parse_show_address(address: str, depth: int | None = None) -> tuple[str, int | None, int]:
    """Resolve a show cursor to its original section, depth and character offset."""
    base, marker, cursor = address.rpartition("::offset=")
    if not marker:
        return address, depth, 0
    match = re.fullmatch(r"([1-9][0-9]*)(?::depth=([0-9]+))?", cursor)
    if not base or not match:
        raise ValueError("Invalid continuation address")
    saved_depth = int(match[2]) if match[2] is not None else None
    if depth is not None and depth != saved_depth:
        raise ValueError("--depth conflicts with the continuation address")
    return base, saved_depth, int(match[1])


def _show_content(section: Section, all_sections: list[Section], depth: int | None,
                  max_tokens: int | None, offset: int = 0):
    """Page through the same depth-filtered text on every invocation."""
    if depth is not None and depth < 0:
        raise ValueError("depth must be nonnegative")
    children = {
        s.start_line: s for s in all_sections
        if s.level > section.level and section.start_line <= s.start_line
        and s.end_line <= section.end_line
    }
    lines = []
    branches = []
    position = 0
    hidden_until = -1
    for number, line in enumerate(section.content.splitlines(keepends=True), section.start_line):
        if number <= hidden_until:
            continue
        child = children.get(number)
        if child:
            hidden = depth is not None and child.level - section.level > depth
            branches.append((position, child, hidden))
            if hidden:
                hidden_until = child.end_line
                continue
        lines.append(line)
        position += len(line)

    visible = "".join(lines)
    if offset < 0 or (offset and offset >= len(visible)):
        raise ValueError("Continuation offset outside the visible section")
    content = visible[offset:]
    truncated = False
    continuation = None
    if max_tokens is not None:
        content, truncated = truncate_content(content, max_tokens)
    end = offset + len(content)
    if truncated:
        continuation = f"{section.address}::offset={end}"
        if depth is not None:
            continuation += f":depth={depth}"

    stubs = []
    omitted_until = -1
    for start, child, hidden in branches:
        if child.start_line <= omitted_until:
            continue
        if hidden or (truncated and start >= end):
            stubs.append(child)
            omitted_until = child.end_line
            # A bare child is equivalent only when it starts at the cursor,
            # covers the remaining content, and retains unlimited depth.
            if depth is None and child.end_line == section.end_line and end == start:
                continuation = child.address
    return content, stubs, truncated, continuation


def render_show_text(section: Section, all_sections: list[Section], depth: Optional[int] = None,
                     max_tokens: Optional[int] = None, *, offset: int = 0) -> str:
    """Render section content in text mode with depth stubs and truncation."""
    content, stubs, truncated, continuation = _show_content(section, all_sections, depth, max_tokens, offset)
    parts = [content if truncated else content.rstrip()]
    if truncated:
        parts.append("\n\n[TRUNCATED]")
        if continuation:
            parts.append(f"\nContinue from: {continuation}")
    if stubs:
        parts.append("\n\nSub-sections:")
        for stub in stubs:
            parts.append(f"\n  → {stub.address}  {stub.heading or ''}  (~{stub.estimated_tokens} tokens)")
    return "".join(parts)


def render_show_json(section: Section, all_sections: list[Section], depth: Optional[int] = None,
                     max_tokens: Optional[int] = None, *, offset: int = 0) -> str:
    """Render section content as JSON with stubs and truncation metadata."""
    content, stubs, truncated, continuation = _show_content(section, all_sections, depth, max_tokens, offset)
    return json.dumps({
        "address": section.address, "heading": section.heading, "level": section.level,
        "estimated_tokens": estimate_tokens(content), "content": content,
        "truncated": truncated, "continuation_address": continuation,
        "stubs": [{"address": stub.address, "heading": stub.heading, "level": stub.level,
                   "estimated_tokens": stub.estimated_tokens} for stub in stubs],
    }, indent=2)


# ---------------------------------------------------------------------------
# SEARCH rendering
# ---------------------------------------------------------------------------

def render_search_text(results: list[dict], query: Optional[str] = None) -> str:
    """Render search results as text."""
    if not results:
        return "No results found."

    lines = []
    if results[0].get("match_kind") == "fuzzy" and results[0].get("matched_term"):
        orig = f'"{query}"' if query else "query"
        lines.append(f'(fuzzy match: {orig} → "{results[0]["matched_term"]}")')
        lines.append("")

    for r in results:
        heading_part = f"  {r['heading']}" if r.get("heading") else ""
        lines.append(f"{r['address']}{heading_part}")
        if r.get("snippet"):
            snippet = r["snippet"].replace("<b>", "**").replace("</b>", "**")
            lines.append(f"  {snippet}")
        lines.append("")

    return "\n".join(lines).rstrip()


def render_search_json(
    results: list[dict],
    total_hits: Optional[int] = None,
    offset: Optional[int] = None,
) -> str:
    """Render search results as JSON."""
    if total_hits is not None and offset is not None:
        return json.dumps(
            {
                "results": results,
                "total_hits": total_hits,
                "offset": offset,
            },
            indent=2,
        )
    return json.dumps(results, indent=2)


# ---------------------------------------------------------------------------
# SIMILAR rendering
# ---------------------------------------------------------------------------

def render_similar_text(results: list[dict]) -> str:
    """Render similar section results as text."""
    if not results:
        return "No similar sections found."

    lines = []
    for r in results:
        heading = r.get("heading") or ""
        lines.append(f"{r['address']:<36} {heading:<20} score: {r['score']:.2f}")
    return "\n".join(lines)


def render_similar_json(results: list[dict]) -> str:
    """Render similar section results as JSON."""
    return json.dumps(results, indent=2)
