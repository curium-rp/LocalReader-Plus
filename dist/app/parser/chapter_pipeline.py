"""Pure 10-stage DOM-first Lexbor chapter normalization pipeline (zero @@...@@ markers).

Stages:
  0. Decode & XHTML pre-parse clean (`xhtml_preclean`) -> `HTMLParser`
  1. Whole-book footnote op replay (`refn.apply_ops`) — MUST run on raw DOM
  2. Inline `<style>` harvest into `BookStyleSheet` + remove bad tags + normalize `lang`
  3. Inline TOC sniper (`nuke_inline_toc`)
  4. Ruby & external link normalization (`ruby.normalize_ruby`, `.external-link`)
  5. Unified CSS intent -> semantic formatting (`<b>`/`<i>`/`<u>`/`<del>`) & `epub-*` layout classes
  6. Unified heading promotion (`headings.normalize_headings`)
  7. DOM cleanup & allowlisted attribute sanitization
  8. Image URL rewriting, text scene breaks, local ornament images, spacer gap transfer
  9. Scoped block ID assignment (`block_ids.assign_epub_block_ids`)
 10. Clean serialization
"""
from __future__ import annotations

import html
import posixpath
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

try:
    from ..utils import normalize_bcp47
except (ImportError, ValueError):
    def normalize_bcp47(value, default=None):
        raw = str(value or "").strip().replace("_", "-")
        primary = raw.split("-")[0].lower()
        return primary or default

from .block_ids import assign_epub_block_ids
from .css_analyzer import BookStyleSheet, EMPTY_STYLESHEET, StyleTraits
from .dom import (
    DeferredDomBatch,
    add_class,
    attrs_to_html,
    clean_node_text,
    class_list,
    del_attr,
    find_parent,
    get_attr,
    get_inner_html,
    has_class,
    has_descendant_tag,
    html_has_narrative_besides_media,
    is_blank_text,
    iter_children,
    node_attrs,
    nodes_in_document_order,
    raw_lang_attr,
    replace_tag,
    replace_with_html,
    safe_unwrap,
    set_attr,
)
from .headings import normalize_headings
from .refn import apply_ops, is_collection, is_definition
from .ruby import normalize_ruby
from .scene_breaks import (
    ImageBytesFn,
    intercept_text_scene_breaks,
    resolve_empty_spacer_gaps,
    wrap_local_ornament_images,
)
from .semantic_classes import (
    ALLOWED_DIRS,
    ALLOWED_EPUB_TYPES,
    ALLOWED_GLOBAL_ATTRS,
    ALLOWED_ROLES,
    ALLOWED_TAG_ATTRS,
    BLOCK_TAGS,
    CONTAINER_BLOCK_TAGS,
    EMPTY_SPACER_MIN_EM,
    ENABLE_ALIGN_CLASSES,
    ENABLE_BOX_CLASS,
    ENABLE_NO_INDENT_CLASS,
    ENABLE_SMALLCAPS_CLASS,
    ENABLE_SPACING_CLASSES,
    HEADING_TAGS,
    LEAF_BLOCK_TAGS,
    LOCAL_ORNAMENT_CLASS_HINTS,
    PROTECTED_CLASSES,
    SCENE_GAP_ABS_MIN_EM,
    SCENE_GAP_EXCESS_MIN_EM,
    SPACE_ABS_MIN_EM,
    SPACE_EXCESS_MIN_EM,
    SPACER_CLASS_HINTS,
    TEMP_CSS_HEADING_ATTR,
    TEMP_ORN_CLASS_ATTR,
)
from .xhtml_preclean import decode_xhtml, pre_parse_clean

ImageRegisterFn = Callable[[str], Tuple[str, str]]

_TOC_WORD_RE = re.compile(r"\b(?:table of contents|contents|toc)\b", re.I)
_RESOURCE_ATTR_RE = re.compile(
    r"""(?:xlink:href|href|srcset|src)\s*=\s*(["'])(.*?)\1""",
    re.I | re.S,
)
_INLINE_CODE_PARENTS = frozenset({
    "p", "div", "li", "blockquote", "td", "th",
    "h1", "h2", "h3", "h4", "h5", "h6",
})
_DECORATIVE_SPAN_TAGS = (
    "span", "font", "label", "small", "big", "abbr", "kbd", "samp",
    "var", "mark", "bdi", "bdo", "time", "data", "tt", "q",
)
_LEGACY_INLINE_RENAME = (
    ("strong", "b"),
    ("em", "i"),
    ("cite", "i"),
    ("dfn", "i"),
    ("ins", "u"),
    ("strike", "del"),
    ("s", "del"),
)
_FORMAT_CHECK_TAGS = (
    "span", "font", "p", "div", "a", "li", "blockquote",
    "td", "th", "dd", "dt", "h1", "h2", "h3", "h4", "h5", "h6",
    "hr", "figure", "section", "aside", "sup", "sub", "small", "mark",
    "img", "image",
)


@dataclass
class ChapterContext:
    doc_id: str
    chapter_href: str
    stylesheet: BookStyleSheet = field(default_factory=lambda: EMPTY_STYLESHEET)
    known_toc_titles: Set[str] = field(default_factory=set)
    rich_toc_map: Dict[str, Any] = field(default_factory=dict)
    chapter_ops: Optional[List[str]] = None
    next_has_header: bool = False
    register_image: Optional[ImageRegisterFn] = None
    fetch_image_bytes: Optional[ImageBytesFn] = None
    on_chapter_css: Optional[Callable[[str], None]] = None


# ---------------------------------------------------------------------------
# Stage 2: Inline <style> Harvest, Bad Tags & Language Normalization
# ---------------------------------------------------------------------------

def _harvest_inline_css_and_strip_bad_tags(
    tree: HTMLParser,
    base_sheet: BookStyleSheet,
    on_chapter_css: Optional[Callable[[str], None]] = None,
) -> BookStyleSheet:
    css_chunks: List[str] = []
    for style_node in list(tree.css("style")):
        text = style_node.text(strip=False) or ""
        if text.strip():
            css_chunks.append(text)
    for bad in list(tree.css("script, style, meta, iframe, link, noscript")):
        bad.decompose()
    if css_chunks:
        combined = "\n".join(css_chunks)
        if on_chapter_css is not None:
            on_chapter_css(combined)
        return base_sheet.with_chapter_css(combined)
    return base_sheet


def _promote_lang_attributes(tree: HTMLParser) -> None:
    """Keep hyphenation & RTL working: `xml:lang` -> `lang`, `html[lang/dir]` -> `body`."""
    html_el = tree.css_first("html")
    body_el = tree.body
    html_lang = normalize_bcp47(raw_lang_attr(html_el))
    body_lang = normalize_bcp47(raw_lang_attr(body_el))
    root_lang = body_lang or html_lang
    if root_lang and body_el is not None and not body_lang:
        set_attr(body_el, "lang", root_lang)

    html_dir = get_attr(html_el, "dir").strip().lower()
    body_dir = get_attr(body_el, "dir").strip().lower()
    if html_dir in ALLOWED_DIRS and body_el is not None and body_dir not in ALLOWED_DIRS:
        set_attr(body_el, "dir", html_dir)

    for node in list(tree.css("*")):
        raw = raw_lang_attr(node)
        tag = normalize_bcp47(raw) if raw else None
        for key in list((node.attributes or {}).keys()):
            if key.lower() == "xml:lang":
                del_attr(node, key)
        if tag:
            set_attr(node, "lang", tag)
        elif get_attr(node, "lang"):
            del_attr(node, "lang")


# ---------------------------------------------------------------------------
# Stage 3: Inline TOC Sniper
# ---------------------------------------------------------------------------

def nuke_inline_toc(tree: HTMLParser) -> bool:
    """Clear pages that consist primarily of inline Table of Contents links."""
    if tree.css_first(".epub-noteref, .epub-footnote, [data-footnote-anchor]") is not None:
        return False
    links = list(tree.css("a"))
    if len(links) <= 3:
        return False
    target = tree.body or tree.root
    if target is None:
        return False
    text_content = clean_node_text(target)
    if not text_content:
        return False
    if not _TOC_WORD_RE.search(text_content):
        return False
    link_text_len = sum(len(clean_node_text(link)) for link in links)
    if link_text_len / len(text_content) > 0.4:
        for child in list(iter_children(target, include_text=True)):
            child.decompose()
        return True
    return False


# ---------------------------------------------------------------------------
# Stage 4: External Links (keeps real `<a>` DOM node)
# ---------------------------------------------------------------------------

def _normalize_external_links(tree: HTMLParser) -> None:
    for anchor in list(tree.css("a[href]")):
        if anchor.parent is None:
            continue
        href = get_attr(anchor, "href").strip()
        if href.lower().startswith(("http://", "https://", "mailto:")):
            set_attr(anchor, "href", href)
            add_class(anchor, "external-link")
            set_attr(anchor, "target", "_blank")
            set_attr(anchor, "rel", "noopener noreferrer")


# ---------------------------------------------------------------------------
# Stage 5: Unified CSS Intent -> Semantic Formatting & Layout Classes
# ---------------------------------------------------------------------------

def _wrap_inner_with_tags(node: Node, tags: List[str]) -> None:
    """Wrap a leaf/inline node's inner HTML with semantic tags (`<b>`, `<i>`, `<u>`, `<del>`)."""
    if not tags or node.parent is None or is_blank_text(node):
        return
    inner = get_inner_html(node)
    for t in tags:
        inner = f"<{t}>{inner}</{t}>"
    replace_tag(node, node.tag, inner_html=inner, attrs=node_attrs(node))


def _record_orn_classes(node: Node, classes: List[str]) -> None:
    if not classes:
        return
    existing = get_attr(node, TEMP_ORN_CLASS_ATTR).split()
    seen = set(existing)
    for c in classes:
        if c not in seen:
            existing.append(c)
            seen.add(c)
    if existing:
        set_attr(node, TEMP_ORN_CLASS_ATTR, " ".join(existing))


def _has_token_hint(classes: List[str], hints: frozenset) -> bool:
    for cls in classes:
        low = cls.lower()
        compact = re.sub(r"[^a-z0-9]", "", low)
        if compact in hints:
            return True
        if any(part in hints for part in re.findall(r"[a-z]+", low)):
            return True
    return False


def _apply_css_intent_and_formatting(tree: HTMLParser, sheet: BookStyleSheet) -> None:
    # 5.0 Remove CSS `display: none` elements (protecting root tags, footnotes, & visually-hidden).
    hidden_batch = DeferredDomBatch()
    for node in nodes_in_document_order(tree, _FORMAT_CHECK_TAGS):
        if node.parent is None or hidden_batch.is_claimed(node):
            continue
        if node.tag in ("html", "head", "body"):
            continue
        if (
            has_class(node, "epub-visually-hidden")
            or has_class(node, "epub-footnote")
            or has_class(node, "epub-noteref")
            or has_class(node, "epub-backlink")
            or get_attr(node, "data-footnote-anchor")
            or is_collection(node)
            or is_definition(node)
            or node.css_first(
                ".epub-footnote, .epub-noteref, .epub-backlink, [data-footnote-anchor]"
            ) is not None
        ):
            continue
        if sheet.resolve(node).display_none is True:
            hidden_batch.decompose(node)
    hidden_batch.flush()

    # 5a. Normalize legacy inline tags into canonical semantic tags (bottom-up so nested tags stay valid).
    for old_tag, new_tag in _LEGACY_INLINE_RENAME:
        for node in reversed(nodes_in_document_order(tree, (old_tag,))):
            if node.parent is None:
                continue
            if has_descendant_tag(node, CONTAINER_BLOCK_TAGS):
                # Never wrap block elements inside inline formatting tags; propagate to leaf blocks.
                for leaf in nodes_in_document_order(node, LEAF_BLOCK_TAGS):
                    if leaf.parent is not None and not has_descendant_tag(leaf, CONTAINER_BLOCK_TAGS):
                        if not is_blank_text(leaf) and find_parent(leaf, (new_tag,)) is None:
                            _wrap_inner_with_tags(leaf, [new_tag])
                safe_unwrap(node)
            else:
                replace_tag(node, new_tag)

    ornament_classes = sheet.ornament_classes()
    spacer_classes = sheet.spacer_classes()
    base_p_top = sheet.baseline_p_top_em()
    base_p_bot = sheet.baseline_p_bottom_em()
    base_p_indent = sheet.by_tag.get("p")
    book_uses_p_indent = bool(
        base_p_indent is not None
        and base_p_indent.text_indent_em is not None
        and base_p_indent.text_indent_em > 0.2
    )

    # Track formatting inherited from container blocks so leaf blocks receive it cleanly.
    inherited_formats: Dict[int, Set[str]] = {}
    leaf_format_wraps: List[Tuple[Node, List[str]]] = []

    for node in nodes_in_document_order(tree, _FORMAT_CHECK_TAGS):
        if node.parent is None:
            continue
        classes = class_list(node)
        traits: StyleTraits = sheet.resolve(node)

        # Record ornament-candidate classes ONLY on relevant nodes (not every `<p>` in the book).
        if classes:
            lower_classes = [c.lower() for c in classes]
            is_img_or_blank = (
                node.tag in ("img", "image", "hr")
                or (node.tag in ("p", "div", "span") and is_blank_text(node))
            )
            if is_img_or_blank and (
                any(c in ornament_classes for c in lower_classes)
                or _has_token_hint(classes, LOCAL_ORNAMENT_CLASS_HINTS)
            ):
                _record_orn_classes(node, classes)

        # Heading font-size hint for Stage 6 (`headings.py`).
        if (
            node.tag in ("p", "div", "span", "font")
            and not is_blank_text(node)
            and traits.font_size_em is not None
        ):
            is_bold_hint = bool(traits.bold) or has_descendant_tag(node, ("b", "strong")) or (
                find_parent(node, ("b", "strong")) is not None
            )
            if traits.font_size_em >= 1.5 and (is_bold_hint or traits.font_size_em >= 1.6):
                set_attr(node, TEMP_CSS_HEADING_ATTR, "1")
            elif traits.font_size_em > 1.15 and is_bold_hint:
                set_attr(node, TEMP_CSS_HEADING_ATTR, "2")

        # Vertical spacing & layout semantic classes (block elements).
        if node.tag in ("p", "div", "blockquote", "figure", "section", "hr"):
            top_em = traits.top_space_em()
            bot_em = traits.bottom_space_em()
            is_empty = is_blank_text(node) and not has_descendant_tag(
                node, ("img", "image", "svg", "picture", "s")
            )
            if ENABLE_SPACING_CLASSES:
                if is_empty:
                    # Empty spacer block (not an ornament with url/content): mark as scene-gap candidate.
                    if not get_attr(node, TEMP_ORN_CLASS_ATTR):
                        if (
                            traits.vertical_span_em() >= EMPTY_SPACER_MIN_EM
                            or any(c.lower() in spacer_classes for c in classes)
                            or _has_token_hint(classes, SPACER_CLASS_HINTS)
                        ):
                            add_class(node, "epub-scene-gap")
                elif node.tag not in HEADING_TAGS and not has_descendant_tag(node, CONTAINER_BLOCK_TAGS):
                    if (
                        top_em >= SCENE_GAP_ABS_MIN_EM
                        and (top_em - base_p_top) >= SCENE_GAP_EXCESS_MIN_EM
                    ):
                        add_class(node, "epub-scene-gap")
                    elif (
                        top_em >= SPACE_ABS_MIN_EM
                        and (top_em - base_p_top) >= SPACE_EXCESS_MIN_EM
                    ):
                        add_class(node, "epub-space-before")
                    if (
                        bot_em >= SPACE_ABS_MIN_EM
                        and (bot_em - base_p_bot) >= SPACE_EXCESS_MIN_EM
                    ):
                        add_class(node, "epub-space-after")

            if (
                ENABLE_NO_INDENT_CLASS
                and not is_empty
                and node.tag in ("p", "div")
                and traits.text_indent_em is not None
                and traits.text_indent_em == 0.0
                and (book_uses_p_indent or has_class(node, "epub-scene-gap") or has_class(node, "epub-space-before"))
            ):
                add_class(node, "epub-no-indent")

            if ENABLE_ALIGN_CLASSES and not is_empty and node.tag in ("p", "div", "blockquote"):
                if traits.text_align == "center":
                    add_class(node, "epub-align-center")
                elif traits.text_align == "right":
                    add_class(node, "epub-align-right")

            if ENABLE_BOX_CLASS and not is_empty and traits.has_border_box:
                add_class(node, "epub-box")

        if ENABLE_SMALLCAPS_CLASS and traits.small_caps and not is_blank_text(node):
            add_class(node, "epub-smallcaps")

        # Inline formatting tags derived from CSS / classes.
        if node.tag in ("hr", "img", "image"):
            continue
        wanted_tags: List[str] = []
        if traits.strike and node.tag != "del" and find_parent(node, ("del",)) is None:
            wanted_tags.append("del")
        if traits.underline and node.tag != "u" and find_parent(node, ("u",)) is None:
            wanted_tags.append("u")
        if traits.italic and node.tag != "i" and find_parent(node, ("i",)) is None:
            wanted_tags.append("i")
        if (
            traits.bold
            and node.tag not in HEADING_TAGS
            and node.tag != "b"
            and find_parent(node, ("b", *HEADING_TAGS)) is None
        ):
            wanted_tags.append("b")

        extra = inherited_formats.get(node.mem_id)
        if extra:
            for t in ("del", "u", "i", "b"):
                if t in extra and t not in wanted_tags and node.tag != t:
                    wanted_tags.append(t)

        if not wanted_tags or is_blank_text(node):
            continue

        if has_descendant_tag(node, CONTAINER_BLOCK_TAGS):
            # Propagate container formatting to leaf text blocks instead of wrapping blocks in <b>.
            for leaf in nodes_in_document_order(node, LEAF_BLOCK_TAGS):
                if leaf.parent is not None and not has_descendant_tag(leaf, CONTAINER_BLOCK_TAGS):
                    inherited_formats.setdefault(leaf.mem_id, set()).update(wanted_tags)
        else:
            leaf_format_wraps.append((node, wanted_tags))

    # Apply formatting wraps deepest-first (reversed document order) so parent replacements
    # never invalidate child node handles!
    for node, tags in reversed(leaf_format_wraps):
        if node.parent is not None and not is_blank_text(node):
            _wrap_inner_with_tags(node, tags)


# ---------------------------------------------------------------------------
# Stage 7: Consolidated DOM Cleanup & Allowlist Attribute Sanitization
# ---------------------------------------------------------------------------

def _unwrap_inline_code(tree: HTMLParser) -> None:
    """Unwrap dialogue/prose `<code>` while leaving `<pre><code>` intact."""
    for code in nodes_in_document_order(tree, ("code",)):
        if code.parent is None:
            continue
        if code.parent.tag not in _INLINE_CODE_PARENTS:
            continue
        if find_parent(code, ("pre",)) is not None:
            continue
        if has_descendant_tag(code, ("code", "pre", "samp")):
            continue
        safe_unwrap(code)


def _next_sibling_block(node: Node) -> Optional[Node]:
    sib = node.next
    while sib is not None:
        if sib.tag == "-text":
            if (sib.text(strip=True) or "").replace("\xa0", "").strip():
                return None
        elif sib.tag in CONTAINER_BLOCK_TAGS:
            return sib
        else:
            return None
        sib = sib.next
    return None


def _unwrap_non_essential_anchors(tree: HTMLParser) -> None:
    for anchor in list(tree.css("a")):
        if anchor.parent is None:
            continue
        if has_class(anchor, "external-link") or get_attr(anchor, "data-footnote-anchor"):
            continue
        classes = {c.lower() for c in class_list(anchor)}
        epub_type = get_attr(anchor, "epub:type").lower()
        protected = any(
            tok in epub_type for tok in ("noteref", "footnote", "endnote", "backlink")
        ) or bool(classes & {"epub-noteref", "epub-footnote", "epub-backlink"})
        is_sup = find_parent(anchor, ("sup",)) is not None or has_descendant_tag(anchor, ("sup",))
        if protected or is_sup:
            continue

        anchor_id = get_attr(anchor, "id") or get_attr(anchor, "name")
        if anchor_id:
            child = anchor.css_first("h1, h2, h3, h4, h5, h6, p, div")
            parent = find_parent(anchor, (*BLOCK_TAGS,))
            nxt = _next_sibling_block(anchor) if (child is None and parent is None) else None
            target = child or parent or nxt
            if target is not None and not get_attr(target, "id"):
                set_attr(target, "id", anchor_id)
                set_attr(target, "data-orig-id", anchor_id)
                safe_unwrap(anchor)
            else:
                # Target already owns an `id` (or none exists): keep a `<span>` carrier so `#anchor_id` survives.
                replace_tag(anchor, "span", attrs={"id": anchor_id})
            continue
        safe_unwrap(anchor)


def _unwrap_decorative_spans(tree: HTMLParser) -> None:
    for span in nodes_in_document_order(tree, _DECORATIVE_SPAN_TAGS):
        if span.parent is None:
            continue
        classes = {c.lower() for c in class_list(span)}
        if (
            (classes & PROTECTED_CLASSES)
            or get_attr(span, "data-footnote-anchor")
            or get_attr(span, TEMP_ORN_CLASS_ATTR)
            or get_attr(span, "lang")
            or get_attr(span, "dir")
        ):
            continue
        span_id = get_attr(span, "id") or get_attr(span, "name")
        if span_id:
            parent = find_parent(span, BLOCK_TAGS)
            if parent is not None and not get_attr(parent, "id"):
                set_attr(parent, "id", span_id)
            else:
                # Keep the span if its anchor id has nowhere safe to move.
                continue
        safe_unwrap(span)


def _sanitize_attributes(tree: HTMLParser) -> None:
    """Allowlist attribute filter (retains protected classes, epub:type, role="doc-*", lang, ids)."""
    for node in list(tree.css("*")):
        attrs = node.attributes or {}
        if not attrs:
            continue
        tag_allowed = ALLOWED_TAG_ATTRS.get(node.tag or "", frozenset())

        for key in list(attrs.keys()):
            key_l = key.lower()
            if key_l == TEMP_CSS_HEADING_ATTR:
                del_attr(node, key)
                continue
            if key_l == "class":
                kept_cls = [c for c in get_attr(node, key).split() if c.lower() in PROTECTED_CLASSES]
                if kept_cls:
                    set_attr(node, key, " ".join(kept_cls))
                else:
                    del_attr(node, key)
                continue
            if key_l == "epub:type":
                kept_types = [t for t in get_attr(node, key).split() if t.lower() in ALLOWED_EPUB_TYPES]
                if kept_types:
                    set_attr(node, key, " ".join(kept_types))
                else:
                    del_attr(node, key)
                continue
            if key_l == "role":
                kept_roles = [r for r in get_attr(node, key).split() if r.lower() in ALLOWED_ROLES]
                if kept_roles:
                    set_attr(node, key, " ".join(kept_roles))
                else:
                    del_attr(node, key)
                continue
            if key_l == "dir":
                dir_val = get_attr(node, key).strip().lower()
                if dir_val in ALLOWED_DIRS:
                    set_attr(node, key, dir_val)
                else:
                    del_attr(node, key)
                continue
            if key_l not in ALLOWED_GLOBAL_ATTRS and key_l not in tag_allowed:
                del_attr(node, key)


def _prune_empty_and_normalize_divs(tree: HTMLParser) -> None:
    batch = DeferredDomBatch()
    for block in nodes_in_document_order(tree, ("p", "div")):
        if block.parent is None or batch.is_claimed(block):
            continue
        is_blank = is_blank_text(block)
        if is_blank:
            has_kept_child = has_descendant_tag(
                block, ("img", "image", "svg", "picture", "br", "hr", "a", "s")
            )
            has_kept_attr = bool(
                get_attr(block, "id")
                or get_attr(block, "data-orig-id")
                or get_attr(block, "data-footnote-anchor")
                or get_attr(block, TEMP_ORN_CLASS_ATTR)
                or has_class(block, "epub-scene-gap")
            )
            if not has_kept_child and not has_kept_attr:
                batch.decompose(block)
            continue

        if block.tag == "div" and not has_descendant_tag(block, CONTAINER_BLOCK_TAGS):
            batch.replace(
                block,
                f"<p{attrs_to_html(node_attrs(block))}>{get_inner_html(block)}</p>",
            )
    batch.flush()


# ---------------------------------------------------------------------------
# Stage 8: Image Rewriting (Deferred SVG Replacement + data:/http(s): Safety)
# ---------------------------------------------------------------------------

def _strip_resource_ref(raw: str, *, is_srcset: bool = False) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("url(") and text.endswith(")"):
        text = text[4:-1].strip().strip("\"'")
    if text.lower().startswith("data:"):
        return text
    if is_srcset:
        # Extract URL token from first srcset candidate (`img 1x, img2 2x` -> `img`).
        first = text.split(",")[0].strip()
        text = first.split()[0] if first else ""
    # Strip fragment/query BEFORE unquoting so `%23` (`#`) and `%3F` (`?`) in filenames survive.
    text = text.split("#", 1)[0].split("?", 1)[0].strip()
    return urllib.parse.unquote(text).strip()


def image_src_from_node(node: Optional[Node]) -> str:
    """Read img/image href even when lexbor normalizes namespaced `xlink:href`."""
    if node is None:
        return ""
    attrs = node.attributes or {}
    for key in ("src", "xlink:href", "href", "srcset"):
        cleaned = _strip_resource_ref(attrs.get(key) or "", is_srcset=(key == "srcset"))
        if cleaned:
            return cleaned
    for key, value in attrs.items():
        lower = str(key or "").lower().replace("{http://www.w3.org/1999/xlink}", "xlink:")
        if not any(tok in lower for tok in ("href", "src")):
            continue
        cleaned = _strip_resource_ref(value or "", is_srcset=(lower == "srcset"))
        if cleaned:
            return cleaned
    html_frag = (node.html or "") + " "
    parent = find_parent(node, ("svg", "picture"))
    if parent is not None:
        html_frag += parent.html or ""
    for match in _RESOURCE_ATTR_RE.finditer(html_frag):
        attr_text = match.group(0).lower()
        cleaned = _strip_resource_ref(match.group(2) or "", is_srcset=attr_text.startswith("srcset"))
        if cleaned and not cleaned.startswith("#"):
            return cleaned
    return ""


def intercept_image_tags(
    tree: HTMLParser,
    ctx: ChapterContext,
) -> List[Tuple[str, str]]:
    """Rewrite EPUB `<img src>` / `<svg><image>` to streaming endpoints using deferred mutations."""
    html_dir = posixpath.dirname(ctx.chapter_href)
    chapter_root = tree.body or tree.root
    chapter_markup = (chapter_root.html if chapter_root is not None else tree.html) or ""
    chapter_mixed = html_has_narrative_besides_media(chapter_markup)

    all_imgs = list(tree.css("img, image"))
    is_standalone = (not chapter_mixed) and (len(all_imgs) == 1)
    default_loading = "lazy" if is_standalone else "eager"

    chapter_images: List[Tuple[str, str]] = []
    batch = DeferredDomBatch()

    for img in all_imgs:
        if img.parent is None or batch.is_claimed(img):
            continue
        src = image_src_from_node(img)
        if not src:
            continue

        # Never rewrite inline data: URIs or external HTTP(S) images into ZIP lookups!
        src_low = src.lower()
        if src_low.startswith(("data:", "http://", "https://")):
            if img.tag == "img":
                add_class(img, "epub-image")
                set_attr(img, "loading", default_loading)
            continue

        clean_src = src
        if clean_src.startswith("/"):
            resolved_path = posixpath.normpath(clean_src).lstrip("/")
        else:
            resolved_path = posixpath.normpath(posixpath.join(html_dir, clean_src)).lstrip("/")

        if ctx.register_image is not None:
            matched_id, zip_path = ctx.register_image(resolved_path)
        else:
            matched_id = posixpath.basename(resolved_path) or "image.jpg"
            zip_path = resolved_path

        chapter_images.append((matched_id, zip_path))
        stream_url = f"/api/library/image/{ctx.doc_id}/{urllib.parse.quote(matched_id, safe='')}"

        in_s = find_parent(img, "s") is not None
        item_loading = "eager" if in_s else default_loading

        img_attrs = img.attributes or {}
        raw_alt = str(img_attrs.get("alt") or "").strip()
        safe_alt = html.escape(raw_alt or "Illustration", quote=True)
        orn_cls = get_attr(img, TEMP_ORN_CLASS_ATTR)
        orn_attr = f' {TEMP_ORN_CLASS_ATTR}="{html.escape(orn_cls, quote=True)}"' if orn_cls else ""

        svg_parent = find_parent(img, ("svg", "picture"))
        dim_attrs = ""
        if svg_parent or img.tag == "image":
            parent_attrs = (svg_parent.attributes or {}) if svg_parent else {}
            for dim_key in ("width", "height"):
                dim_raw = str(img_attrs.get(dim_key) or parent_attrs.get(dim_key) or "").strip()
                dim_match = re.fullmatch(r"(\d+(?:\.\d+)?)(?:px)?", dim_raw, re.I)
                if dim_match:
                    dim_val = int(round(float(dim_match.group(1))))
                    if dim_val > 0:
                        dim_attrs += f' {dim_key}="{dim_val}"'

        clean_img_html = (
            f'<img src="{stream_url}" class="epub-image" loading="{item_loading}"'
            f' alt="{safe_alt}"{dim_attrs}{orn_attr}>'
        )

        if svg_parent is not None:
            if not batch.is_claimed(svg_parent):
                batch.replace(svg_parent, clean_img_html)
        elif img.tag == "image":
            batch.replace(img, clean_img_html)
        else:
            set_attr(img, "src", stream_url)
            set_attr(img, "class", "epub-image")
            set_attr(img, "loading", item_loading)
            if not raw_alt:
                set_attr(img, "alt", "Illustration")
            for attr_name in list((img.attributes or {}).keys()):
                lower = str(attr_name).lower()
                if lower in ("xlink:href", "href", "srcset", "viewbox", "preserveaspectratio") or "href" in lower:
                    del_attr(img, attr_name)

            anchor_parent = find_parent(img, "a")
            if anchor_parent is not None and anchor_parent.parent is not None:
                a_href = get_attr(anchor_parent, "href").lower()
                if (
                    not has_class(anchor_parent, "external-link")
                    and any(a_href.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"))
                ):
                    batch.unwrap(anchor_parent)

    batch.flush()
    return chapter_images


# ---------------------------------------------------------------------------
# Master 10-Stage Entry Point
# ---------------------------------------------------------------------------

def run_chapter_pipeline(
    raw_bytes: bytes | str,
    ctx: ChapterContext,
) -> Tuple[str, List[Tuple[str, str]]]:
    """Run the pure 10-stage DOM-first EPUB normalization pipeline on one chapter."""
    # Stage 0: Decode & XHTML pre-parse clean
    raw_str = pre_parse_clean(decode_xhtml(raw_bytes))
    tree = HTMLParser(raw_str)

    # Stage 1: Whole-book footnote op replay (MUST run on raw parsed tree)
    if ctx.chapter_ops:
        try:
            apply_ops(tree, ctx.chapter_ops)
        except Exception as e:
            print(f"[Parser] Footnote op replay failed for {ctx.chapter_href}: {e}")

    # Stage 2: Harvest chapter `<style>` + strip bad tags + normalize `lang`
    sheet = _harvest_inline_css_and_strip_bad_tags(
        tree, ctx.stylesheet, on_chapter_css=ctx.on_chapter_css
    )
    _promote_lang_attributes(tree)

    # Stage 3: Inline TOC sniper
    if nuke_inline_toc(tree):
        return "<body></body>", []

    # Stage 4: Ruby & external links (clean DOM nodes, zero markers)
    normalize_ruby(tree)
    _normalize_external_links(tree)

    # Stage 5: CSS intent -> semantic formatting & `epub-*` spacing/layout classes
    _apply_css_intent_and_formatting(tree, sheet)

    # Stage 6: Unified heading promotion (real DOM text + CSS size hints)
    normalize_headings(
        tree,
        known_toc_titles=ctx.known_toc_titles,
        current_href=ctx.chapter_href,
        rich_toc_map=ctx.rich_toc_map,
        next_has_header=ctx.next_has_header,
    )

    # Stage 7: DOM cleanup, image rewriting (reads `srcset` & `<svg width/height>` before strip), attr sanitization
    _unwrap_inline_code(tree)
    _unwrap_non_essential_anchors(tree)
    _unwrap_decorative_spans(tree)
    chapter_images = intercept_image_tags(tree, ctx)
    _sanitize_attributes(tree)
    _prune_empty_and_normalize_divs(tree)

    # Stage 8: Scene breaks, local ornament images, spacer gap transfer
    intercept_text_scene_breaks(tree)
    wrap_local_ornament_images(
        tree,
        doc_id=ctx.doc_id,
        chapter_images=chapter_images,
        fetch_image_bytes=ctx.fetch_image_bytes,
    )
    resolve_empty_spacer_gaps(tree)

    # Stage 9: Scoped per-chapter TTS block IDs (`s_0`, `s_1`, ...)
    assign_epub_block_ids(tree)

    # Stage 10: Clean serialization (never strip newlines between inline tags or inside <pre>)
    target = tree.body or tree.root
    page_html = (target.html if target else tree.html) or ""
    return page_html, chapter_images
