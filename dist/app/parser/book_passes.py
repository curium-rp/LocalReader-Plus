"""Unified whole-book post-processing passes & page compaction.

Shared by BOTH the Tier 2 background RAM worker and `synthesize_full_content()`
so pages, scene breaks, image loading, compaction, and TOC target IDs never drift.
"""
from __future__ import annotations

import html
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .css_analyzer import BookStyleSheet
from .dom import apply_image_loading, has_narrative_chars
from .refn import remap_note_pages
from .scene_breaks import (
    ImageBytesFn,
    ImageResolverFn,
    clean_scene_break_contents,
    process_css_scene_breaks,
    process_image_scene_breaks,
)
from .toc import assign_toc_target_ids, build_toc_normalizer_inputs, generate_toc
from .xhtml_preclean import decode_xhtml

_MEDIA_TAG_RE = re.compile(r"<(?:img|image|svg|picture|video|canvas)\b", re.I)
_S_ID_RE = re.compile(r"""id=["']s_\d+""")
_SCENE_BREAK_TAG_RE = re.compile(r"<s(?:\s|>)", re.I)


def raw_chapter_worth_keeping(raw: Optional[bytes]) -> bool:
    """Keep spine HTML that has media, headings, or readable text (drops `&nbsp;` blank verso pages)."""
    if not raw:
        return False
    text = decode_xhtml(raw)
    if (
        _MEDIA_TAG_RE.search(text)
        or re.search(r"<h[1-6]\b", text, re.I)
    ):
        return True
    stripped = re.sub(r"<head\b[^>]*>.*?</head>", " ", text, flags=re.I | re.S)
    stripped = re.sub(r"<script\b[^>]*>.*?</script>", " ", stripped, flags=re.I | re.S)
    stripped = re.sub(r"<style\b[^>]*>.*?</style>", " ", stripped, flags=re.I | re.S)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    # Unescape HTML entities so `<p>&nbsp;</p>` / `&#160;` blank pages are properly filtered out.
    unescaped = html.unescape(stripped).replace("\xa0", " ").replace("\u200b", "")
    leftover = re.sub(r"\s+", " ", unescaped).strip()
    return bool(leftover and has_narrative_chars(leftover))


def page_html_has_reader_content(page_html: str) -> bool:
    """True when normalized page HTML contains reader-visible content (not empty `<body></body>`)."""
    if not page_html:
        return False
    if (
        _S_ID_RE.search(page_html)
        or "<img" in page_html
        or "<image" in page_html
        or _SCENE_BREAK_TAG_RE.search(page_html)
    ):
        return True
    tree = HTMLParser(page_html)
    target = tree.body or tree.root
    residual = (target.text(separator=" ", strip=True) if target is not None else "") or ""
    residual = residual.replace("\xa0", " ").replace("\u200b", "").strip()
    return bool(residual and has_narrative_chars(residual))


def filter_reader_spine(
    spine: List[str],
    htmls: Dict[str, bytes],
    raw_lookup: Callable[[Optional[Dict[str, bytes]], str], Optional[bytes]],
) -> List[str]:
    """Drop blank insert/verso XHTML that would serialize as empty `<body></body>`."""
    kept = [href for href in spine if raw_chapter_worth_keeping(raw_lookup(htmls, href))]
    return kept or list(spine)


def remap_page_index(old: int, spine_to_page: Dict[int, int], kept: List[int]) -> int:
    if old in spine_to_page:
        return spine_to_page[old]
    if old < 0 or not kept:
        return old
    for spine_idx in kept:
        if spine_idx >= old:
            return spine_to_page[spine_idx]
    return spine_to_page[kept[-1]]


def compact_empty_reader_pages_in_memory(
    meta: Dict[str, Any],
    chapters: Dict[int, str],
) -> Optional[Tuple[Dict[int, int], List[int]]]:
    """Drop post-pipeline empty pages in memory and remap `spine`/`toc_map`/`footnotes`/`chapter_images`.

    Performs ZERO disk I/O so it is safe to call under `memory_manager._lock`.
    Returns `(spine_to_page, kept)` when compaction changed indices, else `None`.
    """
    spine = list(meta.get("spine") or [])
    if not spine:
        return None
    kept: List[int] = []
    for idx, _href in enumerate(spine):
        page_html = chapters.get(idx)
        if page_html is None or page_html_has_reader_content(page_html):
            kept.append(idx)
    if not kept or len(kept) == len(spine):
        return None

    spine_to_page = {old: new for new, old in enumerate(kept)}
    meta["spine"] = [spine[i] for i in kept]

    remapped_chapters = {
        new: chapters[old] for new, old in enumerate(kept) if old in chapters
    }
    chapters.clear()
    chapters.update(remapped_chapters)

    old_images = meta.get("chapter_images") or {}
    meta["chapter_images"] = {
        str(new): old_images.get(str(old), []) for new, old in enumerate(kept)
    }

    for entry in meta.get("toc_map") or []:
        if not isinstance(entry, dict):
            continue
        try:
            old = int(entry.get("page_index", -1))
        except (TypeError, ValueError):
            continue
        if old >= 0:
            entry["page_index"] = remap_page_index(old, spine_to_page, kept)

    remap_note_pages(
        meta.get("footnotes"),
        lambda old: remap_page_index(old, spine_to_page, kept),
    )
    meta["total_pages"] = len(meta["spine"])
    meta["totalPages"] = len(meta["spine"])
    titles, rich = build_toc_normalizer_inputs(meta.get("toc_map") or [], meta["spine"])
    meta["known_toc_titles"] = sorted(titles)
    meta["rich_toc_map"] = rich
    return spine_to_page, kept


def stamp_peek_toc_targets(
    pages: List[str],
    toc_map: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Generate fallback TOC if missing, then stamp `target_tts_id` onto filled pages."""
    if not pages:
        return toc_map
    if not toc_map:
        try:
            toc_map = generate_toc(pages)
        except Exception as e:
            print(f"[Parser] Fallback generate_toc failed: {e}")
            return []
    if not toc_map:
        return toc_map

    work = [dict(item) for item in toc_map]
    try:
        assign_toc_target_ids(pages, work)
    except Exception as e:
        print(f"[Parser] assign_toc_target_ids failed: {e}")
        return toc_map

    for src, dst in zip(work, toc_map):
        try:
            pidx = int(dst.get("page_index", -1))
        except (TypeError, ValueError):
            continue
        if 0 <= pidx < len(pages) and pages[pidx]:
            dst["target_tts_id"] = src.get("target_tts_id")
    return toc_map


def apply_book_passes(
    pages: List[str],
    stylesheet: BookStyleSheet,
    image_map: Dict[str, str],
    doc_id: str,
    resolve_image: ImageResolverFn,
    fetch_image_bytes: ImageBytesFn,
    extra_ornament_sheet: Optional[BookStyleSheet] = None,
) -> List[str]:
    """Whole-book normalization passes: CSS/image scene breaks, wrapper cleanup, lazy/eager loading."""
    if not pages:
        return pages
    try:
        pages = process_css_scene_breaks(
            pages,
            stylesheet,
            image_map,
            doc_id,
            resolve_image,
            fetch_image_bytes,
            extra_ornament_sheet=extra_ornament_sheet,
        )
    except Exception as e:
        print(f"[Parser] CSS scene-break pass failed: {e}")
    try:
        pages = process_image_scene_breaks(
            pages, image_map, doc_id, resolve_image, fetch_image_bytes
        )
    except Exception as e:
        print(f"[Parser] Image scene-break pass failed: {e}")
    try:
        pages = clean_scene_break_contents(pages)
    except Exception as e:
        print(f"[Parser] Scene-break cleanup failed: {e}")
    try:
        pages = apply_image_loading(pages)
    except Exception as e:
        print(f"[Parser] Image loading pass failed: {e}")
    return pages
