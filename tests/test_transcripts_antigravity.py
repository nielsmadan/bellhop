import hashlib
import json
from pathlib import Path

import pytest

from bellhop.envelope import render
from bellhop.transcripts.antigravity import contains_input, recorded_input

ENVELOPE = render("bh_fixture", "dispatcher", "fixture challenge", 0)
REQUEST = f"<USER_REQUEST>\n{ENVELOPE}\n</USER_REQUEST>"
INPUT = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": REQUEST}


def test_confirmation_requires_a_complete_new_record_after_the_captured_prefix(
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    entry = json.dumps(INPUT).encode()
    prefix = entry + b"\n"
    digest = hashlib.sha256(prefix).hexdigest()
    path.write_bytes(prefix)
    assert not contains_input(path, len(prefix), digest, ENVELOPE)
    path.write_bytes(prefix + entry)
    assert not contains_input(path, len(prefix), digest, ENVELOPE)
    path.write_bytes(prefix + entry + b"\n")
    assert contains_input(path, len(prefix), digest, ENVELOPE)
    path.write_bytes(b" " * len(prefix) + entry + b"\n")
    assert not contains_input(path, len(prefix), digest, ENVELOPE)


def test_original_input_can_include_native_metadata() -> None:
    record = {
        **INPUT,
        "content": f"{REQUEST}\n<ADDITIONAL_METADATA>\nfixture\n</ADDITIONAL_METADATA>",
    }
    assert recorded_input(record, ENVELOPE)


@pytest.mark.parametrize(
    "change",
    [
        {"source": "SYSTEM"},
        {"type": "MODEL_RESPONSE"},
        {"status": "PENDING"},
        {"content": f"<USER_REQUEST>\nquoted: {ENVELOPE}\n</USER_REQUEST>"},
        {"content": REQUEST.replace("fixture challenge", "different challenge")},
        {"content": REQUEST.replace("bh_fixture", "bh_fixture2")},
        {"content": f"<ADDITIONAL_METADATA>\n{REQUEST}</ADDITIONAL_METADATA>"},
    ],
)
def test_only_the_delivered_envelope_counts(change: dict[str, str]) -> None:
    assert not recorded_input({**INPUT, **change}, ENVELOPE)
