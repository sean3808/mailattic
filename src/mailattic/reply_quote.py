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
(:func:`_to_fragment_in_place`): ``<html>`` and ``<body>`` each turn into a
``<div>`` in place (nested, keeping their own attributes; ``<body>`` translates
``bgcolor`` / ``text`` / ``background`` / ``link`` / ``vlink`` / ``alink``),
``<head>`` loses only its wrapper, and only the DOCTYPE and ``<title>`` are
dropped, so content outside ``<body>`` is never left behind. When ``<body>``
carries plain-colour ``link`` / ``vlink`` / ``alink`` hints and any
``<style>`` exists in the render view, every ``<style>`` must fall inside a
closed CSS grammar (unconditional ``<style>`` with ``@font-face`` /
``@page`` / ``@list`` and simple tag/class/``a:link``/``a:visited`` rules,
without ``all`` or ``!important``); inside that grammar, covered hints are
dropped, non-competing hints emit scoped rules, and anything competing or
outside the grammar falls back to stored text. Fidelity is argued against
HTML/CSS spec semantics; Outlook desktop (Word engine) may render differently
-- same as before this change. ``cid:`` references must be written in canonical
form (identical before and after WHATWG URL tab/newline/edge-control stripping);
otherwise the quote falls back to stored text. After sanitising and attaching
``cid:`` parts, :func:`verify_quoted_html` re-parses the final HTML string
written into the draft, rebuilds the render view, and fails closed to stored
text if any active content (including ``<form>`` and form controls), non-canonical
or unattached required ``cid:``, or unclassifiable structure (unclosed/nested
conditional comments, unknown ``<!`` declarations) remains.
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
    NavigableString,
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
_CSS_WS = " \t\n\r\f"
_HTML_WS = " \t\n\r\f"
_CSS_WS_RE = re.compile(r"[ \t\n\r\f]+")
_ASCII_LOWER_TRANS = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)


def _ascii_lower(text: str) -> str:
    return text.translate(_ASCII_LOWER_TRANS)


def _css_strip(text: str) -> str:
    return text.strip(_CSS_WS)


def _css_lstrip(text: str) -> str:
    return text.lstrip(_CSS_WS)


def _css_rstrip(text: str) -> str:
    return text.rstrip(_CSS_WS)


def _html_strip(text: str) -> str:
    return text.strip(_HTML_WS)


def _css_split_ws(text: str) -> list[str]:
    stripped = _css_strip(text)
    return _CSS_WS_RE.split(stripped) if stripped else []


_LINK_ATTRIBUTES = ("href", "xlink:href", "action", "formaction")
_SCRIPT_URL = re.compile(r"^(?:javascript|vbscript)[ \t\n\r\f]*:", re.ASCII)
_DATA_URL = re.compile(r"^data[ \t\n\r\f]*:", re.ASCII)
# What a URL parser drops before reading the scheme (WHATWG URL: leading and
# trailing C0 controls and spaces, and every tab or newline anywhere).
_URL_EDGE = re.compile(r"^[\x00-\x20]+|[\x00-\x20]+$")
_URL_TAB_NEWLINE = re.compile(r"[\t\n\r]")
_ACTIVE_STYLE = re.compile(
    r"expression[ \t\n\r\f]*\(|(?:javascript|vbscript)[ \t\n\r\f]*:"
    r"|@import(?![A-Za-z0-9_-])",
    re.ASCII,
)
_CSS_HEX_ESCAPE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?")
_CSS_LINE_CONTINUATION = re.compile(r"\\(?:\r\n|[\n\r\f])")
_CSS_CHAR_ESCAPE = re.compile(r"\\(.)", re.DOTALL)
_NON_CANONICAL_CID_REASON = (
    "original writes an inline-image reference in a form mail clients read differently"
)
_NON_ATTACHABLE_LINK_CID_REASON = (
    "original links to an attached file the quote cannot carry"
)
_LINK_STYLESHEET_FALLBACK_REASON = (
    "original's link colours depend on stylesheet rules the quote cannot reproduce"
)
_BODY_STYLESHEET_FALLBACK_REASON = (
    "original's body colours depend on stylesheet rules the quote cannot reproduce"
)
_RESERVED_CLASS_FALLBACK_REASON = (
    "original already uses the quote's reserved class name"
)
_OUTSIDE_BODY_FALLBACK_REASON = (
    "original has content outside its <body>, which mail clients move into the body"
)
_HEAD_MOVABLE_TAGS = frozenset(
    {"style", "meta", "link", "title", "base", "script", "noscript", "template"}
)
_BAD_CID_CHARS = frozenset("\"'()<>\\")
_ATTR_CID_REFERENCE = re.compile(r"[Cc][Ii][Dd]:([^ \t\n\r\f]+)")
_CSS_URL_TOKEN = re.compile(
    r"""[Uu][Rr][Ll]\([ \t\n\r\f]*(?:"([^"]*)"|'([^']*)'|([^)]*))[ \t\n\r\f]*\)"""
)
_DIV_WRAPPER_FALLBACK_REASON = (
    "original's stylesheet targets div elements, "
    "and the quote's wrapper divs would change what it matches"
)
_LEGACY_BODY_COLOR_REASON = (
    "original's body colour uses a legacy HTML colour value the quote cannot reproduce"
)
_CSS_IDENT = r"[A-Za-z_][A-Za-z0-9_-]*"
_CSS_PAGE_AT_RULE = re.compile(rf"@page(?:[ \t\n\r\f]+{_CSS_IDENT})?$", re.ASCII)
_CSS_LIST_AT_RULE = re.compile(r"@list(?:[ \t\n\r\f]+[^;{}]*)?$", re.ASCII)
_CSS_COMPOUND_LINK_PSEUDO = re.compile(r"^a:(link|visited)$", re.ASCII)
_CSS_COMPOUND_TAG_CLASS = re.compile(rf"^({_CSS_IDENT})((?:\.{_CSS_IDENT})*)$")
_CSS_COMPOUND_CLASS_ONLY = re.compile(rf"^((?:\.{_CSS_IDENT})+)$")
_CSS_COMPOUND_VML_WILDCARD = re.compile(r"^[A-Za-z][A-Za-z0-9]*\\:\*$")
_CSS_COMPOUND_DOUBLE_DOT = re.compile(rf"^\.\.{_CSS_IDENT}(?:\.{_CSS_IDENT})*$")
_CSS_VML_ESCAPE_PREFIX = re.compile(r"(?:^|[ \t\n\r\f,>}])[A-Za-z][A-Za-z0-9]*$")
_CSS_PROP_NAME = re.compile(r"^[A-Za-z_-][A-Za-z0-9_-]*$")
_CSS_IMPORTANT = re.compile(r"![ \t\n\r\f]*important(?![A-Za-z0-9_-])", re.ASCII)
_CSS_HEX_COLOR_36 = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CSS_HEX_COLOR_3468 = re.compile(
    r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$"
)
_CSS_NAMED_COLORS = frozenset(
    {
        "aliceblue",
        "antiquewhite",
        "aqua",
        "aquamarine",
        "azure",
        "beige",
        "bisque",
        "black",
        "blanchedalmond",
        "blue",
        "blueviolet",
        "brown",
        "burlywood",
        "cadetblue",
        "chartreuse",
        "chocolate",
        "coral",
        "cornflowerblue",
        "cornsilk",
        "crimson",
        "cyan",
        "darkblue",
        "darkcyan",
        "darkgoldenrod",
        "darkgray",
        "darkgreen",
        "darkgrey",
        "darkkhaki",
        "darkmagenta",
        "darkolivegreen",
        "darkorange",
        "darkorchid",
        "darkred",
        "darksalmon",
        "darkseagreen",
        "darkslateblue",
        "darkslategray",
        "darkslategrey",
        "darkturquoise",
        "darkviolet",
        "deeppink",
        "deepskyblue",
        "dimgray",
        "dimgrey",
        "dodgerblue",
        "firebrick",
        "floralwhite",
        "forestgreen",
        "fuchsia",
        "gainsboro",
        "ghostwhite",
        "gold",
        "goldenrod",
        "gray",
        "green",
        "greenyellow",
        "grey",
        "honeydew",
        "hotpink",
        "indianred",
        "indigo",
        "ivory",
        "khaki",
        "lavender",
        "lavenderblush",
        "lawngreen",
        "lemonchiffon",
        "lightblue",
        "lightcoral",
        "lightcyan",
        "lightgoldenrodyellow",
        "lightgray",
        "lightgreen",
        "lightgrey",
        "lightpink",
        "lightsalmon",
        "lightseagreen",
        "lightskyblue",
        "lightslategray",
        "lightslategrey",
        "lightsteelblue",
        "lightyellow",
        "lime",
        "limegreen",
        "linen",
        "magenta",
        "maroon",
        "mediumaquamarine",
        "mediumblue",
        "mediumorchid",
        "mediumpurple",
        "mediumseagreen",
        "mediumslateblue",
        "mediumspringgreen",
        "mediumturquoise",
        "mediumvioletred",
        "midnightblue",
        "mintcream",
        "mistyrose",
        "moccasin",
        "navajowhite",
        "navy",
        "oldlace",
        "olive",
        "olivedrab",
        "orange",
        "orangered",
        "orchid",
        "palegoldenrod",
        "palegreen",
        "paleturquoise",
        "palevioletred",
        "papayawhip",
        "peachpuff",
        "peru",
        "pink",
        "plum",
        "powderblue",
        "purple",
        "rebeccapurple",
        "red",
        "rosybrown",
        "royalblue",
        "saddlebrown",
        "salmon",
        "sandybrown",
        "seagreen",
        "seashell",
        "sienna",
        "silver",
        "skyblue",
        "slateblue",
        "slategray",
        "slategrey",
        "snow",
        "springgreen",
        "steelblue",
        "tan",
        "teal",
        "thistle",
        "tomato",
        "turquoise",
        "violet",
        "wheat",
        "white",
        "whitesmoke",
        "yellow",
        "yellowgreen",
    }
)
_CSS_OF_TYPE_PSEUDO = re.compile(r":[A-Za-z-]*-of-type(?![A-Za-z0-9_-])", re.ASCII)
_CSS_FUNC_PSEUDO = re.compile(
    r":(?:is|where|not|has|matches|-webkit-any|-moz-any)\(", re.ASCII
)
_CSS_ROOT_PSEUDO = re.compile(r":root(?![A-Za-z0-9_-])", re.ASCII)
_CSS_DIV_TYPE_PREFIX = re.compile(r"^div(?:$|[.#\[:])", re.ASCII)
_CSS_DIV_ANYWHERE = re.compile(
    r"(?:^|[ \t\n\r\f,>+~(])div(?=$|[ \t\n\r\f,>+~).#\[:])", re.ASCII
)
_CSS_SKIP_AT_RULES = frozenset({"@font-face", "@page", "@list"})
# Body attributes that are presentational: carried onto the quote's wrapper.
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


def _is_valid_color(value: str, *, allow_alpha_hex: bool) -> bool:
    stripped = _css_strip(value)
    hex_re = _CSS_HEX_COLOR_3468 if allow_alpha_hex else _CSS_HEX_COLOR_36
    return (
        bool(hex_re.fullmatch(stripped)) or _ascii_lower(stripped) in _CSS_NAMED_COLORS
    )


def _attr_cids_ordered(text: str) -> tuple[list[str], bool]:
    ids: list[str] = []
    valid = True
    for raw_id in _ATTR_CID_REFERENCE.findall(text):
        if any(ch in _BAD_CID_CHARS for ch in raw_id):
            valid = False
        ids.append(urllib.parse.unquote(raw_id))
    return ids, valid


def _css_url_cids_ordered(text: str) -> tuple[list[str], bool]:
    ids: list[str] = []
    valid = True
    for match in _CSS_URL_TOKEN.finditer(text):
        inner = _css_strip(next(g for g in match.groups() if g is not None))
        if _ascii_lower(inner[:4]) != "cid:":
            continue
        raw_id = inner[4:]
        if not raw_id or any(ch in _BAD_CID_CHARS or ch in _CSS_WS for ch in raw_id):
            valid = False
        ids.append(urllib.parse.unquote(raw_id))
    return ids, valid


def _cids_and_canonical_check(text: str) -> tuple[set[str], bool]:
    """Collect ``cid:`` ids after WHATWG URL pre-processing and check literal match."""
    literal, lit_valid = _attr_cids_ordered(text)
    normalised, norm_valid = _attr_cids_ordered(_url_normalised(text))
    return set(normalised), lit_valid and norm_valid and literal == normalised


def _css_cids(text: str) -> tuple[set[str], bool]:
    css = _css_normalised(text)
    literal, lit_valid = _css_url_cids_ordered(css)
    normalised, norm_valid = _css_url_cids_ordered(_url_normalised(css))
    return set(normalised), lit_valid and norm_valid and literal == normalised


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
    inline_parts, non_attachable_cids = _referenced_inline_parts(
        message, required_cids | optional_cids
    )
    attached_images = {part.content_id.casefold() for part in inline_parts}
    link_non_attachable = any(
        cid.casefold() in non_attachable_cids and cid.casefold() not in attached_images
        for cid in optional_cids
    )
    rejection = (
        verify_quoted_html(fragment, attached_images)
        or (_NON_ATTACHABLE_LINK_CID_REASON if link_non_attachable else None)
        or fragment_rejection
    )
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
                if attr_name == "style":
                    cids: set[str] = set()
                    for text in _attr_strings(value):
                        css_cids, css_canonical = _css_cids(text)
                        if not remove_active and not css_canonical:
                            return violation(_NON_CANONICAL_CID_REASON)
                        cids |= css_cids
                else:
                    cids, attr_canonical = _extract_cids_from_attr(value)
                    if not remove_active and not attr_canonical:
                        return violation(_NON_CANONICAL_CID_REASON)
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
                css_cids, css_canonical = _css_cids(style_text)
                if not remove_active and not css_canonical:
                    return violation(_NON_CANONICAL_CID_REASON)
                required_cids.update(css_cids)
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


@dataclass(frozen=True, slots=True)
class _SelectorCompound:
    tag: str | None
    classes: frozenset[str]
    pseudo: str | None  # "link" | "visited" | None


@dataclass(frozen=True, slots=True)
class _StyleRule:
    selectors: tuple[tuple[_SelectorCompound, ...], ...]
    declares_color: bool


def _style_tag_is_unconditional(style_tag: Tag) -> bool:
    # Equivalence: only unconditional text/css applies identically in the quote;
    # media, disabled, or title attributes alter when or whether the sheet applies.
    attrs = style_tag.attrs
    if not attrs:
        return True
    if len(attrs) != 1:
        return False
    ((name, value),) = attrs.items()
    if _ascii_lower(name) != "type":
        return False
    strings = _attr_strings(value)
    return len(strings) == 1 and _ascii_lower(_css_strip(strings[0])) == "text/css"


def _strip_css_comments_and_check_escapes(raw: str) -> str | None:
    # Equivalence: CSS comments are ignored by every parser; restricting escapes
    # to quoted strings and CDO/CDC to leading/trailing edges prevents hidden tokens.
    out: list[str] = []
    quote: str | None = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                out.append(raw[i : i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if raw.startswith("/*", i):
            end = raw.find("*/", i + 2)
            if end == -1:
                return None
            out.append(" ")
            i = end + 2
            continue
        if ch in ('"', "'"):
            quote = ch
        out.append(ch)
        i += 1
    if quote is not None:
        return None
    text = _css_strip("".join(out))
    if text.startswith("<!--"):
        text = _css_lstrip(text[4:])
    if text.endswith("-->"):
        text = _css_rstrip(text[:-3])
    if _contains_outside_strings(text, "<!--") or _contains_outside_strings(
        text, "-->"
    ):
        return None
    # Equivalence: Outlook VML namespace wildcards (v\:*, o\:*, w\:*) are the only
    # out-of-string escapes permitted; every other escape outside a string falls back.
    for idx, ch in _iter_outside_strings(text):
        if ch == "\\" and not (
            text.startswith("\\:*", idx) and _CSS_VML_ESCAPE_PREFIX.search(text[:idx])
        ):
            return None
    return text


def _iter_outside_strings(text: str, start: int = 0) -> Iterable[tuple[int, str]]:
    """Yield ``(index, char)`` for characters in ``text[start:]`` outside quotes."""
    quote: str | None = None
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        yield i, ch
        i += 1


def _contains_outside_strings(text: str, needle: str) -> bool:
    return any(text.startswith(needle, i) for i, _ in _iter_outside_strings(text))


def _find_open_brace(text: str, start: int) -> int | None:
    for i, ch in _iter_outside_strings(text, start):
        if ch == "{":
            return i
        if ch in (";", "}"):
            return None
    return None


def _find_block_end(text: str, open_idx: int) -> int | None:
    for i, ch in _iter_outside_strings(text, open_idx + 1):
        if ch == "{":
            # Nested braces inside a rule or allowed at-rule are outside the grammar.
            return None
        if ch == "}":
            return i
    return None


def _parse_selector_compound(
    compound: str,
) -> _SelectorCompound | Literal["invalid_double_dot"] | None:
    # Equivalence: only tag, tag.class, .class, a:link, a:visited, VML wildcards,
    # and invalid double-dot selectors are classified; everything else falls back.
    if m := _CSS_COMPOUND_LINK_PSEUDO.fullmatch(_ascii_lower(compound)):
        return _SelectorCompound(tag="a", classes=frozenset(), pseudo=m.group(1))
    if m := _CSS_COMPOUND_TAG_CLASS.fullmatch(compound):
        classes = frozenset(_ascii_lower(c) for c in m.group(2).split(".") if c)
        return _SelectorCompound(
            tag=_ascii_lower(m.group(1)), classes=classes, pseudo=None
        )
    if m := _CSS_COMPOUND_CLASS_ONLY.fullmatch(compound):
        classes = frozenset(_ascii_lower(c) for c in m.group(1).split(".") if c)
        return _SelectorCompound(tag=None, classes=classes, pseudo=None)
    # Equivalence: Outlook VML namespace wildcards (v\:*, o\:*, w\:*) cannot match <a>.
    if _CSS_COMPOUND_VML_WILDCARD.fullmatch(compound):
        return _SelectorCompound(
            tag=_ascii_lower(compound), classes=frozenset(), pseudo=None
        )
    # Equivalence: a double-dot selector (e.g. Outlook's ..MsoChpDefault) is a syntax
    # error that causes every CSS parser to drop the entire rule.
    if _CSS_COMPOUND_DOUBLE_DOT.fullmatch(compound):
        return "invalid_double_dot"
    return None


def _parse_selector_list(
    selector_text: str,
) -> tuple[tuple[_SelectorCompound, ...], ...] | None:
    # Equivalence: restricting combinators to descendant (whitespace) and child (>)
    # keeps subject matching independent of sibling order.
    raw_items = selector_text.split(",")
    parsed_items: list[tuple[_SelectorCompound, ...]] = []
    has_invalid_double_dot = False
    for raw_item in raw_items:
        item = _css_strip(raw_item)
        if not item:
            return None
        tokens = _css_split_ws(re.sub(r"[ \t\n\r\f]*>[ \t\n\r\f]*", " > ", item))
        if not tokens or tokens[0] == ">" or tokens[-1] == ">":
            return None
        compounds: list[_SelectorCompound] = []
        prev_was_gt = False
        for tok in tokens:
            if tok == ">":
                if prev_was_gt:
                    return None
                prev_was_gt = True
                continue
            prev_was_gt = False
            parsed = _parse_selector_compound(tok)
            if parsed is None:
                return None
            if parsed == "invalid_double_dot":
                has_invalid_double_dot = True
            else:
                compounds.append(parsed)
        parsed_items.append(tuple(compounds))
    return () if has_invalid_double_dot else tuple(parsed_items)


def _has_important_outside_strings(value: str) -> bool:
    outside = "".join(ch for _, ch in _iter_outside_strings(value))
    return bool(_CSS_IMPORTANT.search(_ascii_lower(outside)))


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split ``text`` on ``sep`` outside quotes and parentheses."""
    parts: list[str] = []
    start = 0
    paren = 0
    for i, ch in _iter_outside_strings(text):
        if ch == "(":
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
        elif ch == sep and paren == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _parse_declarations(block_body: str) -> bool | None:
    # Equivalence: rejecting 'all' and '!important' ensures no declaration resets
    # or overrides the link-hint cascade; only 'color' affects link hints.
    declares_color = False
    for raw_decl in _split_top_level(block_body, ";"):
        decl = _css_strip(raw_decl)
        if not decl:
            continue
        if ":" not in decl:
            return None
        prop, val = decl.split(":", 1)
        prop_cf = _ascii_lower(_css_strip(prop))
        val_stripped = _css_strip(val)
        if not _CSS_PROP_NAME.fullmatch(prop_cf) or not val_stripped:
            return None
        if prop_cf == "all":
            return None
        if _has_important_outside_strings(val_stripped):
            return None
        if prop_cf == "color" and _is_valid_color(val_stripped, allow_alpha_hex=True):
            declares_color = True
    return declares_color


def _parse_closed_stylesheet(style_tag: Tag) -> list[_StyleRule] | None:
    # Equivalence: only @font-face, @page <ident>?, @list, and closed-grammar style
    # rules are allowed; @media/@supports/@import/@layer/@charset fall back.
    if not _style_tag_is_unconditional(style_tag):
        return None
    text = _strip_css_comments_and_check_escapes(style_tag.get_text())
    if text is None:
        return None
    rules: list[_StyleRule] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in _CSS_WS:
            i += 1
        if i >= n:
            break
        brace_idx = _find_open_brace(text, i)
        if brace_idx is None:
            return None
        prelude = _css_strip(text[i:brace_idx])
        close_idx = _find_block_end(text, brace_idx)
        if close_idx is None:
            return None
        if prelude.startswith("@"):
            prelude_cf = _ascii_lower(prelude)
            if not (
                prelude_cf == "@font-face"
                or _CSS_PAGE_AT_RULE.fullmatch(prelude_cf)
                or _CSS_LIST_AT_RULE.fullmatch(prelude_cf)
            ):
                return None
        else:
            selectors = _parse_selector_list(prelude)
            if selectors is None:
                return None
            declares_color = _parse_declarations(text[brace_idx + 1 : close_idx])
            if declares_color is None:
                return None
            if selectors:
                rules.append(
                    _StyleRule(selectors=selectors, declares_color=declares_color)
                )
        i = close_idx + 1
    return rules


def _analyse_presentational_stylesheets(
    view: _RenderView,
) -> tuple[set[str], set[str], bool] | None:
    """Return ``(covered_link, competing_link, body_competes)``, or ``None``."""
    docs: list[tuple[BeautifulSoup, bool]] = [(view.root, True)]
    for sub in view.conditional_subdocs:
        if not sub.comment.decomposed:
            docs.append((sub.soup, False))

    a_class_sets = [
        frozenset(_ascii_lower(c) for c in _attr_strings(a_tag.get("class")))
        for doc, _ in docs
        for a_tag in doc.find_all("a")
    ]
    body_class_sets = [
        frozenset(_ascii_lower(c) for c in _attr_strings(body_tag.get("class")))
        for doc, _ in docs
        for body_tag in doc.find_all("body")
    ]
    covered: set[str] = set()
    competing: set[str] = set()
    body_competes = False

    for doc, is_live in docs:
        for style_tag in doc.find_all("style"):
            rules = _parse_closed_stylesheet(style_tag)
            if rules is None:
                return None
            for rule in rules:
                if is_live and rule.declares_color:
                    for selector in rule.selectors:
                        if len(selector) != 1:
                            continue
                        subj = selector[0]
                        if subj.tag == "a" and not subj.classes:
                            if subj.pseudo is None:
                                covered.update(("link", "visited", "active"))
                            elif subj.pseudo in ("link", "visited"):
                                covered.add(subj.pseudo)
                for selector in rule.selectors:
                    subj = selector[-1]
                    if subj.tag == "body":
                        if not subj.classes or any(
                            subj.classes <= b_cls for b_cls in body_class_sets
                        ):
                            body_competes = True
                    elif (
                        subj.tag is None
                        and subj.classes
                        and any(subj.classes <= b_cls for b_cls in body_class_sets)
                    ):
                        body_competes = True

                    if subj.tag is not None and subj.tag != "a":
                        continue
                    if subj.pseudo == "link":
                        competing.update(("link", "active"))
                    elif subj.pseudo == "visited":
                        competing.update(("visited", "active"))
                    elif subj.classes:
                        if any(subj.classes <= a_cls for a_cls in a_class_sets):
                            competing.update(("link", "visited", "active"))
                    else:
                        competing.update(("link", "visited", "active"))
    return covered, competing, body_competes


def _strip_cdo_cdc_tokens(css: str) -> str:
    text = _css_strip(css)
    if text.startswith("<!--"):
        text = _css_lstrip(text[4:])
    if text.endswith("-->"):
        text = _css_rstrip(text[:-3])
    return text


def _find_next_block_or_stmt(css: str, start: int) -> int | None:
    quote: str | None = None
    paren = 0
    bracket = 0
    i = start
    n = len(css)
    while i < n:
        ch = css[i]
        if quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            paren += 1
        elif ch == ")":
            paren -= 1
            if paren < 0:
                return None
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket -= 1
            if bracket < 0:
                return None
        elif paren == 0 and bracket == 0:
            if ch == "{":
                return i
            if ch == ";":
                return i if css[start:i].lstrip().startswith("@") else None
            if ch == "}":
                return None
        i += 1
    return None


def _find_matching_brace_balanced(css: str, open_idx: int) -> int | None:
    depth = 1
    quote: str | None = None
    i = open_idx + 1
    n = len(css)
    while i < n:
        ch = css[i]
        if quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _split_top_level_full(text: str, sep: str) -> list[str] | None:
    parts: list[str] = []
    start = 0
    quote: str | None = None
    paren = 0
    bracket = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            paren += 1
        elif ch == ")":
            paren -= 1
            if paren < 0:
                return None
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket -= 1
            if bracket < 0:
                return None
        elif ch == sep and paren == 0 and bracket == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    if quote is not None or paren != 0 or bracket != 0:
        return None
    parts.append(text[start:])
    return parts


def _split_compounds(selector: str) -> list[str] | None:
    compounds: list[str] = []
    start: int | None = None
    quote: str | None = None
    paren = 0
    bracket = 0
    i = 0
    n = len(selector)
    while i < n:
        ch = selector[i]
        if quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    return None
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            if start is None:
                start = i
            quote = ch
        elif ch == "(":
            if start is None:
                start = i
            paren += 1
        elif ch == ")":
            paren -= 1
            if paren < 0:
                return None
        elif ch == "[":
            if start is None:
                start = i
            bracket += 1
        elif ch == "]":
            bracket -= 1
            if bracket < 0:
                return None
        elif paren == 0 and bracket == 0 and (ch in _CSS_WS or ch in ">+~"):
            if start is not None:
                compounds.append(selector[start:i])
                start = None
        else:
            if start is None:
                start = i
        i += 1
    if quote is not None or paren != 0 or bracket != 0:
        return None
    if start is not None:
        compounds.append(selector[start:])
    return compounds


def _top_level_compound_chars(compound: str) -> str:
    out: list[str] = []
    quote: str | None = None
    paren = 0
    bracket = 0
    i = 0
    n = len(compound)
    while i < n:
        ch = compound[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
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
        elif paren == 0 and bracket == 0:
            out.append(ch)
        i += 1
    return "".join(out)


def _prelude_conflicts_with_wrapper_divs(
    prelude: str,
    *,
    wrapper_classes: frozenset[str],
    wrapper_ids: frozenset[str],
) -> bool:
    selectors = _split_top_level_full(prelude, ",")
    if selectors is None:
        return True
    for sel in selectors:
        sel_outside = "".join(ch for _, ch in _iter_outside_strings(sel))
        sel_lower = _ascii_lower(sel_outside)
        if (
            _CSS_OF_TYPE_PSEUDO.search(sel_lower)
            or _CSS_FUNC_PSEUDO.search(sel_lower)
            or _CSS_ROOT_PSEUDO.search(sel_lower)
        ):
            return True
        compounds = _split_compounds(sel)
        if compounds is None:
            return True
        matched_div_compounds = 0
        for compound in compounds:
            if not _CSS_DIV_TYPE_PREFIX.match(_ascii_lower(compound)):
                continue
            matched_div_compounds += 1
            top = _top_level_compound_chars(compound)
            classes = {_ascii_lower(c) for c in re.findall(rf"\.({_CSS_IDENT})", top)}
            ids = {
                _ascii_lower(id_val) for id_val in re.findall(rf"#({_CSS_IDENT})", top)
            }
            if any(c not in wrapper_classes for c in classes) or any(
                id_val not in wrapper_ids for id_val in ids
            ):
                continue
            return True
        if _CSS_DIV_ANYWHERE.search(sel_lower) and matched_div_compounds == 0:
            return True
    return False


def _scan_div_wrapper_conflicts(
    css: str,
    *,
    wrapper_classes: frozenset[str],
    wrapper_ids: frozenset[str],
) -> bool:
    """Return True if ``css`` may match a wrapper ``<div>`` or cannot be scanned."""
    i = 0
    n = len(css)
    while i < n:
        while i < n and (css[i] in _CSS_WS or css[i] == ";"):
            i += 1
        if i >= n:
            break
        brace_idx = _find_next_block_or_stmt(css, i)
        if brace_idx is None:
            return True
        if css[brace_idx] == ";":
            i = brace_idx + 1
            continue
        prelude = _css_strip(css[i:brace_idx])
        close_idx = _find_matching_brace_balanced(css, brace_idx)
        if close_idx is None:
            return True
        body = css[brace_idx + 1 : close_idx]
        if prelude.startswith("@"):
            at_tokens = _css_split_ws(prelude)
            at_name = _ascii_lower(at_tokens[0]) if at_tokens else ""
            if at_name not in _CSS_SKIP_AT_RULES and _scan_div_wrapper_conflicts(
                body,
                wrapper_classes=wrapper_classes,
                wrapper_ids=wrapper_ids,
            ):
                return True
        elif _prelude_conflicts_with_wrapper_divs(
            prelude,
            wrapper_classes=wrapper_classes,
            wrapper_ids=wrapper_ids,
        ):
            return True
        i = close_idx + 1
    return False


def _stylesheet_conflicts_with_wrapper_divs(
    view: _RenderView,
    *,
    wrapper_classes: frozenset[str],
    wrapper_ids: frozenset[str],
) -> bool:
    docs: list[BeautifulSoup] = [view.root]
    for sub in view.conditional_subdocs:
        if not sub.comment.decomposed:
            docs.append(sub.soup)
    for doc in docs:
        for style_tag in doc.find_all("style"):
            css = _strip_cdo_cdc_tokens(_css_normalised(style_tag.get_text()))
            if _scan_div_wrapper_conflicts(
                css,
                wrapper_classes=wrapper_classes,
                wrapper_ids=wrapper_ids,
            ):
                return True
    return False


def _uses_reserved_quote_class(view: _RenderView) -> bool:
    docs: list[BeautifulSoup] = [view.root]
    for sub in view.conditional_subdocs:
        if not sub.comment.decomposed:
            docs.append(sub.soup)
    for doc in docs:
        for tag in doc.find_all(True):
            if any(
                _QUOTE_BODY_CLASS in _ascii_lower(cls)
                for cls in _attr_strings(tag.get("class"))
            ):
                return True
        for style_tag in doc.find_all("style"):
            if _QUOTE_BODY_CLASS in _ascii_lower(_css_normalised(style_tag.get_text())):
                return True
    return False


def _body_has_presentational_hints(body: Tag) -> bool:
    for name in (*_BODY_COLOR_STYLE, "background", *_BODY_LINK_ATTRS):
        value = body.get(name)
        if isinstance(value, str) and _html_strip(value):
            return True
    return False


def _is_benign_outside_node(node: object, *, allow_head_movable: bool) -> bool:
    if isinstance(node, (Comment, Doctype)):
        return True
    if isinstance(node, NavigableString):
        return not _html_strip(str(node))
    if isinstance(node, Tag):
        return allow_head_movable and _ascii_lower(node.name) in _HEAD_MOVABLE_TAGS
    return False


def _has_content_outside_body(bodies: list[Tag]) -> bool:
    if not bodies:
        return False
    if len(bodies) > 1:
        return True
    body = bodies[0]
    for node in body.next_siblings:
        if not _is_benign_outside_node(node, allow_head_movable=False):
            return True
    for node in body.previous_siblings:
        if isinstance(node, Tag) and _ascii_lower(node.name) == "head":
            continue
        if not _is_benign_outside_node(node, allow_head_movable=True):
            return True
    parent = body.parent
    if isinstance(parent, Tag) and _ascii_lower(parent.name) == "html":
        for node in parent.next_siblings:
            if not _is_benign_outside_node(node, allow_head_movable=False):
                return True
        for node in parent.previous_siblings:
            if not _is_benign_outside_node(node, allow_head_movable=True):
                return True
    return False


def _to_fragment_in_place(view: _RenderView) -> str | None:
    """Turn the sanitised document into an embeddable fragment, in place (#136).

    Nothing is picked out of the document, so nothing is left behind: only a
    closed list is dropped: the DOCTYPE and the document ``<title>`` (plus what
    the sanitiser already removed). ``<head>`` loses its wrapper and keeps its
    ``<style>`` and conditional comments in place. ``<html>`` and ``<body>``
    each become a ``<div>`` in place (nested, keeping their own attributes).
    Returns a fallback reason if content appears outside ``<body>``, the
    original uses the reserved quote class, wrapper ``<div>``s conflict with
    stylesheet selectors, body colours use legacy values, or presentational-hint
    stylesheet analysis falls outside the closed grammar or competes.
    """
    if _uses_reserved_quote_class(view):
        return _RESERVED_CLASS_FALLBACK_REASON
    root = view.root
    bodies = root.find_all("body")
    if _has_content_outside_body(bodies):
        return _OUTSIDE_BODY_FALLBACK_REASON
    for node in list(root.descendants):
        if isinstance(node, Doctype):
            node.extract()
    for title in root.find_all("title"):
        if title.find_parent("svg") is None:
            title.decompose()
    for head in root.find_all("head"):
        head.unwrap()
    html_tags = root.find_all("html")
    if html_tags or bodies:
        wrapper_classes = frozenset(
            _ascii_lower(c)
            for tag in (*html_tags, *bodies)
            for c in _attr_strings(tag.get("class"))
        )
        wrapper_ids = frozenset(
            _ascii_lower(_html_strip(id_val))
            for tag in (*html_tags, *bodies)
            for id_val in _attr_strings(tag.get("id"))
            if _html_strip(id_val)
        )
        if _stylesheet_conflicts_with_wrapper_divs(
            view,
            wrapper_classes=wrapper_classes,
            wrapper_ids=wrapper_ids,
        ):
            return _DIV_WRAPPER_FALLBACK_REASON
    for html_tag in html_tags:
        html_tag.name = "div"
    covered_pseudos: set[str] = set()
    competing_pseudos: set[str] = set()
    body_competes = False
    if any(_body_has_presentational_hints(body) for body in bodies):
        analysis = _analyse_presentational_stylesheets(view)
        if analysis is None:
            return _LINK_STYLESHEET_FALLBACK_REASON
        covered_pseudos, competing_pseudos, body_competes = analysis
    for body in bodies:
        if reason := _rewrite_body_as_div(
            root,
            body,
            covered_pseudos=covered_pseudos,
            competing_pseudos=competing_pseudos,
            body_competes=body_competes,
        ):
            return reason
    return None


def _rewrite_body_as_div(
    root: BeautifulSoup,
    body: Tag,
    *,
    covered_pseudos: set[str],
    competing_pseudos: set[str],
    body_competes: bool,
) -> str | None:
    """The ``<body>`` becomes a ``<div>`` in place, keeping its presentation.

    Every attribute the sanitiser left on ``<body>`` (``id``, ``class``,
    ``lang``, ``style``, ...) stays as written, so the original's styles that
    target it still apply. The presentational body-only attributes have no
    meaning on a ``<div>`` and are translated instead: ``bgcolor`` / ``text``
    / ``background`` become inline CSS when no rule in the closed grammar can
    match ``<body>``; ``link`` / ``vlink`` / ``alink`` are dropped when
    covered by a live top-level rule setting a valid ``color``, kept as
    scoped link-colour rules when no competing rule exists in the closed
    grammar, and otherwise trigger fallback; non-empty colour values that are
    not ``#`` + 3/6 hex digits or a CSS named colour trigger fallback. A
    stylesheet rule that targets the ``body`` element by name no longer
    matches the quote (it is a ``<div>`` inside the reply's own body); that
    is accepted.
    """

    def text_of(name: str) -> str:
        value = body.get(name)
        return _html_strip(value) if isinstance(value, str) else ""

    def color_of(name: str) -> str | None:
        value = text_of(name)
        if not value:
            return ""
        if not _is_valid_color(value, allow_alpha_hex=False):
            return None
        return value

    declarations: list[str] = []
    for name, prop in _BODY_COLOR_STYLE.items():
        color = color_of(name)
        if color is None:
            return _LEGACY_BODY_COLOR_REASON
        if color:
            if body_competes:
                return _BODY_STYLESHEET_FALLBACK_REASON
            declarations.append(f"{prop}:{color}")
    if background := text_of("background"):
        if body_competes:
            return _BODY_STYLESHEET_FALLBACK_REASON
        url = urllib.parse.quote(background, safe=_URL_SAFE)
        declarations.append(f'background-image:url("{url}")')
    if body_style := text_of("style"):
        declarations.append(body_style)
    link_hints: list[tuple[str, str]] = []
    for name, pseudo in _BODY_LINK_ATTRS.items():
        color = color_of(name)
        if color is None:
            return _LEGACY_BODY_COLOR_REASON
        if color:
            link_hints.append((pseudo, color))
    rules: list[str] = []
    for pseudo, color in link_hints:
        if pseudo in covered_pseudos:
            continue
        if pseudo in competing_pseudos:
            return _LINK_STYLESHEET_FALLBACK_REASON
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


def _extract_cids_from_attr(value: object) -> tuple[set[str], bool]:
    cids: set[str] = set()
    canonical = True
    for text in _attr_strings(value):
        found, ok = _cids_and_canonical_check(text)
        cids.update(found)
        if not ok:
            canonical = False
    return cids, canonical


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
) -> tuple[tuple[InlinePart, ...], set[str]]:
    referenced = {cid.casefold() for cid in referenced_cids}
    if not referenced:
        return (), set()
    found: dict[str, InlinePart] = {}
    ambiguous: set[str] = set()
    non_attachable: set[str] = set()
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
            non_attachable.add(key)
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
    # showed is unknowable, so neither is attached and the cid stays unresolved.
    attachable = tuple(part for key, part in found.items() if key not in ambiguous)
    return attachable, non_attachable
