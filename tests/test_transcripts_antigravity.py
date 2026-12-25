import hashlib
import io
import json
import os
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from types import TracebackType
from typing import Self, cast

import pytest

from bellhop.delivery import Channel, confirm_if_seen, push
from bellhop.envelope import prefix, render
from bellhop.routes.fake import FakeRoute
from bellhop.store import Push, claim, connect, insert_message, record_outcome
from bellhop.transcripts import antigravity
from bellhop.transcripts.antigravity import (
    checkpoint,
    contains_input,
    has_prompt_prefix,
    recorded_input,
)
from conftest import (
    ANTIGRAVITY_GENERATION,
    NOW,
    append_native_input,
    make_message,
    native_session,
)

OLD_LIMIT = 8 * 1024 * 1024
MAX_PIECE = 64 * 1024
ENVELOPE = render("bh_fixture", "dispatcher", "fixture challenge", 0)
REQUEST = f"<USER_REQUEST>\n{ENVELOPE}\n</USER_REQUEST>"
INPUT = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": REQUEST}


def _filler_bytes(minimum_bytes: int) -> bytes:
    line = json.dumps({"type": "MODEL_RESPONSE", "content": "x" * 1000}).encode() + b"\n"
    repeats = (minimum_bytes + len(line) - 1) // len(line)
    return line * repeats


def _padded_input_line(envelope: str, total_bytes: int) -> bytes:
    base = {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{envelope}\n</USER_REQUEST>",
        "pad": "",
    }
    raw = json.dumps(base).encode() + b"\n"
    pad_len = total_bytes - len(raw)
    assert pad_len >= 0
    base["pad"] = "p" * pad_len
    result = json.dumps(base).encode() + b"\n"
    assert len(result) == total_bytes
    return result


class _RecordingBinaryIO:
    def __init__(
        self,
        inner: io.BufferedReader,
        reads: list[int | None],
        on_read: Callable[[int], None] | None = None,
    ) -> None:
        self._inner = inner
        self._reads = reads
        self._on_read = on_read

    def read(self, size: int | None = -1) -> bytes:
        self._reads.append(size)
        data = self._inner.read() if size is None else self._inner.read(size)
        if self._on_read is not None:
            self._on_read(len(self._reads))
        return data

    def __enter__(self) -> Self:
        self._inner.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._inner.__exit__(exc_type, exc, tb)


def _spy_open(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    on_read: Callable[[int], None] | None = None,
) -> tuple[list[int], list[int | None]]:
    opens: list[int] = []
    reads: list[int | None] = []
    real_open = Path.open

    def wrapped(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        handle = real_open(self, mode, *args, **kwargs)  # type: ignore[call-overload]
        if self == target and mode == "rb":
            opens.append(1)
            return _RecordingBinaryIO(cast(io.BufferedReader, handle), reads, on_read)
        return handle

    monkeypatch.setattr(Path, "open", wrapped)
    return opens, reads


def test_confirmation_requires_a_complete_new_record_after_the_captured_prefix(
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    entry = json.dumps(INPUT).encode()
    prefix_bytes = entry + b"\n"
    digest = hashlib.sha256(prefix_bytes).hexdigest()
    path.write_bytes(prefix_bytes)
    assert not contains_input(path, len(prefix_bytes), digest, ENVELOPE)
    path.write_bytes(prefix_bytes + entry)
    assert not contains_input(path, len(prefix_bytes), digest, ENVELOPE)
    path.write_bytes(prefix_bytes + entry + b"\n")
    assert contains_input(path, len(prefix_bytes), digest, ENVELOPE)
    path.write_bytes(b" " * len(prefix_bytes) + entry + b"\n")
    assert not contains_input(path, len(prefix_bytes), digest, ENVELOPE)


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


def test_checkpoint_push_and_confirmation_work_above_eight_mib(
    tmp_path: Path, native_transcript: Path
) -> None:
    history = _filler_bytes(OLD_LIMIT + 4096)
    native_transcript.write_bytes(history)
    session = native_session(native_transcript)

    captured = checkpoint(session)
    assert captured == (native_transcript, len(history), hashlib.sha256(history).hexdigest())

    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        pending = insert_message(
            conn, make_message(1, harness="antigravity", target=session.session_id)
        )
        route = FakeRoute()
        sent = push(conn, pending, session, Channel(route), NOW, interrupt=False)
        assert (sent.state, sent.transcript_offset, sent.transcript_prefix) == (
            "sent",
            len(history),
            hashlib.sha256(history).hexdigest(),
        )
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "sent"
        append_native_input(native_transcript, route.pushes[0][1])
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "confirmed"


def test_start_prompt_is_found_above_eight_mib_and_stops_at_first_match(
    monkeypatch: pytest.MonkeyPatch, native_transcript: Path
) -> None:
    session = native_session(native_transcript)
    start_envelope = render("bh_000000000001", "dispatcher", "start prompt", 0)
    filler = _filler_bytes(OLD_LIMIT + 4096)

    native_transcript.write_bytes(filler)
    append_native_input(native_transcript, start_envelope)
    assert has_prompt_prefix(session, prefix("bh_000000000001"))

    native_transcript.write_bytes(b"")
    append_native_input(native_transcript, start_envelope)
    with native_transcript.open("ab") as handle:
        handle.write(b"not json\n")
        handle.write(filler)
    opens, reads = _spy_open(monkeypatch, native_transcript)
    assert has_prompt_prefix(session, prefix("bh_000000000001"))
    assert len(opens) == 1
    assert len(reads) == 1
    assert reads[0] is not None and 0 < reads[0] <= MAX_PIECE


def test_above_limit_leaves_message_sent_and_rejects_oversized_parts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_transcript: Path
) -> None:
    limit = 320
    monkeypatch.setattr(antigravity, "LIMIT", limit)
    session = native_session(native_transcript)

    too_big = b'{"a":"' + b"x" * (limit - 8) + b'"}\n'
    assert len(too_big) == limit + 1
    native_transcript.write_bytes(too_big)
    assert checkpoint(session) is None
    assert not contains_input(
        native_transcript, len(too_big), hashlib.sha256(too_big).hexdigest(), ENVELOPE
    )

    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        pending = insert_message(
            conn, make_message(1, harness="antigravity", target=session.session_id)
        )
        route = FakeRoute()
        sent = push(conn, pending, session, Channel(route), NOW, interrupt=False)
        assert (sent.state, sent.transcript_offset) == ("sent", None)
        append_native_input(native_transcript, route.pushes[0][1])
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "sent"

        small_prefix = b'{"ok":1}\n'
        native_transcript.write_bytes(small_prefix)
        pending_two = insert_message(
            conn, make_message(2, harness="antigravity", target=session.session_id)
        )
        sent_two = push(conn, pending_two, session, Channel(route), NOW, interrupt=False)
        envelope_two = route.pushes[-1][1]
        assert sent_two.state == "sent"
        assert sent_two.transcript_offset == len(small_prefix)

        exact_line = _padded_input_line(envelope_two, limit)
        native_transcript.write_bytes(small_prefix + exact_line)
        assert contains_input(
            native_transcript,
            len(small_prefix),
            hashlib.sha256(small_prefix).hexdigest(),
            envelope_two,
        )
        native_transcript.write_bytes(exact_line)
        assert has_prompt_prefix(session, prefix(pending_two.id))

        over_line = _padded_input_line(envelope_two, limit + 1)
        native_transcript.write_bytes(small_prefix + over_line)
        assert not contains_input(
            native_transcript,
            len(small_prefix),
            hashlib.sha256(small_prefix).hexdigest(),
            envelope_two,
        )
        assert confirm_if_seen(conn, sent_two, session, None, NOW).state == "sent"

        native_transcript.write_bytes(over_line)
        assert not has_prompt_prefix(session, prefix(pending_two.id))

        entry = _padded_input_line(envelope_two, 200)
        extra = b'{"b":"' + b"y" * (limit - 200 - 8) + b'"}\n'
        assert len(entry) + len(extra) == limit + 1
        native_transcript.write_bytes(small_prefix + entry + extra)
        assert confirm_if_seen(conn, sent_two, session, None, NOW).state == "sent"
        native_transcript.write_bytes(small_prefix + extra + entry)
        assert confirm_if_seen(conn, sent_two, session, None, NOW).state == "sent"
        native_transcript.write_bytes(too_big + entry)
        assert not has_prompt_prefix(session, prefix(pending_two.id))

        monkeypatch.setattr(antigravity, "LIMIT", MAX_PIECE * 3)
        multi_ok = entry + _filler_bytes(MAX_PIECE * 2)
        assert len(multi_ok) <= MAX_PIECE * 3
        native_transcript.write_bytes(small_prefix + multi_ok)
        assert contains_input(
            native_transcript,
            len(small_prefix),
            hashlib.sha256(small_prefix).hexdigest(),
            envelope_two,
        )
        multi_over = entry + _filler_bytes(MAX_PIECE * 3)
        assert len(multi_over) > MAX_PIECE * 3
        native_transcript.write_bytes(small_prefix + multi_over)
        assert not contains_input(
            native_transcript,
            len(small_prefix),
            hashlib.sha256(small_prefix).hexdigest(),
            envelope_two,
        )


def test_old_receipt_is_confirmed_by_new_code_and_checkpoint_keeps_stored_meaning(
    tmp_path: Path, native_transcript: Path
) -> None:
    session = native_session(native_transcript)
    history = _filler_bytes(4096)
    native_transcript.write_bytes(history)
    old_offset = len(history)
    old_digest = hashlib.sha256(history).hexdigest()

    assert checkpoint(session) == (native_transcript, old_offset, old_digest)

    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        pending = insert_message(
            conn, make_message(1, harness="antigravity", target=session.session_id)
        )
        old_push = Push(
            session.session_id,
            "antigravity-language-server",
            old_offset,
            native_transcript,
            ANTIGRAVITY_GENERATION,
            old_digest,
            0,
            harness="antigravity",
        )
        assert claim(conn, pending.id, old_push, NOW)
        sent = record_outcome(
            conn, pending.id, FakeRoute().push(session, "x", interrupt=False), NOW
        )
        with native_transcript.open("ab") as handle:
            handle.write(_filler_bytes(OLD_LIMIT + 4096))
        append_native_input(native_transcript, render(pending.id, pending.sender, pending.body, 0))
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "confirmed"


def test_reads_are_bounded_to_chunks_and_use_one_open_file(
    monkeypatch: pytest.MonkeyPatch, native_transcript: Path
) -> None:
    session = native_session(native_transcript)
    history = _filler_bytes(MAX_PIECE * 4 + 123)
    native_transcript.write_bytes(history)

    opens, reads = _spy_open(monkeypatch, native_transcript)
    captured = checkpoint(session)
    assert captured == (native_transcript, len(history), hashlib.sha256(history).hexdigest())
    assert len(opens) == 1
    assert len(reads) > 1
    assert all(size is not None and 0 < size <= MAX_PIECE for size in reads)

    tail_filler = _filler_bytes(MAX_PIECE * 2 + 77)
    with native_transcript.open("ab") as handle:
        handle.write(tail_filler)
    append_native_input(native_transcript, ENVELOPE)

    opens, reads = _spy_open(monkeypatch, native_transcript)
    assert contains_input(native_transcript, captured[1], captured[2], ENVELOPE)
    assert len(opens) == 1
    assert len(reads) > 4
    assert all(size is not None and 0 < size <= MAX_PIECE for size in reads)

    opens, reads = _spy_open(monkeypatch, native_transcript)
    assert has_prompt_prefix(session, prefix("bh_fixture"))
    assert len(opens) == 1
    assert len(reads) > 4
    assert all(size is not None and 0 < size <= MAX_PIECE for size in reads)


def test_evidence_rules_chunk_boundaries_and_replacement_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_transcript: Path
) -> None:
    session = native_session(native_transcript)
    entry = json.dumps(INPUT).encode()

    native_transcript.write_bytes(entry)
    assert checkpoint(session) is None

    prefix_bytes = b'{"ok":1}\n'
    digest = hashlib.sha256(prefix_bytes).hexdigest()
    native_transcript.write_bytes(prefix_bytes[:-1])
    assert not contains_input(native_transcript, len(prefix_bytes), digest, ENVELOPE)

    native_transcript.write_bytes(prefix_bytes + b"not json\n" + entry + b"\n")
    assert not contains_input(native_transcript, len(prefix_bytes), digest, ENVELOPE)

    native_transcript.write_bytes(prefix_bytes + entry + b"\n" + b'{"partial')
    assert contains_input(native_transcript, len(prefix_bytes), digest, ENVELOPE)

    boundary_pad = _padded_input_line(ENVELOPE, MAX_PIECE)
    native_transcript.write_bytes(prefix_bytes + boundary_pad)
    assert contains_input(native_transcript, len(prefix_bytes), digest, ENVELOPE)
    assert has_prompt_prefix(session, prefix("bh_fixture"))

    newline_at_chunk_start = b'{"x":"' + b"a" * (MAX_PIECE - len(prefix_bytes) - 8) + b'"}\n'
    assert (len(prefix_bytes) + len(newline_at_chunk_start) - 1) == MAX_PIECE
    native_transcript.write_bytes(prefix_bytes + newline_at_chunk_start + entry + b"\n")
    assert contains_input(native_transcript, len(prefix_bytes), digest, ENVELOPE)

    original_prefix = _filler_bytes(MAX_PIECE * 2)
    original_digest = hashlib.sha256(original_prefix).hexdigest()
    native_transcript.write_bytes(original_prefix + b'{"other":1}\n')
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(original_prefix + entry + b"\n")

    def swap_after_first_read(call_index: int) -> None:
        if call_index == 1 and replacement.exists():
            os.replace(replacement, native_transcript)

    opens, _ = _spy_open(monkeypatch, native_transcript, on_read=swap_after_first_read)
    assert not contains_input(native_transcript, len(original_prefix), original_digest, ENVELOPE)
    assert len(opens) == 1
    assert contains_input(native_transcript, len(original_prefix), original_digest, ENVELOPE)
