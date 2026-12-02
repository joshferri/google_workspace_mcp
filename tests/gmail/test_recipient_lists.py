"""Recipients given as lists (or list-looking strings) become one header value."""

import base64
from email import message_from_bytes
from email.policy import SMTP

import pytest

from gmail.gmail_tools import _normalize_recipients, _prepare_gmail_message

ADDRESSES = ["a@example.com", "b@example.com", "c@example.com"]
JOINED = "a@example.com, b@example.com, c@example.com"


@pytest.mark.parametrize(
    "value",
    [
        ADDRESSES,
        '["a@example.com","b@example.com","c@example.com"]',
        ' ["a@example.com", "b@example.com", "c@example.com"] ',
        "['a@example.com', 'b@example.com', 'c@example.com']",
    ],
)
def test_list_forms_are_joined(value):
    assert _normalize_recipients(value) == JOINED


@pytest.mark.parametrize(
    "value",
    ["a@example.com", JOINED, "Jane Doe <jane@example.com>"],
)
def test_plain_strings_unchanged(value):
    assert _normalize_recipients(value) == value


def test_empty_values():
    assert _normalize_recipients(None) is None
    assert _normalize_recipients([]) is None
    assert _normalize_recipients(["", "  "]) is None


def _headers_of(raw: str):
    return message_from_bytes(base64.urlsafe_b64decode(raw), policy=SMTP)


def test_prepare_message_joins_list_recipients():
    raw, *_ = _prepare_gmail_message(
        subject="Hi",
        body="Body",
        to='["a@example.com","b@example.com","c@example.com"]',
        cc=["d@example.com", "e@example.com"],
    )
    msg = _headers_of(raw)
    assert msg["To"] == JOINED
    assert msg["Cc"] == "d@example.com, e@example.com"
