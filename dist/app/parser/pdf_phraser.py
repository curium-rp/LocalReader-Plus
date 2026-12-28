"""LocalReader-Plus PDF Parser (PyMuPDF extraction pipeline).

Converts text-based PDFs into LocalReader-Plus reader HTML pages, image maps,
TOC maps, and detected language metadata.

Pipeline stages:
1. Open & validate PDF (reject DRM/corrupted and scanned image-only documents).
2. Profile document (char-weighted body font baseline, running headers/footers,
   margin page numbers, language text sample, and internal GOTO footnote links).
3. Per-page layout extraction (table detection, simple 2-column reading order,
   footnote block splitting & destination assignment, margin filtering).
4. Span & block HTML rendering (direct HTML with zero `@@...@@` markers,
   bold/italic/superscript, drop-cap merging, de-hyphenation, scene breaks,
   deduplicated images, and cross-page paragraph continuation).
5. Post-pass cleanup (unwrap dead footnote callouts, build/bind TOC target IDs,
   and apply lazy/eager image loading).
"""
from __future__ import annotations

from collections import Counter
import hashlib
import html
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .scene_breaks import detect_strict_scene_break
from ..utils import language_from_pdf_doc, language_from_text_heuristic
from .dom import apply_image_loading, epub_image_html
from .toc import assign_toc_target_ids, generate_toc

__all__ = ["PdfParseError", "parse_pdf_document"]

_PARAGRAPH_TERMINATORS = (
    ".", "!", "?", "…", "。", "！", "？", "”", '"', "’", "'", "」", "』",
)
_ALLOWED_BLOCK_TAGS = frozenset({
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "td",
})
_BROWSER_SAFE_IMAGE_EXTS = frozenset({
    "png", "jpg", "jpeg", "webp", "gif", "bmp", "avif",
})
_PDF_CALLOUT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d{1,3}|[ivxlcdm]{1,4}|[*†‡§¶※]+)(?![A-Za-z0-9])",
    re.I,
)
_PDF_FOOTNOTE_START_RE = re.compile(
    r"^\s*(?:\d{1,3}|[ivxlcdm]{1,4}|[*†‡§¶※])[.)]?\s+\S",
    re.I,
)
_SPACED_ELLIPSIS_RE = re.compile(r"\.\s+\.\s+\.")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_INVISIBLE_WS_RE = re.compile(r"[\s\u00a0\u200b\u200c\u200d\ufeff]+")
_ARABIC_PAGE_NUM_RE = re.compile(
    r"^(?:(?:p\.?|pg\.?|page)\s*)?[-–—|\[(\s]*\d{1,4}(?:\s*(?:/|of)\s*\d{1,4})?[-–—|\])\s]*$",
    re.I,
)
_ROMAN_PAGE_NUM_RE = re.compile(
    r"^[-–—|\[(\s]*(?:x{0,3}(?:ix|iv|v?i{0,3}))[-–—|\])\s]*$",
    re.I,
)
_ALPHA_CHARS_RE = re.compile(
    r"[A-Za-z\u00C0-\u024F\u0400-\u04FF\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF]"
)
_NOTEREF_LINK_RE = re.compile(
    r'<a epub:type="noteref" class="epub-noteref" href="#([^"]+)">(<sup>.*?</sup>)</a>',
    re.S,
)


class PdfParseError(Exception):
    """Typed PDF parsing error carrying an HTTP-compatible status code and detail."""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Geometry & Basic Helpers
# ---------------------------------------------------------------------------

def _rect_tuple(rect: Any) -> Optional[Tuple[float, float, float, float]]:
    if rect is None:
        return None
    if hasattr(rect, "x0"):
        return (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
    try:
        return (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
    except (TypeError, ValueError, IndexError):
        return None


def _point_xy(point: Any) -> Optional[Tuple[float, float]]:
    if point is None or isinstance(point, str):
        return None
    if hasattr(point, "x"):
        return (float(point.x), float(point.y))
    try:
        return (float(point[0]), float(point[1]))
    except (TypeError, ValueError, IndexError):
        return None


def _rects_intersect(
    a: Optional[Tuple[float, float, float, float]],
    b: Optional[Tuple[float, float, float, float]],
    pad: float = 0.5,
) -> bool:
    if not a or not b:
        return False
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (
        ax1 < bx0 - pad
        or ax0 > bx1 + pad
        or ay1 < by0 - pad
        or ay0 > by1 + pad
    )


def _overlap_area(
    a: Optional[Tuple[float, float, float, float]],
    b: Optional[Tuple[float, float, float, float]],
) -> float:
    if not a or not b:
        return 0.0
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return (x1 - x0) * (y1 - y0)


def _bbox_area(bbox: Optional[Tuple[float, float, float, float]]) -> float:
    if not bbox:
        return 0.0
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _point_in_bbox(
    point_xy: Optional[Tuple[float, float]],
    bbox: Optional[Tuple[float, float, float, float]],
    pad: float = 2.0,
) -> bool:
    if not point_xy or not bbox:
        return False
    x, y = point_xy
    x0, y0, x1, y1 = bbox
    return (x0 - pad) <= x <= (x1 + pad) and (y0 - pad) <= y <= (y1 + pad)


def _clean_raw_span_text(raw: str) -> str:
    """Clean private-use Symbol glyphs while keeping private-use space as space."""
    return (raw or "").replace("\uf0b7", "").replace("\uf020", " ")


def _visible_text_exists(markup: str) -> bool:
    stripped = _HTML_TAG_RE.sub("", markup or "")
    unescaped = html.unescape(stripped)
    return bool(_INVISIBLE_WS_RE.sub("", unescaped))


def _wrap_tts_block(
    markup: str,
    block_idx: int,
    block_tag: str = "p",
) -> Tuple[str, int]:
    """Wrap one PDF HTML block with a sequential TTS block ID (`s_N`)."""
    clean = (markup or "").strip()
    if not clean:
        return "", block_idx
    if block_tag not in _ALLOWED_BLOCK_TAGS:
        block_tag = "p"
    if not _visible_text_exists(clean):
        return "", block_idx
    return f'<{block_tag} id="s_{block_idx}">{clean}</{block_tag}>', block_idx + 1


def _sample_page_indices(page_count: int, head: int = 5, spread: int = 12) -> List[int]:
    """Pick front pages plus evenly-spaced pages across the document."""
    if page_count <= 0:
        return []
    indices: List[int] = list(range(min(head, page_count)))
    if page_count > head and spread > 0:
        remaining = page_count - head
        step = max(1.0, remaining / float(spread))
        seen = set(indices)
        pos = float(head)
        while pos < page_count and len(indices) < head + spread:
            idx = int(pos)
            if idx not in seen:
                seen.add(idx)
                indices.append(idx)
            pos += step
        if (page_count - 1) not in seen:
            indices.append(page_count - 1)
    return indices


def _has_extractable_text(doc: Any) -> bool:
    """True if the PDF has usable text (checks front + distributed pages)."""
    page_count = len(doc)
    if page_count == 0:
        return True
    total_chars = 0
    for idx in _sample_page_indices(page_count, head=5, spread=12):
        try:
            raw = doc[idx].get_text("text") or ""
        except Exception:
            continue
        total_chars += len(_INVISIBLE_WS_RE.sub("", raw))
        if total_chars >= 50:
            return True
    return False


# ---------------------------------------------------------------------------
# Block / Line Metrics & Document Profiling
# ---------------------------------------------------------------------------

def _iter_block_lines(block: Any) -> List[Dict[str, Any]]:
    return block.get("lines", []) if isinstance(block, dict) else []


def _line_text_and_size(line: Dict[str, Any]) -> Tuple[str, float]:
    parts: List[str] = []
    sizes: List[float] = []
    for span in line.get("spans", []):
        cleaned = _clean_raw_span_text(span.get("text") or "")
        if not cleaned.strip():
            continue
        parts.append(cleaned)
        sizes.append(float(span.get("size") or 0.0))
    return "".join(parts), (max(sizes) if sizes else 0.0)


def _block_plain_and_sizes(block: Dict[str, Any]) -> Tuple[str, float, float]:
    parts: List[str] = []
    sizes: List[float] = []
    for line in _iter_block_lines(block):
        text, size = _line_text_and_size(line)
        if text.strip():
            parts.append(text)
            sizes.append(size)
    joined = " ".join(" ".join(parts).split())
    max_size = max(sizes) if sizes else 0.0
    min_size = min(sizes) if sizes else 0.0
    return joined, max_size, min_size


def _element_text_metrics(element: Dict[str, Any]) -> Tuple[str, float, float]:
    return _block_plain_and_sizes(element.get("block") or {})


def _normalize_margin_key(text: str) -> str:
    """Normalize top/bottom margin text for cross-page repetition matching."""
    without_digits = re.sub(r"\d+", "", text or "")
    normalized = " ".join(without_digits.split()).strip().lower()
    if len(_ALPHA_CHARS_RE.findall(normalized)) < 3:
        return ""
    return normalized


def _is_margin_page_number(text: str, max_size: float, body_size: float) -> bool:
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 24:
        return False
    if _ARABIC_PAGE_NUM_RE.fullmatch(cleaned):
        return max_size <= body_size * 1.15
    stripped_roman = re.sub(r"[-–—|\[\]()\s]+", "", cleaned)
    if stripped_roman and _ROMAN_PAGE_NUM_RE.fullmatch(cleaned):
        return max_size <= body_size * 1.05
    return False


def _profile_document(doc: Any, text_only_flags: int) -> Dict[str, Any]:
    """Compute body font baseline, running header/footer filters, and language sample."""
    page_count = len(doc)
    font_weights: Counter[float] = Counter()
    body_sample_set = set(_sample_page_indices(page_count, head=20, spread=40))
    collect_margins = page_count >= 4

    top_candidates: List[Tuple[int, str, float]] = []
    bottom_candidates: List[Tuple[int, str, float]] = []
    lang_chunks: List[str] = []
    lang_chars = 0

    for pno in range(page_count):
        need_body = pno in body_sample_set
        need_lang = lang_chars < 8000
        if not collect_margins and not need_body and not need_lang:
            continue
        page = doc[pno]
        rect = getattr(page, "rect", None)
        page_y0 = float(rect.y0) if rect is not None else 0.0
        page_height = float(rect.y1 - rect.y0) if rect is not None else 0.0
        try:
            page_dict = page.get_text("dict", flags=text_only_flags)
        except Exception:
            try:
                page_dict = page.get_text("dict")
            except Exception:
                continue

        for block in page_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            bbox = _rect_tuple(block.get("bbox"))
            if need_body:
                for line in _iter_block_lines(block):
                    for span in line.get("spans", []):
                        flags = int(span.get("flags") or 0)
                        if flags & 1:
                            continue
                        size = float(span.get("size") or 0.0)
                        if size <= 0.0:
                            continue
                        cleaned = _INVISIBLE_WS_RE.sub(
                            "", _clean_raw_span_text(span.get("text") or "")
                        )
                        if cleaned:
                            bucket = round(size * 2.0) / 2.0
                            font_weights[bucket] += len(cleaned)

            if collect_margins and page_height > 0.0 and bbox is not None:
                block_h = bbox[3] - bbox[1]
                rel_y0 = bbox[1] - page_y0
                rel_y1 = bbox[3] - page_y0
                if block_h <= page_height * 0.06:
                    in_top = rel_y1 <= page_height * 0.11
                    in_bottom = rel_y0 >= page_height * 0.89
                    if in_top or in_bottom:
                        plain, max_size, _ = _block_plain_and_sizes(block)
                        if plain and len(plain) <= 100:
                            if in_top:
                                top_candidates.append((pno, plain, max_size))
                            if in_bottom:
                                bottom_candidates.append((pno, plain, max_size))

            if need_lang:
                plain, _, _ = _block_plain_and_sizes(block)
                if plain:
                    lang_chunks.append(plain)
                    lang_chars += len(plain)

    body_size = font_weights.most_common(1)[0][0] if font_weights else 11.0
    body_size = max(6.0, min(body_size, 36.0))

    repeated_top: Set[str] = set()
    repeated_bottom: Set[str] = set()
    strip_top_pgnums = False
    strip_bottom_pgnums = False

    if collect_margins:
        top_key_pages: Dict[str, Set[int]] = {}
        top_pgnum_pages: Set[int] = set()
        for pno, plain, max_size in top_candidates:
            if _is_margin_page_number(plain, max_size, body_size):
                top_pgnum_pages.add(pno)
            elif max_size <= body_size * 1.08:
                key = _normalize_margin_key(plain)
                if key:
                    top_key_pages.setdefault(key, set()).add(pno)

        bottom_key_pages: Dict[str, Set[int]] = {}
        bottom_pgnum_pages: Set[int] = set()
        for pno, plain, max_size in bottom_candidates:
            if _is_margin_page_number(plain, max_size, body_size):
                bottom_pgnum_pages.add(pno)
            elif max_size <= body_size * 1.08:
                key = _normalize_margin_key(plain)
                if key:
                    bottom_key_pages.setdefault(key, set()).add(pno)

        repeated_top = {k for k, pages in top_key_pages.items() if len(pages) >= 3}
        repeated_bottom = {k for k, pages in bottom_key_pages.items() if len(pages) >= 3}
        strip_top_pgnums = len(top_pgnum_pages) >= 2
        strip_bottom_pgnums = len(bottom_pgnum_pages) >= 2

    return {
        "body_size": body_size,
        "repeated_top": repeated_top,
        "repeated_bottom": repeated_bottom,
        "strip_top_pgnums": strip_top_pgnums,
        "strip_bottom_pgnums": strip_bottom_pgnums,
        "lang_sample": " ".join(lang_chunks)[:8000],
    }


def _is_running_header_or_footer(
    plain: str,
    max_size: float,
    bbox: Optional[Tuple[float, float, float, float]],
    page_y0: float,
    page_height: float,
    profile: Dict[str, Any],
) -> bool:
    """True when a margin-band text block is a confirmed running header/footer or page number."""
    if not plain or len(plain) > 100 or not bbox or page_height <= 0.0:
        return False
    block_h = bbox[3] - bbox[1]
    if block_h > page_height * 0.06:
        return False

    body_size = profile["body_size"]
    rel_y0 = bbox[1] - page_y0
    rel_y1 = bbox[3] - page_y0
    in_top = rel_y1 <= page_height * 0.11
    in_bottom = rel_y0 >= page_height * 0.89
    if not in_top and not in_bottom:
        return False

    if in_top:
        if (
            profile["strip_top_pgnums"]
            and rel_y1 <= page_height * 0.10
            and _is_margin_page_number(plain, max_size, body_size)
        ):
            return True
        if max_size <= body_size * 1.08:
            key = _normalize_margin_key(plain)
            if key and key in profile["repeated_top"]:
                return True

    if in_bottom:
        if (
            profile["strip_bottom_pgnums"]
            and rel_y0 >= page_height * 0.90
            and _is_margin_page_number(plain, max_size, body_size)
        ):
            return True
        if max_size <= body_size * 1.08:
            key = _normalize_margin_key(plain)
            if key and key in profile["repeated_bottom"]:
                return True

    return False


# ---------------------------------------------------------------------------
# Reading Order (1-Column Jitter Snap & Simple 2-Column Gutter Detection)
# ---------------------------------------------------------------------------

def _sort_single_column(elements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Top-to-bottom sort with local left-to-right snap for vertically overlapping blocks."""
    ordered = sorted(elements, key=lambda e: (e["bbox"][1], e["bbox"][0]))
    n = len(ordered)
    changed = True
    passes = 0
    while changed and passes < 4:
        changed = False
        passes += 1
        for i in range(n - 1):
            a = ordered[i]["bbox"]
            b = ordered[i + 1]["bbox"]
            overlap_y = min(a[3], b[3]) - max(a[1], b[1])
            min_h = min(a[3] - a[1], b[3] - b[1])
            if min_h > 0.0 and overlap_y >= 0.5 * min_h and b[2] <= a[0] + 2.0:
                ordered[i], ordered[i + 1] = ordered[i + 1], ordered[i]
                changed = True
    return ordered


def _sort_page_elements(
    elements: List[Dict[str, Any]],
    page_x0: float,
    page_width: float,
) -> List[Dict[str, Any]]:
    """Order page elements cleanly for single-column or clear two-column pages."""
    if len(elements) <= 1 or page_width <= 0.0:
        return elements

    narrow_text = [
        el for el in elements
        if el.get("type") == "text" and (el["bbox"][2] - el["bbox"][0]) < page_width * 0.55
    ]
    mid_page = page_x0 + page_width * 0.5
    left_text = [
        el for el in narrow_text if (el["bbox"][0] + el["bbox"][2]) * 0.5 < mid_page
    ]
    right_text = [
        el for el in narrow_text if (el["bbox"][0] + el["bbox"][2]) * 0.5 >= mid_page
    ]

    if len(left_text) >= 2 and len(right_text) >= 2:
        left_max_x = max(el["bbox"][2] for el in left_text)
        right_min_x = min(el["bbox"][0] for el in right_text)
        gutter_w = right_min_x - left_max_x
        gutter_x = (left_max_x + right_min_x) * 0.5
        ly0 = min(el["bbox"][1] for el in left_text)
        ly1 = max(el["bbox"][3] for el in left_text)
        ry0 = min(el["bbox"][1] for el in right_text)
        ry1 = max(el["bbox"][3] for el in right_text)
        overlap_y = min(ly1, ry1) - max(ly0, ry0)
        min_span_y = min(ly1 - ly0, ry1 - ry0)

        if (
            gutter_w >= 6.0
            and (page_x0 + page_width * 0.35) <= gutter_x <= (page_x0 + page_width * 0.65)
            and min_span_y > 0.0
            and overlap_y >= max(40.0, 0.35 * min_span_y)
        ):
            spanning: List[Dict[str, Any]] = []
            left_col: List[Dict[str, Any]] = []
            right_col: List[Dict[str, Any]] = []

            for el in elements:
                x0, _, x1, _ = el["bbox"]
                width = x1 - x0
                crosses_gutter = x0 < left_max_x and x1 > right_min_x
                if width >= page_width * 0.55 or crosses_gutter:
                    spanning.append(el)
                elif (x0 + x1) * 0.5 < gutter_x:
                    left_col.append(el)
                else:
                    right_col.append(el)

            spanning.sort(key=lambda e: (e["bbox"][1], e["bbox"][0]))
            left_col = _sort_single_column(left_col)
            right_col = _sort_single_column(right_col)

            result: List[Dict[str, Any]] = []
            li = 0
            ri = 0
            for span_el in spanning:
                band_y = span_el["bbox"][1]
                while li < len(left_col) and (left_col[li]["bbox"][1] + left_col[li]["bbox"][3]) * 0.5 < band_y:
                    result.append(left_col[li])
                    li += 1
                while ri < len(right_col) and (right_col[ri]["bbox"][1] + right_col[ri]["bbox"][3]) * 0.5 < band_y:
                    result.append(right_col[ri])
                    ri += 1
                result.append(span_el)

            result.extend(left_col[li:])
            result.extend(right_col[ri:])
            return result

    return _sort_single_column(elements)


# ---------------------------------------------------------------------------
# Footnote GOTO Detection, Block Splitting & Destination Assignment
# ---------------------------------------------------------------------------

def _is_callout_token(text: str, flags: int = 0) -> bool:
    token = (text or "").strip()
    if not token:
        return False
    if len(token) <= 4 and _PDF_CALLOUT_TOKEN_RE.fullmatch(token):
        return True
    if (flags & 1) and len(token) <= 6 and re.fullmatch(r"[\w*†‡§¶※]+", token):
        return True
    return False


def _collect_goto_notes(doc: Any, link_goto_kind: int) -> List[Dict[str, Any]]:
    """Pair internal GOTO hotspots with concrete destination points for footnote linking."""
    notes: List[Dict[str, Any]] = []
    by_id: Dict[str, Dict[str, Any]] = {}

    for pno in range(len(doc)):
        try:
            links = doc[pno].get_links()
        except Exception:
            continue
        for link in links:
            if link.get("kind") != link_goto_kind:
                continue
            dest_page = link.get("page")
            if dest_page is None or dest_page < 0 or dest_page >= len(doc):
                continue
            src_rect = _rect_tuple(link.get("from"))
            if not src_rect:
                continue
            width = src_rect[2] - src_rect[0]
            height = src_rect[3] - src_rect[1]
            # TOC/chapter GOTOs are wide; footnote markers stay narrow.
            if width > 48.0 or (width > 16.0 and height > 22.0):
                continue
            dest_point = _point_xy(link.get("to"))
            if dest_point is None:
                continue
            if dest_page < pno:
                continue
            if dest_page == pno and dest_point[1] <= src_rect[3]:
                continue

            note_id = f"R_{dest_page}_{int(dest_point[0])}_{int(dest_point[1])}"
            existing = by_id.get(note_id)
            if existing is not None:
                existing["src_rects"].append((pno, src_rect))
                continue

            entry = {
                "id": note_id,
                "src_page": pno,
                "src_rect": src_rect,
                "src_rects": [(pno, src_rect)],
                "dst_page": dest_page,
                "dst_point": dest_point,
            }
            by_id[note_id] = entry
            notes.append(entry)

    return notes


def _note_src_score(
    span_bbox: Optional[Tuple[float, float, float, float]],
    text: str,
    flags: int,
    note: Dict[str, Any],
    page_index: Optional[int],
) -> Optional[float]:
    best: Optional[float] = None
    for src_page, src_rect in note.get("src_rects") or [(note["src_page"], note["src_rect"])]:
        if page_index is not None and src_page != page_index:
            continue
        overlap = _overlap_area(span_bbox, src_rect)
        if overlap <= 0.0 and not _rects_intersect(span_bbox, src_rect, pad=0.25):
            continue
        span_area = _bbox_area(span_bbox) or 1.0
        center = (
            (span_bbox[0] + span_bbox[2]) * 0.5,
            (span_bbox[1] + span_bbox[3]) * 0.5,
        )
        center_in = _point_in_bbox(center, src_rect, pad=0.25)
        callout = _is_callout_token(text, flags)
        overlap_ratio = overlap / span_area
        has_embedded = bool(_PDF_CALLOUT_TOKEN_RE.search(text or ""))
        if not callout and not center_in and overlap_ratio < 0.35 and not (has_embedded and overlap > 0.0):
            continue
        if not callout and len((text or "").strip()) > 8 and overlap_ratio < 0.55:
            if not (has_embedded and overlap > 0.0):
                continue
        score = overlap + (80.0 if callout else 0.0) + (12.0 if center_in else 0.0)
        if has_embedded and not callout:
            score += 18.0
        score -= min(len((text or "").strip()), 80) * 0.6
        if best is None or score > best:
            best = score
    return best


def _noteref_html(note_id: str, token: str) -> str:
    safe_id = html.escape(note_id, quote=True)
    return (
        f'<a epub:type="noteref" class="epub-noteref" href="#{safe_id}">'
        f"<sup>{html.escape(token)}</sup></a>"
    )


def _text_is_footnote_like(
    text: str,
    max_fontsize: float,
    bbox: Optional[Tuple[float, float, float, float]],
    page_height: Optional[float],
    body_size: float,
) -> bool:
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 360:
        return False
    height = (bbox[3] - bbox[1]) if bbox else 0.0
    if height > 96.0 and len(cleaned) > 180:
        return False
    starts = bool(_PDF_FOOTNOTE_START_RE.match(cleaned))
    fn_size_cap = max(8.5, min(body_size * 0.92, body_size - 0.5))
    small = max_fontsize > 0.0 and max_fontsize <= fn_size_cap
    near_bottom = bool(page_height and bbox and bbox[1] > page_height * 0.62)
    return starts or (small and len(cleaned) < 220) or (near_bottom and starts)


def _text_is_story(
    text: str,
    bbox: Optional[Tuple[float, float, float, float]],
    max_fontsize: float,
    body_size: float,
) -> bool:
    cleaned = (text or "").strip()
    height = (bbox[3] - bbox[1]) if bbox else 0.0
    if _PDF_FOOTNOTE_START_RE.match(cleaned) and len(cleaned) < 280:
        return False
    if len(cleaned) > 220:
        return True
    story_min_size = max(body_size * 0.92, 9.0)
    if height > 72.0 and len(cleaned) > 90 and max_fontsize >= story_min_size:
        return True
    return False


def _line_is_footnote(text: str, size: float, block_body_size: float, doc_body_size: float) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _PDF_FOOTNOTE_START_RE.match(cleaned):
        return True
    ref_size = max(block_body_size, doc_body_size)
    if ref_size > 0.0 and size > 0.0 and size <= ref_size * 0.88 and len(cleaned) < 240:
        return True
    if size > 0.0 and size <= min(9.5, doc_body_size * 0.85) and len(cleaned) < 240:
        return True
    return False


def _rebuild_text_element(
    element: Dict[str, Any],
    lines: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not lines:
        return None
    xs0 = min(line["bbox"][0] for line in lines)
    ys0 = min(line["bbox"][1] for line in lines)
    xs1 = max(line["bbox"][2] for line in lines)
    ys1 = max(line["bbox"][3] for line in lines)
    block = dict(element.get("block") or {})
    block["lines"] = list(lines)
    block["bbox"] = (xs0, ys0, xs1, ys1)
    return {"type": "text", "bbox": (xs0, ys0, xs1, ys1), "block": block}


def _split_footnote_dest_blocks(
    elements: List[Dict[str, Any]],
    dest_notes: List[Dict[str, Any]],
    page_height: Optional[float],
    body_size: float,
) -> List[Dict[str, Any]]:
    """Split mixed story+note blocks and stacked multi-note blocks along dest Y coords."""
    if not dest_notes:
        return elements

    dest_ys_by_index: Dict[int, List[float]] = {}
    for note in dest_notes:
        dest_point = note.get("dst_point")
        if not dest_point:
            continue
        for index, element in enumerate(elements):
            if element.get("type") != "text":
                continue
            if _point_in_bbox(dest_point, element["bbox"], pad=6.0):
                dest_ys_by_index.setdefault(index, []).append(dest_point[1])

    rebuilt: List[Dict[str, Any]] = []
    for index, element in enumerate(elements):
        split_ys = sorted(set(dest_ys_by_index.get(index) or []))
        if not split_ys or element.get("type") != "text":
            rebuilt.append(element)
            continue

        text, max_size, _ = _element_text_metrics(element)
        is_story = _text_is_story(text, element["bbox"], max_size, body_size)
        is_fn = _text_is_footnote_like(text, max_size, element["bbox"], page_height, body_size)
        # Single destination inside a pure footnote block needs no split.
        if len(split_ys) == 1 and not is_story and is_fn:
            rebuilt.append(element)
            continue

        lines = list(_iter_block_lines(element.get("block") or {}))
        if len(lines) <= 1:
            rebuilt.append(element)
            continue

        line_metrics = [_line_text_and_size(line) for line in lines]
        block_body_size = max((m[1] for m in line_metrics), default=max_size)
        cut_points: List[int] = []

        for dest_y in split_ys:
            for line_i, line in enumerate(lines):
                if line_i == 0:
                    continue
                line_text, line_size = line_metrics[line_i]
                line_bbox = line.get("bbox")
                at_or_below = bool(line_bbox and line_bbox[1] >= dest_y - 8.0)
                contains = bool(
                    line_bbox
                    and _point_in_bbox((element["bbox"][0], dest_y), line_bbox, pad=4.0)
                )
                if (at_or_below or contains) and _line_is_footnote(
                    line_text, line_size, block_body_size, body_size
                ):
                    cut_points.append(line_i)
                    break

        unique_cuts = sorted(set(c for c in cut_points if 0 < c < len(lines)))
        if not unique_cuts:
            rebuilt.append(element)
            continue

        start = 0
        for cut in unique_cuts:
            chunk = _rebuild_text_element(element, lines[start:cut])
            if chunk:
                rebuilt.append(chunk)
            start = cut
        tail = _rebuild_text_element(element, lines[start:])
        if tail:
            rebuilt.append(tail)

    return rebuilt


def _dest_score(
    element: Dict[str, Any],
    dest_point: Tuple[float, float],
    page_height: Optional[float],
    body_size: float,
) -> Optional[float]:
    bbox = element.get("bbox")
    text, max_size, _ = _element_text_metrics(element)
    if not text or not bbox:
        return None
    contains = _point_in_bbox(dest_point, bbox, pad=3.0)
    dy = abs(bbox[1] - dest_point[1])
    dx = abs(bbox[0] - dest_point[0])
    if not contains and dy > 36.0:
        return None
    fn_like = _text_is_footnote_like(text, max_size, bbox, page_height, body_size)
    story = _text_is_story(text, bbox, max_size, body_size)
    if story and not fn_like:
        return None
    if not contains and not fn_like:
        return None
    dist = dy + dx * 0.25
    if contains:
        dist *= 0.12
    if fn_like:
        dist *= 0.35
    else:
        dist += 40.0
    return dist


def _assign_dest_notes(
    elements: List[Dict[str, Any]],
    dest_notes: List[Dict[str, Any]],
    page_height: Optional[float],
    body_size: float,
) -> Dict[int, Dict[str, Any]]:
    """Map each destination note to a footnote-like text element, never chapter prose."""
    assigned: Dict[int, Dict[str, Any]] = {}
    used: Set[str] = set()
    text_indices = [i for i, el in enumerate(elements) if el.get("type") == "text"]

    for note in dest_notes:
        dest_point = note.get("dst_point")
        if not dest_point or note["id"] in used:
            continue
        scored: List[Tuple[float, int]] = []
        for index in text_indices:
            if index in assigned:
                continue
            score = _dest_score(elements[index], dest_point, page_height, body_size)
            if score is not None:
                scored.append((score, index))
        if not scored:
            continue
        scored.sort(key=lambda item: item[0])
        assigned[scored[0][1]] = note
        used.add(note["id"])

    return assigned


# ---------------------------------------------------------------------------
# Span Markup, Inline Formatting & Hyphenation
# ---------------------------------------------------------------------------

def _is_inline_drop_cap(prev: Dict[str, Any], cur: Dict[str, Any]) -> bool:
    letter = prev["text"].strip()
    return (
        len(letter) == 1
        and letter.isalpha()
        and prev["size"] >= cur["size"] * 1.4
        and cur["text"][:1].isalpha()
    )


def _span_separator(prev: Dict[str, Any], cur: Dict[str, Any]) -> str:
    """Decide joiner between two spans: '', ' ', or '-' (dropped line-break hyphen)."""
    if prev["line"] != cur["line"]:
        prev_r = prev["text"].rstrip()
        cur_l = cur["text"].lstrip()
        if (
            prev_r.endswith("-")
            and prev_r[-2:-1].isalpha()
            and cur_l[:1].islower()
        ):
            return "-"
        return " "
    if cur.get("space_before"):
        return " "
    if prev["text"][-1:].isspace() or cur["text"][:1].isspace():
        return " "
    if _is_inline_drop_cap(prev, cur):
        return ""
    pb, cb = prev["bbox"], cur["bbox"]
    if not pb or not cb:
        return " "
    gap = cb[0] - pb[2]
    ref_size = min(prev["size"] or 10.0, cur["size"] or 10.0)
    return " " if gap > 0.2 * ref_size else ""


def _wrap_styled_text(text: str, bold: bool, italic: bool, sup: bool) -> str:
    """Wrap escaped text in clean inline HTML while keeping edge whitespace outside tags."""
    if not text:
        return ""
    if not (bold or italic or sup):
        return html.escape(text)
    lead_len = len(text) - len(text.lstrip(" "))
    trail_len = len(text) - len(text.rstrip(" "))
    core_end = len(text) - trail_len if trail_len else len(text)
    lead = text[:lead_len]
    core = text[lead_len:core_end]
    trail = text[core_end:]
    if not core:
        return html.escape(text)
    inner = html.escape(core)
    if sup:
        inner = f"<sup>{inner}</sup>"
    if italic:
        inner = f"<i>{inner}</i>"
    if bold:
        inner = f"<b>{inner}</b>"
    return f"{lead}{inner}{trail}"


def _render_callout_span(
    cleaned: str,
    note_id: str,
    span_bbox: Optional[Tuple[float, float, float, float]],
    src_rect: Optional[Tuple[float, float, float, float]],
    flags: int,
    bold: bool,
    italic: bool,
) -> Tuple[str, bool]:
    """Wrap the callout token inside `cleaned` with a direct `<a epub:type="noteref">`."""
    stripped = cleaned.strip()
    if _is_callout_token(stripped, flags):
        lead = " " if cleaned[:1].isspace() else ""
        trail = " " if cleaned[-1:].isspace() else ""
        return f"{lead}{_noteref_html(note_id, stripped)}{trail}", True

    match: Optional[Tuple[int, int, str]] = None
    if span_bbox and src_rect and span_bbox[2] > span_bbox[0]:
        ox0 = max(span_bbox[0], src_rect[0])
        ox1 = min(span_bbox[2], src_rect[2])
        if ox1 > ox0:
            span_w = span_bbox[2] - span_bbox[0]
            frac0 = (ox0 - span_bbox[0]) / span_w
            frac1 = (ox1 - span_bbox[0]) / span_w
            i0 = max(0, min(len(cleaned), int(frac0 * len(cleaned))))
            i1 = max(i0, min(len(cleaned), int(frac1 * len(cleaned)) + 1))
            region_start = max(0, i0 - 2)
            region = cleaned[region_start:min(len(cleaned), i1 + 2)]
            found = _PDF_CALLOUT_TOKEN_RE.search(region)
            if found:
                match = (
                    region_start + found.start(1),
                    region_start + found.end(1),
                    found.group(1),
                )

    if match is None:
        found = _PDF_CALLOUT_TOKEN_RE.search(cleaned)
        if found and len(found.group(1)) <= 4:
            match = (found.start(1), found.end(1), found.group(1))

    if match is None:
        return _wrap_styled_text(cleaned, bold, italic, False), False

    start, end, token = match
    prefix = _wrap_styled_text(cleaned[:start], bold, italic, False)
    suffix = _wrap_styled_text(cleaned[end:], bold, italic, False)
    return f"{prefix}{_noteref_html(note_id, token)}{suffix}", True


def _block_span_markup(
    block: Dict[str, Any],
    src_notes: List[Dict[str, Any]],
    page_index: int,
    body_size: float,
    referenced_note_ids: Set[str],
    allow_bold: bool = True,
) -> Tuple[str, str, float, bool]:
    """Render one PDF text block to `(plain, markup, max_fontsize, is_mostly_bold)`."""
    collected: List[Dict[str, Any]] = []
    max_fontsize = 0.0
    bold_chars = 0
    total_chars = 0

    for line_i, line in enumerate(_iter_block_lines(block)):
        pending_space = False
        for span in line.get("spans", []):
            raw = span.get("text") or ""
            size = float(span.get("size") or 0.0)
            cleaned = _clean_raw_span_text(raw)
            if not cleaned.strip():
                if cleaned:
                    pending_space = True
                continue
            if size > max_fontsize:
                max_fontsize = size
            flags = int(span.get("flags") or 0)
            char_count = len(cleaned.strip())
            total_chars += char_count
            if flags & 16:
                bold_chars += char_count
            collected.append({
                "bbox": _rect_tuple(span.get("bbox")),
                "text": cleaned,
                "flags": flags,
                "size": size,
                "line": line_i,
                "space_before": pending_space,
            })
            pending_space = False

    # Strip leading bullet consistently from both plain text and rendered HTML.
    while collected:
        first_stripped = collected[0]["text"].lstrip()
        if first_stripped.startswith("•"):
            remainder = first_stripped[1:].lstrip()
            if remainder:
                collected[0]["text"] = remainder
                break
            collected.pop(0)
            if collected:
                collected[0]["space_before"] = False
        else:
            break

    if not collected:
        return "", "", max_fontsize, False

    # Match each GOTO note on this page to its single best callout span in this block.
    winners: Dict[str, Tuple[float, int, Dict[str, Any]]] = {}
    for span_i, span in enumerate(collected):
        for note in src_notes:
            score = _note_src_score(
                span["bbox"], span["text"], span["flags"], note, page_index
            )
            if score is None:
                continue
            prev = winners.get(note["id"])
            if prev is None or score > prev[0]:
                winners[note["id"]] = (score, span_i, note)

    wrap_at: Dict[int, Dict[str, Any]] = {
        span_i: note for _note_id, (_score, span_i, note) in winners.items()
    }

    # Resolve inter-span separators and line-break de-hyphenation BEFORE HTML wrapping.
    tokens: List[Dict[str, Any]] = []
    for span_i, span in enumerate(collected):
        text = _SPACED_ELLIPSIS_RE.sub("...", span["text"])
        sep = ""
        if span_i > 0:
            sep = _span_separator(collected[span_i - 1], span)
            if sep == "-":
                prev_text = tokens[-1]["text"].rstrip()
                if prev_text.endswith("-"):
                    tokens[-1]["text"] = prev_text[:-1]
                    text = text.lstrip()
                    sep = ""
                else:
                    sep = " "

        flags = span["flags"]
        is_sup = bool(flags & 1) and (
            span["size"] <= max(body_size * 0.88, max_fontsize * 0.82)
            or len(text.strip()) <= 12
        )
        tokens.append({
            "text": text,
            "sep": sep,
            "flags": flags,
            "bbox": span["bbox"],
            "note": wrap_at.get(span_i),
            "bold": allow_bold and bool(flags & 16),
            "italic": bool(flags & 2),
            "sup": is_sup,
        })

    # Build plain text and merged-style HTML runs.
    plain_parts: List[str] = []
    pieces: List[str] = []
    run_text: List[str] = []
    run_style: Optional[Tuple[bool, bool, bool]] = None

    def flush_run() -> None:
        nonlocal run_text, run_style
        if run_text and run_style is not None:
            pieces.append(_wrap_styled_text("".join(run_text), *run_style))
        run_text = []
        run_style = None

    for tok in tokens:
        sep = tok["sep"]
        text = tok["text"]
        if sep:
            plain_parts.append(sep)
        plain_parts.append(text)

        note = tok["note"]
        if note is not None:
            flush_run()
            if sep:
                pieces.append(sep)
            src_rect = None
            for src_page, rect in note.get("src_rects") or [(note["src_page"], note["src_rect"])]:
                if src_page != page_index:
                    continue
                src_rect = rect
                if _rects_intersect(tok["bbox"], rect, pad=0.25):
                    break
            callout_html, linked = _render_callout_span(
                text,
                note["id"],
                tok["bbox"],
                src_rect,
                tok["flags"],
                tok["bold"],
                tok["italic"],
            )
            if linked:
                referenced_note_ids.add(note["id"])
            pieces.append(callout_html)
            continue

        style = (tok["bold"], tok["italic"], tok["sup"])
        if run_style == style and not tok["sup"]:
            if sep:
                run_text.append(sep)
            run_text.append(text)
        else:
            flush_run()
            if sep:
                pieces.append(sep)
            run_style = style
            run_text = [text]

    flush_run()

    markup = re.sub(r"\s{2,}", " ", "".join(pieces)).strip()
    plain = " ".join("".join(plain_parts).split()).strip()
    is_mostly_bold = total_chars > 0 and (bold_chars / float(total_chars)) >= 0.7
    return plain, markup, max_fontsize, is_mostly_bold


def _strip_outer_bold(markup: str) -> str:
    """Avoid redundant `<b>` inside heading tags (CSS already styles headings bold)."""
    return re.sub(r"</?b>", "", markup or "")


def _classify_heading_tag(
    plain: str,
    max_fontsize: float,
    is_mostly_bold: bool,
    body_size: float,
) -> Optional[str]:
    """Return 'h1'/'h2'/'h3' if block visually qualifies as a heading, else None."""
    if not plain or len(plain) >= 100 or plain.endswith(_PARAGRAPH_TERMINATORS):
        return None
    h1_min = max(body_size * 1.55, body_size + 5.0)
    h2_min = max(body_size * 1.25, body_size + 2.0)
    h3_min = max(body_size * 1.12, body_size + 1.2)

    if max_fontsize >= h1_min:
        return "h1"
    if max_fontsize >= h2_min:
        return "h2"
    if max_fontsize >= h3_min and (is_mostly_bold or plain.isupper()) and len(plain) <= 80:
        return "h3"
    return None


def _can_hold_as_drop_cap(
    plain: str,
    max_fontsize: float,
    bbox: Optional[Tuple[float, float, float, float]],
    page_x0: float,
    page_width: float,
    body_size: float,
) -> bool:
    """True for a left-aligned oversized single letter (not a centered Roman heading)."""
    if len(plain) != 1 or not plain.isalpha():
        return False
    if max_fontsize < max(body_size * 1.45, body_size + 3.0):
        return False
    if bbox and page_width > 0.0:
        center_x = (bbox[0] + bbox[2]) * 0.5
        if abs(center_x - (page_x0 + page_width * 0.5)) < page_width * 0.12:
            return False
    return True


def _drop_cap_matches_block(
    cap_bbox: Optional[Tuple[float, float, float, float]],
    next_bbox: Optional[Tuple[float, float, float, float]],
    body_size: float,
) -> bool:
    """True when `next_bbox` sits immediately beside/adjacent to the drop cap."""
    if not cap_bbox or not next_bbox:
        return False
    vertically_near = (
        next_bbox[1] <= cap_bbox[3] + body_size * 1.5
        and next_bbox[3] >= cap_bbox[1] - body_size * 0.5
    )
    return vertically_near and next_bbox[0] >= cap_bbox[0] - 4.0


def _join_held_paragraph(
    held: Dict[str, str],
    next_plain: str,
    next_markup: str,
) -> Tuple[str, str]:
    """Merge cross-block/cross-page continuation with safe hyphen rejoining."""
    prev_plain = held["plain"]
    prev_markup = held["markup"]
    should_dehyphenate = (
        len(prev_plain) >= 2
        and prev_plain.endswith("-")
        and prev_plain[-2].isalpha()
        and next_plain[:1].islower()
    )
    if should_dehyphenate:
        cut_markup = re.sub(r"-((?:</(?:i|b|sup)>)*)\s*$", r"\1", prev_markup)
        if cut_markup != prev_markup:
            return prev_plain[:-1] + next_plain, cut_markup + next_markup
    return f"{prev_plain} {next_plain}", f"{prev_markup} {next_markup}"


# ---------------------------------------------------------------------------
# Image & Table Extraction Helpers
# ---------------------------------------------------------------------------

def _save_pdf_image(
    pymupdf_mod: Any,
    block: Dict[str, Any],
    doc_id: str,
    output_dir: Path,
    image_map: Dict[str, str],
    image_hash_to_id: Dict[str, str],
    next_image_id: int,
) -> Tuple[str, int]:
    """Extract, normalize, deduplicate, and save one PDF image block."""
    width = block.get("width", 0) or 0
    height = block.get("height", 0) or 0
    if width < 50 or height < 50:
        return "", next_image_id

    image_bytes = block.get("image")
    if not image_bytes or len(image_bytes) < 1024:
        return "", next_image_id

    raw_ext = str(block.get("ext") or "jpg").strip().lower().lstrip(".")
    if raw_ext not in _BROWSER_SAFE_IMAGE_EXTS:
        try:
            pix = pymupdf_mod.Pixmap(image_bytes)
            if pix.n - pix.alpha > 3:
                pix = pymupdf_mod.Pixmap(pymupdf_mod.csRGB, pix)
            image_bytes = pix.tobytes("png")
            raw_ext = "png"
        except Exception:
            return "", next_image_id

    digest = hashlib.sha256(image_bytes).hexdigest()
    assigned_id = image_hash_to_id.get(digest)
    if assigned_id is None:
        assigned_id = str(next_image_id)
        image_filename = f"image_{next_image_id}.{raw_ext}"
        with open(output_dir / image_filename, "wb") as img_file:
            img_file.write(image_bytes)
        image_map[assigned_id] = image_filename
        image_hash_to_id[digest] = assigned_id
        next_image_id += 1

    img_html = epub_image_html(
        f"/api/library/image/{doc_id}/{assigned_id}",
        "lazy",
        'style="max-width:100%; height:auto;"',
    )
    return img_html, next_image_id


def _render_pdf_table(
    rows: Sequence[Any],
    block_idx: int,
) -> Tuple[str, int]:
    """Render one PyMuPDF table extraction into reader-compatible HTML."""
    has_content = False
    parts = [
        "<table class='pdf-table' border='1' "
        "style='border-collapse: collapse; width: 100%; margin: 10px 0;'>"
    ]
    for row in rows or ():
        if not row:
            continue
        parts.append("<tr>")
        for cell in row:
            cell_text = " ".join(
                line.strip()
                for line in str(cell or "").splitlines()
                if line.strip()
            )
            if cell_text:
                cell_html, block_idx = _wrap_tts_block(
                    html.escape(cell_text), block_idx, "td"
                )
                if cell_html:
                    has_content = True
                    parts.append(cell_html)
                else:
                    parts.append("<td></td>")
            else:
                parts.append("<td></td>")
        parts.append("</tr>")
    if not has_content:
        return "", block_idx
    parts.append("</table>")
    return "".join(parts), block_idx


def _unwrap_dead_noterefs(pages: List[str], dead_ids: Set[str]) -> List[str]:
    """Convert footnote callouts whose destination was never emitted back into plain `<sup>`."""
    if not dead_ids:
        return pages

    def _replace(match: re.Match) -> str:
        target_id = html.unescape(match.group(1))
        if target_id in dead_ids:
            return match.group(2)
        return match.group(0)

    return [_NOTEREF_LINK_RE.sub(_replace, page) for page in pages]


def _extract_pdf_toc(doc: Any) -> List[Dict[str, Any]]:
    page_count = len(doc)
    raw_toc = doc.get_toc() or []
    toc_map: List[Dict[str, Any]] = []
    for item in raw_toc:
        if not item or len(item) < 3:
            continue
        lvl, title, page_num = item[0], item[1], item[2]
        clean_title = " ".join(str(title or "").split()).strip()
        if not clean_title:
            continue
        if not isinstance(page_num, int) or page_num < 1 or page_num > page_count:
            continue
        toc_map.append({
            "title": clean_title,
            "level": max(1, int(lvl or 1)),
            "page_index": page_num - 1,
            "anchor_id": None,
        })
    return toc_map


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------

def parse_pdf_document(
    pdf_path: Path | str,
    doc_id: str,
    output_dir: Path | str,
) -> Dict[str, Any]:
    """Parse a PDF file into LocalReader-Plus pages, images, TOC, and language."""
    try:
        import pymupdf
    except ImportError as exc:
        raise PdfParseError("PyMuPDF library not installed.", status_code=500) from exc

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = None

    try:
        try:
            doc = pymupdf.open(str(pdf_path))
        except Exception as exc:
            raise PdfParseError(
                "Cannot read PDF file (corrupted or DRM protected)", status_code=400
            ) from exc

        if getattr(doc, "needs_pass", False):
            raise PdfParseError(
                "Cannot read PDF file (corrupted or DRM protected)", status_code=400
            )

        book_lang = language_from_pdf_doc(doc)

        if not _has_extractable_text(doc):
            raise PdfParseError(
                "Scanned (image-only) PDFs are not supported for TTS.", status_code=400
            )

        text_only_flags = getattr(pymupdf, "TEXTFLAGS_DICT", 0) & ~getattr(
            pymupdf, "TEXT_PRESERVE_IMAGES", 0
        )
        profile = _profile_document(doc, text_only_flags)
        body_size = profile["body_size"]

        toc_map = _extract_pdf_toc(doc)
        pdf_notes = _collect_goto_notes(doc, pymupdf.LINK_GOTO)

        src_notes_by_page: Dict[int, List[Dict[str, Any]]] = {}
        dest_notes_by_page: Dict[int, List[Dict[str, Any]]] = {}
        for note in pdf_notes:
            seen_src_pages: Set[int] = set()
            for src_page, _ in note.get("src_rects") or [(note["src_page"], note["src_rect"])]:
                if src_page not in seen_src_pages:
                    seen_src_pages.add(src_page)
                    src_notes_by_page.setdefault(src_page, []).append(note)
            dst_page = note.get("dst_page")
            if dst_page is not None:
                dest_notes_by_page.setdefault(dst_page, []).append(note)

        pages: List[str] = []
        image_map: Dict[str, str] = {}
        image_hash_to_id: Dict[str, str] = {}
        next_image_id = 1
        global_block_idx = 0
        referenced_note_ids: Set[str] = set()
        emitted_note_ids: Set[str] = set()

        held_text: Optional[Dict[str, str]] = None
        held_cap: Optional[Dict[str, Any]] = None

        def flush_held(buf: List[str]) -> None:
            nonlocal held_text, global_block_idx
            if held_text is not None:
                block_html, global_block_idx = _wrap_tts_block(
                    held_text["markup"], global_block_idx
                )
                if block_html:
                    buf.append(block_html)
                held_text = None

        def flush_cap(buf: List[str]) -> None:
            nonlocal held_cap, global_block_idx
            if held_cap is not None:
                tag = held_cap.get("fallback_tag") or "h2"
                block_html, global_block_idx = _wrap_tts_block(
                    html.escape(held_cap["char"]), global_block_idx, tag
                )
                if block_html:
                    buf.append(block_html)
                held_cap = None

        last_page_index = len(doc) - 1
        for page_index in range(len(doc)):
            page = doc[page_index]
            page_parts: List[str] = []
            page_had_body_text = False
            rect = getattr(page, "rect", None)
            page_x0 = float(rect.x0) if rect is not None else 0.0
            page_y0 = float(rect.y0) if rect is not None else 0.0
            page_width = float(rect.x1 - rect.x0) if rect is not None else 0.0
            page_height = float(rect.y1 - rect.y0) if rect is not None else 0.0
            page_bottom_y = float(rect.y1) if rect is not None else 0.0

            src_notes = src_notes_by_page.get(page_index, [])
            dest_notes = dest_notes_by_page.get(page_index, [])

            elements: List[Dict[str, Any]] = []
            table_bboxes: List[Tuple[float, float, float, float]] = []

            # find_tables() needs ruling lines; prose pages have none, so skip when empty.
            get_drawings = getattr(page, "get_cdrawings", None) or page.get_drawings
            if hasattr(page, "find_tables") and get_drawings():
                try:
                    for tab in page.find_tables():
                        tab_bbox = _rect_tuple(tab.bbox)
                        if not tab_bbox:
                            continue
                        elements.append({
                            "type": "table",
                            "bbox": tab_bbox,
                            "data": tab.extract(),
                        })
                        table_bboxes.append(tab_bbox)
                except Exception:
                    pass

            blocks = page.get_text("dict").get("blocks", [])
            for block in blocks:
                b_bbox = _rect_tuple(block.get("bbox"))
                if not b_bbox:
                    continue
                cx = (b_bbox[0] + b_bbox[2]) * 0.5
                cy = (b_bbox[1] + b_bbox[3]) * 0.5
                in_table = any(
                    tb[0] <= cx <= tb[2] and tb[1] <= cy <= tb[3]
                    for tb in table_bboxes
                )
                if not in_table:
                    elements.append({
                        "type": "text" if block.get("type") == 0 else "image",
                        "bbox": b_bbox,
                        "block": block,
                    })

            elements = _sort_page_elements(elements, page_x0, page_width)
            elements = _split_footnote_dest_blocks(
                elements, dest_notes, page_bottom_y or None, body_size
            )
            dest_assignment = _assign_dest_notes(
                elements, dest_notes, page_bottom_y or None, body_size
            )

            for elem_index, element in enumerate(elements):
                el_type = element["type"]

                if el_type == "text":
                    block = element["block"]
                    block_note_ids: Set[str] = set()
                    block_text, block_markup, max_fontsize, is_mostly_bold = _block_span_markup(
                        block, src_notes, page_index, body_size, block_note_ids
                    )
                    if not block_text or block_text in ("•", "-", "·"):
                        continue

                    dest_note = dest_assignment.get(elem_index)

                    # Strip confirmed running headers/footers & margin page numbers (never footnotes).
                    if dest_note is None and _is_running_header_or_footer(
                        block_text,
                        max_fontsize,
                        element["bbox"],
                        page_y0,
                        page_height,
                        profile,
                    ):
                        continue

                    referenced_note_ids.update(block_note_ids)

                    # Footnote destination block.
                    if dest_note is not None:
                        flush_cap(page_parts)
                        flush_held(page_parts)
                        safe_id = html.escape(dest_note["id"], quote=True)
                        fn_inner = block_markup or html.escape(block_text)
                        page_parts.append(
                            f'<p epub:type="footnote" class="epub-footnote" id="{safe_id}">'
                            f"{fn_inner}</p>"
                        )
                        emitted_note_ids.add(dest_note["id"])
                        continue

                    heading_tag = _classify_heading_tag(
                        block_text, max_fontsize, is_mostly_bold, body_size
                    )
                    is_scene_break = detect_strict_scene_break(block_text, True)

                    # Detect a standalone drop-cap block and hold it for the adjacent paragraph.
                    if (
                        not is_scene_break
                        and _can_hold_as_drop_cap(
                            block_text,
                            max_fontsize,
                            element["bbox"],
                            page_x0,
                            page_width,
                            body_size,
                        )
                    ):
                        flush_cap(page_parts)
                        flush_held(page_parts)
                        held_cap = {
                            "char": block_text,
                            "bbox": element["bbox"],
                            "fallback_tag": heading_tag or "h2",
                        }
                        continue

                    # Attach a pending drop cap only to an adjacent body text block.
                    if held_cap is not None:
                        if (
                            heading_tag is None
                            and not is_scene_break
                            and _drop_cap_matches_block(
                                held_cap["bbox"], element["bbox"], body_size
                            )
                        ):
                            cap_char = held_cap["char"]
                            joiner = (
                                ""
                                if cap_char not in ("A", "I") and block_text[:1].isalpha()
                                else " "
                            )
                            block_markup = (
                                html.escape(cap_char)
                                + joiner
                                + (block_markup or html.escape(block_text))
                            )
                            block_text = cap_char + joiner + block_text
                            held_cap = None
                        else:
                            flush_cap(page_parts)

                    if heading_tag is not None or is_scene_break:
                        flush_held(page_parts)

                    emit_markup = block_markup or html.escape(block_text)
                    if heading_tag is None and not is_scene_break and held_text is not None:
                        block_text, emit_markup = _join_held_paragraph(
                            held_text, block_text, emit_markup
                        )
                        held_text = None

                    if is_scene_break:
                        page_parts.append(f"<s>{html.escape(block_text)}</s>")
                    elif heading_tag is not None:
                        heading_inner = _strip_outer_bold(emit_markup)
                        heading_html, global_block_idx = _wrap_tts_block(
                            heading_inner, global_block_idx, heading_tag
                        )
                        if heading_html:
                            page_parts.append(heading_html)
                    elif not block_text.endswith(_PARAGRAPH_TERMINATORS):
                        page_had_body_text = True
                        held_text = {"plain": block_text, "markup": emit_markup}
                    else:
                        page_had_body_text = True
                        block_html, global_block_idx = _wrap_tts_block(
                            emit_markup, global_block_idx
                        )
                        if block_html:
                            page_parts.append(block_html)

                elif el_type == "image":
                    flush_cap(page_parts)
                    flush_held(page_parts)
                    try:
                        img_html, next_image_id = _save_pdf_image(
                            pymupdf,
                            element["block"],
                            doc_id,
                            out_dir,
                            image_map,
                            image_hash_to_id,
                            next_image_id,
                        )
                        if img_html:
                            page_parts.append(img_html)
                    except Exception:
                        pass

                elif el_type == "table":
                    flush_cap(page_parts)
                    flush_held(page_parts)
                    table_html, global_block_idx = _render_pdf_table(
                        element.get("data") or (), global_block_idx
                    )
                    if table_html:
                        page_parts.append(table_html)

            # Never carry a drop cap across a page boundary.
            flush_cap(page_parts)

            # Flush trailing held text on the final page, or if a whole middle page was a
            # single unbroken continuation so it never becomes a bogus [Blank Page].
            if page_index == last_page_index or (not page_parts and page_had_body_text):
                flush_held(page_parts)

            inner_html = "".join(page_parts)
            if inner_html.strip():
                pages.append(f'<div class="pdf-page">{inner_html}</div>')
            else:
                pages.append(
                    f'<div class="pdf-page"><p id="s_{global_block_idx}">[Blank Page]</p></div>'
                )
                global_block_idx += 1

        dead_note_ids = referenced_note_ids - emitted_note_ids
        if dead_note_ids:
            pages = _unwrap_dead_noterefs(pages, dead_note_ids)

        if not book_lang:
            book_lang = language_from_text_heuristic(profile["lang_sample"])

        if not toc_map:
            toc_map = generate_toc(pages)
        assign_toc_target_ids(pages, toc_map)
        pages = apply_image_loading(pages)

        return {
            "pages": pages,
            "image_map": image_map,
            "toc_map": toc_map,
            "language": book_lang,
            "bookType": "pdf",
        }
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
