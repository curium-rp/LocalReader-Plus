"""EPUB Table of Contents parser (NCX + EPUB3 Nav), target binder, and fallback generator.

Improvements over legacy `epub_normalizer.py`:
- Dynamic XML namespace detection for NCX (handles unnamespaced NCX cleanly).
- EPUB3 Nav supports `.xhtml`, `.html`, and `.htm` and runs `pre_parse_clean` before Lexbor.
- `build_toc_normalizer_inputs` keys `rich_toc_map` by full normalized spine path
  (plus unique basename fallback) to eliminate multi-folder `index.xhtml` collisions.
- `assign_toc_target_ids` caches `HTMLParser` per `page_index` (O(unique pages) instead
  of O(toc_entries * page_size)) and preserves local anchor headings when titles diverge.
"""
from __future__ import annotations

import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Set, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from .dom import class_list, clean_inline_text, get_attr, iter_children, nodes_in_document_order
from .semantic_classes import HEADING_TAGS_TUPLE
from .xhtml_preclean import decode_xhtml, pre_parse_clean

_NON_WORD_RE = re.compile(r"[^\w]")
_JUNK_TITLE_RE = re.compile(r"^[\W_]+$")
_FALLBACK_HEADING_RE = re.compile(
    r"^(chapter|prologue|epilogue|part|volume|interlude)\b|^act\s*[\dIVXLCDM]+",
    re.I,
)


def norm_epub_path(path: str) -> str:
    clean = urllib.parse.unquote(str(path or "")).replace("\\", "/").strip()
    clean = clean.split("#")[0].split("?")[0].strip()
    if not clean:
        return ""
    return posixpath.normpath(clean).lstrip("/").lower()


# ---------------------------------------------------------------------------
# TOC Target Binding (`target_tts_id`)
# ---------------------------------------------------------------------------

def _normalize_toc_title(text: str) -> str:
    return _NON_WORD_RE.sub("", (text or "").lower())


def _toc_titles_match(clean_title: str, heading_text: str) -> bool:
    if not clean_title or not heading_text:
        return False
    if clean_title == heading_text:
        return True
    # Avoid short titles like "I" or "1" matching unrelated headings like "Introduction".
    if clean_title in heading_text and (
        len(clean_title) >= 4 or len(clean_title) * 2 >= len(heading_text)
    ):
        return True
    min_len = max(8, len(clean_title) // 2)
    return heading_text in clean_title and len(heading_text) >= min_len


def _node_tts_id(node: Optional[Node]) -> Optional[str]:
    if node is None:
        return None
    node_id = get_attr(node, "id")
    return node_id if node_id.startswith("s_") else None


def _heading_text_key(heading: Node) -> str:
    return _normalize_toc_title(clean_inline_text(heading))


def _first_unclaimed_tts_id(
    node: Any,
    claimed_ids: Set[str],
    tags: Optional[Tuple[str, ...]] = None,
) -> Optional[str]:
    root = (node.body or node.root) if isinstance(node, HTMLParser) else node
    if root is None:
        return None
    if tags:
        for child in nodes_in_document_order(root, tags):
            child_id = _node_tts_id(child)
            if child_id and child_id not in claimed_ids:
                return child_id
        return None

    ordered: List[Node] = []

    def visit(parent: Node) -> None:
        child = parent.child
        while child is not None:
            next_child = child.next
            if child.tag != "-text":
                ordered.append(child)
            visit(child)
            child = next_child

    visit(root)
    for child in ordered:
        child_id = _node_tts_id(child)
        if child_id and child_id not in claimed_ids:
            return child_id
    return None


def _anchor_element(page_tree: HTMLParser, anchor: str) -> Optional[Node]:
    clean_anchor = urllib.parse.unquote((anchor or "").split("#")[-1]).strip()
    if not clean_anchor:
        return None
    safe = clean_anchor.replace("\\", "\\\\").replace('"', '\\"')
    return page_tree.css_first(f'[data-orig-id="{safe}"], [id="{safe}"], [name="{safe}"]')


def _anchor_tts_id(
    page_tree: HTMLParser,
    toc_item: Dict[str, Any],
    claimed_ids: Set[str],
    clean_title: str,
) -> Optional[str]:
    """Resolve an anchor fragment onto its TTS ID (prefers title-matching heading inside anchor)."""
    el = _anchor_element(page_tree, toc_item.get("anchor_id") or "")
    if el is None:
        return None

    el_id = _node_tts_id(el)
    if el_id and el_id not in claimed_ids:
        if el.tag in HEADING_TAGS_TUPLE:
            heading_text = _heading_text_key(el)
            if heading_text and clean_title and not _toc_titles_match(clean_title, heading_text):
                return None
        return el_id

    first_unclaimed_heading_id: Optional[str] = None
    has_heading_tts_id = False
    for heading in nodes_in_document_order(el, HEADING_TAGS_TUPLE):
        heading_id = _node_tts_id(heading)
        if not heading_id:
            continue
        has_heading_tts_id = True
        if heading_id in claimed_ids:
            continue
        if first_unclaimed_heading_id is None:
            first_unclaimed_heading_id = heading_id
        heading_text = _heading_text_key(heading)
        if clean_title and heading_text and _toc_titles_match(clean_title, heading_text):
            return heading_id

    # If the explicit anchor container owns an unclaimed heading (e.g. `<div id="sec2"><h2>II</h2></div>`
    # for TOC entry `"2. The Journey"`), prefer that local heading over letting `pending` steal the page top.
    if first_unclaimed_heading_id:
        return first_unclaimed_heading_id
    if not has_heading_tts_id:
        return _first_unclaimed_tts_id(el, claimed_ids)
    return None


def assign_toc_target_ids(pages: List[str], toc: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Map each TOC entry to a TTS block ID on its own page (with per-page Lexbor caching)."""
    claimed_by_page: Dict[int, Set[str]] = {}
    parsed_cache: Dict[int, HTMLParser] = {}
    pending: List[Tuple[Dict[str, Any], int]] = []

    def get_tree(p_idx: int) -> HTMLParser:
        tree = parsed_cache.get(p_idx)
        if tree is None:
            tree = HTMLParser(pages[p_idx] or "")
            parsed_cache[p_idx] = tree
        return tree

    for toc_item in toc:
        p_idx = toc_item.get("page_index", 0)
        if not isinstance(p_idx, int) or p_idx < 0 or p_idx >= len(pages):
            toc_item["target_tts_id"] = None
            continue

        claimed_ids = claimed_by_page.setdefault(p_idx, set())
        page_tree = get_tree(p_idx)
        clean_title = _normalize_toc_title(toc_item.get("title") or "")
        target_tts_id: Optional[str] = None

        if clean_title:
            for heading in nodes_in_document_order(page_tree, HEADING_TAGS_TUPLE):
                heading_id = _node_tts_id(heading)
                if not heading_id or heading_id in claimed_ids:
                    continue
                if _toc_titles_match(clean_title, _heading_text_key(heading)):
                    target_tts_id = heading_id
                    break

        if not target_tts_id:
            target_tts_id = _anchor_tts_id(page_tree, toc_item, claimed_ids, clean_title)

        if target_tts_id:
            claimed_ids.add(target_tts_id)
            toc_item["target_tts_id"] = target_tts_id
        else:
            toc_item["target_tts_id"] = None
            pending.append((toc_item, p_idx))

    for toc_item, p_idx in pending:
        claimed_ids = claimed_by_page.setdefault(p_idx, set())
        page_tree = get_tree(p_idx)
        target_tts_id = _first_unclaimed_tts_id(page_tree, claimed_ids, HEADING_TAGS_TUPLE)
        if not target_tts_id:
            target_tts_id = _first_unclaimed_tts_id(page_tree, claimed_ids)
        if target_tts_id:
            claimed_ids.add(target_tts_id)
        toc_item["target_tts_id"] = target_tts_id

    return toc


# ---------------------------------------------------------------------------
# Fallback TOC Generation (TOC-less EPUBs & Legacy PDFs)
# ---------------------------------------------------------------------------

def generate_toc(pages: List[str]) -> List[Dict[str, Any]]:
    """Build TOC from headings across processed pages when NCX/Nav is absent."""
    toc: List[Dict[str, Any]] = []

    for page_index, page_html in enumerate(pages):
        tree = HTMLParser(page_html or "")
        body = tree.body or tree.root
        if body is None:
            continue
        for heading in nodes_in_document_order(body, HEADING_TAGS_TUPLE):
            title = clean_inline_text(heading)
            if not title or len(title) >= 150 or _JUNK_TITLE_RE.match(title):
                continue
            if any(item["page_index"] == page_index and item["title"] == title for item in toc):
                continue
            toc.append({
                "title": title,
                "level": int(heading.tag[1]),
                "page_index": page_index,
                "anchor_id": get_attr(heading, "data-orig-id") or get_attr(heading, "id") or None,
            })

    if not toc:
        semantic = ("chapter", "chap", "title", "heading", "h1", "h2", "h3")
        for page_index, page_html in enumerate(pages):
            tree = HTMLParser(page_html or "")
            body = tree.body or tree.root
            if body is None:
                continue
            for element in nodes_in_document_order(body, ("p", "div", "span")):
                classes = class_list(element)
                if not classes or not any(
                    marker in cls.lower() for cls in classes for marker in semantic
                ):
                    continue
                title = clean_inline_text(element)
                if title and len(title) < 150 and not _JUNK_TITLE_RE.match(title):
                    toc.append({
                        "title": title,
                        "level": 1,
                        "page_index": page_index,
                        "anchor_id": get_attr(element, "data-orig-id") or get_attr(element, "id") or None,
                    })
                    break

    if not toc:
        for page_index, page_html in enumerate(pages):
            tree = HTMLParser(page_html or "")
            body = tree.body or tree.root
            if body is None:
                continue
            checked = 0
            for element in nodes_in_document_order(body, ("p", "div")):
                title = clean_inline_text(element)
                if not title or _JUNK_TITLE_RE.match(title):
                    continue
                checked += 1
                if len(title) < 100 and _FALLBACK_HEADING_RE.match(title):
                    toc.append({
                        "title": title,
                        "level": 1,
                        "page_index": page_index,
                        "anchor_id": get_attr(element, "data-orig-id") or get_attr(element, "id") or None,
                    })
                    break
                if checked >= 2:
                    break

    if toc:
        levels = sorted({item["level"] for item in toc})
        level_map = {level: index + 1 for index, level in enumerate(levels)}
        for item in toc:
            item["level"] = level_map[item["level"]]

    if len(toc) > 2:
        duplicate_levels = sum(
            toc[i]["page_index"] == toc[i - 1]["page_index"]
            and toc[i]["level"] == toc[i - 1]["level"]
            for i in range(1, len(toc))
        )
        if duplicate_levels / len(toc) >= 0.25:
            for i in range(1, len(toc)):
                if (
                    toc[i]["page_index"] == toc[i - 1]["page_index"]
                    and toc[i]["level"] == toc[i - 1]["level"]
                ):
                    toc[i]["level"] += 1

    return sorted(toc, key=lambda item: item["page_index"])


# ---------------------------------------------------------------------------
# Normalizer Input Maps & NCX / Nav Parsing
# ---------------------------------------------------------------------------

def build_toc_normalizer_inputs(
    toc_map: Optional[List[Dict[str, Any]]],
    spine: Optional[List[str]],
) -> Tuple[Set[str], Dict[str, List[Dict[str, str]]]]:
    """Build `(known_toc_titles, rich_toc_map)` keyed by full normalized spine path (+ unique basename)."""
    titles: Set[str] = set()
    rich: Dict[str, List[Dict[str, str]]] = {}
    spine_list = list(spine or [])
    norm_spine = [norm_epub_path(s) for s in spine_list]

    base_counts: Dict[str, int] = {}
    for ns in norm_spine:
        base = posixpath.basename(ns)
        if base:
            base_counts[base] = base_counts.get(base, 0) + 1

    for entry in toc_map or []:
        title = str((entry or {}).get("title") or "").strip()
        if not title:
            continue
        clean = " ".join(title.split()).lower()
        titles.add(clean)
        pidx = (entry or {}).get("page_index", -1)
        try:
            pidx_i = int(pidx)
        except (TypeError, ValueError):
            pidx_i = -1
        if 0 <= pidx_i < len(norm_spine):
            full_href = norm_spine[pidx_i]
            payload = {
                "title": title,
                "clean_title": clean,
                "anchor": str((entry or {}).get("anchor_id") or ""),
            }
            if full_href:
                rich.setdefault(full_href, []).append(payload)
                base = posixpath.basename(full_href)
                if base and base != full_href and base_counts.get(base) == 1:
                    rich.setdefault(base, []).append(payload)
    return titles, rich


def ensure_toc_normalizer_inputs(meta: dict) -> Tuple[Set[str], Dict[str, Any]]:
    titles = meta.get("known_toc_titles")
    rich = meta.get("rich_toc_map")
    if titles is None or not isinstance(rich, dict):
        titles_set, rich = build_toc_normalizer_inputs(
            meta.get("toc_map") or [], meta.get("spine") or []
        )
        meta["known_toc_titles"] = sorted(titles_set)
        meta["rich_toc_map"] = rich
        return titles_set, rich
    if isinstance(titles, set):
        return titles, rich
    return set(titles), rich


def parse_epub_toc(manifest: Dict[str, Any], raw: str = "") -> List[Dict[str, Any]]:
    """Map NCX or EPUB3 Nav markup onto spine page indexes."""
    toc_file = manifest.get("toc_file", "") or ""
    spine = list(manifest.get("spine", []) or [])
    toc: List[Dict[str, Any]] = []

    raw_text = decode_xhtml(raw) if raw else ""
    toc_norm = norm_epub_path(toc_file)
    toc_dir = posixpath.dirname(toc_norm) if toc_norm else ""
    norm_spine = [norm_epub_path(s) for s in spine]
    base_to_indices: Dict[str, List[int]] = {}
    for idx, ns in enumerate(norm_spine):
        base = posixpath.basename(ns)
        if base:
            base_to_indices.setdefault(base, []).append(idx)

    def _resolve_toc_src(src: str) -> Tuple[int, Optional[str]]:
        raw_href, has_hash, raw_anchor = (src or "").partition("#")
        chref = urllib.parse.unquote(raw_href.split("?")[0]).strip()
        anchor = urllib.parse.unquote(raw_anchor).strip() if has_hash else None
        if anchor == "":
            anchor = None

        if not chref:
            if has_hash and toc_norm:
                for idx, ns in enumerate(norm_spine):
                    if ns == toc_norm:
                        return idx, anchor
            return -1, anchor

        chref_clean = chref.replace("\\", "/")
        if chref_clean.startswith("/"):
            resolved = posixpath.normpath(chref_clean).lstrip("/").lower()
        else:
            joined = posixpath.join(toc_dir, chref_clean) if toc_dir else chref_clean
            resolved = posixpath.normpath(joined).lstrip("/").lower()

        for idx, ns in enumerate(norm_spine):
            if ns == resolved:
                return idx, anchor

        direct = posixpath.normpath(chref_clean).lstrip("/").lower()
        if direct != resolved:
            for idx, ns in enumerate(norm_spine):
                if ns == direct:
                    return idx, anchor

        base = posixpath.basename(resolved)
        hits = base_to_indices.get(base, [])
        if len(hits) == 1:
            return hits[0], anchor

        return -1, anchor

    if toc_file and "ncx" in toc_file.lower() and raw_text:
        try:
            root = ET.fromstring(raw_text)
            # Dynamic namespace detection handles both standard NCX and unnamespaced NCX files.
            ns = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") and "}" in root.tag else ""

            def walk_ncx(elem: ET.Element, level: int = 1) -> None:
                for np in elem.findall(f"{ns}navPoint"):
                    lbl = np.find(f"{ns}navLabel")
                    title = ""
                    if lbl is not None:
                        t_node = lbl.find(f"{ns}text")
                        if t_node is not None and t_node.text:
                            title = t_node.text.strip()
                    cnt = np.find(f"{ns}content")
                    src = cnt.attrib.get("src", "") if cnt is not None else ""
                    pidx, anchor = _resolve_toc_src(src)
                    if title and pidx >= 0:
                        toc.append({
                            "title": title,
                            "level": level,
                            "page_index": pidx,
                            "anchor_id": anchor,
                        })
                    walk_ncx(np, level + 1)

            nav_map = root.find(f"{ns}navMap")
            if nav_map is not None:
                walk_ncx(nav_map)
        except Exception as e:
            print(f"[TOC] NCX parse error: {e}")

    if not toc and raw_text and "htm" in toc_file.lower():
        try:
            tree = HTMLParser(pre_parse_clean(raw_text))
            nav = (
                tree.css_first('nav[epub\\:type~="toc"]')
                or tree.css_first('nav[role~="doc-toc"]')
                or tree.css_first("nav#toc")
                or tree.css_first("nav")
            )
            if nav:
                def walk_nav_list(list_node: Node, level: int = 1) -> None:
                    for child in iter_children(list_node):
                        if child.tag in ("ol", "ul"):
                            walk_nav_list(child, level)
                            continue
                        if child.tag != "li":
                            continue
                        link: Optional[Node] = None
                        nested_lists: List[Node] = []

                        def collect_li_parts(node: Node) -> None:
                            nonlocal link
                            for item in iter_children(node):
                                if item.tag in ("ol", "ul"):
                                    nested_lists.append(item)
                                elif item.tag == "a" and link is None:
                                    link = item
                                else:
                                    collect_li_parts(item)

                        collect_li_parts(child)
                        emitted = False
                        if link is not None:
                            title = clean_inline_text(link)
                            src = get_attr(link, "href")
                            pidx, anchor = _resolve_toc_src(src)
                            if title and pidx >= 0:
                                toc.append({
                                    "title": title,
                                    "level": level,
                                    "page_index": pidx,
                                    "anchor_id": anchor,
                                })
                                emitted = True
                        child_level = level + 1 if emitted else level
                        for sub_list in nested_lists:
                            walk_nav_list(sub_list, child_level)

                def walk_nav_root(container: Node) -> None:
                    for child in iter_children(container):
                        if child.tag in ("ol", "ul"):
                            walk_nav_list(child, 1)
                        else:
                            walk_nav_root(child)

                walk_nav_root(nav)
        except Exception as e:
            print(f"[TOC] HTML parse error: {e}")

    return toc
