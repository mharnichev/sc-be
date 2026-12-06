"""HTML fragment policy shared by product writes and legacy response serialization."""

from __future__ import annotations

import re
from html.parser import HTMLParser

import nh3


_SPACE = r"(?:\s|&nbsp;|&#160;|&#x0*a0;)*+"
_TITLE = rf"{_SPACE}(?:Опис|Description)(?:{_SPACE}:{_SPACE}|{_SPACE})"
_ATTRIBUTES = r"(?:\s[^<>]*)?"
_LEADING_DESCRIPTION_HEADING = re.compile(
    rf"\A{_SPACE}(?:"
    rf"<p{_ATTRIBUTES}>{_SPACE}(?:<(strong|b){_ATTRIBUTES}>{_TITLE}</\1>{_SPACE}|{_TITLE})</p>"
    rf"|<(h[2-6]){_ATTRIBUTES}>{_TITLE}</\2>)",
    re.IGNORECASE,
)


def remove_leading_description_heading(value: str | None) -> str | None:
    if value is None:
        return None
    while match := _LEADING_DESCRIPTION_HEADING.match(value):
        value = value[match.end():]
    return value


_PRODUCT_HTML = nh3.Cleaner(
    tags={
        "p", "br", "div", "span", "strong", "em", "b", "i", "u", "s",
        "ul", "ol", "li", "h2", "h3", "h4", "h5", "h6", "blockquote",
        "code", "pre", "a",
    },
    attributes={"a": {"href", "title"}},
    clean_content_tags={
        "script", "style", "iframe", "object", "embed", "svg", "math",
        "template", "noscript", "textarea", "title",
    },
    url_schemes={"http", "https", "mailto"},
    link_rel="noopener noreferrer",
    strip_comments=True,
)


def sanitize_product_html(value: str | None) -> str | None:
    """Keep inert product formatting; never trust stored or imported HTML as safe.

    Relative links are permitted by nh3's default URL policy, but executable URL
    schemes, inline styles, event handlers, images and foreign namespaces are not.
    Response sanitization deliberately leaves the underlying ORM record untouched.
    """
    return None if value is None else _PRODUCT_HTML.clean(value)


class _ProductDescriptionText(HTMLParser):
    _BOUNDARIES = {'br', 'div', 'p', 'ul', 'ol', 'li', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre'}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._BOUNDARIES:
            self.parts.append(' ')

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BOUNDARIES:
            self.parts.append(' ')


def product_description_text(value: str | None) -> str | None:
    if not value:
        return None
    parser = _ProductDescriptionText()
    parser.feed(sanitize_product_html(value) or '')
    parser.close()
    return ' '.join(''.join(parser.parts).split())[:1000].rstrip() or None
