"""Email text to plain text (FR-49, S-28). Standard library only; nothing is fetched or rendered.

Order: pick the plain part (else HTML → text, with scripts, styles, images, comments and quoted
blocks dropped) → Unicode NFKC → control and zero-width characters out → quoted replies cut →
every URL, `www.` address and `mailto:` → "[link]" → whitespace collapsed → cut at max_chars.
"""

import re
import unicodedata
from html.parser import HTMLParser

from assistant.integrations.gmail import MessageText

LINK = "[link]"
_SKIP_TAGS = {"script", "style", "head", "title", "noscript", "template", "svg", "object", "iframe", "blockquote"}
_BREAK_TAGS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "hr", "section"}
_VOID = {"br", "hr", "img", "meta", "link", "input", "area", "base", "col", "embed", "source", "track", "wbr"}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip: list[str] = []  # open skipped elements

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = " ".join(v or "" for k, v in attrs if k == "class")
        if tag not in _VOID and (self.skip or tag in _SKIP_TAGS or "gmail_quote" in classes):
            self.skip.append(tag)  # also a quoted Gmail reply (<div class="gmail_quote">)
            return
        if tag in _BREAK_TAGS:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.skip and tag in _BREAK_TAGS:
            self.out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.skip:
            if tag in self.skip:
                while self.skip and self.skip.pop() != tag:
                    pass
            return
        if tag in _BREAK_TAGS:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(data)

    # comments, <!doctype>, processing instructions: dropped (HTMLParser ignores them by default)


def html_to_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    return "".join(parser.out)


_INVISIBLE = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb]"
)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,20}://\S+|\bwww\.\S+|\bmailto:\S+")
_QUOTE_START = re.compile(r"(?im)^(?:on\b(?:.|\n){0,300}?\bwrote:|-{2,}\s*original message\s*-{2,}|from:\s.+\n\s*sent:\s.+)")


def strip_quotes(text: str) -> str:
    """Drop everything from the first quoted-reply header on, and any line starting with ">"."""
    match = _QUOTE_START.search(text)
    if match:
        text = text[: match.start()]
    return "\n".join(line for line in text.split("\n") if not line.lstrip().startswith(">"))


def collapse(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.split("\n")]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def clean_text(message: MessageText, max_chars: int) -> str:
    plain = (message.plain or "").strip()
    text = message.plain if plain else html_to_text(message.html or "")
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _INVISIBLE.sub("", text.replace("\t", " "))
    text = strip_quotes(text)
    text = _URL.sub(LINK, text)
    return collapse(text)[:max_chars]
