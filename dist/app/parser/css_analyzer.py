"""Book-wide CSS Intent Analyzer (`BookStyleSheet`).

Parses EPUB stylesheets once per book session (< 1 ms) plus optional chapter
inline `<style>` overlays into structured `StyleTraits` per selector.

Instead of leaking raw publisher CSS into the reader DOM (which breaks themes,
pagination, and user typography overrides), the pipeline queries `BookStyleSheet`
to recover author intent:
- Inline formatting (bold / italic / underline / strikethrough — incl. `.calibreN`)
- Heading font-size hints
- Vertical spacing gaps & silent scene breaks (measured relative to baseline `<p>`)
- Visual CSS ornaments (`background-image: url(...)`, `list-style-image`, `content:`)
- Extensible layout hooks (`text-indent: 0`, `text-align`, border boxes, small-caps)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple

from selectolax.lexbor import LexborNode as Node

from .dom import class_list, get_attr

_CSS_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_CSS_URL_RE = re.compile(r"""url\(\s*['"]?([^'")\s]+)['"]?\s*\)""", re.I)
_LENGTH_RE = re.compile(r"^(-?\d+(?:\.\d+)?|\.\d+)\s*(em|rem|px|pt|%|ex|ch|vh|vw)?$", re.I)

_BOLD_CLASS_RE = re.compile(
    r"\b(bold|bld|strong|calibre_bold|fw-bold|font-bold|b-text)\b", re.I
)
_ITAL_CLASS_RE = re.compile(
    r"\b(italic|it|em|emphasis|oblique|calibre_italic|fs-italic|i-text)\b", re.I
)
_UND_CLASS_RE = re.compile(
    r"\b(underline|u-text|calibre_under|text-decoration-underline)\b", re.I
)
_DEL_CLASS_RE = re.compile(
    r"\b(strike|strikethrough|line-through|del|text-decoration-line-through)\b", re.I
)

_FONT_SIZE_KEYWORDS: Dict[str, float] = {
    "xx-small": 0.6,
    "x-small": 0.75,
    "small": 0.89,
    "medium": 1.0,
    "large": 1.2,
    "x-large": 1.5,
    "xx-large": 2.0,
    "xxx-large": 2.5,
    "larger": 1.2,
    "smaller": 0.85,
}

_SKIP_AT_RULES = ("@font-face", "@page", "@keyframes", "@-webkit-keyframes", "@import", "@charset", "@namespace")
_NESTED_AT_RULES = ("@media", "@supports", "@layer", "@document")
_NON_SCREEN_MEDIA_RE = re.compile(
    r"\b(?:print|speech|aural|braille|embossed|tty|tv|projection|amzn-mobi|amzn-kf8|amzn-et)\b",
    re.I,
)


def _should_descend_at_rule(header_low: str) -> bool:
    if not any(header_low.startswith(nest) for nest in _NESTED_AT_RULES):
        return False
    if header_low.startswith("@media"):
        query = header_low[len("@media"):].strip()
        if not query:
            return True
        # Allow if any comma-separated media query branch targets screen / all (not print/Kindle-only).
        for branch in query.split(","):
            b = branch.strip()
            if not b:
                continue
            if b.startswith("not ") and ("screen" in b or "all" in b):
                continue
            if _NON_SCREEN_MEDIA_RE.search(b):
                continue
            return True
        return False
    if header_low.startswith("@supports"):
        query = header_low[len("@supports"):].strip()
        if query.startswith("not "):
            return False
    return True

_SIMPLE_SELECTOR_RE = re.compile(
    r"^(?:([a-zA-Z][a-zA-Z0-9_-]*))?(?:\.([a-zA-Z_-][a-zA-Z0-9_-]*))?(?:::?(before|after))?$"
)


@dataclass(frozen=True)
class StyleTraits:
    bold: Optional[bool] = None
    italic: Optional[bool] = None
    underline: Optional[bool] = None
    strike: Optional[bool] = None
    small_caps: Optional[bool] = None
    monospace: Optional[bool] = None

    font_size_em: Optional[float] = None

    margin_top_em: Optional[float] = None
    margin_bottom_em: Optional[float] = None
    padding_top_em: Optional[float] = None
    padding_bottom_em: Optional[float] = None
    height_em: Optional[float] = None
    text_indent_em: Optional[float] = None

    text_align: Optional[str] = None
    has_border_box: Optional[bool] = None
    display_none: Optional[bool] = None

    ornament_url: str = ""
    ornament_content: bool = False

    def is_empty(self) -> bool:
        return self == EMPTY_TRAITS

    def top_space_em(self) -> float:
        return max(0.0, self.margin_top_em or 0.0) + max(0.0, self.padding_top_em or 0.0)

    def bottom_space_em(self) -> float:
        return max(0.0, self.margin_bottom_em or 0.0) + max(0.0, self.padding_bottom_em or 0.0)

    def vertical_span_em(self) -> float:
        return self.top_space_em() + self.bottom_space_em() + max(0.0, self.height_em or 0.0)

    def is_ornament(self) -> bool:
        return bool(self.ornament_url or self.ornament_content)


EMPTY_TRAITS = StyleTraits()


def merge_traits(base: StyleTraits, override: StyleTraits) -> StyleTraits:
    if base is EMPTY_TRAITS:
        return override
    if override is EMPTY_TRAITS:
        return base
    return StyleTraits(
        bold=override.bold if override.bold is not None else base.bold,
        italic=override.italic if override.italic is not None else base.italic,
        underline=override.underline if override.underline is not None else base.underline,
        strike=override.strike if override.strike is not None else base.strike,
        small_caps=override.small_caps if override.small_caps is not None else base.small_caps,
        monospace=override.monospace if override.monospace is not None else base.monospace,
        font_size_em=override.font_size_em if override.font_size_em is not None else base.font_size_em,
        margin_top_em=override.margin_top_em if override.margin_top_em is not None else base.margin_top_em,
        margin_bottom_em=override.margin_bottom_em if override.margin_bottom_em is not None else base.margin_bottom_em,
        padding_top_em=override.padding_top_em if override.padding_top_em is not None else base.padding_top_em,
        padding_bottom_em=override.padding_bottom_em if override.padding_bottom_em is not None else base.padding_bottom_em,
        height_em=override.height_em if override.height_em is not None else base.height_em,
        text_indent_em=override.text_indent_em if override.text_indent_em is not None else base.text_indent_em,
        text_align=override.text_align if override.text_align is not None else base.text_align,
        has_border_box=override.has_border_box if override.has_border_box is not None else base.has_border_box,
        display_none=override.display_none if override.display_none is not None else base.display_none,
        ornament_url=override.ornament_url or base.ornament_url,
        ornament_content=override.ornament_content or base.ornament_content,
    )


def first_css_url(block_or_val: str) -> str:
    """Extract first local relative url(...) from CSS text; skip data:/http(s):/file:."""
    match = _CSS_URL_RE.search(block_or_val or "")
    if not match:
        return ""
    url = match.group(1).strip()
    if url.lower().startswith(("data:", "http:", "https:", "file:")):
        return ""
    return url.split("#")[0].split("?")[0]


def _parse_length_em(token: str, *, is_font_size: bool = False) -> Optional[float]:
    raw = (token or "").strip().lower()
    if not raw or raw in ("auto", "inherit", "initial", "unset", "none"):
        return None
    if is_font_size and raw in _FONT_SIZE_KEYWORDS:
        return _FONT_SIZE_KEYWORDS[raw]
    m = _LENGTH_RE.match(raw)
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if val == 0.0:
        return 0.0
    if unit in ("em", "rem"):
        return val
    if unit == "px":
        return val / 16.0
    if unit == "pt":
        return val / 12.0
    if unit == "%":
        return (val / 100.0) if is_font_size else None
    if unit in ("ex", "ch"):
        return val * 0.5
    return None


def _parse_box_shorthand_tb(value: str) -> Tuple[Optional[float], Optional[float]]:
    """Parse CSS 1/2/3/4-value margin/padding shorthand into (top_em, bottom_em)."""
    parts = [p for p in value.split() if p]
    if not parts:
        return None, None
    vals = [_parse_length_em(p) for p in parts[:4]]
    if len(vals) == 1:
        return vals[0], vals[0]
    if len(vals) == 2:
        return vals[0], vals[0]
    if len(vals) >= 3:
        return vals[0], vals[2]
    return None, None


def _is_nonempty_css_content(val: str) -> bool:
    raw = (val or "").strip()
    low = raw.lower()
    if not raw or low in ("none", "normal", "inherit", "initial"):
        return False
    if raw in ('""', "''"):
        return False
    # Quoted whitespace-only strings (e.g. clearfix content: " ") are not ornaments.
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        inner = raw[1:-1]
        if not inner.strip() or inner.lower() in ("\\00a0", "\\a0"):
            return False
    return True


def parse_declarations(decl_block: str) -> StyleTraits:
    """Parse a semicolon-separated CSS declaration block into `StyleTraits`."""
    if not decl_block or ":" not in decl_block:
        return EMPTY_TRAITS

    bold: Optional[bool] = None
    italic: Optional[bool] = None
    underline: Optional[bool] = None
    strike: Optional[bool] = None
    small_caps: Optional[bool] = None
    monospace: Optional[bool] = None
    font_size_em: Optional[float] = None
    margin_top_em: Optional[float] = None
    margin_bottom_em: Optional[float] = None
    padding_top_em: Optional[float] = None
    padding_bottom_em: Optional[float] = None
    height_em: Optional[float] = None
    text_indent_em: Optional[float] = None
    text_align: Optional[str] = None
    has_border_box: Optional[bool] = None
    display_none: Optional[bool] = None
    ornament_url = ""
    ornament_content = False

    for raw_decl in decl_block.split(";"):
        decl = raw_decl.strip()
        if not decl or ":" not in decl:
            continue
        prop_raw, _, val_raw = decl.partition(":")
        prop = prop_raw.strip().lower()
        val = re.sub(r"\s*!important\s*$", "", val_raw.strip(), flags=re.I).strip()
        if not prop or not val:
            continue
        val_l = val.lower()

        if prop == "font-weight":
            if re.match(r"^(?:bold|bolder|[6-9]00)\b", val_l):
                bold = True
            elif re.match(r"^(?:normal|lighter|[1-5]00)\b", val_l):
                bold = False
        elif prop == "font-style":
            if re.match(r"^(?:italic|oblique)\b", val_l):
                italic = True
            elif val_l.startswith("normal"):
                italic = False
        elif prop == "font":
            tokens = val_l.split()
            if any(t in ("bold", "bolder", "600", "700", "800", "900") for t in tokens):
                bold = True
            if any(t in ("italic", "oblique") for t in tokens):
                italic = True
            for tok in tokens:
                sz = _parse_length_em(tok.split("/")[0], is_font_size=True)
                if sz is not None and sz > 0:
                    font_size_em = sz
                    break
        elif prop in ("text-decoration", "text-decoration-line"):
            if val_l == "none":
                underline = False
                strike = False
            else:
                if re.search(r"\bunderline\b", val_l):
                    underline = True
                if re.search(r"\bline-through\b", val_l):
                    strike = True
        elif prop == "font-variant":
            if "small-caps" in val_l:
                small_caps = True
            elif val_l == "normal":
                small_caps = False
        elif prop == "font-family":
            if "monospace" in val_l or "courier" in val_l or "consolas" in val_l:
                monospace = True
        elif prop == "font-size":
            sz = _parse_length_em(val_l, is_font_size=True)
            if sz is not None and sz > 0:
                font_size_em = sz
        elif prop == "margin":
            mt, mb = _parse_box_shorthand_tb(val_l)
            if mt is not None:
                margin_top_em = mt
            if mb is not None:
                margin_bottom_em = mb
        elif prop == "margin-top":
            mt = _parse_length_em(val_l)
            if mt is not None:
                margin_top_em = mt
        elif prop == "margin-bottom":
            mb = _parse_length_em(val_l)
            if mb is not None:
                margin_bottom_em = mb
        elif prop == "padding":
            pt, pb = _parse_box_shorthand_tb(val_l)
            if pt is not None:
                padding_top_em = pt
            if pb is not None:
                padding_bottom_em = pb
        elif prop == "padding-top":
            pt = _parse_length_em(val_l)
            if pt is not None:
                padding_top_em = pt
        elif prop == "padding-bottom":
            pb = _parse_length_em(val_l)
            if pb is not None:
                padding_bottom_em = pb
        elif prop in ("height", "min-height"):
            h = _parse_length_em(val_l)
            if h is not None and h > 0:
                height_em = max(height_em or 0.0, h)
        elif prop == "text-indent":
            ti = _parse_length_em(val_l)
            if ti is not None:
                text_indent_em = ti
        elif prop == "text-align":
            if val_l in ("center", "right", "left", "justify"):
                text_align = val_l
        elif prop == "display":
            if val_l == "none":
                display_none = True
            else:
                display_none = False
        elif prop in ("border", "border-left", "border-top", "border-bottom"):
            if val_l != "none" and not val_l.startswith("0"):
                has_border_box = True
        elif prop in ("background", "background-image"):
            url = first_css_url(val)
            if url:
                ornament_url = url
        elif prop in ("list-style", "list-style-image"):
            url = first_css_url(val)
            if url:
                ornament_url = url
        elif prop == "content":
            url = first_css_url(val)
            if url:
                ornament_url = url
            elif _is_nonempty_css_content(val):
                ornament_content = True

    return StyleTraits(
        bold=bold,
        italic=italic,
        underline=underline,
        strike=strike,
        small_caps=small_caps,
        monospace=monospace,
        font_size_em=font_size_em,
        margin_top_em=margin_top_em,
        margin_bottom_em=margin_bottom_em,
        padding_top_em=padding_top_em,
        padding_bottom_em=padding_bottom_em,
        height_em=height_em,
        text_indent_em=text_indent_em,
        text_align=text_align,
        has_border_box=has_border_box,
        display_none=display_none,
        ornament_url=ornament_url,
        ornament_content=ornament_content,
    )


def _iter_css_rules(css_text: str) -> Iterator[Tuple[str, str]]:
    """Walk CSS yielding (selector_group, declaration_block), handling @media/@supports safely."""
    if not css_text:
        return
    cleaned = _CSS_COMMENT_RE.sub("", css_text)
    n = len(cleaned)
    i = 0

    def skip_balanced_block(pos: int) -> int:
        depth = 0
        quote = ""
        while pos < n:
            ch = cleaned[pos]
            if quote:
                if ch == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if ch == quote:
                    quote = ""
            else:
                if ch in ('"', "'"):
                    quote = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth <= 0:
                        return pos + 1
            pos += 1
        return pos

    def scan_range(start: int, end: int) -> Iterator[Tuple[str, str]]:
        pos = start
        while pos < end:
            # Skip whitespace and stray semicolons.
            while pos < end and cleaned[pos] in " \t\r\n;":
                pos += 1
            if pos >= end:
                break
            header_start = pos
            quote = ""
            while pos < end:
                ch = cleaned[pos]
                if quote:
                    if ch == "\\" and pos + 1 < end:
                        pos += 2
                        continue
                    if ch == quote:
                        quote = ""
                else:
                    if ch in ('"', "'"):
                        quote = ch
                    elif ch == "{":
                        break
                    elif ch == ";" and cleaned[header_start] == "@":
                        pos += 1
                        header_start = -1
                        break
                pos += 1
            if header_start < 0 or pos >= end:
                continue
            header = cleaned[header_start:pos].strip()
            block_start = pos + 1
            block_end_after = skip_balanced_block(pos)
            block_end = min(block_end_after - 1, end)
            pos = block_end_after

            header_low = header.lower()
            if header_low.startswith("@"):
                if any(header_low.startswith(skip) for skip in _SKIP_AT_RULES):
                    continue
                if _should_descend_at_rule(header_low):
                    yield from scan_range(block_start, block_end)
                continue
            if header:
                yield header, cleaned[block_start:block_end]

    yield from scan_range(0, n)


def _extract_selector_key(raw_selector: str) -> Optional[Tuple[Optional[str], Optional[str], bool]]:
    """Map a single CSS selector onto (tag_lower, class_lower, is_pseudo) or None.

    Supports simple `.cls`, `tag.cls`, `tag`, and compound descendant tails like
    `div.chapter p.break` (uses the rightmost compound segment when it has a class).
    """
    sel = raw_selector.strip()
    if not sel or "[" in sel:
        return None
    # Strip combinator prefix and inspect rightmost segment for class-targeted rules.
    parts = re.split(r"[\s>+~]+", sel)
    tail = parts[-1].strip() if parts else ""
    if not tail:
        return None
    # If there's a parent combinator and no class on the tail, skip to avoid over-matching all `<p>`.
    if len(parts) > 1 and "." not in tail:
        return None
    # Handle multi-class `.a.b` by binding the last class token conservatively only for single class.
    if tail.count(".") > 1:
        return None
    m = _SIMPLE_SELECTOR_RE.match(tail)
    if not m:
        return None
    tag_part = m.group(1).lower() if m.group(1) else None
    cls_part = m.group(2).lower() if m.group(2) else None
    pseudo = bool(m.group(3))
    if not tag_part and not cls_part:
        return None
    return tag_part, cls_part, pseudo


class BookStyleSheet:
    """Compiled per-book CSS intent lookup table."""

    def __init__(self) -> None:
        self.by_tag: Dict[str, StyleTraits] = {}
        self.by_class: Dict[str, StyleTraits] = {}
        self.by_tag_class: Dict[Tuple[str, str], StyleTraits] = {}
        self._ornament_classes: Set[str] = set()
        self._spacer_classes: Set[str] = set()
        self._resolve_cache: Dict[Tuple[str, Tuple[str, ...]], StyleTraits] = {}

    @classmethod
    def parse(cls, css_text: str) -> "BookStyleSheet":
        sheet = cls()
        if css_text:
            sheet._ingest(css_text)
        return sheet

    def clone(self) -> "BookStyleSheet":
        copy = BookStyleSheet()
        copy.by_tag = dict(self.by_tag)
        copy.by_class = dict(self.by_class)
        copy.by_tag_class = dict(self.by_tag_class)
        copy._ornament_classes = set(self._ornament_classes)
        copy._spacer_classes = set(self._spacer_classes)
        return copy

    def with_chapter_css(self, inline_css: str) -> "BookStyleSheet":
        if not inline_css or not inline_css.strip():
            return self
        merged = self.clone()
        merged._ingest(inline_css)
        return merged

    def _ingest(self, css_text: str) -> None:
        self._resolve_cache.clear()
        for selector_group, decl_block in _iter_css_rules(css_text):
            traits = parse_declarations(decl_block)
            if traits.is_empty():
                continue
            for raw_sel in selector_group.split(","):
                parsed = _extract_selector_key(raw_sel)
                if parsed is None:
                    continue
                tag_part, cls_part, is_pseudo = parsed
                # Pseudo-elements (::before / ::after) only contribute ornament/content traits.
                applied = (
                    StyleTraits(
                        ornament_url=traits.ornament_url,
                        ornament_content=traits.ornament_content,
                    )
                    if is_pseudo
                    else traits
                )
                if applied.is_empty():
                    continue

                if tag_part and cls_part:
                    key = (tag_part, cls_part)
                    self.by_tag_class[key] = merge_traits(
                        self.by_tag_class.get(key, EMPTY_TRAITS), applied
                    )
                elif cls_part:
                    self.by_class[cls_part] = merge_traits(
                        self.by_class.get(cls_part, EMPTY_TRAITS), applied
                    )
                elif tag_part:
                    self.by_tag[tag_part] = merge_traits(
                        self.by_tag.get(tag_part, EMPTY_TRAITS), applied
                    )

                if cls_part:
                    if applied.is_ornament():
                        self._ornament_classes.add(cls_part)
                    if applied.vertical_span_em() >= 1.0:
                        self._spacer_classes.add(cls_part)

    def baseline_p_top_em(self) -> float:
        p = self.by_tag.get("p", EMPTY_TRAITS)
        return p.top_space_em()

    def baseline_p_bottom_em(self) -> float:
        p = self.by_tag.get("p", EMPTY_TRAITS)
        return p.bottom_space_em()

    def ornament_classes(self) -> FrozenSet[str]:
        return frozenset(self._ornament_classes)

    def spacer_classes(self) -> FrozenSet[str]:
        return frozenset(self._spacer_classes)

    def ornament_traits_for_class(self, class_name: str) -> Optional[StyleTraits]:
        cls_l = (class_name or "").strip().lower()
        if not cls_l:
            return None
        combined = self.by_class.get(cls_l, EMPTY_TRAITS)
        for (tag_k, cls_k), tr in self.by_tag_class.items():
            if cls_k == cls_l and tr.is_ornament():
                combined = merge_traits(combined, tr)
        return combined if combined.is_ornament() else None

    def resolve_for(self, tag: str, classes: Iterable[str], inline_style: str = "") -> StyleTraits:
        tag_l = (tag or "").lower()
        cls_tuple = tuple(c.lower() for c in classes if c)
        cache_key = (tag_l, cls_tuple)
        base = self._resolve_cache.get(cache_key)
        if base is None:
            result = self.by_tag.get(tag_l, EMPTY_TRAITS)
            for cls_l in cls_tuple:
                tr = self.by_class.get(cls_l)
                if tr is not None:
                    result = merge_traits(result, tr)
                tc = self.by_tag_class.get((tag_l, cls_l))
                if tc is not None:
                    result = merge_traits(result, tc)

            # Fallback to conventional class-name hints ONLY when CSS did not decide.
            if cls_tuple:
                class_str = " ".join(cls_tuple)
                if result.bold is None and _BOLD_CLASS_RE.search(class_str):
                    result = replace(result, bold=True)
                if result.italic is None and _ITAL_CLASS_RE.search(class_str):
                    result = replace(result, italic=True)
                if result.underline is None and _UND_CLASS_RE.search(class_str):
                    result = replace(result, underline=True)
                if result.strike is None and _DEL_CLASS_RE.search(class_str):
                    result = replace(result, strike=True)

            self._resolve_cache[cache_key] = result
            base = result

        if inline_style:
            inline_traits = parse_declarations(inline_style)
            if not inline_traits.is_empty():
                return merge_traits(base, inline_traits)
        return base

    def resolve(self, node: Optional[Node]) -> StyleTraits:
        if node is None:
            return EMPTY_TRAITS
        return self.resolve_for(
            node.tag or "",
            class_list(node),
            get_attr(node, "style"),
        )


EMPTY_STYLESHEET = BookStyleSheet()
