"""DOM-first `<ruby>` and CSS fake-ruby normalizer (zero @@...@@ markers).

Handles:
1. Standard interleaved HTML5 ruby: `<ruby>漢<rt>かん</rt>字<rt>じ</rt></ruby>`
2. Tabular HTML5 ruby: `<ruby><rb>漢</rb><rb>字</rb><rt>かん</rt><rt>じ</rt></ruby>`
   (pairs N `<rb>` bases with N `<rt>` readings instead of dropping trailing `<rt>`!)
3. `<rtc>` annotation containers: `<ruby><rb>東</rb><rb>京</rb><rtc><rt>とう</rt><rt>きょう</rt></rtc></ruby>`
4. CSS fake-ruby furigana hacks (`position: relative; white-space: nowrap` + `position: absolute; top: -...`)

Emits clean `<ruby>base<rp>(</rp><rt>reading</rt><rp>)</rp></ruby>` directly in the DOM.
"""
from __future__ import annotations

import html
import re
from typing import List, Optional, Tuple

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from .dom import DeferredDomBatch, get_attr, iter_children

_RUBY_REL_RE = re.compile(r"position\s*:\s*relative", re.I)
_RUBY_ABS_RE = re.compile(r"position\s*:\s*absolute", re.I)
_RUBY_NOWRAP_RE = re.compile(r"white-space\s*:\s*nowrap", re.I)
_RUBY_NEG_TOP_RE = re.compile(r"top\s*:\s*-\s*[\d.]+", re.I)


def _collect_text_excluding(node: Optional[Node], skip_tags: Tuple[str, ...]) -> str:
    if node is None:
        return ""
    skip = set(skip_tags)
    parts: List[str] = []

    def walk(parent: Node) -> None:
        child = parent.child
        while child is not None:
            nxt = child.next
            tag = child.tag
            if tag == "-text":
                parts.append(child.text(strip=False) or "")
            elif tag not in skip:
                walk(child)
            child = nxt

    walk(node)
    return "".join(parts)


def _render_ruby_pair(base: str, reading: str) -> str:
    safe_base = html.escape(base, quote=False)
    safe_rt = html.escape(reading, quote=False)
    return f"<ruby>{safe_base}<rp>(</rp><rt>{safe_rt}</rt><rp>)</rp></ruby>"


def _normalize_single_ruby(ruby: Node) -> Optional[str]:
    """Convert one `<ruby>` element into clean canonical `<ruby>` HTML, or None to keep as-is."""
    direct_children = list(iter_children(ruby, include_text=True))
    direct_tags = [c.tag for c in direct_children if c.tag != "-text"]

    # Case 1: Tabular ruby (<rb>...<rb>...<rt>...<rt>..., no interleaved rt between rbs)
    rb_nodes = [c for c in direct_children if c.tag == "rb"]
    rt_nodes = [c for c in direct_children if c.tag == "rt"]
    rtc_nodes = [c for c in direct_children if c.tag == "rtc"]

    if rb_nodes and rtc_nodes:
        # Pair <rb> with first <rtc>'s <rt> elements when counts align; else combine.
        first_rtc_rts = [c for c in iter_children(rtc_nodes[0]) if c.tag == "rt"]
        if len(first_rtc_rts) == len(rb_nodes):
            parts: List[str] = []
            for rb, rt in zip(rb_nodes, first_rtc_rts):
                base = _collect_text_excluding(rb, ("rt", "rp")).strip()
                reading = (rt.text(separator="", strip=True) or "").strip()
                if base and reading:
                    parts.append(_render_ruby_pair(base, reading))
                elif base:
                    parts.append(html.escape(base, quote=False))
            return "".join(parts) if parts else None

    if len(rb_nodes) >= 2 and len(rt_nodes) >= 2:
        # Check if all <rb> come before all <rt> (tabular layout).
        first_rt_pos = next((idx for idx, t in enumerate(direct_tags) if t == "rt"), -1)
        last_rb_pos = max((idx for idx, t in enumerate(direct_tags) if t == "rb"), default=-1)
        if last_rb_pos < first_rt_pos and len(rb_nodes) == len(rt_nodes):
            parts = []
            for rb, rt in zip(rb_nodes, rt_nodes):
                base = _collect_text_excluding(rb, ("rt", "rp")).strip()
                reading = (rt.text(separator="", strip=True) or "").strip()
                if base and reading:
                    parts.append(_render_ruby_pair(base, reading))
                elif base:
                    parts.append(html.escape(base, quote=False))
            return "".join(parts) if parts else None

    # Case 2: Standard interleaved ruby (<ruby>base<rt>ann</rt>...</ruby>)
    if rt_nodes:
        segments: List[str] = []
        base_buf: List[str] = []
        trailing_rts: List[str] = []
        had_rt = False

        for child in direct_children:
            tag = child.tag
            if tag == "rp":
                continue
            if tag == "rt":
                had_rt = True
                raw_base = "".join(base_buf)
                lead_space = " " if raw_base and raw_base[0].isspace() and segments else ""
                base = raw_base.strip()
                base_buf.clear()
                rt_text = (child.text(separator="", strip=True) or "").strip()
                if base and rt_text:
                    segments.append(lead_space + _render_ruby_pair(base, rt_text))
                elif base:
                    segments.append(lead_space + html.escape(base, quote=False))
                elif rt_text:
                    # Consecutive <rt> with empty base_buf (e.g., partial tabular): keep it!
                    trailing_rts.append(rt_text)
            elif tag == "-text":
                base_buf.append(child.text(strip=False) or "")
            else:
                base_buf.append(_collect_text_excluding(child, ("rt", "rp")))

        if trailing_rts and segments:
            # Merge orphan consecutive <rt> into the previous ruby's <rt> rather than dropping it.
            extra = html.escape("".join(trailing_rts), quote=False)
            segments[-1] = segments[-1].replace("</rt>", f"{extra}</rt>", 1)

        raw_tail = "".join(base_buf)
        if raw_tail.strip():
            lead_space = " " if raw_tail[0].isspace() and segments else ""
            segments.append(lead_space + html.escape(raw_tail.strip(), quote=False))

        if had_rt and segments:
            return "".join(segments)

    # Case 3: Fallback — aggregate all descendant <rt> over remaining base text
    annotation = "".join(
        (rt.text(separator="", strip=True) or "").strip()
        for rt in ruby.css("rt")
    )
    base = _collect_text_excluding(ruby, ("rt", "rp")).strip()
    if base and annotation:
        return _render_ruby_pair(base, annotation)
    return None


def normalize_native_ruby(tree: HTMLParser) -> None:
    """Normalize all native `<ruby>` elements into clean canonical `<ruby>` DOM nodes."""
    batch = DeferredDomBatch()
    for ruby in list(tree.css("ruby")):
        if ruby.parent is None or batch.is_claimed(ruby):
            continue
        replacement = _normalize_single_ruby(ruby)
        if replacement:
            batch.replace(ruby, replacement)
    batch.flush()


def normalize_fake_ruby(tree: HTMLParser) -> None:
    """Convert CSS-positioned fake-ruby `<span>` hacks into real `<ruby>` DOM nodes."""
    batch = DeferredDomBatch()
    for span in list(tree.css("span")):
        if span.parent is None or batch.is_claimed(span):
            continue
        style = get_attr(span, "style")
        if not (_RUBY_REL_RE.search(style) and _RUBY_NOWRAP_RE.search(style)):
            continue
        annotation: Optional[Node] = None
        bases: List[Node] = []
        for child in iter_children(span, include_text=False):
            child_style = get_attr(child, "style")
            if _RUBY_ABS_RE.search(child_style) and _RUBY_NEG_TOP_RE.search(child_style):
                annotation = child
            else:
                bases.append(child)
        if annotation is None or not bases:
            continue
        annotation_text = (annotation.text(separator="", strip=True) or "").strip()
        base_text = "".join(
            (child.text(separator="", strip=True) or "") for child in bases
        ).strip()
        if not annotation_text or not base_text:
            continue
        batch.replace(span, _render_ruby_pair(base_text, annotation_text))
    batch.flush()


def normalize_ruby(tree: HTMLParser) -> None:
    """Run native and CSS fake-ruby normalization in place."""
    normalize_native_ruby(tree)
    normalize_fake_ruby(tree)
