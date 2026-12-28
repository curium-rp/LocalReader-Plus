"""Unified EPUB scene-break, CSS spacing gap, and ornament image detector.

Every DOM-mutating scan uses `DeferredDomBatch` so Lexbor never dereferences
freed C nodes inside cached block lists.
"""
from __future__ import annotations

import base64
import html
import posixpath
import re
import struct
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from .css_analyzer import BookStyleSheet
from .dom import (
    DeferredDomBatch,
    add_class,
    clean_node_text,
    del_attr,
    epub_image_html,
    find_parent,
    get_attr,
    has_class,
    has_descendant_tag,
    has_letter_or_digit,
    is_blank_text,
    iter_children,
    nodes_in_document_order,
    set_attr,
)
from .semantic_classes import (
    CONTAINER_BLOCK_TAGS,
    HEADING_TAGS,
    LOCAL_ORNAMENT_CLASS_HINTS,
    ORNAMENT_KEYWORDS,
    SCENE_BREAK_INNER_WRAPPERS,
    TEMP_ORN_CLASS_ATTR,
)

ImageResolverFn = Callable[[Dict[str, str], str], Optional[Tuple[str, str]]]
ImageBytesFn = Callable[[str, str], Optional[bytes]]

_SCENE_BREAK_FORBIDDEN_PUNCT = frozenset(".,!?:;\"'“”‘’「」『』()[]{}<>。、・？！…")
_SCENE_BREAK_VALID_SINGLES = frozenset("*#-_~♦◇◆○●■□▼▽★☆❖✦✧⁂※•·§†‡—–―─═━❦❧❀✿")
_SCENE_BREAK_TAG_RE = re.compile(r"<s(?:\s|>)", re.I)

_SANDWICH_BLOCK_TAGS: Tuple[str, ...] = (
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "div", "blockquote", "li", "pre", "dd", "dt", "figcaption",
    "span", "hr", "img", "image", "svg",
)

# Max dimensions for ornament images:
# - Standard ornament: height < 150px and width < 1000px
# - High-DPI (2x/3x) horizontal divider bar: height < 100px, width <= 2400px, aspect >= 4:1
# Full illustrations (height >= 150px) are NEVER classified as scene breaks.
_ORNAMENT_MAX_HEIGHT = 150
_ORNAMENT_MAX_WIDTH = 1000
_HIDPI_RULE_MAX_HEIGHT = 100
_HIDPI_RULE_MAX_WIDTH = 2400
_HIDPI_RULE_MIN_RATIO = 4.0

_SVG_LENGTH_UNIT_PX: Dict[str, float] = {
    "": 1.0,
    "px": 1.0,
    "pt": 4.0 / 3.0,
    "em": 16.0,
    "rem": 16.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
}


def detect_strict_scene_break(text: str, allow_breaks_flag: bool = True) -> bool:
    """Strictly determine if a short symbol-only text block is a scene break."""
    if not allow_breaks_flag:
        return False
    chars = [c for c in (text or "") if not c.isspace()]
    if not chars or len(chars) > 20:
        return False
    if has_letter_or_digit(text):
        return False
    if any(c in _SCENE_BREAK_FORBIDDEN_PUNCT for c in chars):
        return False
    if len(chars) >= 2:
        return True
    return chars[0] in _SCENE_BREAK_VALID_SINGLES


def _has_nonblank_inline_siblings(img: Node) -> bool:
    """True if `img` has non-blank text or non-block inline siblings inside its parent."""
    parent = img.parent
    if parent is None:
        return False
    for ch in iter_children(parent, include_text=True):
        if ch.mem_id == img.mem_id:
            continue
        if ch.tag == "-text":
            if (ch.text(strip=True) or "").replace("\xa0", "").replace("\u200b", "").strip():
                return True
        elif ch.tag not in CONTAINER_BLOCK_TAGS and ch.tag not in ("s", "br"):
            if not is_blank_text(ch) or ch.tag in ("img", "image", "svg", "picture"):
                return True
    return False


def _is_standalone_image_for_scene_break(img: Node, top_node: Optional[Node]) -> bool:
    """True only when `img` sits alone as a block-level ornament, never inline mid-sentence."""
    if top_node is None or top_node.parent is None:
        return False
    if top_node.mem_id != img.mem_id:
        # Climbed into a blank wrapper containing only this single image.
        return is_blank_text(top_node) and len(top_node.css("img, image")) == 1
    # Did not climb into a wrapper: only allow if directly inside body/section/main/article
    # with no non-blank text or inline siblings.
    parent = img.parent
    if parent is None or parent.tag not in ("body", "section", "main", "article"):
        return False
    return not _has_nonblank_inline_siblings(img)


# ---------------------------------------------------------------------------
# Sandwich / Heading Context Helpers
# ---------------------------------------------------------------------------

def block_is_or_in_heading(node: Optional[Node]) -> bool:
    if node is None:
        return False
    if node.tag in HEADING_TAGS:
        return True
    return find_parent(node, HEADING_TAGS) is not None


def _is_ancestor(ancestor: Node, node: Optional[Node]) -> bool:
    if ancestor is None or node is None:
        return False
    target_id = ancestor.mem_id
    curr = node.parent
    while curr is not None:
        if curr.mem_id == target_id:
            return True
        curr = curr.parent
    return False


def nearest_text_block(
    blocks: List[Node],
    start: int,
    step: int,
    *,
    reference_node: Optional[Node] = None,
) -> Optional[Node]:
    idx = start
    while 0 <= idx < len(blocks):
        node = blocks[idx]
        if node is not None and node.parent is not None and not is_blank_text(node):
            # Skip container wrappers (e.g. `<div class="chapter">`) and ancestors of `reference_node`
            # so a wrapper around the chapter body is never mistaken for a preceding narrative paragraph.
            if reference_node is not None and _is_ancestor(node, reference_node):
                idx += step
                continue
            if node.tag in ("div", "section", "aside", "article", "main", "blockquote", "li") and has_descendant_tag(
                node, CONTAINER_BLOCK_TAGS
            ):
                idx += step
                continue
            return node
        idx += step
    return None


def sandwich_allows_scene_break(blocks: List[Node], index: int) -> bool:
    """True only when the node sits between two non-heading content blocks."""
    ref = blocks[index] if 0 <= index < len(blocks) else None
    prev_node = nearest_text_block(blocks, index - 1, -1, reference_node=ref)
    next_node = nearest_text_block(blocks, index + 1, 1, reference_node=ref)
    if not prev_node or not next_node:
        return False
    if block_is_or_in_heading(prev_node) or block_is_or_in_heading(next_node):
        return False
    return True


def scene_break_open_tag(tag: Node) -> str:
    s_tag = "<s"
    orig_id = get_attr(tag, "id")
    data_id = get_attr(tag, "data-orig-id")
    if orig_id:
        s_tag += f' id="{html.escape(orig_id, quote=True)}"'
    if data_id:
        s_tag += f' data-orig-id="{html.escape(data_id, quote=True)}"'
    return s_tag + ">"


def climb_empty_ornament_wrapper(tag: Node) -> Node:
    top_node = tag
    curr = tag.parent
    while curr is not None and curr.tag in SCENE_BREAK_INNER_WRAPPERS:
        if curr.tag == "section":
            break
        if not is_blank_text(curr) or len(curr.css("img, image")) > 1:
            break
        top_node = curr
        curr = curr.parent
    return top_node


def ornament_scene_break_open_tag(top_node: Optional[Node], img: Optional[Node] = None) -> str:
    candidates = [top_node, img]
    if top_node is not None:
        candidates.append(top_node.css_first("[id], [data-orig-id]"))
    for node in candidates:
        if node is None:
            continue
        if get_attr(node, "id") or get_attr(node, "data-orig-id"):
            return scene_break_open_tag(node)
    return "<s>"


def drop_scene_break_target_ids(node: Optional[Node]) -> None:
    if node is None:
        return
    del_attr(node, "id")
    del_attr(node, "data-orig-id")


def _orn_class_has_local_hint(raw_classes: str) -> bool:
    if not raw_classes:
        return False
    for token in raw_classes.lower().split():
        compact = re.sub(r"[^a-z0-9]", "", token)
        if compact in LOCAL_ORNAMENT_CLASS_HINTS:
            return True
        if any(part in LOCAL_ORNAMENT_CLASS_HINTS for part in re.findall(r"[a-z]+", token)):
            return True
    return False


# ---------------------------------------------------------------------------
# Image Dimension Inspection & Unified Ornament Classifier
# ---------------------------------------------------------------------------

def _parse_svg_length(raw: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(px|pt|em|rem|in|cm|mm)?\s*", raw or "", re.I)
    if not m:
        return 0
    val = float(m.group(1))
    unit = (m.group(2) or "").lower()
    px = val * _SVG_LENGTH_UNIT_PX.get(unit, 0.0)
    return int(round(px)) if px > 0 else 0


def image_size_from_bytes(data: Optional[bytes]) -> Tuple[int, int]:
    """Decode (width, height) from PNG, GIF, WebP, JPEG, or SVG header bytes in RAM."""
    if not data:
        return 0, 0
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            w, h = struct.unpack(">LL", data[16:24])
            return int(w), int(h)
        if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
            w, h = struct.unpack("<HH", data[6:10])
            return int(w), int(h)
        if len(data) >= 25 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
                w = struct.unpack_from("<H", data, 26)[0] & 0x3FFF
                h = struct.unpack_from("<H", data, 28)[0] & 0x3FFF
                return int(w), int(h)
            if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                bits = struct.unpack_from("<I", data, 21)[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return int(w), int(h)
            if chunk == b"VP8X" and len(data) >= 30:
                w = 1 + (data[24] | (data[25] << 8) | (data[26] << 16))
                h = 1 + (data[27] | (data[28] << 8) | (data[29] << 16))
                return int(w), int(h)
        if data.startswith(b"\xff\xd8"):
            i = 2
            sof_markers = (
                0xC0, 0xC1, 0xC2, 0xC3,
                0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB,
                0xCD, 0xCE, 0xCF,
            )
            while i < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                while i < len(data) and data[i] == 0xFF:
                    i += 1
                if i >= len(data):
                    break
                marker = data[i]
                i += 1
                if marker == 0x00 or marker == 0x01 or (0xD0 <= marker <= 0xD8):
                    continue
                if marker == 0xD9 or marker == 0xDA:
                    break
                if marker in sof_markers and i + 6 < len(data):
                    h = (data[i + 3] << 8) + data[i + 4]
                    w = (data[i + 5] << 8) + data[i + 6]
                    return int(w), int(h)
                if i + 1 >= len(data):
                    break
                length = (data[i] << 8) + data[i + 1]
                if length < 2:
                    break
                i += length
        head = data[:2048].lstrip()
        if head.startswith((b"<svg", b"<?xml", b"<!DOCTYPE svg", b"<!doctype svg")):
            head_str = head.decode("utf-8", errors="ignore")
            svg_m = re.search(r"<svg\b([^>]*)>", head_str, re.I | re.S)
            if svg_m:
                svg_attrs = svg_m.group(1)
                wm = re.search(r"""\bwidth\s*=\s*["']([^"']+)["']""", svg_attrs, re.I)
                hm = re.search(r"""\bheight\s*=\s*["']([^"']+)["']""", svg_attrs, re.I)
                if wm and hm:
                    sw = _parse_svg_length(wm.group(1))
                    sh = _parse_svg_length(hm.group(1))
                    if sw > 0 and sh > 0:
                        return sw, sh
                vbm = re.search(
                    r"""\bviewBox\s*=\s*["']\s*-?\d+(?:\.\d+)?[\s,]+-?\d+(?:\.\d+)?[\s,]+(\d+(?:\.\d+)?)[\s,]+(\d+(?:\.\d+)?)\s*["']""",
                    svg_attrs,
                    re.I,
                )
                if vbm:
                    return int(round(float(vbm.group(1)))), int(round(float(vbm.group(2))))
    except Exception:
        pass
    return 0, 0


def _img_attr_dimensions(img: Node) -> Tuple[int, int]:
    """Read explicit positive integer width/height HTML attributes when present."""
    w = _parse_svg_length(get_attr(img, "width"))
    h = _parse_svg_length(get_attr(img, "height"))
    return w, h


def _is_small_ornament_size(w: int, h: int) -> bool:
    """True only for small ornaments or high-DPI thin horizontal divider bars."""
    if w <= 0 or h <= 0 or h >= _ORNAMENT_MAX_HEIGHT:
        return False
    if w < _ORNAMENT_MAX_WIDTH:
        return True
    return h < _HIDPI_RULE_MAX_HEIGHT and w <= _HIDPI_RULE_MAX_WIDTH and (w / h) >= _HIDPI_RULE_MIN_RATIO


def _is_large_illustration_size(w: int, h: int) -> bool:
    """True when dimensions clearly indicate a real illustration rather than an ornament."""
    if h >= _ORNAMENT_MAX_HEIGHT:
        return True
    if w >= _ORNAMENT_MAX_WIDTH:
        if h > 0 and h < _HIDPI_RULE_MAX_HEIGHT and w <= _HIDPI_RULE_MAX_WIDTH and (w / h) >= _HIDPI_RULE_MIN_RATIO:
            return False
        return True
    return False


def _decode_data_uri_bytes(src: str) -> Optional[bytes]:
    if not src or not src.lower().startswith("data:"):
        return None
    header, sep, payload = src.partition(",")
    if not sep:
        return None
    try:
        if ";base64" in header.lower():
            return base64.b64decode(payload, validate=False)
        return urllib.parse.unquote_to_bytes(payload)
    except Exception:
        return None


def _extract_filename_clues(filename: str) -> Set[str]:
    """Extract lowercase word & camelCase clues from an image basename (without extension)."""
    base = posixpath.basename(str(filename or ""))
    stem, _ext = posixpath.splitext(base)
    clues: Set[str] = set(re.findall(r"[a-z]+", stem.lower()))
    for part in re.findall(r"[A-Z]?[a-z]+", stem):
        clues.add(part.lower())
    return clues


def _strict_symbol_alt(alt_text: str) -> str:
    cleaned = " ".join((alt_text or "").split()).strip()
    if not cleaned or cleaned.lower() == "illustration":
        return ""
    return cleaned if detect_strict_scene_break(cleaned, allow_breaks_flag=True) else ""


def classify_ornament_image(
    filename: str,
    data: Optional[bytes],
    count: int,
    *,
    alt_text: str = "",
    has_local_hint: bool = False,
    attr_size: Tuple[int, int] = (0, 0),
) -> Dict[str, Any]:
    """Classify small ornament images into `symbols`, `wrap`, or `skip` without harming illustrations."""
    attr_w, attr_h = attr_size
    w, h = image_size_from_bytes(data)
    if w > 0 and h > 0:
        if not _is_small_ornament_size(w, h):
            return {"kind": "skip"}
    elif not _is_large_illustration_size(attr_w, attr_h) and _is_small_ornament_size(attr_w, attr_h):
        w, h = attr_w, attr_h
    else:
        # Unknown/undecodable dimensions: never guess an image is a scene break.
        return {"kind": "skip"}

    if count < 2 and not has_local_hint:
        return {"kind": "skip"}

    symbol_alt = _strict_symbol_alt(alt_text)
    if symbol_alt:
        return {"kind": "symbols", "text": symbol_alt}

    clues = _extract_filename_clues(filename)
    shape = "●"
    if clues & {"circle", "dot", "bullet"}:
        shape = "●"
    elif clues & {"box", "square"}:
        shape = "■"
    elif clues & {"star", "asterisk", "asterism"}:
        shape = "★"
    elif clues & {"diamond", "rhombus", "orn", "ornament", "fleuron", "flourish", "dinkus"}:
        shape = "◆"
    elif "triangle" in clues:
        shape = "▼"
    elif clues & {"line", "rule", "bar"}:
        shape = "—"

    kw_match = any(keyword in clues for keyword in ORNAMENT_KEYWORDS)
    ratio = w / h

    is_symbolic = False
    if kw_match:
        is_symbolic = True
    elif (count >= 3 or has_local_hint) and h < 100 and ratio >= 1.5:
        is_symbolic = True

    if is_symbolic:
        if shape == "—":
            return {"kind": "symbols", "text": "———"}
        symbol_count = 3 if ratio >= 8 else min(5, max(1, round(ratio)))
        return {"kind": "symbols", "text": "".join([shape] * symbol_count)}

    if has_local_hint:
        return {"kind": "wrap"}
    if w <= 150 and h <= 150 and count > 5:
        return {"kind": "wrap"}
    return {"kind": "skip"}


# ---------------------------------------------------------------------------
# Per-Chapter Scene Break Passes (Stage 8)
# ---------------------------------------------------------------------------

def intercept_text_scene_breaks(tree: HTMLParser) -> bool:
    """Convert strict symbol paragraphs (`* * *`, `◆ ◆ ◆`, etc.) to `<s>...</s>`."""
    batch = DeferredDomBatch()
    for p in nodes_in_document_order(tree, ("p", "div")):
        if p.parent is None or batch.is_claimed(p):
            continue
        if has_descendant_tag(p, ("img", "image", "svg", "picture", "p", "div", "s")):
            continue
        text = clean_node_text(p)
        if not text or len(text) > 30:
            continue
        if detect_strict_scene_break(text, allow_breaks_flag=True):
            open_tag = scene_break_open_tag(p)
            batch.replace(p, f"{open_tag}{html.escape(text)}</s>")
    return batch.flush() > 0


def _resolve_local_image_bytes(
    tag: Node,
    *,
    doc_id: str,
    img_lookup: Dict[str, Tuple[str, str]],
    fetch_image_bytes: Optional[ImageBytesFn],
) -> Tuple[str, Optional[bytes], bool]:
    """Return `(filename_hint, image_bytes, checked_bytes)` for a Stage-8 `<img>` candidate."""
    src = get_attr(tag, "src")
    if src.lower().startswith("data:"):
        return "", _decode_data_uri_bytes(src), True

    if fetch_image_bytes is None:
        return posixpath.basename(urllib.parse.unquote(src)), None, False

    pair = img_lookup.get(src)
    if pair is None and doc_id:
        prefix = f"/api/library/image/{doc_id}/"
        if src.startswith(prefix):
            assigned = urllib.parse.unquote(src.removeprefix(prefix))
            pair = img_lookup.get(assigned)
    if pair is not None:
        img_id, zip_path = pair
        return img_id, fetch_image_bytes(img_id, zip_path), True
    return posixpath.basename(urllib.parse.unquote(src)), None, True


def wrap_local_ornament_images(
    tree: HTMLParser,
    *,
    doc_id: str = "",
    chapter_images: Optional[List[Tuple[str, str]]] = None,
    fetch_image_bytes: Optional[ImageBytesFn] = None,
) -> bool:
    """Convert or wrap publisher-marked small ornament images in `<s>` (never full illustrations)."""
    img_lookup: Dict[str, Tuple[str, str]] = {}
    if chapter_images:
        for img_id, zip_path in chapter_images:
            if doc_id:
                url = f"/api/library/image/{doc_id}/{urllib.parse.quote(img_id, safe='')}"
                img_lookup[url] = (img_id, zip_path)
            img_lookup[img_id] = (img_id, zip_path)

    blocks = nodes_in_document_order(tree, _SANDWICH_BLOCK_TAGS)
    batch = DeferredDomBatch()
    for i, tag in enumerate(blocks):
        if tag.tag not in ("img", "image") or tag.parent is None or batch.is_claimed(tag):
            continue
        if find_parent(tag, "s") or find_parent(tag, HEADING_TAGS):
            continue
        top_wrapper = climb_empty_ornament_wrapper(tag)
        if batch.is_claimed(top_wrapper):
            continue
        if not _is_standalone_image_for_scene_break(tag, top_wrapper):
            continue
        orn_parts = [get_attr(tag, TEMP_ORN_CLASS_ATTR)]
        if top_wrapper is not None and top_wrapper.mem_id != tag.mem_id:
            orn_parts.append(get_attr(top_wrapper, TEMP_ORN_CLASS_ATTR))
        if not _orn_class_has_local_hint(" ".join(orn_parts)):
            continue
        if not sandwich_allows_scene_break(blocks, i):
            continue

        attr_size = _img_attr_dimensions(tag)
        alt_text = get_attr(tag, "alt")
        filename_hint, data, checked_bytes = _resolve_local_image_bytes(
            tag,
            doc_id=doc_id,
            img_lookup=img_lookup,
            fetch_image_bytes=fetch_image_bytes,
        )

        if checked_bytes:
            classified = classify_ornament_image(
                filename_hint,
                data,
                count=1,
                alt_text=alt_text,
                has_local_hint=True,
                attr_size=attr_size,
            )
            kind = classified["kind"]
            if kind == "skip":
                continue
            open_tag = ornament_scene_break_open_tag(top_wrapper, tag)
            if kind == "symbols":
                batch.replace(top_wrapper, f"{open_tag}{html.escape(classified['text'])}</s>")
            else:
                drop_scene_break_target_ids(tag)
                inner = tag.html or ""
                batch.replace(top_wrapper, f"{open_tag}{inner}</s>")
        else:
            # Standalone pipeline call without `fetch_image_bytes`: reject large attrs, else convert/wrap.
            if _is_large_illustration_size(attr_size[0], attr_size[1]):
                continue
            open_tag = ornament_scene_break_open_tag(top_wrapper, tag)
            symbol_alt = _strict_symbol_alt(alt_text)
            if symbol_alt:
                batch.replace(top_wrapper, f"{open_tag}{html.escape(symbol_alt)}</s>")
            else:
                drop_scene_break_target_ids(tag)
                inner = tag.html or ""
                batch.replace(top_wrapper, f"{open_tag}{inner}</s>")

    changed = batch.flush() > 0
    if changed:
        strip_scene_break_inner_wrappers(tree)
    return changed


def resolve_empty_spacer_gaps(tree: HTMLParser) -> bool:
    """Promote sandwiched empty `epub-scene-gap` spacer blocks onto the next text block.

    Transferring `epub-scene-gap` onto the following narrative paragraph keeps the DOM
    free of empty spacer blocks (cleaner for TTS IDs, indent-follow, and horizontal columns).
    Leading/trailing empty spacers at chapter edges are cleanly removed.
    """
    blocks = nodes_in_document_order(tree, _SANDWICH_BLOCK_TAGS)
    batch = DeferredDomBatch()
    for i, node in enumerate(blocks):
        if node.parent is None or batch.is_claimed(node):
            continue
        if not has_class(node, "epub-scene-gap"):
            continue
        # Only empty spacer blocks are transferred; text paragraphs keep their own class.
        if not is_blank_text(node) or has_descendant_tag(node, ("img", "image", "svg", "picture", "s", "a")):
            continue
        if get_attr(node, "data-footnote-anchor"):
            continue
        if sandwich_allows_scene_break(blocks, i):
            nxt = nearest_text_block(blocks, i + 1, 1, reference_node=node)
            if nxt is not None and not block_is_or_in_heading(nxt):
                add_class(nxt, "epub-scene-gap")
                spacer_id = get_attr(node, "id") or get_attr(node, "data-orig-id")
                if spacer_id and not get_attr(nxt, "id"):
                    set_attr(nxt, "id", spacer_id)
                batch.decompose(node)
                continue
        # Non-sandwiched empty spacer at chapter top/bottom (keep if it owns an anchor id).
        if not (get_attr(node, "id") or get_attr(node, "data-orig-id")):
            batch.decompose(node)
    return batch.flush() > 0


# ---------------------------------------------------------------------------
# Scene-Break Wrapper Cleanup
# ---------------------------------------------------------------------------

def strip_scene_break_inner_wrappers(tree: HTMLParser) -> bool:
    """Unwrap leftover inner/outer containers around `<s>` so only symbols or one image remain."""
    modified = False
    for s_tag in list(tree.css("s")):
        if s_tag.parent is None:
            continue
        while True:
            wrappers = [
                child
                for child in iter_children(s_tag)
                if child.tag in SCENE_BREAK_INNER_WRAPPERS
            ]
            if not wrappers:
                break
            for wrapper in wrappers:
                if wrapper.parent is None:
                    continue
                wrapper.unwrap()
                modified = True

        media = s_tag.css_first("img, image, svg")
        if media is not None:
            for child in list(iter_children(s_tag, include_text=True)):
                if child.parent is None:
                    continue
                if child.mem_id == media.mem_id or child.tag in ("img", "image", "svg"):
                    continue
                if has_descendant_tag(child, ("img", "image", "svg")):
                    continue
                child.decompose()
                modified = True

        curr = s_tag.parent
        while curr is not None and curr.tag in SCENE_BREAK_INNER_WRAPPERS:
            if curr.tag == "section":
                break
            parent = curr.parent
            if parent is None:
                break
            # If `curr` contains only this `<s>` (no sibling text or extra images), unwrap it.
            has_other_text = False
            for ch in iter_children(curr, include_text=True):
                if ch.mem_id == s_tag.mem_id:
                    continue
                if ch.tag == "-text":
                    if (ch.text(strip=True) or "").replace("\xa0", "").strip():
                        has_other_text = True
                        break
                elif not is_blank_text(ch):
                    has_other_text = True
                    break
            if has_other_text:
                break
            if len(list(curr.css("s"))) != 1:
                break
            if len(curr.css("img, image, svg")) > len(s_tag.css("img, image, svg")):
                break
            # Preserve any anchor id on the wrapper before unwrapping.
            curr_id = get_attr(curr, "id")
            if curr_id and not get_attr(s_tag, "id"):
                set_attr(s_tag, "id", curr_id)
            curr_orig = get_attr(curr, "data-orig-id")
            if curr_orig and not get_attr(s_tag, "data-orig-id"):
                set_attr(s_tag, "data-orig-id", curr_orig)
            curr.unwrap()
            modified = True
            curr = parent
    return modified


def clean_scene_break_contents(pages: List[str]) -> List[str]:
    """Post-pass cleaning leftover wrapper tags inside/around `<s>` elements."""
    if not pages:
        return pages
    new_pages: List[str] = []
    for page_html in pages:
        if not page_html or not _SCENE_BREAK_TAG_RE.search(page_html):
            new_pages.append(page_html)
            continue
        tree = HTMLParser(page_html)
        if not strip_scene_break_inner_wrappers(tree):
            new_pages.append(page_html)
            continue
        target = tree.body or tree.root
        page_str = (target.html if target else tree.html) or ""
        new_pages.append(page_str)
    return new_pages


# ---------------------------------------------------------------------------
# Whole-Book CSS & Repeated-Image Scene-Break Passes
# ---------------------------------------------------------------------------

def _can_decompose_unconfirmed_empty(tag: Node) -> bool:
    if tag.tag not in ("div", "p", "span") or tag.parent is None:
        return False
    if get_attr(tag, "id") or get_attr(tag, "data-orig-id") or get_attr(tag, "data-footnote-anchor"):
        return False
    if has_class(tag, "epub-scene-gap"):
        return False
    if has_descendant_tag(tag, ("img", "image", "svg", "picture", "br", "hr", "a", "s")):
        return False
    return True


def _resolve_css_ornament_inner(
    class_name: str,
    count: int,
    stylesheet: BookStyleSheet,
    image_map: Dict[str, str],
    doc_id: str,
    resolve_image: ImageResolverFn,
    fetch_image_bytes: ImageBytesFn,
) -> Optional[str]:
    traits = stylesheet.ornament_traits_for_class(class_name)
    if traits is None or not traits.is_ornament():
        return None
    if traits.ornament_url:
        matched = resolve_image(image_map, traits.ornament_url) or resolve_image(
            image_map, posixpath.basename(traits.ornament_url)
        )
        if matched:
            img_id, zip_path = matched
            data = fetch_image_bytes(img_id, zip_path)
            w, h = image_size_from_bytes(data)
            if w > 0 and h > 0 and _is_large_illustration_size(w, h):
                return None
            classified = classify_ornament_image(img_id, data, count, has_local_hint=True)
            if classified["kind"] == "symbols":
                return classified["text"]
            if classified["kind"] == "wrap":
                src = f"/api/library/image/{doc_id}/{urllib.parse.quote(img_id, safe='')}"
                return epub_image_html(src, "eager")
            return None
        return "◆ ◆ ◆"
    return "◆ ◆ ◆"


def process_css_scene_breaks(
    pages: List[str],
    stylesheet: BookStyleSheet,
    image_map: Dict[str, str],
    doc_id: str,
    resolve_image: ImageResolverFn,
    fetch_image_bytes: ImageBytesFn,
    extra_ornament_sheet: Optional[BookStyleSheet] = None,
) -> List[str]:
    """Count empty ornament classes across all chapters, convert confirmed breaks, strip temp attrs."""
    if not pages:
        return pages

    class_counts: Dict[str, int] = {}
    for page_html in pages:
        if TEMP_ORN_CLASS_ATTR not in page_html:
            continue
        tree = HTMLParser(page_html)
        for tag in tree.css("hr, div, p, span"):
            if is_blank_text(tag) and not has_descendant_tag(tag, ("img", "image", "svg")):
                for cls in get_attr(tag, TEMP_ORN_CLASS_ATTR).split():
                    cls_l = cls.lower()
                    class_counts[cls_l] = class_counts.get(cls_l, 0) + 1

    confirmed_classes: Dict[str, str] = {}
    for cls_l, count in class_counts.items():
        if count < 4:
            continue
        inner = _resolve_css_ornament_inner(
            cls_l, count, stylesheet, image_map, doc_id, resolve_image, fetch_image_bytes
        )
        if inner is None and extra_ornament_sheet is not None:
            inner = _resolve_css_ornament_inner(
                cls_l, count, extra_ornament_sheet, image_map, doc_id, resolve_image, fetch_image_bytes
            )
        if inner is not None:
            confirmed_classes[cls_l] = inner

    new_pages: List[str] = []
    attr_strip_dq = re.compile(rf'\s*{TEMP_ORN_CLASS_ATTR}="[^"]*"')
    attr_strip_sq = re.compile(rf"\s*{TEMP_ORN_CLASS_ATTR}='[^']*'")

    for page_html in pages:
        if "<hr" not in page_html and TEMP_ORN_CLASS_ATTR not in page_html:
            new_pages.append(page_html)
            continue
        tree = HTMLParser(page_html)
        blocks = nodes_in_document_order(tree, _SANDWICH_BLOCK_TAGS)
        batch = DeferredDomBatch()
        for i, tag in enumerate(blocks):
            if tag.tag not in ("hr", "div", "p", "span") or tag.parent is None or batch.is_claimed(tag):
                continue
            if not is_blank_text(tag) or has_descendant_tag(tag, ("img", "image", "svg")):
                continue
            classes = [c.lower() for c in get_attr(tag, TEMP_ORN_CLASS_ATTR).split() if c]
            inner = next((confirmed_classes[c] for c in classes if c in confirmed_classes), None)
            if inner is not None and sandwich_allows_scene_break(blocks, i):
                batch.replace(tag, f"{scene_break_open_tag(tag)}{inner}</s>")
            elif classes and _can_decompose_unconfirmed_empty(tag):
                batch.decompose(tag)

        modified = batch.flush() > 0
        if strip_scene_break_inner_wrappers(tree):
            modified = True
        if modified:
            target = tree.body or tree.root
            page_str = (target.html if target else tree.html) or ""
        else:
            page_str = page_html
        page_str = attr_strip_dq.sub("", page_str)
        page_str = attr_strip_sq.sub("", page_str)
        new_pages.append(page_str)
    return new_pages


def _p_open_tag_preserving_ids(node: Optional[Node]) -> str:
    tag = "<p"
    if node is not None:
        orig_id = get_attr(node, "id")
        data_id = get_attr(node, "data-orig-id")
        if orig_id:
            tag += f' id="{html.escape(orig_id, quote=True)}"'
        if data_id:
            tag += f' data-orig-id="{html.escape(data_id, quote=True)}"'
    return tag + ">"


def process_image_scene_breaks(
    pages: List[str],
    image_map: Dict[str, str],
    doc_id: str,
    resolve_image: ImageResolverFn,
    fetch_image_bytes: ImageBytesFn,
) -> List[str]:
    """Count standalone ornament images across all pages, convert to symbols/wrap, and guard illustrations."""
    if not pages:
        return pages

    src_prefix = f"/api/library/image/{doc_id}/"
    src_counts: Dict[str, int] = {}
    src_in_s: Set[str] = set()
    src_outside_s: Set[str] = set()
    src_symbol_alts: Dict[str, str] = {}

    for page_html in pages:
        if src_prefix not in page_html:
            continue
        tree = HTMLParser(page_html)
        for img in tree.css("img, image"):
            if find_parent(img, HEADING_TAGS):
                continue
            src = get_attr(img, "src")
            if not src.startswith(src_prefix):
                continue
            in_s = find_parent(img, "s") is not None
            if not in_s:
                top_node = climb_empty_ornament_wrapper(img)
                if not _is_standalone_image_for_scene_break(img, top_node):
                    continue
                src_outside_s.add(src)
            else:
                src_in_s.add(src)
            src_counts[src] = src_counts.get(src, 0) + 1
            sym_alt = _strict_symbol_alt(get_attr(img, "alt"))
            if sym_alt and src not in src_symbol_alts:
                src_symbol_alts[src] = sym_alt

    action_map: Dict[str, Tuple[str, str]] = {}
    for src, count in src_counts.items():
        assigned_id = urllib.parse.unquote(src.removeprefix(src_prefix))
        matched = resolve_image(image_map, assigned_id)
        if not matched:
            continue
        img_id, zip_path = matched
        data = fetch_image_bytes(img_id, zip_path)
        w, h = image_size_from_bytes(data)

        # Defense-in-depth: if a full-sized illustration somehow ended up inside `<s>`, unwrap it back to `<p>`.
        if src in src_in_s and w > 0 and h > 0 and _is_large_illustration_size(w, h):
            action_map[src] = ("unwrap_illustration", "")
            continue

        classified = classify_ornament_image(
            img_id,
            data,
            count,
            alt_text=src_symbol_alts.get(src, ""),
            has_local_hint=(src in src_in_s),
        )
        if classified["kind"] == "symbols":
            action_map[src] = ("symbols", classified["text"])
        elif classified["kind"] == "wrap" and src in src_outside_s:
            action_map[src] = ("wrap", "")

    if not action_map:
        return pages

    new_pages: List[str] = []
    for page_html in pages:
        if not any(src in page_html for src in action_map):
            new_pages.append(page_html)
            continue
        tree = HTMLParser(page_html)
        blocks = nodes_in_document_order(tree, _SANDWICH_BLOCK_TAGS)
        batch = DeferredDomBatch()
        for i, tag in enumerate(blocks):
            if tag.tag not in ("img", "image") or tag.parent is None or batch.is_claimed(tag):
                continue
            src = get_attr(tag, "src")
            if src not in action_map:
                continue
            if find_parent(tag, HEADING_TAGS):
                continue

            kind, chars = action_map[src]
            s_parent = find_parent(tag, "s")

            if s_parent is not None:
                if batch.is_claimed(s_parent):
                    continue
                if kind == "symbols":
                    open_tag = ornament_scene_break_open_tag(s_parent, tag)
                    batch.replace(s_parent, f"{open_tag}{html.escape(chars)}</s>")
                elif kind == "unwrap_illustration":
                    p_open = _p_open_tag_preserving_ids(s_parent)
                    inner = tag.html or ""
                    batch.replace(s_parent, f"{p_open}{inner}</p>")
                continue

            if kind == "unwrap_illustration":
                continue
            if not sandwich_allows_scene_break(blocks, i):
                continue
            top_node = climb_empty_ornament_wrapper(tag)
            if top_node is None or top_node.parent is None or batch.is_claimed(top_node):
                continue
            if not _is_standalone_image_for_scene_break(tag, top_node):
                continue
            open_tag = ornament_scene_break_open_tag(top_node, tag)
            if kind == "wrap":
                drop_scene_break_target_ids(tag)
                inner = tag.html or ""
            else:
                inner = html.escape(chars)
            batch.replace(top_node, f"{open_tag}{inner}</s>")

        if batch.flush() > 0:
            strip_scene_break_inner_wrappers(tree)
            target = tree.body or tree.root
            page_str = (target.html if target else tree.html) or ""
            new_pages.append(page_str)
        else:
            new_pages.append(page_html)
    return new_pages
