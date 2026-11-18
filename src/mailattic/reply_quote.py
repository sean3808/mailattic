"""Quote an original message's own HTML in a reply (#136).

A reply used to quote the stored ``body_text``: the sender's plain-text
alternative or the flattened HTML, which reads as a text dump in Outlook and
makes the customer's own earlier message look edited. The fix quotes the
original as it arrived (the RFC822 bytes fetched on demand; nothing is stored,
D-20261105-1), with its inline ``cid:`` images.

Sanitising, ``cid:`` collection, and the fail-closed post-condition gate all
share one explicit **render view** (:func:`_build_render_view`):

- Live markup in the HTML document.
- The inner HTML of every downlevel-hidden conditional comment
  (``<!--[if ...]>...<![endif]-->``, whatever the condition), parsed recursively
  as a sub-document.
- Downlevel-revealed conditional sections (``<![if ...]>...<![endif]>``) and
  hybrid conditional comments (``<!--[if ...]><!-->...<!--<![endif]-->`` and the
  ``<!-- -->`` variant), whose body is already live markup and whose markers
  stay byte-identical.
- Ordinary HTML comments (not starting with ``[if``) are outside the render
  view: they are neither sanitised nor scanned for ``cid:``.

Conditional comments whose inner HTML carries no active content are kept
byte-for-byte so Word VML details are not rewritten. ``cid:`` references are
percent-decoded (RFC 2392) before matching against ``Content-ID`` headers.
``cid:`` references in ``<a href>`` / ``<area href>`` are not required to
resolve (if a matching part exists it is still attached, otherwise the link
ships as written); every other ``cid:`` (images, VML, ``background``,
``style``, ``<style>``) must resolve.
CSS (``style`` attributes and ``<style>`` text) is checked as a renderer reads
it: comments removed and escapes decoded, so ``@\\69mport`` counts as
``@import``. The sanitised document becomes the fragment **in place**
(:func:`_to_fragment_in_place`): ``<body>`` turns into a ``<div>`` keeping its
attributes (``<html>`` attributes merge into it, unioning ``class`` and falling
back if any other same-name attribute disagrees; ``<body link/vlink/alink>``
hints are dropped when covered by a live top-level rule setting ``color``,
kept as scoped rules when no colour-setting rule in the render view can compete
with that state, and otherwise fall back), ``<html>`` /
``<head>`` lose only their wrappers, and only the DOCTYPE and ``<title>`` are
dropped, so content outside ``<body>`` is never left behind.
After sanitising and attaching ``cid:`` parts, :func:`verify_quoted_html`
re-parses the final HTML string written into the draft, rebuilds the render
view, and fails closed to stored text if any active content (including
``<form>`` and form controls), unattached required ``cid:``, or unclassifiable
structure (unclosed/nested conditional comments, unknown ``<!`` declarations)
remains.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Literal

from bs4 import (
    BeautifulSoup,
    CData,
    Comment,
    Declaration,
    Doctype,
    ProcessingInstruction,
    Tag,
)

from .parser import _MAIL_POLICY, _detect_and_decode, _without_lone_surrogates

QuoteCategory = Literal["no_html", "temporary", "settings", "permanent", "unquotable"]

QUOTE_NOTICE_BY_CATEGORY: dict[QuoteCategory, str] = {
    "no_html": (
        "the original was plain text, so the quote reads the same as what they sent"
    ),
    "temporary": (
        "the customer will see their earlier mail as flattened text "
        "(lost images, tables as | text); send as is, regenerate the draft "
        "later, or reply from Outlook"
    ),
    "settings": (
        "the customer will see their earlier mail as flattened text; "
        "fix the send settings, then regenerate the draft"
    ),
    "permanent": (
        "the customer will see their earlier mail as flattened text "
        "(lost images, tables as | text); regenerating will not change this"
    ),
    "unquotable": (
        "the customer will see their earlier mail as flattened text; "
        "the original's HTML could not be quoted safely, and regenerating "
        "gives the same result"
    ),
}


def quote_notice_for_category(category: QuoteCategory) -> str:
    """Return the user-facing fallback notice sentence for a reason category."""
    return QUOTE_NOTICE_BY_CATEGORY[category]


class OriginalUnavailable(Exception):
    """The original could not be fetched; the message is the user-facing reason."""

    def __init__(self, reason: str, *, category: QuoteCategory = "temporary") -> None:
        super().__init__(reason)
        self.category: QuoteCategory = category


class _UnclassifiableHtml(Exception):
    """Raised when the render view encounters HTML it cannot safely classify."""


@dataclass(frozen=True, slots=True)
class InlinePart:
    """An inline image (or other part) the quoted HTML references by ``cid:``."""

    content_id: str  # without angle brackets
    maintype: str
    subtype: str
    payload: bytes
    filename: str | None


@dataclass(frozen=True, slots=True)
class QuotableOriginal:
    html_fragment: str
    inline_parts: tuple[InlinePart, ...]
    # ``cid:`` references with no matching part in the original (as written).
    unresolved_cids: tuple[str, ...] = ()
    # Non-None when the fail-closed post-condition gate rejected the quote.
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _ConditionalSubdoc:
    comment: Comment
    prefix: str
    suffix: str
    soup: BeautifulSoup


@dataclass(frozen=True, slots=True)
class _RenderView:
    root: BeautifulSoup
    conditional_subdocs: tuple[_ConditionalSubdoc, ...]

    def documents(self) -> tuple[BeautifulSoup, ...]:
        return (self.root, *(sub.soup for sub in self.conditional_subdocs))


_ACTIVE_TAGS = (
    "meta",
    "script",
    "iframe",
    "frame",
    "frameset",
    "object",
    "embed",
    "applet",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "base",
    "link",
)
# Active tags the reader sees or whose removal/renaming changes layout/selectors:
# the sanitiser leaves them for the gate to refuse (Sean ruling on #136).
_VISIBLE_ACTIVE_TAGS = frozenset({"form", "input", "button", "select", "textarea"})
# Removing an active style drops the sender's layout, so it is refused instead.
_ACTIVE_STYLE_REASON = (
    "original HTML has an active style rule (expression, @import or script URL), "
    "and removing it would change the original's layout"
)
_LINK_ATTRIBUTES = ("href", "xlink:href", "action", "formaction")
_SCRIPT_URL = re.compile(r"^(?:javascript|vbscript)\s*:", re.IGNORECASE)
_DATA_URL = re.compile(r"^data\s*:", re.IGNORECASE)
# What a URL parser drops before reading the scheme (WHATWG URL: leading and
# trailing C0 controls and spaces, and every tab or newline anywhere).
_URL_EDGE = re.compile(r"^[\x00-\x20]+|[\x00-\x20]+$")
_URL_TAB_NEWLINE = re.compile(r"[\t\n\r]")
_ACTIVE_STYLE = re.compile(
    r"expression\s*\(|(?:javascript|vbscript)\s*:|@import\b", re.IGNORECASE
)
_CID_REFERENCE = re.compile(r"cid:([^\"'\s)>]+)", re.IGNORECASE)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_HEX_ESCAPE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?")
_CSS_LINE_CONTINUATION = re.compile(r"\\(?:\r\n|[\n\r\f])")
_CSS_CHAR_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_CSS_CDO_CDC = re.compile(r"<!--|-->")
_CSS_TYPE_SELECTOR = re.compile(r"^([a-z][a-z0-9_-]*)")
# Body attributes that are presentational: carried onto the quote's wrapper.
_BODY_COLOR = re.compile(r"^#?[0-9A-Za-z]{1,32}$")
_BODY_COLOR_STYLE = {"bgcolor": "background-color", "text": "color"}
_BODY_LINK_ATTRS = {"link": "link", "vlink": "visited", "alink": "active"}
# Handled by _rewrite_body_as_div itself (class/style merged, the rest translated).
_BODY_TRANSLATED_ATTRIBUTES = frozenset(
    {"class", "style", "background", *_BODY_COLOR_STYLE, *_BODY_LINK_ATTRS}
)
_QUOTE_BODY_CLASS = "mailattic-quoted-body"
# URL characters left as-is inside url("..."); quotes, parentheses, backslash
# and whitespace are percent-encoded so the value cannot end the CSS string.
_URL_SAFE = ":/?#[]@!$&*+,;=%~-._"


def _css_normalised(text: str) -> str:
    """CSS text as a CSS parser reads it: comments removed, escapes decoded.

    ``@\\69mport`` and ``e\\78pression(`` are ``@import`` and ``expression(`` to
    a renderer, so active-content and ``cid:`` checks run on this form.
    """

    def hex_char(match: re.Match[str]) -> str:
        code = int(match.group(1), 16)
        return chr(code) if 0 < code <= 0x10FFFF else "\ufffd"

    text = _CSS_COMMENT.sub("", text)
    text = _CSS_LINE_CONTINUATION.sub("", text)
    text = _CSS_HEX_ESCAPE.sub(hex_char, text)
    return _CSS_CHAR_ESCAPE.sub(lambda match: match.group(1), text)


def _url_normalised(text: str) -> str:
    """A URL as a browser reads its scheme: ``java&#9;script:`` is ``javascript:``."""
    return _URL_TAB_NEWLINE.sub("", _URL_EDGE.sub("", text))


def _css_is_active(text: str) -> bool:
    # url() values go through the URL parser too, so tabs and newlines inside
    # a scheme (`java\9 script:`) vanish before the browser reads it.
    css = _css_normalised(text)
    return bool(
        _ACTIVE_STYLE.search(css) or _ACTIVE_STYLE.search(_URL_TAB_NEWLINE.sub("", css))
    )


def _cids_in_text(text: str) -> set[str]:
    return {urllib.parse.unquote(cid) for cid in _CID_REFERENCE.findall(text)}


def _css_cids(text: str) -> set[str]:
    return _cids_in_text(_css_normalised(text))


_HIDDEN_COND_RE = re.compile(
    r"^(\[if\b[^\]]*\]>)(.*)(<!\[endif\])$", re.DOTALL | re.IGNORECASE
)
_REVEALED_OPEN_RE = re.compile(r"^\s*\[if\b[^\]]*\]\s*$", re.IGNORECASE)
_REVEALED_CLOSE_RE = re.compile(r"^\s*\[endif\]\s*$", re.IGNORECASE)
_HYBRID_OPEN_RE = re.compile(r"^\s*\[if\b[^\]]*\]>\s*<!(?:--\s*)?$", re.IGNORECASE)
_HYBRID_CLOSE_RE = re.compile(r"^\s*<!\[endif\]\s*$", re.IGNORECASE)
_COND_MARKER_RE = re.compile(r"^\s*\[if\b|<!\[endif\]|\[endif\]", re.IGNORECASE)
_NESTED_COND_RE = re.compile(r"\[if\b|<!\[endif\]|\[endif\]", re.IGNORECASE)
_XML_NAMESPACE_PI = re.compile(r"xml:namespace\s[^<>]*\Z", re.IGNORECASE)
_REVEALED_DECL_PREFIX_RE = re.compile(r"<!\[(?:if\b|endif\])", re.IGNORECASE)


class _UnknownDeclScanner(HTMLParser):
    """Detect unknown ``<!`` declarations and ``<![CDATA[`` sections."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.found: str | None = None

    def parse_bogus_comment(self, i: int, report: int = 1) -> int:
        if self.found is None:
            snippet = self.rawdata[i : i + 24]
            if not _REVEALED_DECL_PREFIX_RE.match(snippet):
                self.found = snippet
        return super().parse_bogus_comment(i, report)

    def unknown_decl(self, data: str) -> None:
        if self.found is None:
            self.found = data[:24]


def _scan_unknown_declarations(html_text: str) -> None:
    scanner = _UnknownDeclScanner()
    scanner.feed(html_text)
    scanner.close()
    if scanner.found is not None:
        raise _UnclassifiableHtml(f"unknown declaration {scanner.found!r}")


def _reject_unsupported_node(node: object) -> None:
    # Outlook's quoted history carries `<?xml:namespace prefix="o" ns="..." />`:
    # an inert namespace declaration, kept as written. Any other PI is unknown.
    if isinstance(node, ProcessingInstruction) and _XML_NAMESPACE_PI.match(node):
        return
    if isinstance(node, (CData, Declaration, ProcessingInstruction)):
        raise _UnclassifiableHtml(f"unsupported {type(node).__name__.lower()}")


def _check_subdoc_nodes(soup: BeautifulSoup) -> None:
    for node in soup.descendants:
        _reject_unsupported_node(node)
        if isinstance(node, Comment) and _COND_MARKER_RE.search(str(node)):
            raise _UnclassifiableHtml("nested conditional comment")


def _build_render_view(html_text: str) -> _RenderView:
    """Parse ``html_text`` into its render view: live markup + conditional comments.

    Ordinary HTML comments (not starting with ``[if``) are excluded.
    Raises :class:`_UnclassifiableHtml` for unclosed or nested conditional
    comments or unknown ``<!`` declarations.
    """
    _scan_unknown_declarations(html_text)
    soup = BeautifulSoup(html_text, "html.parser")
    subdocs: list[_ConditionalSubdoc] = []
    revealed_depth = 0
    for node in soup.descendants:
        _reject_unsupported_node(node)
        if not isinstance(node, Comment):
            continue
        text = str(node)
        hidden = _HIDDEN_COND_RE.match(text)
        if hidden is not None:
            prefix, inner, suffix = hidden.groups()
            if revealed_depth > 0 or _NESTED_COND_RE.search(inner):
                raise _UnclassifiableHtml("nested conditional comment")
            _scan_unknown_declarations(inner)
            inner_soup = BeautifulSoup(inner, "html.parser")
            _check_subdoc_nodes(inner_soup)
            subdocs.append(
                _ConditionalSubdoc(
                    comment=node,
                    prefix=prefix,
                    suffix=suffix,
                    soup=inner_soup,
                )
            )
            continue
        if _REVEALED_OPEN_RE.match(text) or _HYBRID_OPEN_RE.match(text):
            revealed_depth += 1
            if revealed_depth > 1:
                raise _UnclassifiableHtml("nested conditional comment")
            continue
        if _REVEALED_CLOSE_RE.match(text) or _HYBRID_CLOSE_RE.match(text):
            revealed_depth -= 1
            if revealed_depth < 0:
                raise _UnclassifiableHtml("unmatched conditional comment endif")
            continue
        if _COND_MARKER_RE.search(text):
            raise _UnclassifiableHtml("unclosed conditional comment")
    if revealed_depth != 0:
        raise _UnclassifiableHtml("unclosed conditional comment")
    return _RenderView(root=soup, conditional_subdocs=tuple(subdocs))


def quotable_original_from_rfc822(rfc822: bytes) -> QuotableOriginal | None:
    """Return the original's sanitised HTML body and its referenced inline parts.

    ``None`` when the original has no HTML body (a plain-text original already
    reads the same as the stored text).
    """
    message = BytesParser(policy=_MAIL_POLICY).parsebytes(rfc822)
    if not isinstance(message, EmailMessage):
        return None
    html_part = message.get_body(preferencelist=("html",))
    if html_part is None:
        return None
    raw = html_part.get_payload(decode=True)
    if not isinstance(raw, bytes):
        return None
    # Same decoding as ingest, so mislabelled Big5 and friends read correctly.
    source_html = _without_lone_surrogates(
        _detect_and_decode(raw, html_part.get_content_charset())
    )
    fragment, required_cids, optional_cids, fragment_rejection = _sanitised_fragment(
        source_html
    )
    inline_parts = _referenced_inline_parts(message, required_cids | optional_cids)
    attached_images = {
        part.content_id.casefold() for part in inline_parts if part.maintype == "image"
    }
    rejection = verify_quoted_html(fragment, attached_images) or fragment_rejection
    unresolved = tuple(
        sorted(cid for cid in required_cids if cid.casefold() not in attached_images)
    )
    return QuotableOriginal(
        html_fragment=fragment,
        inline_parts=inline_parts,
        unresolved_cids=unresolved,
        rejection_reason=rejection,
    )


def _is_link_href(tag_name: str, attr_name: str) -> bool:
    return attr_name == "href" and tag_name in ("a", "area")


def _inspect_soup(
    soup: BeautifulSoup, *, remove_active: bool
) -> tuple[bool, set[str], set[str], str | None]:
    """Scan ``soup`` for active content and ``cid:`` references.

    Returns ``(changed, required_cids, optional_cids, violation)``. ``cid:``
    values on ``<a href>`` / ``<area href>`` are optional (attached when present,
    never required to resolve); every other ``cid:`` is required. When
    ``remove_active`` is true, active content the reader cannot see is stripped
    in place; content whose removal would change what the reader sees (form
    controls, active styles) is left for the gate. Otherwise the first
    active-content violation is returned.
    """
    changed = False
    if remove_active:
        for tag in soup.find_all(_ACTIVE_TAGS):
            tag_name = tag.name.casefold()
            # Already gone with an active ancestor (e.g. a form inside <object>).
            if tag.decomposed or tag_name in _VISIBLE_ACTIVE_TAGS:
                continue
            tag.decompose()
            changed = True
    required_cids: set[str] = set()
    optional_cids: set[str] = set()

    def violation(reason: str) -> tuple[bool, set[str], set[str], str]:
        return changed, required_cids, optional_cids, reason

    for tag in soup.find_all(True):
        tag_name = tag.name.casefold()
        if not remove_active and tag_name == "form":
            return violation(
                "original HTML has a <form>, "
                "and changing it would change the original's layout"
            )
        if not remove_active and tag_name in _VISIBLE_ACTIVE_TAGS:
            return violation(
                f"original HTML has a form control <{tag.name}>, "
                "and removing it would change what the customer sent"
            )
        if not remove_active and tag_name in _ACTIVE_TAGS:
            return violation(f"original HTML retained active tag <{tag.name}>")
        for name in list(tag.attrs):
            attr_name = name.casefold()
            value = tag.attrs[name]
            if _is_active_attribute(attr_name, value):
                if attr_name == "style":
                    if not remove_active:
                        return violation(_ACTIVE_STYLE_REASON)
                    continue
                if not remove_active:
                    return violation(f"original HTML retained active attribute {name}")
                del tag.attrs[name]
                changed = True
            else:
                cids = _extract_cids_from_attr(value)
                if attr_name == "style":
                    for text in _attr_strings(value):
                        cids |= _css_cids(text)
                if _is_link_href(tag_name, attr_name):
                    optional_cids.update(cids)
                else:
                    required_cids.update(cids)
        if tag_name == "style":
            style_text = tag.get_text()
            if _css_is_active(style_text):
                if not remove_active:
                    return violation(_ACTIVE_STYLE_REASON)
            elif style_text:
                required_cids.update(_css_cids(style_text))
    return changed, required_cids, optional_cids, None


def _sanitise_soup(soup: BeautifulSoup) -> tuple[bool, set[str], set[str]]:
    """Remove active content from ``soup`` and collect ``cid:`` references."""
    changed, required_cids, optional_cids, _ = _inspect_soup(soup, remove_active=True)
    return changed, required_cids, optional_cids


def _sanitised_fragment(
    source_html: str,
) -> tuple[str, set[str], set[str], str | None]:
    """The quotable HTML, required/optional ``cid:`` ids, and any fallback reason.

    Uses :func:`_build_render_view` so sanitising and ``cid:`` collection share
    the exact same view of live markup and conditional comments.
    """
    try:
        view = _build_render_view(source_html)
    except _UnclassifiableHtml:
        return source_html, set(), set(), None

    _, required_cids, optional_cids = _sanitise_soup(view.root)
    for subdoc in view.conditional_subdocs:
        if subdoc.comment.decomposed:
            # Went with an active ancestor (e.g. inside <object>): not quoted.
            continue
        sub_changed, sub_required, sub_optional = _sanitise_soup(subdoc.soup)
        required_cids.update(sub_required)
        optional_cids.update(sub_optional)
        if sub_changed:
            subdoc.comment.replace_with(
                Comment(f"{subdoc.prefix}{subdoc.soup}{subdoc.suffix}")
            )

    rejection = _to_fragment_in_place(view)
    return str(view.root), required_cids, optional_cids, rejection


def _attr_compare_key(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " ".join(item.strip() for item in value if isinstance(item, str)).strip()
    return ""


def _merge_html_attrs_into_body(html_tag: Tag, body: Tag) -> str | None:
    """Merge ``<html>`` attributes into ``<body>``, rejecting conflicting values."""
    for name, html_val in html_tag.attrs.items():
        if name.casefold() == "class":
            body_classes = _attr_strings(body.get("class"))
            seen = set(body_classes)
            merged = list(body_classes)
            for cls in _attr_strings(html_val):
                if cls not in seen:
                    merged.append(cls)
                    seen.add(cls)
            if merged:
                body.attrs["class"] = merged
            continue
        if name not in body.attrs:
            body.attrs[name] = html_val
            continue
        if _attr_compare_key(html_val) != _attr_compare_key(body.attrs[name]):
            return (
                f"original's <html> and <body> both set {name}, "
                "and the quote cannot keep both"
            )
    return None


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split ``text`` on ``sep`` outside quotes, parentheses, and brackets."""
    parts: list[str] = []
    start = 0
    quote: str | None = None
    paren = 0
    bracket = 0
    for i, ch in enumerate(text):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]" and bracket > 0:
            bracket -= 1
        elif ch == sep and paren == 0 and bracket == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _matching_brace(text: str, open_idx: int) -> int:
    """Return the index of the '}' matching '{' at ``open_idx``, or ``len(text)``."""
    depth = 1
    quote: str | None = None
    i = open_idx + 1
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return i - 1 if depth == 0 else n


def _block_sets_color(block_body: str) -> bool:
    """Return True if any top-level declaration in ``block_body`` sets ``color``."""
    top_chars: list[str] = []
    quote: str | None = None
    i = 0
    n = len(block_body)
    while i < n:
        ch = block_body[i]
        if quote is not None:
            top_chars.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            top_chars.append(ch)
            i += 1
        elif ch == "{":
            i = _matching_brace(block_body, i) + 1
        else:
            top_chars.append(ch)
            i += 1
    for decl in _split_top_level("".join(top_chars), ";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        if prop.strip().casefold() == "color" and val.strip():
            return True
    return False


def _iter_css_rules(
    css: str, *, include_nested_at_rules: bool
) -> Iterable[tuple[str, str]]:
    """Yield ``(prelude, block_body)`` for style rules in ``css``."""
    n = len(css)
    i = 0
    prelude_start = 0
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote is not None:
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch == ";":
            prelude_start = i + 1
            i += 1
            continue
        if ch == "{":
            prelude = css[prelude_start:i]
            block_end = _matching_brace(css, i)
            block_body = css[i + 1 : block_end]
            if prelude.lstrip().startswith("@"):
                if include_nested_at_rules:
                    yield from _iter_css_rules(block_body, include_nested_at_rules=True)
            else:
                yield prelude, block_body
            i = block_end + 1
            prelude_start = i
            continue
        i += 1


def _subject_compound(selector: str) -> str:
    """Return the subject compound after the last combinator outside []/()."""
    quote: str | None = None
    paren = 0
    bracket = 0
    last_sep_end = 0
    for i, ch in enumerate(selector):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]" and bracket > 0:
            bracket -= 1
        elif paren == 0 and bracket == 0 and (ch.isspace() or ch in ">+~"):
            last_sep_end = i + 1
    return selector[last_sep_end:].strip()


def _has_top_level_pseudo(subject: str, target_pseudo: str) -> bool:
    """Return True if ``target_pseudo`` appears on ``subject`` outside []/()."""
    quote: str | None = None
    paren = 0
    bracket = 0
    plen = len(target_pseudo)
    n = len(subject)
    for i, ch in enumerate(subject):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]" and bracket > 0:
            bracket -= 1
        elif paren == 0 and bracket == 0 and subject.startswith(target_pseudo, i):
            if i > 0 and subject[i - 1] == ":":
                continue
            after = i + plen
            if after < n and (subject[after].isalnum() or subject[after] in "_-"):
                continue
            return True
    return False


def _selector_could_compete(selector: str, pseudo: str) -> bool:
    """Return True if ``selector`` could compete with a body ``pseudo`` hint."""
    subject = _subject_compound(selector).casefold()
    if not subject:
        return False
    if (m := _CSS_TYPE_SELECTOR.match(subject)) and m.group(1) != "a":
        return False
    if pseudo == "link" and _has_top_level_pseudo(subject, ":visited"):
        return False
    return not (pseudo == "visited" and _has_top_level_pseudo(subject, ":link"))


def _analyse_link_stylesheets(
    view: _RenderView,
) -> tuple[set[str], list[str]]:
    """Return ``(covered_pseudos, competing_color_selectors)`` across ``view``."""
    covered: set[str] = set()
    color_selectors: list[str] = []
    docs: list[tuple[BeautifulSoup, bool]] = [(view.root, True)]
    for sub in view.conditional_subdocs:
        if not sub.comment.decomposed:
            docs.append((sub.soup, False))

    for doc, is_live in docs:
        for style_tag in doc.find_all("style"):
            css = _CSS_CDO_CDC.sub(" ", _css_normalised(style_tag.get_text()))
            if is_live:
                for prelude, block_body in _iter_css_rules(
                    css, include_nested_at_rules=False
                ):
                    if not _block_sets_color(block_body):
                        continue
                    selectors = {
                        sel.strip().casefold() for sel in _split_top_level(prelude, ",")
                    }
                    for pseudo in ("link", "visited", "active"):
                        targets = {
                            "a",
                            f"a:{pseudo}",
                            f":{pseudo}",
                            "a:any-link",
                            ":any-link",
                        }
                        if selectors & targets:
                            covered.add(pseudo)
            for prelude, block_body in _iter_css_rules(
                css, include_nested_at_rules=True
            ):
                if _block_sets_color(block_body):
                    color_selectors.extend(
                        sel.strip() for sel in _split_top_level(prelude, ",")
                    )
    return covered, color_selectors


def _to_fragment_in_place(view: _RenderView) -> str | None:
    """Turn the sanitised document into an embeddable fragment, in place (#136).

    Nothing is picked out of the document, so nothing is left behind: content
    before ``<body>``, after ``</body>`` or after ``</html>`` stays where it
    was, in order. Only a closed list is dropped: the DOCTYPE and the
    document ``<title>`` (plus what the sanitiser already removed). ``<head>``
    loses its wrapper and keeps its ``<style>`` and conditional comments in
    place. ``<body>`` becomes a ``<div>`` (:func:`_rewrite_body_as_div`), and
    ``<html>`` merges its attributes into it (or becomes a ``<div>`` itself
    when there is no body). Returns a fallback reason if merging or link
    cascade handling cannot preserve the original's rendering.
    """
    root = view.root
    for node in list(root.descendants):
        if isinstance(node, Doctype):
            node.extract()
    for title in root.find_all("title"):
        if title.find_parent("svg") is None:
            title.decompose()
    for head in root.find_all("head"):
        head.unwrap()
    bodies = root.find_all("body")
    for html_tag in root.find_all("html"):
        if bodies:
            for body in bodies:
                if reason := _merge_html_attrs_into_body(html_tag, body):
                    return reason
            html_tag.unwrap()
        else:
            html_tag.name = "div"
    covered_pseudos, color_selectors = _analyse_link_stylesheets(view)
    for body in bodies:
        if reason := _rewrite_body_as_div(
            root,
            body,
            covered_pseudos=covered_pseudos,
            color_selectors=color_selectors,
        ):
            return reason
    return None


def _rewrite_body_as_div(
    root: BeautifulSoup,
    body: Tag,
    *,
    covered_pseudos: set[str],
    color_selectors: list[str],
) -> str | None:
    """The ``<body>`` becomes the quote's ``<div>``, keeping its presentation.

    Every attribute the sanitiser left on ``<body>`` (``id``, ``class``,
    ``lang``, ``style``, ...) stays as written, so the original's styles that
    target it still apply. The presentational body-only attributes have no
    meaning on a ``<div>`` and are translated instead: ``bgcolor`` / ``text``
    / ``background`` become the equivalent CSS; ``link`` / ``vlink`` /
    ``alink`` are dropped when covered by a live top-level rule setting
    ``color``, kept as scoped link-colour rules when no colour-setting rule
    in the render view can compete with that state, and otherwise trigger
    fallback; values that are not plain colours are dropped rather than
    written into CSS. A stylesheet rule that targets the ``body`` element by
    name no longer matches the quote (it is a ``<div>`` inside the reply's
    own body); that is accepted.
    """

    def text_of(name: str) -> str:
        value = body.get(name)
        return value.strip() if isinstance(value, str) else ""

    def color_of(name: str) -> str:
        value = text_of(name)
        return value if _BODY_COLOR.match(value) else ""

    declarations = [
        f"{prop}:{color}"
        for name, prop in _BODY_COLOR_STYLE.items()
        if (color := color_of(name))
    ]
    if background := text_of("background"):
        url = urllib.parse.quote(background, safe=_URL_SAFE)
        declarations.append(f'background-image:url("{url}")')
    if body_style := text_of("style"):
        declarations.append(body_style)
    link_hints = [
        (pseudo, color)
        for name, pseudo in _BODY_LINK_ATTRS.items()
        if (color := color_of(name))
    ]
    rules: list[str] = []
    for pseudo, color in link_hints:
        if pseudo in covered_pseudos:
            continue
        if any(_selector_could_compete(sel, pseudo) for sel in color_selectors):
            return (
                "original's link colours depend on its stylesheet, "
                "and the quote cannot reproduce that order"
            )
        rules.append(f".{_QUOTE_BODY_CLASS} a:{pseudo}{{color:{color}}}")
    classes = _attr_strings(body.get("class")) + ([_QUOTE_BODY_CLASS] if rules else [])
    attrs: dict[str, str | list[str]] = {}
    if classes:
        attrs["class"] = classes
    for name, value in body.attrs.items():
        if name.casefold() not in _BODY_TRANSLATED_ATTRIBUTES:
            attrs[name] = value
    if declarations:
        attrs["style"] = ";".join(declarations)
    body.name = "div"
    body.attrs = attrs
    if rules:
        link_rules = root.new_tag("style")
        link_rules.string = " ".join(rules)
        body.insert_before(link_rules)
    return None


def verify_quoted_html(html_text: str, attached_cids: Iterable[str]) -> str | None:
    """Fail-closed post-condition gate on the final HTML written into a draft.

    Re-parses ``html_text``, builds the render view, and returns ``None`` only
    when (a) no active content appears anywhere in the render view and (b)
    every required ``cid:`` in the render view maps to an attached image part.
    Otherwise returns a user-facing rejection reason.
    """
    try:
        view = _build_render_view(html_text)
    except _UnclassifiableHtml as exc:
        return f"original HTML has unsupported structure: {exc}"

    cids_in_view: set[str] = set()
    for doc in view.documents():
        _, doc_required_cids, _, violation = _inspect_soup(doc, remove_active=False)
        if violation is not None:
            return violation
        cids_in_view.update(doc_required_cids)

    attached_folded = {cid.casefold() for cid in attached_cids}
    missing = sorted(
        cid for cid in cids_in_view if cid.casefold() not in attached_folded
    )
    if missing:
        return (
            "original references inline images missing from the message: "
            + ", ".join(missing)
        )
    return None


def _attr_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _extract_cids_from_attr(value: object) -> set[str]:
    cids: set[str] = set()
    for text in _attr_strings(value):
        cids.update(_cids_in_text(text))
    return cids


def _is_active_attribute(name: str, value: object) -> bool:
    """An event handler, or a value that runs script when followed or styled.

    Script URLs are refused in every attribute, not a list of URL attributes,
    so SVG animation targets and unknown attributes cannot carry one. A link
    may not open a ``data:`` document; images may still use ``data:``.
    """
    if name.startswith("on"):
        return True
    for text in _attr_strings(value):
        url = _url_normalised(text)
        if _SCRIPT_URL.match(url):
            return True
        if name in _LINK_ATTRIBUTES and _DATA_URL.match(url):
            return True
        if name == "style" and _css_is_active(text):
            return True
    return False


def _referenced_inline_parts(
    message: EmailMessage, referenced_cids: set[str]
) -> tuple[InlinePart, ...]:
    referenced = {cid.casefold() for cid in referenced_cids}
    if not referenced:
        return ()
    found: dict[str, InlinePart] = {}
    ambiguous: set[str] = set()
    for part in message.walk():
        if part.is_multipart():
            continue
        raw_cid = part.get("Content-ID")
        if not raw_cid:
            continue
        cid = str(raw_cid).strip().strip("<>").strip()
        key = cid.casefold()
        if key not in referenced:
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        candidate = InlinePart(
            content_id=cid,
            maintype=part.get_content_maintype(),
            subtype=part.get_content_subtype(),
            payload=payload,
            filename=part.get_filename(),
        )
        earlier = found.setdefault(key, candidate)
        if (earlier.maintype, earlier.subtype, earlier.payload) != (
            candidate.maintype,
            candidate.subtype,
            candidate.payload,
        ):
            ambiguous.add(key)
    # Two different parts under one Content-ID: which one the sender's client
    # showed is unknowable, so neither is attached and the cid stays unresolved.
    return tuple(part for key, part in found.items() if key not in ambiguous)
