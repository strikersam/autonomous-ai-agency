"""services/seo_tags.py - find HTML start tags in source text without re-serialising it.

The SEO fixer inserts attributes into files that may be templates, so it needs
the exact offsets of each tag and attribute. A ``<tag[^>]*>`` regex ends at the
first ``>``, also inside a quoted value; this scanner follows the HTML rules for
quotes, skips text that is not markup (comments, scripts) and steps over
template expressions such as ``{{ a > b }}``.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterator, Optional, Tuple

_RAW_TEXT_TAGS = {"script", "style", "textarea", "title", "xmp", "iframe", "noembed",
                  "noframes", "plaintext"}
# Bounded, so that a stray "{{" neither swallows the page nor costs quadratic time.
_TEMPLATE_SPAN = (r"\{\{.{0,500}?\}\}|\{%.{0,500}?%\}|<%.{0,500}?%>|<\?.{0,500}?\?>")
_TEMPLATE_SPAN_RE = re.compile(_TEMPLATE_SPAN, re.DOTALL)
_MARKUP_RE = re.compile(rf"<!--|{_TEMPLATE_SPAN}|<([a-z][^\s/>]*)", re.DOTALL | re.IGNORECASE)
_TAG_LIKE_RE = re.compile(r"<[a-z/!]", re.IGNORECASE)
_TEMPLATE_VALUE_RE = re.compile(r"[{}]|<%|<\?|\$[a-z_]|^\s*(?:\[|@(?!/)|__\w+__\s*$)", re.IGNORECASE)
# Attributes that can set any other attribute, so a missing one may not be missing.
_SPREAD_NAMES = {":", "v-bind", "x-bind", "data-bind", "th:attr", "th:attrappend",
                 "th:attrprepend", "data-th-attr"}

_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_LONG_HEX_RE = re.compile(r"\b(?=[a-f]*\d)[0-9a-f]{8,}\b", re.IGNORECASE)
# Camera and app prefixes that are also ordinary words, so only with a number.
_NUMBERED_PREFIX_RE = re.compile(r"(?:sam|signal)[\d\W_]*\d[\d\W_]*", re.IGNORECASE)
# Camera prefixes, stock sites and words that say "a picture" but not of what.
_MEANINGLESS_WORDS = frozenset("""
    img imgp image images dsc dscn dscf pxl mvimg gopr cimg pict hpim mg wa whatsapp vid
    dji fb mvi hdr received
    photo photos foto picture pictures pic pics immagine bild imagen screenshot screen shot
    schermata alle bildschirmfoto um capture écran captura pantalla de
    unsplash pexels pixabay shutterstock istock istockphoto adobestock gettyimages stock
    untitled unnamed download file copy final edited scaled thumb thumbnail min small large
    placeholder spacer blank pixel default temp tmp test at am pm
""".split())


class _UnclearTag(Exception):
    """Where a tag ends cannot be told; *resume* is the first index known to be past the doubt."""

    def __init__(self, resume: int) -> None:
        super().__init__(resume)
        self.resume = resume


@dataclass(frozen=True)
class Attribute:
    """One attribute as written; *name* is lower case, *value* is raw (not unescaped)."""

    name: str
    value: Optional[str]
    quote: str
    start: int
    end: int

    @property
    def templated(self) -> bool:
        """True when the value is (partly) filled in by a template engine."""
        return bool(_TEMPLATE_VALUE_RE.search(self.value or ""))


@dataclass(frozen=True)
class StartTag:
    """A start tag and its offsets in the source text."""

    name: str
    start: int
    end: int
    insert_at: int
    attrs: Tuple[Attribute, ...]
    opaque: bool  # a template or spread may add attributes that are not visible here

    def get(self, name: str) -> Optional[Attribute]:
        """The attribute with exactly this name."""
        return next((a for a in self.attrs if a.name == name), None)

    def mentions(self, name: str, include_data: bool = True) -> bool:
        """True when *name* is set or bound: ``alt``, ``[attr.alt]``, ``:alt``, ``ng-attr-alt``."""
        return any(name in re.split(r"[^a-z0-9]+", a.name) for a in self.attrs
                   if include_data or not a.name.startswith("data-"))


def _template_end(text: str, pos: int, quote: str = "") -> int:
    """End of the template expression at *pos*, or *pos* when there is none.

    An expression with markup in it is unclear when it also holds *quote*, the
    one around the value: ``"{{ "<a>" }}"`` reads like ``"{{"`` and later tags.
    """
    span = _TEMPLATE_SPAN_RE.match(text, pos) if text[pos] in "{<" else None
    if not span:
        return pos
    if quote in span[0] and _TAG_LIKE_RE.search(span[0], 2):
        raise _UnclearTag(span.end())
    return span.end()


def _scan_until(text: str, pos: int, stops: str, quote: str = "") -> int:
    """First index from *pos* holding one of *stops*, stepping over template expressions."""
    while pos < len(text) and text[pos] not in stops:
        pos = max(pos + 1, _template_end(text, pos, quote))
    return pos


def _skip_space(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _parse_attribute(text: str, start: int) -> Attribute:
    """The attribute at *start*."""
    name_end = _scan_until(text, start + 1, " \t\r\n\f/>=")
    name = text[start:name_end].lower()
    pos = _skip_space(text, name_end)
    if text[pos:pos + 1] != "=":
        return Attribute(name, None, "", start, name_end)
    pos = _skip_space(text, pos + 1)
    quote = text[pos:pos + 1]
    if quote in ("'", '"'):
        end = _scan_until(text, pos + 1, quote, quote)
        if end >= len(text):
            raise _UnclearTag(end)
        return Attribute(name, text[pos + 1:end], quote, start, end + 1)
    end = _scan_until(text, pos, " \t\r\n\f>")
    value = text[pos:end]
    if value.startswith("{") and value.count("{") != value.count("}"):
        raise _UnclearTag(end)  # an expression with spaces or ">" in it
    return Attribute(name, value, "", start, end)


def _parse_start_tag(text: str, start: int, name: str) -> StartTag:
    """The tag at *start*; raises _UnclearTag when its end cannot be told for certain."""
    pos = insert_at = start + 1 + len(name)
    attrs = []
    opaque = False
    while pos < len(text):
        if text[pos] == ">":
            return StartTag(name.lower(), start, pos + 1, insert_at, tuple(attrs), opaque)
        if text[pos].isspace() or text[pos] == "/":
            pos += 1
            continue
        template_end = _template_end(text, pos)
        if template_end > pos:
            opaque, pos = True, template_end
            continue
        attr = _parse_attribute(text, pos)
        if re.search("[<\"']", _TEMPLATE_SPAN_RE.sub("", attr.name)):
            raise _UnclearTag(attr.end)  # a quote or the tag is not closed where it should be
        attrs.append(attr)
        opaque = opaque or "{" in attr.name or attr.name.split(".")[0] in _SPREAD_NAMES
        pos = insert_at = attr.end
    raise _UnclearTag(pos)


def iter_start_tags(text: str, name: str) -> Iterator[StartTag]:
    """Every well-formed ``<name ...>`` in *text*, outside comments, raw text and templates."""
    pos = 0
    while pos >= 0 and (m := _MARKUP_RE.search(text, pos)):
        if m[0] == "<!--":
            pos = _after(text, "-->", m.start() + 2)  # "<!-->" is a complete comment
            continue
        if not m[1]:
            pos = m.end()
            continue
        # Every tag is parsed, so that markup inside an attribute is not taken for a tag.
        try:
            tag = _parse_start_tag(text, m.start(), m[1])
        except _UnclearTag as unclear:
            pos = _after(text, ">", unclear.resume)
            continue
        pos = tag.end
        if tag.name == name:
            yield tag
        if tag.name in _RAW_TEXT_TAGS:
            closing = re.compile(rf"</{tag.name}(?=[\s/>])", re.IGNORECASE).search(text, pos)
            if not closing or tag.name == "plaintext":
                return
            pos = closing.end()


def _after(text: str, what: str, pos: int) -> int:
    """Index just past the next *what*, or -1 when there is none."""
    found = text.find(what, pos)
    return found + len(what) if found >= 0 else -1


def alt_from_src(src: str) -> str:
    """Alt text from an image's file name, or "" when the name says nothing.

    ``img/hero-banner_2.jpg`` gives ``Hero banner 2``; ``IMG_2041.jpg``, hashes
    and ``data:`` URIs give "".
    """
    path = html.unescape(src).split("?")[0].split("#")[0]
    if path.endswith("/") or path.strip().lower().startswith("data:"):
        return ""
    stem = PurePosixPath(path).stem
    words = re.sub(r"[-_\s]+", " ", stem).strip()
    hashless = _LONG_HEX_RE.sub(" ", _UUID_RE.sub(" ", stem))
    if _NUMBERED_PREFIX_RE.fullmatch(stem):
        return ""
    if not any(_is_meaningful(w) for w in re.split(r"[\W_]+", hashless)):
        return ""
    return words[:1].upper() + words[1:]


def _is_meaningful(word: str) -> bool:
    core = word.strip("0123456789").lower()
    if not core or any(c.isdigit() for c in core) or core in _MEANINGLESS_WORDS:
        return False
    return len(core) > 1 or core >= "\u2e80"  # one letter says nothing, one CJK character can
