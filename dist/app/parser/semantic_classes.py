"""Closed semantic class registry, tag sets, and layout thresholds for EPUB Parser v2.

Single source of truth shared conceptually with `dist/app/ui/css/reader-typography.css`.
Adding a new CSS-derived reader feature means:
  1. Register its class name here (`PROTECTED_CLASSES`).
  2. Emit it from `chapter_pipeline.py` using `BookStyleSheet` traits.
  3. Style it in `reader-typography.css`.
"""
from __future__ import annotations

from typing import Dict, FrozenSet, Tuple

# ---------------------------------------------------------------------------
# Reader Semantic Classes (ONLY classes in this set survive attribute cleanup)
# ---------------------------------------------------------------------------

# Footnotes & references (read by footnotes.js, library.js, chapter-model.js)
FOOTNOTE_CLASSES: FrozenSet[str] = frozenset({
    "epub-footnote",
    "epub-noteref",
    "epub-backlink",
})

# Media & accessibility contracts (read by camera.js, style.css, reader-typography.css)
MEDIA_CLASSES: FrozenSet[str] = frozenset({
    "epub-image",
    "epub-icon",
    "epub-visually-hidden",
    "external-link",
    "pagebreak",
    "page-break",
})

# Spacing & scene-gap classes (Phase 1 CSS-intent preservation)
SPACING_CLASSES: FrozenSet[str] = frozenset({
    "epub-space-before",
    "epub-space-after",
    "epub-scene-gap",
})

# Extensible layout classes (parsed by css_analyzer.py; enable via FEATURE_FLAGS below)
LAYOUT_CLASSES: FrozenSet[str] = frozenset({
    "epub-no-indent",
    "epub-align-center",
    "epub-align-right",
    "epub-box",
    "epub-smallcaps",
    "epub-mono",
})

PROTECTED_CLASSES: FrozenSet[str] = (
    FOOTNOTE_CLASSES | MEDIA_CLASSES | SPACING_CLASSES | LAYOUT_CLASSES
)

# Feature toggles for optional CSS-derived semantic classes.
# Spacing preservation is enabled by default; extra visual classes can be flipped on
# independently without touching pipeline logic.
ENABLE_SPACING_CLASSES: bool = True
ENABLE_NO_INDENT_CLASS: bool = True
ENABLE_ALIGN_CLASSES: bool = False
ENABLE_BOX_CLASS: bool = False
ENABLE_SMALLCAPS_CLASS: bool = False

# Spacing thresholds (in em, relative to body text size):
# A block gets a spacing class only when BOTH its absolute spacing AND its excess
# above the book's baseline `<p>` margin cross these thresholds.
SPACE_ABS_MIN_EM: float = 1.4
SPACE_EXCESS_MIN_EM: float = 1.0
SCENE_GAP_ABS_MIN_EM: float = 2.2
SCENE_GAP_EXCESS_MIN_EM: float = 1.6
EMPTY_SPACER_MIN_EM: float = 1.0

# ---------------------------------------------------------------------------
# Tag & Attribute Registries
# ---------------------------------------------------------------------------

HEADING_TAGS: FrozenSet[str] = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
HEADING_TAGS_TUPLE: Tuple[str, ...] = ("h1", "h2", "h3", "h4", "h5", "h6")
BLOCK_TAGS: Tuple[str, ...] = ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6")

CONTAINER_BLOCK_TAGS: FrozenSet[str] = frozenset({
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "ul", "ol", "li", "table", "thead", "tbody", "tfoot",
    "tr", "td", "th", "section", "article", "aside", "header", "footer",
    "nav", "main", "figure", "figcaption", "pre", "dl", "dt", "dd",
    "address", "hr", "details", "summary",
})

LEAF_BLOCK_TAGS: Tuple[str, ...] = (
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6",
    "li", "blockquote", "td", "th", "dt", "dd", "figcaption", "pre",
    "address", "summary",
)

# Attributes permitted to survive Stage 7 sanitization.
ALLOWED_GLOBAL_ATTRS: FrozenSet[str] = frozenset({
    "id",
    "data-orig-id",
    "data-footnote-anchor",
    "data-orn-class",   # Stripped after whole-book CSS scene-break pass
    "lang",
    "dir",              # Filtered to ALLOWED_DIRS (preserves RTL Arabic/Hebrew books)
    "class",            # Filtered to PROTECTED_CLASSES
    "epub:type",        # Filtered to ALLOWED_EPUB_TYPES
    "role",             # Filtered to ALLOWED_ROLES
})

ALLOWED_DIRS: FrozenSet[str] = frozenset({"rtl", "ltr", "auto"})

ALLOWED_TAG_ATTRS: Dict[str, FrozenSet[str]] = {
    "a": frozenset({"href", "target", "rel"}),
    "img": frozenset({"src", "alt", "loading", "width", "height"}),
    "image": frozenset({"href", "xlink:href", "width", "height"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan"}),
    "ol": frozenset({"start"}),
}

ALLOWED_EPUB_TYPES: FrozenSet[str] = frozenset({
    "noteref",
    "footnote",
    "endnote",
    "backlink",
    "footnotes",
    "endnotes",
})

ALLOWED_ROLES: FrozenSet[str] = frozenset({
    "doc-noteref",
    "doc-backlink",
    "doc-footnote",
    "doc-endnote",
    "doc-endnotes",
})

# Ornament / scene-break vocabulary
ORNAMENT_KEYWORDS: Tuple[str, ...] = (
    "circle", "dot", "bullet",
    "box", "square",
    "star", "asterisk", "asterism",
    "break", "scenebreak", "sectionbreak", "spacebreak", "dinkus",
    "line", "rule", "bar",
    "ornament", "orn", "fleuron", "flourish",
    "sep", "separator", "div", "divider",
    "diamond", "rhombus", "triangle",
    "decoration", "decor",
)

LOCAL_ORNAMENT_CLASS_HINTS: FrozenSet[str] = frozenset({
    "ornament", "fleuron", "decoration", "divider", "scenebreak",
})

SPACER_CLASS_HINTS: FrozenSet[str] = frozenset({
    "spacebreak", "scenebreak", "sectionbreak", "spacer", "blank",
    "blankline", "asterism", "gap", "pause",
})

SCENE_BREAK_INNER_WRAPPERS: Tuple[str, ...] = (
    "div", "p", "figure", "section", "span", "a", "center", "blockquote",
)

# Temporary attribute used between Stage 5 (CSS analysis) and Stage 6 (headings).
TEMP_CSS_HEADING_ATTR = "data-css-heading"
TEMP_ORN_CLASS_ATTR = "data-orn-class"
