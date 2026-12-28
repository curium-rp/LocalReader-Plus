"""Unified EPUB heading normalization and TOC-anchored heading promotion.

Operates strictly on clean real DOM text (no @@...@@ marker pollution) and
consumes `BookStyleSheet` size/bold hints stamped via `data-css-heading`.
"""
from __future__ import annotations

import difflib
import html
import posixpath
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Set

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from .dom import (
    clean_node_text,
    del_attr,
    find_by_attr,
    find_parent,
    get_attr,
    get_inner_html,
    has_descendant_tag,
    iter_children,
    nodes_in_document_order,
    replace_tag,
    replace_with_html,
    set_attr,
)
from .semantic_classes import HEADING_TAGS_TUPLE, TEMP_CSS_HEADING_ATTR

_HEADING_PATTERN_RE = re.compile(
    r"^(chapter\s*[\dIVXLCDM]+|prologue|epilogue|part\s*[\dIVXLCDM]+|"
    r"volume\s*[\dIVXLCDM]+)(?:[\s:,\-].*)?$",
    re.I,
)
_H1_KEYWORDS_RE = re.compile(
    r"^(prologue|epilogue|part\b|volume\b|book\b)", re.I
)
_STRICT_IMG_HEADING_RE = re.compile(
    r"^(chapter|prologue|epilogue|part|volume)[\s_-]*[\dIVX]+$",
    re.I,
)
_SHORT_LABEL_RE = re.compile(
    r"^(?:(?:chapter|chap|ch|part|vol|volume|book|section|act|scene|ep|episode)\.?\s*[\dIVXLCDM]+"
    r"|[\dIVXLCDM]+|prologue|epilogue|interlude|afterword|preface|foreword|introduction|conclusion)\.?$",
    re.I,
)
_PROSE_SENTENCE_SPLIT_RE = re.compile(
    r"(?:[A-Za-z]{4,}|[\u3040-\u9fff])[.!?。！？]\s+\S"
)
_IMAGE_EXCLUDE_ALT = (
    "cover", "title page", "illustration", "insert", "frontispiece", "copyright",
)
_PROMOTABLE_TAGS = (
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "section", "header",
)


def _norm_href_key(href: str) -> str:
    clean = urllib.parse.unquote(str(href or "")).replace("\\", "/")
    clean = clean.split("#")[0].split("?")[0].strip()
    if not clean:
        return ""
    return posixpath.normpath(clean).lstrip("/").lower()


def lookup_rich_toc_nodes(
    current_href: Optional[str],
    rich_toc_map: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Resolve TOC entries for `current_href` by full normalized path first, then basename."""
    if not current_href or not rich_toc_map:
        return []
    full_key = _norm_href_key(current_href)
    if full_key and full_key in rich_toc_map:
        return rich_toc_map[full_key]
    base_key = posixpath.basename(full_key) if full_key else ""
    if base_key and base_key in rich_toc_map:
        return rich_toc_map[base_key]
    return []


def promote_image_headers(tree: HTMLParser) -> None:
    """Lift a sibling heading image into an empty `<h1>`/`<h2>`/`<h3>` safely."""
    for heading in nodes_in_document_order(tree, ("h1", "h2", "h3")):
        if heading.parent is None:
            continue
        if clean_node_text(heading) or has_descendant_tag(heading, ("img", "image", "svg", "picture")):
            continue

        sibling = heading.next
        while sibling is not None and sibling.tag == "-text" and not (sibling.text(strip=True) or ""):
            sibling = sibling.next
        if sibling is None or sibling.tag not in ("div", "p", "section", "figure"):
            continue

        # Only lift an image when the sibling has no narrative text OR the image is its
        # very first non-blank element — never yank an illustration from deep in a chapter div.
        sibling_text = clean_node_text(sibling)
        first_el: Optional[Node] = None
        for ch in iter_children(sibling, include_text=True):
            if ch.tag == "-text":
                if (ch.text(strip=True) or "").replace("\xa0", "").strip():
                    first_el = ch
                    break
            else:
                first_el = ch
                break
        if first_el is None or first_el.tag == "-text":
            continue

        if first_el.tag in ("img", "image", "svg", "picture"):
            movable = first_el
        elif first_el.tag == "a" and has_descendant_tag(first_el, ("img", "image", "svg", "picture")) and not clean_node_text(first_el):
            movable = first_el
        elif not sibling_text:
            media = sibling.css_first("img, image, svg, picture")
            if media is None:
                continue
            anchor = find_parent(media, ("a",))
            movable = (
                anchor
                if anchor is not None and find_parent(anchor, (sibling.tag,)) == sibling
                else media
            )
        else:
            continue

        image_html = movable.html or ""
        if not image_html:
            continue
        replace_tag(heading, heading.tag, inner_html=image_html)
        if not sibling_text and not has_descendant_tag(sibling, ("h1", "h2", "h3")):
            sibling.decompose()
        else:
            movable.decompose()


def _get_leaf_candidate(container: Node) -> Node:
    """Descend into a container to locate the leaf block to promote (never leaving `<h1><p>`)."""
    descendants = nodes_in_document_order(container, ("p", "div", "section", "header"))
    if not descendants:
        return container

    # Even a single nested child (`<div id="ch1"><p>Chapter 1</p></div>`) should descend
    # so we promote `<p>` into `<h1>` (transferring `id`) rather than creating `<h1><p>`.
    if len(descendants) >= 1 or len(clean_node_text(container)) > 200:
        for child in nodes_in_document_order(
            container, ("p", "div", "section", "header", "span", "img", "image", "svg")
        ):
            if child.tag not in ("img", "image", "svg") and has_descendant_tag(
                child, ("p", "div", "section")
            ):
                continue
            text = "" if child.tag in ("img", "image", "svg") else clean_node_text(child)
            has_media = child.tag in ("img", "image", "svg") or has_descendant_tag(
                child, ("img", "image", "svg", "picture")
            )
            valid_text = bool(text and len(text) < 150 and any(c.isalnum() for c in text))
            valid_image = bool(has_media and not any(c.isalnum() for c in text))
            if valid_text or valid_image:
                return child
    return container


def _promote_target_to_h1(target: Node, anchor_source: Optional[Node] = None) -> None:
    """Promote `target` to `<h1>`, moving any anchor ID cleanly from `anchor_source`."""
    source_id = ""
    if anchor_source is not None and anchor_source.mem_id != target.mem_id:
        source_id = get_attr(anchor_source, "id") or get_attr(anchor_source, "name")
    if source_id and not get_attr(target, "id"):
        set_attr(target, "id", source_id)
        if anchor_source is not None and anchor_source.mem_id != target.mem_id:
            del_attr(anchor_source, "id")
            del_attr(anchor_source, "name")
    replace_tag(target, "h1")


def inject_mapped_image_headings(
    tree: HTMLParser,
    current_href: str,
    rich_toc_map: Dict[str, Any],
) -> bool:
    """Promote image-only chapter title wrappers matched against `rich_toc_map`."""
    if not current_href or not rich_toc_map or tree.css_first("h1, h2, h3"):
        return False

    expected_nodes = lookup_rich_toc_nodes(current_href, rich_toc_map)
    if not expected_nodes:
        return False

    for image in nodes_in_document_order(tree, ("img", "image")):
        parent = find_parent(image, ("div", "p", "section"))
        parent_id = get_attr(parent, "id").lower()
        image_alt = get_attr(image, "alt").lower()
        anchor = find_parent(image, ("a",))
        anchor_href = get_attr(anchor, "href").lower()

        for expected in expected_nodes:
            expected_anchor = str(expected.get("anchor", "")).lower()
            expected_title = str(expected.get("clean_title", "")).lower()
            matches = bool(
                expected_anchor
                and (expected_anchor in parent_id or expected_anchor in anchor_href)
            )
            if not matches:
                matches = bool(
                    expected_title
                    and len(expected_title) > 3
                    and expected_title in image_alt
                )
            if not matches:
                continue

            wrapper = find_parent(image, ("div", "p"))
            if wrapper is None or clean_node_text(wrapper):
                continue
            inner = get_inner_html(wrapper)
            if len(image_alt) < 4 or "image" in image_alt or "img" in image_alt:
                hidden = html.escape(str(expected.get("title", "")))
                inner = f'<span class="epub-visually-hidden">{hidden}</span>{inner}'
            replace_tag(wrapper, "h1", inner_html=inner)
            return True
    return False


def inject_image_headings(
    tree: HTMLParser,
    known_toc_titles: Optional[Set[str]],
) -> None:
    """No-TOC-map fallback: promote chapter title image wrappers matching known titles."""
    if tree.css_first("h1, h2, h3"):
        return

    for image in nodes_in_document_order(tree, ("img", "image")):
        src = get_attr(image, "src").lower()
        alt = get_attr(image, "alt").lower()
        if any(label in alt for label in _IMAGE_EXCLUDE_ALT):
            continue

        filename = src.split("/")[-1].split(".")[0]
        matched = False
        for title in known_toc_titles or set():
            if len(title) < 4:
                continue
            if title == alt or title in alt:
                matched = True
                break
            for number in re.findall(r"\d+", title):
                if (
                    number in filename
                    or number.zfill(2) in filename
                    or number.zfill(3) in filename
                ) and any(k in filename for k in ("ch", "chap", "chapter", "part", "vol")):
                    matched = True
                    break
            if matched:
                break
            clean_title = "".join(c for c in title if c.isalnum())
            clean_file = "".join(c for c in filename if c.isalnum())
            clean_alt = "".join(c for c in alt if c.isalnum())
            if clean_title and (clean_title in clean_file or clean_title in clean_alt):
                matched = True
                break

        if not matched:
            matched = bool(
                _STRICT_IMG_HEADING_RE.match(filename) or _STRICT_IMG_HEADING_RE.match(alt)
            )

        if matched:
            wrapper = find_parent(image, ("div", "p"))
            if wrapper is not None and not clean_node_text(wrapper):
                replace_tag(wrapper, "h1")
                return


def apply_super_fallback_headings(
    tree: HTMLParser,
    known_toc_titles: Optional[Set[str]] = None,
) -> None:
    """Last-resort heading promotion from chapter patterns, attributes, or CSS font sizes."""
    for index, block in enumerate(nodes_in_document_order(tree, ("p", "div"))):
        if index >= 20:
            break
        if has_descendant_tag(block, ("p", "div", "section", "ul", "ol", "table")):
            continue
        raw_text = clean_node_text(block)
        if not raw_text or len(raw_text) > 120:
            continue

        heading_level = ""
        text_lower = raw_text.lower()
        if _HEADING_PATTERN_RE.match(raw_text):
            heading_level = "h1" if _H1_KEYWORDS_RE.search(text_lower) else "h2"
        elif not raw_text.endswith((".", "!", "?", '"', "”", "’", "»")):
            identifying_attrs = " ".join((
                get_attr(block, "id").lower(),
                get_attr(block, "class").lower(),
            ))
            if (
                re.search(r"\b(chapter|title|chap|heading)\b", identifying_attrs)
                or "toc" in identifying_attrs
                or (
                    known_toc_titles
                    and text_lower in known_toc_titles
                    and len(raw_text) < 60
                )
            ):
                heading_level = "h1" if "title" in identifying_attrs else "h2"
            if not heading_level:
                # Consult CSS heading hint stamped in Stage 5 (covers both stylesheet & inline CSS).
                css_hint = get_attr(block, TEMP_CSS_HEADING_ATTR)
                if not css_hint:
                    for span in nodes_in_document_order(block, ("span", "font", "b", "strong")):
                        css_hint = get_attr(span, TEMP_CSS_HEADING_ATTR)
                        if css_hint:
                            break
                if css_hint == "1":
                    heading_level = "h1"
                elif css_hint == "2":
                    heading_level = "h2"
        if heading_level:
            replace_tag(block, heading_level)
            return


def normalize_headings(
    tree: HTMLParser,
    *,
    known_toc_titles: Optional[Set[str]] = None,
    current_href: Optional[str] = None,
    rich_toc_map: Optional[Dict[str, Any]] = None,
    next_has_header: bool = False,
) -> None:
    """Stage 6: promote image headers, TOC-mapped headings, or fallback headings."""
    promote_image_headers(tree)

    existing_headers = [
        h for h in nodes_in_document_order(tree, ("h1", "h2", "h3"))
        if len(clean_node_text(h)) >= 1 or has_descendant_tag(h, ("img", "image", "svg", "picture"))
    ]
    if existing_headers or next_has_header:
        return

    expected_nodes = lookup_rich_toc_nodes(current_href, rich_toc_map)
    if expected_nodes:
        primary = expected_nodes[0]
        anchor = str(primary.get("anchor", ""))
        title = " ".join(str(primary.get("title", "")).split()).lower()
        anchor_target: Optional[Node] = None
        target: Optional[Node] = None

        if anchor:
            anchor_target = find_by_attr(tree, "id", anchor) or find_by_attr(tree, "name", anchor)
            if anchor_target is not None:
                cand = _get_leaf_candidate(anchor_target)
                if clean_node_text(cand) or has_descendant_tag(
                    cand, ("img", "image", "svg", "picture")
                ):
                    target = anchor_target

        if target is None and title and len(title) > 2:
            candidates = nodes_in_document_order(
                tree, (*HEADING_TAGS_TUPLE, "p", "div", "span", "header")
            )[:30]
            for block in candidates:
                block_text = clean_node_text(block).lower()
                if len(block_text) < 2 or len(block_text) > 150:
                    continue
                min_len = min(len(title), len(block_text))
                max_len = max(len(title), len(block_text))
                prefix_ok = (
                    min_len >= 4
                    and min_len >= max_len * 0.5
                    and (title.startswith(block_text) or block_text.startswith(title))
                )
                if (
                    block_text == title
                    or prefix_ok
                    or difflib.SequenceMatcher(None, title, block_text).ratio() >= 0.85
                ):
                    target = block
                    break

        if target is not None:
            leaf = _get_leaf_candidate(target)
            if leaf.tag == "span":
                parent_block = find_parent(leaf, _PROMOTABLE_TAGS)
                if parent_block is not None and not has_descendant_tag(parent_block, ("p", "div", "section")):
                    parent_text = clean_node_text(parent_block).lower()
                    span_text = clean_node_text(leaf).lower()
                    if parent_text == span_text or len(parent_text) <= 150:
                        leaf = parent_block
            if leaf.tag not in _PROMOTABLE_TAGS:
                leaf = find_parent(leaf, _PROMOTABLE_TAGS)
            if leaf is not None and not has_descendant_tag(leaf, ("p", "div", "section")):
                if clean_node_text(leaf) or has_descendant_tag(
                    leaf, ("img", "image", "svg", "picture")
                ):
                    _promote_target_to_h1(leaf, anchor_source=anchor_target or target)
                    return

        if inject_mapped_image_headings(tree, current_href or "", rich_toc_map or {}):
            return

        # Fallback inside TOC-mapped chapter: promote first short non-prose leaf block.
        body = tree.body or tree.root
        if body is None:
            return
        for element in nodes_in_document_order(
            body, ("p", "div", "section", "header", "img", "image", "svg")
        ):
            if element.tag not in ("img", "image", "svg") and has_descendant_tag(
                element, ("p", "div", "section")
            ):
                continue
            clean_text = "" if element.tag in ("img", "image", "svg") else clean_node_text(element)
            has_media = element.tag in ("img", "image", "svg") or has_descendant_tag(
                element, ("img", "image", "svg", "picture")
            )
            if clean_text and len(clean_text) > 150:
                break
            if clean_text and any(c.isalnum() for c in clean_text):
                is_short_label = bool(_SHORT_LABEL_RE.match(clean_text))
                looks_like_prose = not is_short_label and (
                    clean_text[0] in ('"', "“", "‘", "«", "「", "『")
                    or clean_text.endswith((".", "。", '"', "”", "’", "»", "」", "』"))
                    or (clean_text.endswith(("!", "?", "！", "？")) and len(clean_text) > 60)
                    or bool(_PROSE_SENTENCE_SPLIT_RE.search(clean_text))
                )
                if looks_like_prose:
                    break
            valid_text = bool(
                clean_text and len(clean_text) <= 150 and any(c.isalnum() for c in clean_text)
            )
            valid_image = bool(has_media and not any(c.isalnum() for c in clean_text))
            if not (valid_text or valid_image):
                continue
            if element.tag in ("img", "image", "svg"):
                parent = find_parent(element, ("p", "div", "section"))
                if parent is not None and len(clean_node_text(parent)) < 150 and not has_descendant_tag(
                    parent, ("p", "div", "section")
                ):
                    replace_tag(parent, "h1")
                else:
                    replace_with_html(element, f"<h1>{element.html or ''}</h1>")
            else:
                replace_tag(element, "h1")
            return
        return

    if rich_toc_map:
        return

    inject_image_headings(tree, known_toc_titles)
    if not tree.css_first("h1, h2, h3"):
        apply_super_fallback_headings(tree, known_toc_titles)
