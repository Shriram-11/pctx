"""Text and JSON rendering for pctx output.

Implements formatting for ls, outline, and show commands,
including token estimation, depth-limited child stubs,
and hierarchical truncation.
"""

from __future__ import annotations

import json
from typing import Optional

from pctx.models import Document, Section
from pctx.parser import estimate_tokens


# ---------------------------------------------------------------------------
# Truncation helpers
# ---------------------------------------------------------------------------

def truncate_content(
    content: str, max_tokens: int
) -> tuple[str, bool]:
    """Truncate content to respect max_tokens.

    Priority:
      1. Include complete paragraphs
      2. If a single paragraph exceeds the budget, truncate at word/line boundary
    Returns (truncated_content, was_truncated).
    """
    if estimate_tokens(content) <= max_tokens:
        return content, False

    paragraphs = content.split("\n\n")
    included_paras: list[str] = []
    current_tokens = 0

    for p in paragraphs:
        p_with_sep = (p + "\n\n") if included_paras else p
        p_tokens = estimate_tokens(p_with_sep)
        if current_tokens + p_tokens <= max_tokens:
            included_paras.append(p)
            current_tokens += p_tokens
        else:
            break

    if included_paras:
        return "\n\n".join(included_paras).strip(), True

    # Even the first paragraph exceeds max_tokens: truncate lines
    lines = content.splitlines()
    included_lines: list[str] = []
    line_tokens = 0
    for line in lines:
        l_tokens = estimate_tokens(line + "\n")
        if line_tokens + l_tokens <= max_tokens:
            included_lines.append(line)
            line_tokens += l_tokens
        else:
            break

    if included_lines:
        return "\n".join(included_lines).strip(), True

    # Fallback to byte slice
    max_bytes = max(1, max_tokens * 4)
    raw = content.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return raw.strip(), True


# ---------------------------------------------------------------------------
# LS rendering
# ---------------------------------------------------------------------------

def render_ls_text(
    documents: list[Document],
    token_counts: Optional[dict[str, int]] = None,
) -> str:
    """Render documents list as clean compact text."""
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
) -> str:
    """Render documents list as JSON."""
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

def _show_content(section: Section, all_sections: list[Section], depth: Optional[int], max_tokens: Optional[int]):
    """Select visible lines in source order and retain the first omitted branches."""
    children = sorted((s for s in all_sections if s.level > section.level
                       and s.start_line >= section.start_line and s.end_line <= section.end_line),
                      key=lambda s: (s.start_line, s.level))
    lines = section.content.splitlines(keepends=True)
    stubs: list[Section] = []
    hidden_until = -1
    if depth is not None:
        for child in children:
            relative = child.level - section.level if section.level else child.level
            if relative > depth and child.start_line > hidden_until:
                stubs.append(child)
                hidden_until = child.end_line
    visible = []
    line_numbers = []
    for i, line in enumerate(lines):
        number = section.start_line + i
        if not any(stub.start_line <= number <= stub.end_line for stub in stubs):
            visible.append(line)
            line_numbers.append(number)
    content = "".join(visible)
    truncated = False
    continuation = None
    if max_tokens is not None:
        content, truncated = truncate_content(content, max_tokens)
        if truncated:
            consumed = len(content)
            pos = 0
            omitted_line = section.start_line
            for line, number in zip(visible, line_numbers):
                remaining = line[max(0, consumed - pos):]
                if pos + len(line) > consumed and remaining.strip():
                    omitted_line = number
                    break
                pos += len(line)
            containing = [c for c in children if c.start_line <= omitted_line <= c.end_line]
            continuation = max(containing, key=lambda c: c.level).address if containing else section.address
            # Add first omitted branches, retaining depth stubs and avoiding nested duplicates.
            for child in children:
                if child.start_line < omitted_line:
                    continue
                if any(stub.start_line <= child.start_line <= stub.end_line for stub in stubs):
                    continue
                stubs.append(child)
            stubs.sort(key=lambda child: child.start_line)
    return content, stubs, truncated, continuation


def render_show_text(section: Section, all_sections: list[Section], depth: Optional[int] = None,
                     max_tokens: Optional[int] = None) -> str:
    """Render section content in text mode with depth stubs and truncation."""
    content, stubs, truncated, continuation = _show_content(section, all_sections, depth, max_tokens)
    parts = [content.rstrip()]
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
                     max_tokens: Optional[int] = None) -> str:
    """Render section content as JSON with stubs and truncation metadata."""
    content, stubs, truncated, continuation = _show_content(section, all_sections, depth, max_tokens)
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
