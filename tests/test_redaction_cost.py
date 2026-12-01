"""Redaction must stay fast on hostile text and must redact exactly what it always did.

The middleware redacts every request header and query value on the event loop, so a header that made the
token pattern slow froze every request. The reference pattern below is the one used before the fix.
"""
import random
import re
import time

import pytest

from blocks_genesis._lmt.redaction import REDACTED, redact_value, sanitize_dict

REFERENCE_JWT = re.compile(r"eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
REFERENCE_GRANT_ID = re.compile(r"dg_[0-9a-fA-F]{64}")

TIME_LIMIT_SECONDS = 0.25

HOSTILE_TEXTS = {
    "eyJ repeated": "eyJ" * 30000,
    "eyJ repeated then one segment": "eyJ" * 30000 + ".a",
    "eyJ repeated then two dots and nothing": "eyJ" * 30000 + ".a.",
    "eyJ then one long run": "eyJ" + "A" * 90000,
    "eyJ.a repeated": "eyJ.a" * 20000,
    "eyJa.b. repeated": "eyJa.b." * 12000,
    "dg_ with hex repeated": ("dg_" + "a" * 63) * 1400,
    "run of dots": "." * 90000,
}


def reference_redact(value: str) -> str:
    return REFERENCE_GRANT_ID.sub(REDACTED, REFERENCE_JWT.sub(REDACTED, value))


@pytest.mark.parametrize("text", HOSTILE_TEXTS.values(), ids=HOSTILE_TEXTS.keys())
def test_hostile_text_is_redacted_within_the_time_limit(text):
    started = time.perf_counter()
    redact_value(text)
    assert time.perf_counter() - started < TIME_LIMIT_SECONDS


def test_a_hostile_header_does_not_slow_sanitizing_a_request():
    headers = {"x-trace": "eyJ" * 20000, "accept": "application/json"}

    started = time.perf_counter()
    sanitized = sanitize_dict(headers)

    assert time.perf_counter() - started < TIME_LIMIT_SECONDS
    assert sanitized["accept"] == "application/json"


def test_a_token_after_a_long_hostile_run_is_still_redacted():
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln"

    assert redact_value("eyJ" * 20000 + " " + token) == "eyJ" * 20000 + " " + REDACTED


@pytest.mark.parametrize("text, expected", [
    ("Bearer eyJhbGci.eyJzdWIi.c2ln done", f"Bearer {REDACTED} done"),
    ("abc.eyJx.y.z", f"abc.{REDACTED}"),
    ("tokeneyJhbGci.eyJzdWIi.c2ln", f"token{REDACTED}"),
    ("id_token_eyJhbGci.eyJzdWIi.c2ln", f"id_token_{REDACTED}"),
    ("eyJhbGci.eyJzdWIi.", REDACTED),
    ("eyJhbGci.eyJzdWIi", "eyJhbGci.eyJzdWIi"),
    ("eyJ", "eyJ"),
    ("", ""),
])
def test_redaction_results_for_known_shapes(text, expected):
    assert redact_value(text) == expected


def test_redaction_matches_the_previous_pattern_on_random_text():
    random.seed(20261130)
    pieces = ["eyJ", "ey", "J", ".", ".", "-", "_", "a", "Z", "0", " ", "=", ":", "dg_", "x" * 5, "e"]
    for _ in range(20000):
        text = "".join(random.choice(pieces) for _ in range(random.randint(0, 40)))
        assert redact_value(text) == reference_redact(text), text
