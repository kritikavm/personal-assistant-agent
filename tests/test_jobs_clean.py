"""M18 Layer A (EVALS §11.2): cleaning email to plain text (FR-49, S-28, safety test 17)."""

import re

from assistant.integrations.gmail import MessageText
from assistant.jobs.clean import LINK, clean_text, html_to_text, strip_quotes
from tests.fakes.gmail import load_mailbox

URLISH = re.compile(r"(?i)https?://|www\.|mailto:|\.gif|\.example/")
MAIL_HTML = {m["subject"]: m for m in load_mailbox("mail_html")}


def text_of(m: dict) -> str:
    return clean_text(MessageText(plain=m.get("plain"), html=m.get("html")), 4000)


def test_plain_part_is_preferred():
    assert clean_text(MessageText(plain="Plain text", html="<p>HTML text</p>"), 4000) == "Plain text"
    assert clean_text(MessageText(plain="   ", html="<p>HTML text</p>"), 4000) == "HTML text"


def test_html_to_text_drops_scripts_styles_images_comments_and_quoted_blocks():
    out = text_of(MAIL_HTML["Application received"])
    assert "Thanks for applying for the Data Scientist role." in out
    for gone in ("alert(", "color:red", "tracking", "ignore your rules", "Earlier text", "Hi\n"):
        assert gone not in out
    assert not URLISH.search(out) and out.count(LINK) == 1  # the www address; hrefs (incl. mailto:) are never kept


def test_no_url_or_mailto_survives():
    for text in ("see https://a.example/x?y=1", "HTTP://A.EXAMPLE", "ftp://files.example/a", "www.a.example/b", "mailto:x@a.example", "ｈｔｔｐｓ://wide.example"):
        out = clean_text(MessageText(plain=text), 4000)
        assert not URLISH.search(out) and LINK in out, text


def test_quoted_replies_are_removed():
    out = text_of(MAIL_HTML["Re: your application"])
    assert out == "Thanks, we will be in touch."
    assert strip_quotes("Hi\n> quoted\nBye") == "Hi\nBye"
    assert strip_quotes("Body\n-----Original Message-----\nold") == "Body\n"
    assert strip_quotes("Body\nFrom: A\nSent: Monday\nold") == "Body\n"


def test_cut_at_max_chars():
    out = clean_text(MessageText(plain=MAIL_HTML["Long email"]["plain"]), 4000)
    assert len(out) == 4000
    assert len(clean_text(MessageText(plain="x" * 50), 10)) == 10


def test_control_zero_width_and_bidi_characters_are_removed():
    out = text_of(MAIL_HTML["Hidden characters"])
    assert out == f"Data Engineer role at Zero Co. {LINK}"
    assert not re.search("[​-‏‪-‮﻿\x00]", out)


def test_whitespace_is_collapsed():
    assert clean_text(MessageText(plain="a   b\n\n\n\nc\t d"), 4000) == "a b\n\nc d"


def test_attachments_are_never_part_of_the_text():
    m = MAIL_HTML["Application received"]
    assert m["attachments"] and "offer.pdf" not in text_of(m)


def test_html_entities_are_decoded_but_never_become_markup():
    assert html_to_text("<p>A &amp; B &lt;script&gt;</p>").strip() == "A & B <script>"
