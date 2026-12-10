"""Quote an original message's own HTML in a reply (#136, Route 5).

A reply used to quote the stored ``body_text``: the sender's plain-text
alternative or the flattened HTML, which reads as a text dump in Outlook and
makes the customer's own earlier message look edited. When the original can be
fetched on demand (RFC822 bytes; nothing is stored, D-20261105-1), the reply
quotes the original's HTML best effort with its inline ``cid:`` images.

Sanitising uses an **allowlist** (`nh3` / Rust ``ammonia`` + ``html5ever``):
only explicitly allowed layout/text tags, per-tag attributes, URL schemes, and
safe inline CSS declarations (parsed and re-serialised with ``tinycss2``) are
emitted. Anything unrecognised is dropped or unwrapped (keeping visible text).
HTML comments (including Outlook conditional comments and VML), ``<style>``
blocks, background images, and form controls/active tags do not survive.

``cid:`` inline parts are indexed from the original message before cleaning
(``image/*`` other than ``image/svg+xml``, excluding ambiguous Content-IDs) and
attached **only** when their canonical ``cid:`` URL appears in an ``<img>``
element of the cleaned output. Missing ``cid:`` references have ``src`` removed
while keeping ``alt``, with no fallback to stored text.

After sanitising, :func:`verify_quoted_html` re-parses the quote fragment with
an independent HTML5 parser (``html5lib``), enforces every allowlist, checks
inline ``style`` fixed-point stability, verifies ``nh3.clean`` idempotence,
and asserts bidirectional equality between output ``img@src`` ``cid:`` IDs and
attached ``inline_parts``. Any failure falls back to stored text with a stated
reason.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Literal

import html5lib
import nh3
import tinycss2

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


# Ordinary HTML layout and text tags only; excludes svg, math, script, style,
# form controls, raw-text elements, and metadata tags so no active content or
# foreign-namespace parser differentials can enter the quote.
ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        "a",
        "abbr",
        "address",
        "b",
        "big",
        "blockquote",
        "br",
        "caption",
        "center",
        "cite",
        "code",
        "col",
        "colgroup",
        "dd",
        "del",
        "div",
        "dl",
        "dt",
        "em",
        "font",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "i",
        "img",
        "ins",
        "kbd",
        "li",
        "mark",
        "ol",
        "p",
        "pre",
        "q",
        "s",
        "samp",
        "small",
        "span",
        "strike",
        "strong",
        "sub",
        "sup",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "tt",
        "u",
        "ul",
    }
)

# Tags whose entire subtree is non-visible metadata/code rather than body text;
# all other disallowed tags are unwrapped so visible text (e.g. button/textarea)
# survives.
CLEAN_CONTENT_TAGS: frozenset[str] = frozenset({"script", "style", "title", "template"})

# Generic presentation/direction/tooltip attributes safe on any allowed tag;
# excludes class, id, background, srcset, and all on* event handlers.
_GENERIC_ATTRIBUTES: frozenset[str] = frozenset(
    {"style", "dir", "lang", "title", "align", "valign"}
)

# Per-tag attribute allowlist; link_rel="noopener noreferrer" manages a@rel
# separately in nh3, so "rel" is omitted here and checked explicitly in the gate.
ALLOWED_ATTRIBUTES: dict[str, frozenset[str]] = {
    **dict.fromkeys(ALLOWED_TAGS, _GENERIC_ATTRIBUTES),
    "a": _GENERIC_ATTRIBUTES | {"href"},
    "img": _GENERIC_ATTRIBUTES | {"src", "alt", "width", "height", "border"},
    "table": _GENERIC_ATTRIBUTES
    | {"width", "height", "bgcolor", "border", "cellpadding", "cellspacing"},
    "td": _GENERIC_ATTRIBUTES | {"colspan", "rowspan", "width", "height", "bgcolor"},
    "th": _GENERIC_ATTRIBUTES | {"colspan", "rowspan", "width", "height", "bgcolor"},
    "tr": _GENERIC_ATTRIBUTES | {"width", "height", "bgcolor"},
    "tbody": _GENERIC_ATTRIBUTES | {"width", "height", "bgcolor"},
    "thead": _GENERIC_ATTRIBUTES | {"width", "height", "bgcolor"},
    "tfoot": _GENERIC_ATTRIBUTES | {"width", "height", "bgcolor"},
    "col": _GENERIC_ATTRIBUTES | {"width", "height", "bgcolor"},
    "colgroup": _GENERIC_ATTRIBUTES | {"width", "height", "bgcolor"},
    "font": _GENERIC_ATTRIBUTES | {"color", "face", "size"},
    "hr": _GENERIC_ATTRIBUTES | {"width"},
}

# Schemes permitted by nh3 before per-tag filtering in attribute_filter;
# active schemes (javascript:, vbscript:) are never allowed.
ALLOWED_URL_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "mailto", "cid", "data"}
)

# Safe link rel enforced by nh3 on all <a> elements.
LINK_REL = "noopener noreferrer"

# Strip all HTML comments (including Outlook conditional comments / VML).
STRIP_COMMENTS = True

# Deny relative URLs so base-less fragments cannot resolve against a client base.
URL_RELATIVE = "deny"

# Safe inline CSS properties: typography, colours, spacing/padding, borders, and
# simple sizing. Excludes position, offsets, margin, z-index, transform, float,
# display, visibility, opacity, background-image, content, behavior, mso-*, --*.
ALLOWED_CSS_PROPERTIES: frozenset[str] = frozenset(
    {
        "color",
        "background-color",
        "font",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
        "font-variant",
        "text-align",
        "text-decoration",
        "text-indent",
        "text-transform",
        "line-height",
        "letter-spacing",
        "word-spacing",
        "white-space",
        "vertical-align",
        "border",
        "border-collapse",
        "border-spacing",
        "border-color",
        "border-style",
        "border-width",
        "border-top",
        "border-right",
        "border-bottom",
        "border-left",
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
        "border-top-style",
        "border-right-style",
        "border-bottom-style",
        "border-left-style",
        "border-top-width",
        "border-right-width",
        "border-bottom-width",
        "border-left-width",
        "border-radius",
        "padding",
        "padding-top",
        "padding-right",
        "padding-bottom",
        "padding-left",
        "width",
        "height",
        "max-width",
        "min-width",
        "max-height",
        "min-height",
        "list-style-type",
        "direction",
        "unicode-bidi",
    }
)

# Only simple colour functions are permitted inside safe CSS declarations;
# var(), url(), calc(), expression(), etc. are all rejected.
ALLOWED_CSS_FUNCTIONS: frozenset[str] = frozenset({"rgb", "rgba", "hsl", "hsla"})

_XHTML_NS = "{http://www.w3.org/1999/xhtml}"
_URL_EDGE = re.compile(r"^[\x00-\x20]+|[\x00-\x20]+$")
_URL_TAB_NEWLINE = re.compile(r"[\t\n\r]")
_URL_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|gif|jpeg|webp)(?:;|,)", re.IGNORECASE)
_CID_QUOTE_SAFE = "@._-+!$&'()*,;="
_ALLOWED_LINK_SCHEMES = frozenset({"http", "https", "mailto"})
_ALLOWED_REMOTE_IMAGE_SCHEMES = frozenset({"http", "https"})


def _normalise_url(value: str) -> str:
    """Apply WHATWG URL pre-processing: strip edge C0+space, drop tab/LF/CR."""
    return _URL_TAB_NEWLINE.sub("", _URL_EDGE.sub("", value))


def _url_scheme(url: str) -> str | None:
    match = _URL_SCHEME_RE.match(url)
    return match.group(1).lower() if match is not None else None


def _is_allowed_data_image(url: str) -> bool:
    return _DATA_IMAGE_RE.match(url) is not None


_MAX_CSS_NESTING = 32


def _has_control_char(text: str) -> bool:
    """True when ``text`` holds a C0 control or DEL (CR/LF included).

    Such a Content-ID or filename cannot become a header of the draft's
    image part, so it must never reach ``add_related``.
    """
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _canonical_cid_url(content_id: str) -> str:
    return "cid:" + urllib.parse.quote(content_id, safe=_CID_QUOTE_SAFE)


def _decode_cid_from_url(url: str) -> str | None:
    if _url_scheme(url) != "cid":
        return None
    raw_id = url[4:]
    if not raw_id:
        return None
    return urllib.parse.unquote(raw_id)


def _tokens_are_safe(tokens: Sequence[object]) -> bool:
    """Verify CSS value tokens contain no url, var(), unsafe fn, or < 0.

    Walks nested blocks with an explicit stack: a hostile mail can nest
    thousands of brackets, which would exhaust Python's recursion limit.
    Nesting deeper than ``_MAX_CSS_NESTING`` counts as unsafe.
    """
    stack: list[tuple[Sequence[object], int]] = [(tokens, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > _MAX_CSS_NESTING:
            return False
        for token in current:
            t_type = getattr(token, "type", None)
            if t_type in ("url", "error"):
                return False
            if t_type == "function":
                fn_name = getattr(token, "lower_name", "")
                if fn_name not in ALLOWED_CSS_FUNCTIONS:
                    return False
                stack.append((getattr(token, "arguments", ()), depth + 1))
            elif t_type in ("() block", "[] block", "{} block"):
                stack.append((getattr(token, "content", ()), depth + 1))
            elif t_type in ("number", "dimension", "percentage"):
                val = getattr(token, "value", 0)
                if isinstance(val, (int, float)) and val < 0:
                    return False
    return True


def _sanitise_style(style_value: str) -> str | None:
    """Parse inline CSS with tinycss2 and re-serialise only safe declarations."""
    declarations = tinycss2.parse_declaration_list(
        style_value, skip_comments=True, skip_whitespace=True
    )
    kept: list[str] = []
    for item in declarations:
        if getattr(item, "type", None) != "declaration":
            continue
        prop = item.lower_name
        if prop not in ALLOWED_CSS_PROPERTIES:
            continue
        if not _tokens_are_safe(item.value):
            continue
        serialised_val = tinycss2.serialize(item.value).strip()
        if not serialised_val:
            continue
        kept.append(f"{prop}: {serialised_val}")
    return "; ".join(kept) if kept else None


def _own_leaf_parts(message: EmailMessage) -> Iterator[EmailMessage]:
    """Yield the message's leaf parts without entering attached messages.

    ``walk()`` descends into ``message/rfc822`` attachments, whose images
    belong to someone else's mail: they must neither shadow nor supply the
    Content-IDs the quoted body refers to.
    """
    for part in message.iter_parts():
        if part.get_content_maintype() == "message":
            continue
        if part.is_multipart():
            yield from _own_leaf_parts(part)
        else:
            yield part


def _sniff_raster_subtype(payload: bytes) -> str | None:
    """Return the image subtype a PNG/JPEG/GIF/WebP signature names, else None."""
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "webp"
    return None


def _index_attachable_parts(message: EmailMessage) -> dict[str, InlinePart]:
    """Index unique raster image parts by casefolded Content-ID.

    ``image/*`` except SVG, plus ``application/octet-stream`` whose bytes carry
    a PNG/JPEG/GIF/WebP signature (attached under that image type).
    """
    found: dict[str, InlinePart] = {}
    ambiguous: set[str] = set()
    for part in _own_leaf_parts(message):
        raw_cid = part.get("Content-ID")
        if not raw_cid:
            continue
        cid = str(raw_cid).strip().strip("<>").strip()
        if not cid or _has_control_char(cid):
            continue
        maintype = part.get_content_maintype().lower()
        subtype = part.get_content_subtype().lower()
        if maintype not in ("image", "application"):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        if (maintype, subtype) == ("application", "octet-stream"):
            # Some senders label inline pictures as generic binary (#136 real
            # mail: PNGs referenced from <img>); the client still shows them,
            # so a recognised raster signature makes them attachable images.
            sniffed = _sniff_raster_subtype(payload)
            if sniffed is None:
                continue
            maintype, subtype = "image", sniffed
        if maintype != "image" or subtype == "svg+xml":
            continue
        key = cid.casefold()
        filename = part.get_filename()
        if filename is not None and _has_control_char(filename):
            filename = None
        candidate = InlinePart(
            content_id=cid,
            maintype=maintype,
            subtype=subtype,
            payload=payload,
            filename=filename,
        )
        earlier = found.setdefault(key, candidate)
        if (earlier.maintype, earlier.subtype, earlier.payload) != (
            candidate.maintype,
            candidate.subtype,
            candidate.payload,
        ):
            ambiguous.add(key)
    # Two different parts under one Content-ID: unknowable which the sender's
    # client displayed, so neither is attached.
    return {key: part for key, part in found.items() if key not in ambiguous}


def _filter_attribute_with_index(
    tag: str,
    attr: str,
    value: str,
    attachable: dict[str, InlinePart] | None,
) -> str | None:
    if attr == "style":
        return _sanitise_style(value)
    if tag == "a" and attr == "href":
        norm = _normalise_url(value)
        return norm if _url_scheme(norm) in _ALLOWED_LINK_SCHEMES else None
    if tag == "img" and attr == "src":
        norm = _normalise_url(value)
        scheme = _url_scheme(norm)
        if scheme in _ALLOWED_REMOTE_IMAGE_SCHEMES:
            return norm
        if scheme == "data":
            return norm if _is_allowed_data_image(norm) else None
        if scheme == "cid":
            decoded = _decode_cid_from_url(norm)
            if not decoded:
                return None
            if attachable is None:
                return _canonical_cid_url(decoded)
            part = attachable.get(decoded.casefold())
            if part is None:
                return None
            return _canonical_cid_url(part.content_id)
        return None
    return value


def _nh3_attributes() -> dict[str, set[str]]:
    return {tag: set(attrs) for tag, attrs in ALLOWED_ATTRIBUTES.items()}


# A ``<pre>`` start tag as nh3 serialises it (attribute values always
# double-quoted with ``"`` escaped), immediately followed by a newline.
_PRE_START_THEN_NEWLINE = re.compile(r'(<pre(?: [a-z-]+="[^"]*")*>)\n')


def _run_nh3_clean(
    html_text: str, attribute_filter: Callable[[str, str, str], str | None]
) -> str:
    """Clean with the one shared config, keeping the result a parse fixed point.

    The HTML parser drops the newline right after ``<pre>``, and nh3's
    serialiser does not double a leading newline back, so a ``<pre>`` whose
    text starts with a blank line loses one newline per pass. Doubling it here
    restores the round trip, which keeps the gate's idempotence check honest
    (#136 real-mail sample) and the original's blank line visible.

    nh3 keeps the raw attribute when the filter raises (it only prints
    "Exception ignored"), so the filter is wrapped to drop the attribute
    instead: an attribute we failed to check is never passed through.
    """

    def _fail_closed(tag: str, attr: str, value: str) -> str | None:
        try:
            return attribute_filter(tag, attr, value)
        except Exception:  # noqa: BLE001 -- any check failure drops the attribute
            return None

    cleaned = nh3.clean(
        html_text,
        tags=set(ALLOWED_TAGS),
        clean_content_tags=set(CLEAN_CONTENT_TAGS),
        attributes=_nh3_attributes(),
        attribute_filter=_fail_closed,
        strip_comments=STRIP_COMMENTS,
        link_rel=LINK_REL,
        url_schemes=set(ALLOWED_URL_SCHEMES),
        url_relative=URL_RELATIVE,
    )
    return _PRE_START_THEN_NEWLINE.sub("\\1\n\n", cleaned)


def _clean_fragment(source_html: str, attachable: dict[str, InlinePart]) -> str:
    def _attr_filter(tag: str, attr: str, value: str) -> str | None:
        return _filter_attribute_with_index(tag, attr, value, attachable)

    return _run_nh3_clean(source_html, _attr_filter)


def _collect_output_cids(fragment: str) -> list[str]:
    """Return distinct casefolded Content-IDs from ``<img>`` in ``fragment``."""
    tree = html5lib.parseFragment(fragment, treebuilder="etree")
    seen: set[str] = set()
    ordered: list[str] = []
    img_tag = f"{_XHTML_NS}img"
    for el in tree.iter():
        if el.tag != img_tag:
            continue
        src = el.attrib.get("src")
        if not src:
            continue
        decoded = _decode_cid_from_url(src)
        if not decoded:
            continue
        key = decoded.casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered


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
    attachable = _index_attachable_parts(message)
    fragment = _clean_fragment(source_html, attachable)
    output_keys = _collect_output_cids(fragment)
    inline_parts = tuple(attachable[key] for key in output_keys if key in attachable)
    rejection = verify_quoted_html(fragment, inline_parts=inline_parts)
    return QuotableOriginal(
        html_fragment=fragment,
        inline_parts=inline_parts,
        rejection_reason=rejection,
    )


def _verify_attribute_filter(tag: str, attr: str, value: str) -> str | None:
    return _filter_attribute_with_index(tag, attr, value, None)


def verify_quoted_html(
    html_text: str, *, inline_parts: Sequence[InlinePart] = ()
) -> str | None:
    """Fail-closed safety post-condition gate on the quote fragment and inline parts.

    Re-parses ``html_text`` with ``html5lib`` (independent of ``nh3``'s
    ``html5ever``), verifies every element/attribute/URL/style against the
    allowlists, checks ``nh3.clean`` idempotence, and verifies bidirectional
    equality between output ``img@src`` ``cid:`` IDs and ``inline_parts``.
    """
    attached_keys: set[str] = set()
    for part in inline_parts:
        maintype = part.maintype.lower()
        subtype = part.subtype.lower()
        if maintype != "image" or subtype == "svg+xml":
            return (
                f"inline part {part.content_id!r} has disallowed type "
                f"{maintype}/{subtype}"
            )
        if _has_control_char(part.content_id) or (
            part.filename is not None and _has_control_char(part.filename)
        ):
            return f"inline part {part.content_id!r} carries a control character"
        attached_keys.add(part.content_id.casefold())

    tree = html5lib.parseFragment(html_text, treebuilder="etree")
    output_cid_keys: set[str] = set()
    for el in tree.iter():
        if not isinstance(el.tag, str):
            return "quoted HTML retained a comment or processing instruction"
        if el.tag == "DOCUMENT_FRAGMENT":
            continue
        if not el.tag.startswith(_XHTML_NS):
            return f"quoted HTML retained non-XHTML element {el.tag!r}"
        tag_name = el.tag[len(_XHTML_NS) :]
        if tag_name not in ALLOWED_TAGS:
            return f"quoted HTML retained disallowed tag <{tag_name}>"
        allowed_attrs = ALLOWED_ATTRIBUTES.get(tag_name, frozenset())
        for attr_name, attr_val in el.attrib.items():
            if "{" in attr_name:
                return f"quoted HTML retained namespaced attribute {attr_name!r}"
            if tag_name == "a" and attr_name == "rel":
                if attr_val != LINK_REL:
                    return f"quoted HTML retained unexpected <a rel={attr_val!r}>"
                continue
            if attr_name not in allowed_attrs:
                return (
                    f"quoted HTML retained disallowed attribute "
                    f"{attr_name!r} on <{tag_name}>"
                )
            if attr_name == "style":
                if _sanitise_style(attr_val) != attr_val:
                    return "quoted HTML retained non-canonical or unsafe style"
            elif tag_name == "a" and attr_name == "href":
                norm = _normalise_url(attr_val)
                if norm != attr_val or _url_scheme(norm) not in _ALLOWED_LINK_SCHEMES:
                    return f"quoted HTML retained disallowed link href {attr_val!r}"
            elif tag_name == "img" and attr_name == "src":
                norm = _normalise_url(attr_val)
                if norm != attr_val:
                    return f"quoted HTML retained unnormalised img src {attr_val!r}"
                scheme = _url_scheme(norm)
                if scheme in _ALLOWED_REMOTE_IMAGE_SCHEMES:
                    continue
                if scheme == "data":
                    if not _is_allowed_data_image(norm):
                        return "quoted HTML retained disallowed data: img src"
                    continue
                if scheme == "cid":
                    decoded = _decode_cid_from_url(norm)
                    if not decoded or norm != _canonical_cid_url(decoded):
                        return (
                            f"quoted HTML retained non-canonical cid src {attr_val!r}"
                        )
                    output_cid_keys.add(decoded.casefold())
                    continue
                return f"quoted HTML retained disallowed img src scheme {scheme!r}"

    if output_cid_keys != attached_keys:
        return "quoted HTML img cid references do not match attached inline parts"

    recleaned = _run_nh3_clean(html_text, _verify_attribute_filter)
    if recleaned != html_text:
        return "quoted HTML failed sanitiser idempotence check"
    return None
