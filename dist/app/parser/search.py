"""Shared plain-text search across normalized chapter HTML (EPUB & legacy)."""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List

from selectolax.lexbor import LexborHTMLParser as HTMLParser

_SEARCH_BLOCK_TAGS = frozenset({
    "p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "section", "article", "header", "footer", "ul", "ol", "table",
    "thead", "tbody", "tfoot", "pre", "hr", "dd", "dt", "figure", "figcaption",
    "n", "nav", "aside", "main", "details", "summary",
})

# Inline formatting: concatenate so `the ne<em>xt</em> day` stays `the next day`.
_SEARCH_GLUE_TAGS = frozenset({
    "em", "i", "b", "strong", "u", "s", "strike", "del", "ins", "mark",
    "small", "big", "sub", "sup", "span", "font", "a", "abbr", "cite",
    "q", "code", "dfn", "ruby", "rt", "rp",
})

_WORD_CHAR_RE = re.compile(r"\w")


def html_to_search_text(page_html: str) -> str:
    """Extract plain text for search: keep word spacing, never split words at inline tags."""
    tree = HTMLParser(page_html or "")
    target = tree.body or tree.root
    if target is None:
        return ""

    parts: List[str] = []
    only_glue_since_text = True
    crossed_block = False

    def append_text(text: str) -> None:
        nonlocal only_glue_since_text, crossed_block
        if not text:
            return
        if parts:
            prev = parts[-1]
            has_ws = prev[-1].isspace() or text[0].isspace()
            if not has_ws and (crossed_block or not only_glue_since_text):
                parts.append(" ")
        parts.append(text)
        only_glue_since_text = True
        crossed_block = False

    def walk(node) -> None:
        nonlocal only_glue_since_text, crossed_block
        child = node.child
        while child is not None:
            nxt = child.next
            tag = child.tag
            if tag == "-text":
                append_text(child.text(strip=False) or "")
            elif tag not in ("script", "style", "rt", "rp"):
                is_block = tag in _SEARCH_BLOCK_TAGS
                is_glue = tag in _SEARCH_GLUE_TAGS
                if is_block:
                    crossed_block = True
                elif not is_glue:
                    only_glue_since_text = False
                walk(child)
                if is_block:
                    crossed_block = True
                elif not is_glue:
                    only_glue_since_text = False
            child = nxt

    walk(target)
    return "".join(parts)


def escape_search_query(q_norm: str) -> str:
    """Escape each word token individually and join with `\\s+`, handling smart quotes."""
    tokens = [token for token in re.split(r"\s+", q_norm) if token]
    escaped_tokens = [
        re.escape(token).replace("'", r"['‘’´`]").replace('"', r'["“”]')
        for token in tokens
    ]
    return r"\s+".join(escaped_tokens)


def search_pages_text(
    pages_iter: Iterable[tuple],
    query: str,
    match_case: bool = False,
    whole_word: bool = False,
) -> List[Dict[str, Any]]:
    """Shared plain-text search across `(page_index, page_html)` pairs."""
    if not query or not query.strip():
        return []
    q_norm = (
        query.strip()
        .replace("‘", "'")
        .replace("’", "'")
        .replace("´", "'")
        .replace("`", "'")
        .replace("“", '"')
        .replace("”", '"')
    )
    flags = 0 if match_case else re.IGNORECASE
    escaped_q = escape_search_query(q_norm)
    if not escaped_q:
        return []

    if whole_word:
        # Only anchor with \b on edges that are word characters so queries like
        # `"hello"`, `Dr.`, or `C++` still match cleanly.
        prefix = r"\b" if _WORD_CHAR_RE.match(q_norm[0]) else r"(?<!\w)"
        suffix = r"\b" if _WORD_CHAR_RE.match(q_norm[-1]) else r"(?!\w)"
        pattern_str = f"{prefix}{escaped_q}{suffix}"
    else:
        pattern_str = escaped_q

    try:
        pattern = re.compile(pattern_str, flags)
    except re.error:
        return []

    matches: List[Dict[str, Any]] = []
    for page_index, page_html in pages_iter:
        if not page_html:
            continue
        page_text = html_to_search_text(page_html)
        for match in pattern.finditer(page_text):
            pos = match.start()
            context_start = max(0, pos - 50)
            context_end = min(len(page_text), match.end() + 50)
            snippet = page_text[context_start:context_end].strip()
            if context_start > 0:
                snippet = "..." + snippet
            if context_end < len(page_text):
                snippet = snippet + "..."
            matches.append({
                "page_index": page_index,
                "snippet": snippet,
                "position": pos,
            })
    return matches


def group_search_matches(
    raw_matches: List[Dict[str, Any]],
    query: str,
    *,
    max_per_page: int = 3,
) -> Dict[str, Any]:
    """Group flat match records into the `{results, total_matches, query, pages_with_matches}` shape."""
    page_map: Dict[int, List[Dict[str, Any]]] = {}
    for match in raw_matches:
        p_idx = match["page_index"]
        page_map.setdefault(p_idx, []).append({
            "position": match["position"],
            "snippet": match["snippet"],
        })
    results = [
        {
            "page_index": p_idx,
            "match_count": len(m_list),
            "matches": m_list[:max_per_page],
        }
        for p_idx, m_list in sorted(page_map.items())
    ]
    return {
        "results": results,
        "total_matches": len(raw_matches),
        "query": query,
        "pages_with_matches": len(results),
    }
