"""XHTML pre-parse hygiene before feeding raw chapter markup to Lexbor.

Handles EPUB XHTML constructs that HTML5 parsers otherwise misinterpret:
- UTF-8 BOM (`utf-8-sig`)
- `<?xml ...?>` processing declarations
- `<!DOCTYPE ... [ <!ENTITY ...> ]>` declarations with internal DTD subsets
- XHTML self-closing non-void elements (`<a id="x"/>`, `<div/>`, `<span/>`, `<title/>`)
- Kobo reader injection artifacts (`kobo.js`, `koboSpanStyle`, `koboSpan`)
"""
from __future__ import annotations

import re

_XML_DECL_RE = re.compile(r"<\?xml.*?\?>", re.I | re.S)

# Matches both standard <!DOCTYPE html ...> and internal DTD subsets <!DOCTYPE ... [ <!ENTITY ...> ]>.
_DOCTYPE_RE = re.compile(
    r"<!DOCTYPE\b(?:[^\[>]|\[[^\]]*\])*>",
    re.I | re.S,
)

# HTML5 void elements and SVG/MathML foreign elements where self-closing /> is valid.
_HTML_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "command", "embed", "hr", "img", "input",
    "keygen", "link", "menuitem", "meta", "param", "source", "track", "wbr",
})
_SVG_SELF_CLOSING_TAGS = frozenset({
    "svg", "image", "path", "rect", "circle", "ellipse", "line", "polyline",
    "polygon", "use", "stop", "defs", "g", "symbol", "clippath", "mask",
    "pattern", "lineargradient", "radialgradient", "filter", "feblend",
    "fecolormatrix", "fecomponenttransfer", "fecomposite", "feconvolvematrix",
    "fediffuselighting", "fedisplacementmap", "fedistantlight", "fedropshadow",
    "feflood", "fefunca", "fefuncb", "fefuncg", "fefuncr", "fegaussianblur",
    "feimage", "femerge", "femergenode", "femorphology", "feoffset",
    "fepointlight", "fespecularlighting", "fespotlight", "fetile",
    "feturbulence", "marker", "metadata", "animate", "animatemotion",
    "animatetransform", "mpath", "set", "desc", "view", "switch",
    "foreignobject", "text", "tspan", "textpath", "solidcolor",
    "mprescripts", "none", "mspace",
})
_SELF_CLOSING_SKIP_TAGS = _HTML_VOID_TAGS | _SVG_SELF_CLOSING_TAGS

_SELF_CLOSED_TAG_RE = re.compile(
    r"""<!--[\s\S]*?-->|<([A-Za-z][A-Za-z0-9:-]*)(\s(?:"[^"]*"|'[^']*'|[^"'<>])*?)?\s*/>""",
)

_KOBO_RES = (
    re.compile(r'<script[^>]*src="[^"]*kobo\.js"[^>]*>.*?</script>', re.I | re.S),
    re.compile(r'<style[^>]*id="koboSpanStyle"[^>]*>.*?</style>', re.I | re.S),
    re.compile(r'\s*class="koboSpan"', re.I),
    re.compile(r'\s*id="kobo\.[^"]*"', re.I),
)


def decode_xhtml(raw: bytes | str) -> str:
    """Decode raw EPUB XHTML bytes cleanly, stripping any leading UTF-8 BOM."""
    if isinstance(raw, bytes):
        if raw.startswith(b"\xef\xbb\xbf"):
            return raw[3:].decode("utf-8", errors="replace")
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                return raw.decode("utf-16")
            except UnicodeDecodeError:
                pass
        return raw.decode("utf-8", errors="replace")
    return raw.lstrip("\ufeff") if raw else ""


def _expand_self_closing_non_void(match: re.Match) -> str:
    tag = match.group(1)
    if not tag:
        return match.group(0)
    local_name = tag.split(":")[-1].lower()
    if local_name in _SELF_CLOSING_SKIP_TAGS:
        return match.group(0)
    attrs = (match.group(2) or "").rstrip()
    return f"<{tag}{attrs}></{tag}>"


def pre_parse_clean(html_string: str) -> str:
    """Strip XML prolog / DOCTYPE (incl. internal subsets) / Kobo noise and expand XHTML self-closing tags."""
    if not html_string:
        return ""
    if html_string.startswith("\ufeff"):
        html_string = html_string.lstrip("\ufeff")
    if "<?" in html_string:
        html_string = _XML_DECL_RE.sub("", html_string)
    if "<!" in html_string:
        html_string = _DOCTYPE_RE.sub("", html_string)
    if "/>" in html_string:
        html_string = _SELF_CLOSED_TAG_RE.sub(
            _expand_self_closing_non_void,
            html_string,
        )
    if "kobo" in html_string.lower():
        for pattern in _KOBO_RES:
            html_string = pattern.sub("", html_string)
    return html_string
