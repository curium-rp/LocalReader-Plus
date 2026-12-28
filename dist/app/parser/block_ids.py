"""Scoped per-chapter TTS / reader block ID assignment (`s_0`, `s_1`, ...).

Improvements over legacy `assign_epub_block_ids`:
- Rescues mixed-content containers (`<li>Lead text<ul><li>Sub</li></ul></li>`,
  `<div>Intro<p>Body</p></div>`) by wrapping direct inline runs in `<p>` so TTS
  and progress tracking never skip them.
- Preserves semantic structure of `<dt>`, `<dd>`, `<figcaption>`, and `<summary>`
  instead of turning them into `<p>` (which broke `<dl>` and `<details>`).
- Never duplicates `data-orig-id` across both outer wrapper (`<li>`/`<blockquote>`)
  and inner `<p>`.
- Unwraps bare `<div><s>...</s></div>` wrappers so scene breaks stay clean `<s>`.
- Recognizes `<image>` alongside `<img>` in media-only blocks and preserves
  `.external-link` and footnote anchors when unwrapping image wrappers.
"""
from __future__ import annotations

import html
from typing import Dict, List, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from .dom import (
    DeferredDomBatch,
    attrs_to_html,
    get_attr,
    get_inner_html,
    has_class,
    has_descendant_tag,
    is_blank_text,
    iter_children,
    nodes_in_document_order,
    replace_with_html,
    safe_unwrap,
    set_attr,
    sync_node_attrs,
)
from .semantic_classes import (
    CONTAINER_BLOCK_TAGS,
    HEADING_TAGS_TUPLE,
    PROTECTED_CLASSES,
)

# Tags that directly receive `id="s_N"` without changing tag name.
_PRESERVE_TAGS = frozenset({
    *HEADING_TAGS_TUPLE,
    "p", "pre", "td", "th", "dt", "dd", "figcaption", "summary",
})

# Wrapper tags that wrap their text in an inner `<p id="s_N">`.
_INNER_P_WRAP_TAGS = frozenset({"li", "blockquote", "figure"})

_BLOCK_TAGS: Tuple[str, ...] = (
    "p", "div", *HEADING_TAGS_TUPLE, "li", "blockquote", "figure",
    "aside", "article", "section", "main", "header", "footer", "center",
    "hgroup", "pre", "address", "dd", "dt", "figcaption", "summary", "td", "th",
)

_NESTED_BLOCK_TAGS = frozenset({
    "p", "div", "ul", "ol", "li", "dl", "table", "td", "th", "blockquote", "figure",
    "aside", "article", "section", "main", "header", "footer", "nav",
    "center", "form", "hgroup", "pre", "address",
    "dd", "dt", "figcaption", "summary", "details", *HEADING_TAGS_TUPLE,
})

_MIXED_CONTAINERS: Tuple[str, ...] = (
    "li", "blockquote", "div", "section", "aside", "article", "main",
    "header", "footer", "center",
)

_MEDIA_TAGS: Tuple[str, ...] = ("img", "image", "s", "picture", "svg", "figure")


def _clean_block_attrs(attrs: Dict[str, str]) -> None:
    raw_class = attrs.pop("class", None)
    if raw_class:
        kept = [c for c in str(raw_class).split() if c.lower() in PROTECTED_CLASSES]
        if kept:
            attrs["class"] = " ".join(kept)
    attrs.pop("style", None)


def _unwrap_bare_scene_break_wrappers(tree: HTMLParser) -> None:
    """Turn `<div><s>* * *</s></div>` into clean `<s>* * *</s>` before ID assignment."""
    batch = DeferredDomBatch()
    for div in nodes_in_document_order(tree, ("div",)):
        if div.parent is None or batch.is_claimed(div):
            continue
        children = [
            c for c in iter_children(div, include_text=True)
            if not (c.tag == "-text" and not (c.text(strip=True) or "").replace("\xa0", "").strip())
        ]
        if len(children) == 1 and children[0].tag == "s":
            s_node = children[0]
            div_id = get_attr(div, "id")
            if div_id and not get_attr(s_node, "id"):
                set_attr(s_node, "id", div_id)
            div_orig = get_attr(div, "data-orig-id")
            if div_orig and not get_attr(s_node, "data-orig-id"):
                set_attr(s_node, "data-orig-id", div_orig)
            batch.unwrap(div)
    batch.flush()


def _wrap_mixed_content_runs(tree: HTMLParser) -> None:
    """Wrap direct inline runs inside mixed-content blocks (e.g. `<li>Text<ul>...</ul></li>`)."""
    # Process bottom-up by reversing document order so inner mixed containers settle first.
    containers = list(reversed(nodes_in_document_order(tree, _MIXED_CONTAINERS)))
    for container in containers:
        if container.parent is None:
            continue
        direct = list(iter_children(container, include_text=True))
        has_direct_block = any(c.tag in _NESTED_BLOCK_TAGS for c in direct)
        if not has_direct_block:
            continue

        # Check if there is any non-blank direct inline/text content outside block children.
        runs: List[List[Node]] = []
        current_run: List[Node] = []
        for ch in direct:
            if ch.tag in _NESTED_BLOCK_TAGS or ch.tag in ("hr", "s"):
                if current_run:
                    runs.append(current_run)
                    current_run = []
            else:
                current_run.append(ch)
        if current_run:
            runs.append(current_run)

        meaningful_runs: List[List[Node]] = []
        for run in runs:
            has_content = False
            for item in run:
                if item.tag == "-text":
                    if (item.text(strip=True) or "").replace("\xa0", "").replace("\u200b", "").strip():
                        has_content = True
                        break
                elif item.tag not in ("br",) and (
                    not is_blank_text(item) or item.tag in ("img", "image", "svg", "picture")
                ):
                    has_content = True
                    break
            if has_content:
                meaningful_runs.append(run)

        if not meaningful_runs:
            continue

        # Rebuild container inner HTML wrapping each meaningful inline run in `<p>...</p>`.
        rebuilt: List[str] = []
        run_node_ids = {id(n): idx for idx, r in enumerate(meaningful_runs) for n in r}
        emitted_runs = set()
        for ch in direct:
            run_idx = run_node_ids.get(id(ch))
            if run_idx is not None:
                if run_idx in emitted_runs:
                    continue
                emitted_runs.add(run_idx)
                run_html = "".join(
                    html.escape(n.text(strip=False) or "", quote=False)
                    if n.tag == "-text"
                    else (n.html or "")
                    for n in meaningful_runs[run_idx]
                )
                rebuilt.append(f"<p>{run_html}</p>")
            else:
                if ch.tag == "-text":
                    rebuilt.append(html.escape(ch.text(strip=False) or "", quote=False))
                else:
                    rebuilt.append(ch.html or "")

        attrs = dict(container.attributes or {})
        replace_with_html(
            container,
            f"<{container.tag}{attrs_to_html(attrs)}>{''.join(rebuilt)}</{container.tag}>",
        )


def _is_protected_anchor(anchor: Node) -> bool:
    if has_class(anchor, "external-link"):
        return True
    if get_attr(anchor, "data-footnote-anchor"):
        return True
    classes = {c.lower() for c in get_attr(anchor, "class").split()}
    if classes & {"epub-noteref", "epub-footnote", "epub-backlink"}:
        return True
    epub_type = get_attr(anchor, "epub:type").lower()
    return any(tok in epub_type for tok in ("noteref", "footnote", "endnote", "backlink"))


def assign_epub_block_ids(tree: HTMLParser) -> int:
    """Assign sequential `s_0`, `s_1`, ... IDs to leaf text, heading, and media blocks."""
    _unwrap_bare_scene_break_wrappers(tree)
    _wrap_mixed_content_runs(tree)

    global_idx = 0
    for block in nodes_in_document_order(tree, _BLOCK_TAGS):
        if block.parent is None or has_descendant_tag(block, _NESTED_BLOCK_TAGS):
            continue

        media_nodes = nodes_in_document_order(block, _MEDIA_TAGS)
        text = (block.text(separator=" ", strip=True) or "").replace("\xa0", "").replace("\u200b", "").strip()

        if media_nodes and not text:
            # Pure scene-break wrapper (already handled if bare <div><s>); skip empty <s> inside block.
            if all(m.tag == "s" for m in media_nodes):
                continue
            attrs = dict(block.attributes or {})
            original_id = attrs.get("id")
            for anchor in nodes_in_document_order(block, ("a",)):
                if _is_protected_anchor(anchor):
                    continue
                if not original_id:
                    original_id = get_attr(anchor, "id") or None
                safe_unwrap(anchor)
            _clean_block_attrs(attrs)
            attrs["id"] = f"s_{global_idx}"
            if original_id and not attrs.get("data-orig-id"):
                attrs["data-orig-id"] = original_id
            sync_node_attrs(block, attrs)
            global_idx += 1
            continue

        if not text:
            continue

        attrs = dict(block.attributes or {})
        original_id = attrs.pop("id", None)
        _clean_block_attrs(attrs)

        reader_attrs: Dict[str, str] = {"id": f"s_{global_idx}"}
        if original_id and not attrs.get("data-orig-id"):
            reader_attrs["data-orig-id"] = original_id

        if block.tag in _PRESERVE_TAGS:
            attrs.update(reader_attrs)
            sync_node_attrs(block, attrs)
        elif block.tag in _INNER_P_WRAP_TAGS:
            inner_html = get_inner_html(block)
            # Put `data-orig-id` on the outer `<li>`/`<blockquote>`/`<figure>` ONLY (avoid duplicates).
            p_attrs = {"id": f"s_{global_idx}"}
            if original_id and not attrs.get("data-orig-id"):
                attrs["data-orig-id"] = original_id
            replacement = (
                f"<{block.tag}{attrs_to_html(attrs)}>"
                f"<p{attrs_to_html(p_attrs)}>{inner_html}</p>"
                f"</{block.tag}>"
            )
            replace_with_html(block, replacement)
        else:
            inner_html = get_inner_html(block)
            attrs.update(reader_attrs)
            replacement = f"<p{attrs_to_html(attrs)}>{inner_html}</p>"
            replace_with_html(block, replacement)

        global_idx += 1

    return global_idx
