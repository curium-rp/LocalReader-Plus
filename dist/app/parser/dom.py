"""Safe Selectolax/Lexbor DOM primitives and deferred-mutation helpers.

Lexbor safety rules codified here:
1. `node.css()` / `node.css_first()` in selectolax includes `node` itself — use
   `nodes_in_document_order(node, tags)` when checking descendants only.
2. Never call `replace_with` or `decompose` on nodes while still iterating a
   cached list of node handles (`blocks`). Queue mutations in `DeferredDomBatch`
   and flush once after the read-only scan finishes.
3. Moving a wrapper across `HTMLParser` instances invalidates the source handle —
   always reacquire the marker wrapper under `destination_parent` before unwrapping.
"""
from __future__ import annotations

import html
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

_EPUB_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
_S_BLOCK_RE = re.compile(r"<s\b[^>]*>.*?</s>", re.I | re.S)
_LOADING_ATTR_RE = re.compile(r"""\bloading\s*=\s*(["']?)[A-Za-z]*\1""", re.I)
_LEAD_TAG_RE = re.compile(r"^<([A-Za-z][A-Za-z0-9]*)\b")
_INLINE_SPACE_TAGS = frozenset({
    "br", "p", "div", "li", "tr", "td", "th", "hr",
    "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "section",
})


def has_letter_or_digit(text: str) -> bool:
    """Script-aware Unicode letter/digit check (covers Greek, Arabic, Hebrew, Thai, Hindi, CJK, etc.)."""
    return bool(text) and any(ch.isalnum() for ch in text)


def is_text_node(node: Optional[Node]) -> bool:
    if node is None:
        return False
    tag = node.tag or ""
    return tag.startswith(("-", "#", "_", "!"))


def iter_children(node: Optional[Node], include_text: bool = False):
    """Yield immediate children without descending."""
    if node is None:
        return
    child = node.child
    while child is not None:
        next_child = child.next
        if include_text or child.tag != "-text":
            yield child
        child = next_child


def nodes_in_document_order(root: Any, tags: Iterable[str]) -> List[Node]:
    """Return matching descendant nodes in document order (never includes `root` itself)."""
    wanted = set(tags)
    base = (root.body or root.root) if isinstance(root, HTMLParser) else root
    if base is None:
        return []
    ordered: List[Node] = []

    def visit(parent: Node) -> None:
        child = parent.child
        while child is not None:
            next_child = child.next
            if child.tag in wanted:
                ordered.append(child)
            visit(child)
            child = next_child

    visit(base)
    return ordered


def has_descendant_tag(node: Optional[Node], tags: Iterable[str]) -> bool:
    """Fast early-exit check for any matching descendant tag (excludes `node` itself)."""
    if node is None:
        return False
    wanted = set(tags)

    def visit(parent: Node) -> bool:
        child = parent.child
        while child is not None:
            if child.tag in wanted or visit(child):
                return True
            child = child.next
        return False

    return visit(node)


def get_inner_html(node: Optional[Node]) -> str:
    if node is None:
        return ""
    return node.inner_html or ""


def node_attrs(node: Optional[Node]) -> Dict[str, str]:
    if node is None or not node.attributes:
        return {}
    return {k: ("" if v is None else str(v)) for k, v in node.attributes.items()}


def get_attr(node: Optional[Node], key: str, default: str = "") -> str:
    if node is None:
        return default
    value = (node.attributes or {}).get(key, default)
    return str(value) if value is not None else default


def set_attr(node: Optional[Node], key: str, value: str) -> None:
    if node is not None:
        node.attrs[key] = value


def del_attr(node: Optional[Node], key: str) -> None:
    if node is not None and key in (node.attributes or {}):
        del node.attrs[key]


def class_list(node: Optional[Node]) -> List[str]:
    return get_attr(node, "class").split()


def add_class(node: Optional[Node], *classes: str) -> None:
    if node is None:
        return
    existing = class_list(node)
    seen = set(existing)
    changed = False
    for cls in classes:
        if cls and cls not in seen:
            existing.append(cls)
            seen.add(cls)
            changed = True
    if changed:
        set_attr(node, "class", " ".join(existing))


def remove_class(node: Optional[Node], *classes: str) -> None:
    if node is None:
        return
    drop = set(classes)
    existing = class_list(node)
    kept = [c for c in existing if c not in drop]
    if len(kept) != len(existing):
        if kept:
            set_attr(node, "class", " ".join(kept))
        else:
            del_attr(node, "class")


def has_class(node: Optional[Node], cls: str) -> bool:
    return cls in class_list(node)


def raw_lang_attr(node: Optional[Node]) -> str:
    if node is None:
        return ""
    attrs = node.attributes or {}
    preferred = ""
    xml_lang = ""
    for key, value in attrs.items():
        if not value:
            continue
        lower = key.lower()
        if lower == "lang" and not preferred:
            preferred = str(value)
        elif lower == "xml:lang" and not xml_lang:
            xml_lang = str(value)
    return preferred or xml_lang


def is_blank_text(node: Optional[Node]) -> bool:
    """True when node contains only whitespace, NBSP, or zero-width spaces."""
    if node is None:
        return True
    raw = node.text(strip=True) or ""
    return not raw.replace("\xa0", "").replace("\u200b", "").replace("\ufeff", "").strip()


def clean_node_text(node: Optional[Node], separator: str = " ") -> str:
    if node is None:
        return ""
    raw = node.text(separator=separator, strip=True) or ""
    raw = raw.replace("\xa0", " ").replace("\u200b", "")
    return " ".join(raw.split())


def clean_inline_text(node: Optional[Node]) -> str:
    """Extract readable text preserving inter-tag spaces and turning `<br>` into space.

    Unlike `node.text(strip=True)` (which strips each child text node and glues
    `Chapter <i>One</i>` into `ChapterOne`), this keeps real whitespace while
    not splitting mid-word inline tags like `<i>Ch</i>apter`.
    """
    if node is None:
        return ""
    parts: List[str] = []

    def walk(parent: Node) -> None:
        child = parent.child
        while child is not None:
            nxt = child.next
            tag = child.tag
            if tag == "-text":
                txt = child.text(strip=False) or ""
                if txt:
                    parts.append(txt)
            elif tag in ("rt", "rp", "script", "style"):
                pass
            elif tag in _INLINE_SPACE_TAGS:
                parts.append(" ")
                walk(child)
                parts.append(" ")
            else:
                walk(child)
            child = nxt

    walk(node)
    joined = "".join(parts).replace("\xa0", " ").replace("\u200b", "")
    return " ".join(joined.split())


def attrs_to_html(attrs: Optional[Dict[str, str]]) -> str:
    if not attrs:
        return ""
    return "".join(
        f' {html.escape(str(key), quote=True)}="{html.escape(str(value), quote=True)}"'
        for key, value in attrs.items()
        if value is not None
    )


def sync_node_attrs(node: Node, new_attrs: Dict[str, str]) -> None:
    existing_keys = list((node.attributes or {}).keys())
    for key in existing_keys:
        if key not in new_attrs or new_attrs[key] is None:
            del node.attrs[key]
    for key, value in new_attrs.items():
        if value is not None:
            node.attrs[key] = str(value)


def replace_with_html(node: Optional[Node], markup: str) -> None:
    """Replace `node` with parsed HTML markup safely across parser trees."""
    if node is None or node.parent is None:
        return
    destination_parent = node.parent
    marker = "data-selectolax-replacement-root"
    stripped = (markup or "").lstrip()
    lead_match = _LEAD_TAG_RE.match(stripped)
    lead_tag = lead_match.group(1).lower() if lead_match else ""
    parent_tag = (destination_parent.tag or "").lower()

    if lead_tag in ("td", "th") or parent_tag == "tr":
        fragment = HTMLParser(
            f"<body><table><tbody><tr {marker}>{markup}</tr></tbody></table></body>"
        )
    elif lead_tag == "tr" or parent_tag in ("tbody", "thead", "tfoot"):
        fragment = HTMLParser(
            f"<body><table><tbody {marker}>{markup}</tbody></table></body>"
        )
    elif lead_tag in ("tbody", "thead", "tfoot", "caption", "colgroup") or parent_tag == "table":
        fragment = HTMLParser(f"<body><table {marker}>{markup}</table></body>")
    else:
        fragment = HTMLParser(f"<body><div {marker}>{markup}</div></body>")

    wrapper = fragment.css_first(f"[{marker}]")
    if wrapper is None:
        node.decompose()
        return
    node.replace_with(wrapper)
    # Reacquire after moving across parser trees; the source handle is stale.
    moved_wrapper = destination_parent.css_first(f"[{marker}]")
    if moved_wrapper is not None:
        moved_wrapper.unwrap()


def replace_tag(
    node: Optional[Node],
    new_tag: str,
    *,
    inner_html: Optional[str] = None,
    attrs: Optional[Dict[str, str]] = None,
) -> None:
    if node is None or node.parent is None:
        return
    content = get_inner_html(node) if inner_html is None else inner_html
    node_attr_map = node_attrs(node) if attrs is None else attrs
    replace_with_html(
        node, f"<{new_tag}{attrs_to_html(node_attr_map)}>{content}</{new_tag}>"
    )


def safe_unwrap(node: Optional[Node]) -> None:
    if node is None or node.parent is None:
        return
    if node.tag in ("html", "head", "body", None):
        return
    node.unwrap()


def find_parent(node: Optional[Node], tags: Any, *, stop_at_body: bool = True) -> Optional[Node]:
    wanted = {tags} if isinstance(tags, str) else set(tags)
    parent = node.parent if node is not None else None
    while parent is not None:
        if parent.tag in wanted:
            return parent
        if stop_at_body and parent.tag in ("html", "body", None):
            break
        parent = parent.parent
    return None


def find_by_attr(tree: HTMLParser, key: str, value: str) -> Optional[Node]:
    if not value:
        return None
    safe = str(value).replace("\\", "\\\\").replace('"', '\\"')
    hit = tree.css_first(f'[{key}="{safe}"]')
    if hit is not None:
        return hit
    for node in tree.css(f"[{key}]"):
        if get_attr(node, key) == value:
            return node
    return None


def prepend_text(node: Node, text: str) -> None:
    if node.child is not None:
        node.child.insert_before(text)
    else:
        node.insert_child(text)


def append_text(node: Node, text: str) -> None:
    if node.last_child is not None:
        node.last_child.insert_after(text)
    else:
        node.insert_child(text)


class DeferredDomBatch:
    """Queue DOM replacements/decompositions during a read-only scan, then flush once.

    Prevents Lexbor from dereferencing freed C pointers inside cached node lists.
    Automatically skips descendants of any node already queued for replacement/removal.
    """

    def __init__(self) -> None:
        self._ops: List[Tuple[str, Node, str]] = []
        self._claimed: Set[int] = set()

    def is_claimed(self, node: Node) -> bool:
        return node.mem_id in self._claimed

    def _claim_subtree(self, node: Node) -> None:
        self._claimed.add(node.mem_id)
        for desc in node.css("*"):
            self._claimed.add(desc.mem_id)

    def replace(self, node: Node, markup: str) -> bool:
        if node is None or node.parent is None or self.is_claimed(node):
            return False
        self._claim_subtree(node)
        self._ops.append(("replace", node, markup))
        return True

    def decompose(self, node: Node) -> bool:
        if node is None or node.parent is None or self.is_claimed(node):
            return False
        self._claim_subtree(node)
        self._ops.append(("decompose", node, ""))
        return True

    def unwrap(self, node: Node) -> bool:
        if node is None or node.parent is None or self.is_claimed(node):
            return False
        self._claimed.add(node.mem_id)
        self._ops.append(("unwrap", node, ""))
        return True

    def __bool__(self) -> bool:
        return bool(self._ops)

    def flush(self) -> int:
        applied = 0
        for kind, node, markup in self._ops:
            if node.parent is None:
                continue
            if kind == "replace":
                replace_with_html(node, markup)
                applied += 1
            elif kind == "decompose":
                node.decompose()
                applied += 1
            elif kind == "unwrap":
                safe_unwrap(node)
                applied += 1
        self._ops.clear()
        self._claimed.clear()
        return applied


# ---------------------------------------------------------------------------
# Narrative / Media HTML Helpers
# ---------------------------------------------------------------------------

def html_has_narrative_besides_media(markup: str) -> bool:
    """True when readable text remains after stripping media tags and unescaping entities."""
    if not markup:
        return False
    stripped = re.sub(
        r"<(?:svg|picture)\b[^>]*>.*?</(?:svg|picture)>", " ", markup, flags=re.I | re.S
    )
    stripped = re.sub(r"<(?:img|image)\b[^>]*/?>", " ", stripped, flags=re.I)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    # Unescape HTML entities so &nbsp; / &#160; / &mdash; do not trigger letter checks.
    unescaped = html.unescape(stripped).replace("\xa0", " ").replace("\u200b", "")
    leftover = re.sub(r"\s+", " ", unescaped).strip()
    return has_letter_or_digit(leftover)


def has_narrative_chars(text: str) -> bool:
    return has_letter_or_digit(text)


def epub_image_html(src: str, loading: str, extra_attrs: str = "") -> str:
    extra = f" {extra_attrs.strip()}" if extra_attrs and extra_attrs.strip() else ""
    return f'<img src="{src}" class="epub-image" loading="{loading}"{extra}>'


def _set_img_loading_attr(tag: str, loading: str) -> str:
    if "epub-image" not in tag:
        return tag
    if _LOADING_ATTR_RE.search(tag):
        return _LOADING_ATTR_RE.sub(f'loading="{loading}"', tag, count=1)
    return re.sub(r"\s*/?>$", f' loading="{loading}">', tag)


def _rewrite_epub_image_loading(fragment: str, loading: str) -> str:
    return _EPUB_IMG_TAG_RE.sub(lambda m: _set_img_loading_attr(m.group(0), loading), fragment)


def apply_image_loading(pages: List[str]) -> List[str]:
    """Standalone single-image pages stay lazy; mixed, multi-image, and <s> images become eager."""
    if not pages:
        return pages
    out: List[str] = []
    for page_html in pages:
        if not page_html or "epub-image" not in page_html:
            out.append(page_html)
            continue
        img_count = len(_EPUB_IMG_TAG_RE.findall(page_html))
        is_standalone = img_count == 1 and not html_has_narrative_besides_media(page_html)
        page_loading = "lazy" if is_standalone else "eager"
        rewritten = _rewrite_epub_image_loading(page_html, page_loading)
        rewritten = _S_BLOCK_RE.sub(
            lambda m: _rewrite_epub_image_loading(m.group(0), "eager"),
            rewritten,
        )
        out.append(rewritten)
    return out
