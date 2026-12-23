import pytest

from bellhop.envelope import render
from bellhop.transcripts.antigravity import recorded_input

ENVELOPE = render("bh_fixture", "dispatcher", "fixture challenge", 0)
REQUEST = f"<USER_REQUEST>\n{ENVELOPE}\n</USER_REQUEST>"
INPUT = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": REQUEST}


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
