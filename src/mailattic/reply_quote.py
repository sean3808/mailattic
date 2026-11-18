"""Quote an original message's own HTML in a reply (#136, Route 4).

A reply used to quote the stored ``body_text``: the sender's plain-text
alternative or the flattened HTML, which reads as a text dump in Outlook and
makes the customer's own earlier message look edited. When the original can be
fetched on demand (RFC822 bytes; nothing is stored, D-20261105-1), the reply
quotes the original's HTML best effort with its inline ``cid:`` images.

Visual differences from the original (colours, spacing, stylesheet selectors
matching the renamed wrapper ``<div>``s, link colours) are accepted and never
trigger a fallback to stored text. Fallback remains only when the original HTML
cannot be obtained (unavailable, plain-text only) or when the safety gate
cannot classify the HTML structure.

Sanitising, ``cid:`` collection, and the fail-closed safety gate all share one
explicit **render view** (:func:`_build_render_view`):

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

Active content is removed during sanitising: script/frame/embed/param/meta/
base/link tags, form controls (``<input>``, ``<button>``, ``<select>``,
``<textarea>``), every ``<style>`` block, ``on*`` event attributes, script URLs,
link ``data:`` URLs, and ``style`` attributes carrying active CSS
(``expression(``, ``@import``, script URLs) or ``position:fixed``. ``<form>``,
``<object>`` and ``<applet>`` are unwrapped so the text the reader sees stays.
``<style>`` blocks go because they reach the whole draft (our reply included)
and because html.parser reads their text as raw text while a browser reads
markup inside ``<svg>``/``<math>``; the quote loses the original's class-based
styling, an accepted visual difference. Conditional comments whose inner HTML
carries no active content are kept byte-for-byte so Word VML details are not
rewritten.

``cid:`` references are collected from resource attributes only (``src``,
``srcset`` candidates, ``background``, ``href`` and the like, plus ``style``
``url()``), percent-decoded (RFC 2392) and matched after WHATWG
tab/newline/edge-control stripping. Only ``image/*`` parts other than
``image/svg+xml`` are attached; missing, ambiguous, or non-image ``cid:``
references are left as written with no fallback.

The sanitised document becomes the fragment **in place**
(:func:`_to_fragment_in_place`): ``<html>`` and ``<body>`` each turn into a
``<div>`` in place (nested, keeping their own attributes; ``<body>`` translates
``bgcolor`` / ``text`` / ``background`` to inline style best effort and drops
``link`` / ``vlink`` / ``alink``), ``<head>`` loses only its wrapper, and
DOCTYPE and ``<title>`` are dropped.

After sanitising, :func:`verify_quoted_html` re-parses the final HTML string
written into the draft, rebuilds the render view, and fails closed to stored
text if any active content or unclassifiable structure (unclosed/nested
conditional comments, unknown ``<!`` declarations) remains.
"""

from __future__ import annotations

import re
import urllib.parse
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
    # Non-None when the fail-closed safety gate rejected the quote.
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
    "param",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "base",
    "link",
    # A <style> block reaches the whole draft, our reply included (an original
    # `table{display:none}` hides a quoted price table), and its text is raw
    # text to html.parser but markup inside <svg>/<math> to a browser
    # (`<svg><style><script>` survives as text here and runs there).
    "style",
)
# Unwrapped rather than removed: their children are what the reader sees
# (a form's text, an <object>'s fallback content).
_UNWRAP_TAGS = frozenset({"form", "object", "applet"})
# Attributes that load a resource; a ``cid:`` anywhere else (title, alt, data-*)
# is text, not a reference, and must not pull a part into the draft.
_RESOURCE_ATTRIBUTES = frozenset(
    {
        "src",
        "srcset",
        "background",
        "poster",
        "href",
        "xlink:href",
        "o:href",
        "lowsrc",
        "dynsrc",
        "data",
    }
)
_ASCII_WS = " \t\n\r\f"
_ASCII_LOWER_TRANS = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)


def _ascii_lower(text: str) -> str:
    return text.translate(_ASCII_LOWER_TRANS)


def _ascii_strip(text: str) -> str:
    return text.strip(_ASCII_WS)


_LINK_ATTRIBUTES = ("href", "xlink:href", "action", "formaction")
_SCRIPT_URL = re.compile(r"^(?:javascript|vbscript)[ \t\n\r\f]*:", re.ASCII)
_DATA_URL = re.compile(r"^data[ \t\n\r\f]*:", re.ASCII)
# What a URL parser drops before reading the scheme (WHATWG URL: leading and
# trailing C0 controls and spaces, and every tab or newline anywhere).
_URL_EDGE = re.compile(r"^[\x00-\x20]+|[\x00-\x20]+$")
_URL_TAB_NEWLINE = re.compile(r"[\t\n\r]")
_ACTIVE_STYLE = re.compile(
    r"expression[ \t\n\r\f]*\(|(?:javascript|vbscript)[ \t\n\r\f]*:"
    r"|@import(?![A-Za-z0-9_-])"
    # Not script, but a fixed box escapes the quote and can cover our reply.
    r"|position[ \t\n\r\f]*:[ \t\n\r\f]*fixed",
    re.ASCII,
)
_CSS_HEX_ESCAPE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?")
_CSS_LINE_CONTINUATION = re.compile(r"\\(?:\r\n|[\n\r\f])")
_CSS_CHAR_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_ATTR_CID_REFERENCE = re.compile(r"[Cc][Ii][Dd]:([^ \t\n\r\f]+)")
_CSS_URL_TOKEN = re.compile(
    r"""[Uu][Rr][Ll]\([ \t\n\r\f]*(?:"([^"]*)"|'([^']*)'|([^)]*))[ \t\n\r\f]*\)"""
)
_SAFE_HTML_COLOR = re.compile(r"^(?:#[0-9a-fA-F]{3,8}|[A-Za-z]+)$")
# Body attributes that are presentational: carried onto the quote's wrapper.
_BODY_COLOR_STYLE = {"bgcolor": "background-color", "text": "color"}
_BODY_LINK_ATTRS = frozenset({"link", "vlink", "alink"})
# Handled by _rewrite_body_as_div (style merged, colour/bg translated, links dropped).
_BODY_TRANSLATED_ATTRIBUTES = frozenset(
    {"style", "background", *_BODY_COLOR_STYLE, *_BODY_LINK_ATTRS}
)
# URL characters left as-is inside url("..."); quotes, parentheses, backslash
# and whitespace are percent-encoded so the value cannot end the CSS string.
_URL_SAFE = ":/?#[]@!$&*+,;=%~-._"


def _strip_css_comments_preserving_strings(text: str) -> str:
    """Strip ``/* ... */`` comments outside quoted strings."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                if i + 1 < n:
                    out.append(text[i : i + 2])
                    i += 2
                    continue
                out.append(ch)
                i += 1
                continue
            out.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ('"', "'"):
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _css_normalised(text: str) -> str:
    """CSS text as a CSS parser reads it: comments removed, escapes decoded.

    ``@\\69mport`` and ``e\\78pression(`` are ``@import`` and ``expression(`` to
    a renderer, so active-content and ``cid:`` checks run on this form.
    """

    def hex_char(match: re.Match[str]) -> str:
        code = int(match.group(1), 16)
        return chr(code) if 0 < code <= 0x10FFFF else "\ufffd"

    text = _strip_css_comments_preserving_strings(text)
    text = _CSS_LINE_CONTINUATION.sub("", text)
    text = _CSS_HEX_ESCAPE.sub(hex_char, text)
    return _CSS_CHAR_ESCAPE.sub(lambda match: match.group(1), text)


def _url_normalised(text: str) -> str:
    """A URL as a browser reads its scheme: ``java&#9;script:`` is ``javascript:``."""
    return _URL_TAB_NEWLINE.sub("", _URL_EDGE.sub("", text))


def _css_is_active(text: str) -> bool:
    # url() values go through the URL parser too, so tabs and newlines inside
    # a scheme (`java\9 script:`) vanish before the browser reads it.
    css = _ascii_lower(_css_normalised(text))
    return bool(
        _ACTIVE_STYLE.search(css) or _ACTIVE_STYLE.search(_URL_TAB_NEWLINE.sub("", css))
    )


def _attr_cids(text: str) -> set[str]:
    return {
        urllib.parse.unquote(raw_id)
        for raw_id in _ATTR_CID_REFERENCE.findall(_url_normalised(text))
    }


def _srcset_urls(text: str) -> list[str]:
    """Candidate URLs of a ``srcset`` (HTML: a URL run ends at whitespace, and
    trailing commas on it end the candidate; descriptors run to the next comma)."""
    urls: list[str] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and (text[i] in _ASCII_WS or text[i] == ","):
            i += 1
        start = i
        while i < n and text[i] not in _ASCII_WS:
            i += 1
        url = text[start:i]
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            while i < n and text[i] != ",":
                i += 1
        if url:
            urls.append(url)
    return urls


def _css_cids(text: str) -> set[str]:
    css = _url_normalised(_css_normalised(text))
    ids: set[str] = set()
    for match in _CSS_URL_TOKEN.finditer(css):
        inner = _ascii_strip(next(g for g in match.groups() if g is not None))
        if _ascii_lower(inner[:4]) != "cid:":
            continue
        raw_id = inner[4:]
        if raw_id:
            ids.add(urllib.parse.unquote(raw_id))
    return ids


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
    fragment, referenced_cids = _sanitised_fragment(source_html)
    inline_parts = _referenced_inline_parts(message, referenced_cids)
    rejection = verify_quoted_html(fragment)
    return QuotableOriginal(
        html_fragment=fragment,
        inline_parts=inline_parts,
        rejection_reason=rejection,
    )


def _inspect_soup(
    soup: BeautifulSoup, *, remove_active: bool
) -> tuple[bool, set[str], str | None]:
    """Scan ``soup`` for active content and ``cid:`` references.

    Returns ``(changed, referenced_cids, violation)``. When ``remove_active`` is
    true, active tags/controls/attributes/styles are stripped in place and
    ``<form>`` tags are unwrapped to preserve visible text. Otherwise the first
    active-content violation is returned.
    """
    changed = False
    if remove_active:
        for tag in soup.find_all(_ACTIVE_TAGS):
            if tag.decomposed or tag.name.casefold() in _UNWRAP_TAGS:
                continue
            tag.decompose()
            changed = True
        for wrapper in soup.find_all(list(_UNWRAP_TAGS)):
            if not wrapper.decomposed:
                wrapper.unwrap()
                changed = True
    referenced_cids: set[str] = set()

    def violation(reason: str) -> tuple[bool, set[str], str]:
        return changed, referenced_cids, reason

    for tag in soup.find_all(True):
        if tag.decomposed:
            continue
        tag_name = tag.name.casefold()
        if not remove_active and tag_name in _ACTIVE_TAGS:
            return violation(f"original HTML retained active tag <{tag.name}>")
        for name in list(tag.attrs):
            attr_name = name.casefold()
            value = tag.attrs[name]
            if _is_active_attribute(attr_name, value):
                if not remove_active:
                    return violation(f"original HTML retained active attribute {name}")
                del tag.attrs[name]
                changed = True
            elif attr_name == "style":
                for text in _attr_strings(value):
                    referenced_cids.update(_css_cids(text))
            elif attr_name == "srcset":
                for text in _attr_strings(value):
                    for url in _srcset_urls(text):
                        referenced_cids.update(_attr_cids(url))
            elif attr_name in _RESOURCE_ATTRIBUTES:
                referenced_cids.update(_extract_cids_from_attr(value))
    return changed, referenced_cids, None


def _sanitise_soup(soup: BeautifulSoup) -> tuple[bool, set[str]]:
    """Remove active content from ``soup`` and collect ``cid:`` references."""
    changed, referenced_cids, _ = _inspect_soup(soup, remove_active=True)
    return changed, referenced_cids


def _sanitised_fragment(source_html: str) -> tuple[str, set[str]]:
    """The quotable HTML and referenced ``cid:`` ids.

    Uses :func:`_build_render_view` so sanitising and ``cid:`` collection share
    the exact same view of live markup and conditional comments.
    """
    try:
        view = _build_render_view(source_html)
    except _UnclassifiableHtml:
        return source_html, set()

    _, referenced_cids = _sanitise_soup(view.root)
    for subdoc in view.conditional_subdocs:
        if subdoc.comment.decomposed:
            # Went with an active ancestor (e.g. inside <object>): not quoted.
            continue
        sub_changed, sub_cids = _sanitise_soup(subdoc.soup)
        referenced_cids.update(sub_cids)
        if sub_changed:
            subdoc.comment.replace_with(
                Comment(f"{subdoc.prefix}{subdoc.soup}{subdoc.suffix}")
            )

    _to_fragment_in_place(view)
    return str(view.root), referenced_cids


def _to_fragment_in_place(view: _RenderView) -> None:
    """Turn the sanitised document into an embeddable fragment, in place (#136).

    Drops DOCTYPE and document ``<title>``, unwraps ``<head>``, and converts
    ``<html>`` and ``<body>`` to ``<div>`` in place.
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
    for html_tag in root.find_all("html"):
        html_tag.name = "div"
    for body in root.find_all("body"):
        _rewrite_body_as_div(body)


def _rewrite_body_as_div(body: Tag) -> None:
    """Turn ``<body>`` into a ``<div>`` in place, translating presentation best effort.

    ``bgcolor`` / ``text`` (when safe colour tokens) and ``background`` become
    inline CSS; ``link`` / ``vlink`` / ``alink`` are dropped.
    """

    def text_of(name: str) -> str:
        value = body.get(name)
        return _ascii_strip(value) if isinstance(value, str) else ""

    declarations: list[str] = []
    for name, prop in _BODY_COLOR_STYLE.items():
        color = text_of(name)
        if color and _SAFE_HTML_COLOR.fullmatch(color):
            declarations.append(f"{prop}:{color}")
    if background := text_of("background"):
        url = urllib.parse.quote(background, safe=_URL_SAFE)
        declarations.append(f'background-image:url("{url}")')
    if body_style := text_of("style"):
        declarations.append(body_style)
    attrs: dict[str, str | list[str]] = {}
    for name, value in body.attrs.items():
        if name.casefold() not in _BODY_TRANSLATED_ATTRIBUTES:
            attrs[name] = value
    if declarations:
        attrs["style"] = ";".join(declarations)
    body.name = "div"
    body.attrs = attrs


def verify_quoted_html(html_text: str) -> str | None:
    """Fail-closed safety post-condition gate on the final HTML written into a draft.

    Re-parses ``html_text``, builds the render view, and returns ``None`` only
    when no active content appears anywhere in the render view and the HTML
    structure can be classified. Otherwise returns a user-facing rejection
    reason.
    """
    try:
        view = _build_render_view(html_text)
    except _UnclassifiableHtml as exc:
        return f"original HTML has unsupported structure: {exc}"

    for doc in view.documents():
        _, _, violation = _inspect_soup(doc, remove_active=False)
        if violation is not None:
            return violation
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
        cids.update(_attr_cids(text))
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
        url = _ascii_lower(_url_normalised(text))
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
        maintype = _ascii_lower(part.get_content_maintype())
        subtype = _ascii_lower(part.get_content_subtype())
        if maintype != "image" or subtype == "svg+xml":
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        candidate = InlinePart(
            content_id=cid,
            maintype=maintype,
            subtype=subtype,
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
    # showed is unknowable, so neither is attached.
    return tuple(part for key, part in found.items() if key not in ambiguous)
