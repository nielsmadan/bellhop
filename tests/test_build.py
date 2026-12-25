import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pytest

from bellhop.build import (
    ASK_AGAIN,
    LOOK_EVERY,
    Followed,
    Look,
    Refused,
    Successor,
    Unanswered,
    Watch,
    ask,
    build_of,
    describe,
    followed,
    launcher,
    leads_here,
    look,
    successor_of,
)
from conftest import NOW

BEFORE: Look = (("/opt/bin/bellhop", (1, 1, 1, 1)),)
AFTER: Look = (("/opt/bin/bellhop", (1, 2, 2, 1)),)
NEXT = Successor("/main-2/bellhop bbb", ("/main-2/bin/python", "-m", "bellhop", "_drain"))


def program(path: Path, body: str = "exit 0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def environment(root: Path) -> Path:
    script = program(root / "bin" / "bellhop")
    (root / "pyvenv.cfg").touch()
    return script


def linked(link: Path, target: Path) -> Path:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


def test_a_build_is_its_folder_and_the_content_of_its_python_files(tmp_path: Path) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    for package in (one, two):
        (package / "cli").mkdir(parents=True)
        (package / "cli" / "a.py").write_text("A = 1\n")
    first = build_of(one)
    os.utime(one / "cli" / "a.py", (1, 1))

    assert first is not None
    assert (build_of(one), first.split()[0]) == (first, str(one))
    assert build_of(two) != first
    (one / "cli" / "a.py").write_text("A = 2\n")
    assert build_of(one) != first


def test_a_build_without_readable_python_files_cannot_be_identified(tmp_path: Path) -> None:
    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    (unreadable / "a.py").symlink_to(tmp_path / "missing.py")
    (tmp_path / "empty").mkdir()

    assert (build_of(tmp_path / "empty"), build_of(unreadable)) == (None, None)


def test_only_a_runnable_file_named_bellhop_is_a_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = program(tmp_path / "bin" / "bellhop")
    plain = tmp_path / "plain" / "bellhop"
    plain.parent.mkdir()
    plain.touch()
    monkeypatch.chdir(tmp_path)

    assert launcher("bin/bellhop") == script
    assert (launcher(str(plain)), launcher(sys.executable), launcher("gone/bellhop")) == (
        None,
        None,
        None,
    )


@dataclass(frozen=True)
class Places:
    root: Path

    @property
    def own(self) -> Path:
        return self.root / "main-1" / "bin" / "bellhop"

    @property
    def link(self) -> Path:
        return self.root / "opt" / "bin" / "bellhop"

    @property
    def worktree(self) -> Path:
        return self.root / "worktree" / ".venv" / "bin" / "bellhop"

    def follows(
        self, through: Path | None, *, real_store: bool = True, installed: bool = True
    ) -> Followed:
        env = {
            "HOME": str(self.root),
            "PATH": f"relative:{self.worktree.parent}:{self.link.parent}",
        }
        if not real_store:
            env["XDG_STATE_HOME"] = str(self.root / "elsewhere")
        return followed(
            env, through, executable=str(self.own.with_name("python")), installed=installed
        )


@pytest.fixture
def places(tmp_path: Path) -> Places:
    made = Places(tmp_path)
    environment(made.own.parent.parent)
    environment(made.worktree.parent.parent)
    return made


def test_a_drainer_follows_the_link_it_was_started_through_whatever_path_says(
    places: Places,
) -> None:
    brew = linked(places.root / "brew" / "bin" / "bellhop", places.own)
    linked(places.link, places.own)

    assert places.follows(brew) == Followed(brew)
    assert places.follows(brew, real_store=False) == Followed(brew)


def test_a_drainer_started_by_a_full_path_follows_path_but_no_environment_on_it(
    places: Places,
) -> None:
    linked(places.link, places.own)

    assert places.follows(places.own) == Followed(places.link, from_path=True)
    assert places.follows(None) == Followed(places.link, from_path=True)
    assert places.follows(places.own, real_store=False) == Followed(places.own)


def test_without_a_safe_candidate_only_an_installed_build_follows_its_own_path(
    places: Places,
) -> None:
    assert places.follows(places.own) == Followed(places.own)
    assert places.follows(places.own, installed=False) == Followed(None)


def test_a_folder_on_path_that_cannot_be_read_or_a_link_loop_is_passed_over(
    places: Places,
) -> None:
    linked(places.link, places.own)
    closed = places.root / "closed"
    closed.mkdir(mode=0)
    loop = linked(places.root / "loop" / "bellhop", places.root / "loop" / "bellhop")
    env = {"HOME": str(places.root), "PATH": f"{closed}:{loop.parent}:{places.link.parent}"}
    executable = str(places.own.with_name("python"))
    try:
        found = followed(env, places.own, executable=executable, installed=True)
    finally:
        closed.chmod(0o700)

    assert found == Followed(places.link, from_path=True)
    assert (launcher(str(loop)), leads_here(loop, executable)) == (None, False)


def test_a_name_leads_here_only_while_it_ends_in_this_environment(places: Places) -> None:
    link = linked(places.link, places.own)

    assert leads_here(link, str(places.own.with_name("python"))) is True
    assert leads_here(link, str(places.worktree.with_name("python"))) is False


def test_a_look_changes_when_the_link_moves_or_a_source_file_changes(places: Places) -> None:
    package = places.root / "package"
    package.mkdir()
    (package / "a.py").write_text("A = 1\n")
    link = linked(places.link, places.own)
    first = look((link, None), package)
    again = look((link, None), package)
    link.unlink()
    gone = look((link, None), package)
    linked(link, places.worktree)
    moved = look((link, None), package)
    (package / "a.py").write_text("A = 10\n")
    edited = look((link, None), package)

    assert again == first
    assert len({first, gone, moved, edited}) == 4


def test_a_build_says_who_it_is_and_how_to_start_its_drainer(tmp_path: Path) -> None:
    package = tmp_path / "site-packages" / "bellhop"
    package.mkdir(parents=True)
    (package / "a.py").touch()
    through = program(tmp_path / "opt" / "bellhop")
    said = describe(["/py", "-m", "bellhop", "_drain"], str(through), package)
    name = program(tmp_path / "bin" / "bellhop", f"test \"$*\" = '_drain --build' && echo '{said}'")

    assert ask(str(name), {}) == Successor(
        build_of(package) or "", ("/py", "-m", "bellhop", "_drain"), str(through), installed=True
    )


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("echo broken >&2; exit 1", "{name} _drain --build exited 1: broken"),
        ("echo hello", "{name} does not say which build it is"),
        ("echo '[]'", "{name} does not say which build it is"),
        (
            """echo '{"build": null, "argv": ["/py"], "launcher": null, "installed": true}'""",
            "{name} cannot tell which build it is",
        ),
        (
            """echo '{"build": "b", "argv": [], "launcher": null, "installed": true}'""",
            "{name} does not say how to start its drainer",
        ),
        ("exec sleep 30", "{name} gave no answer within 0.5s"),
    ],
)
def test_a_build_that_does_not_answer_says_why(tmp_path: Path, body: str, problem: str) -> None:
    name = program(tmp_path / "bellhop", body)

    with pytest.raises(Unanswered) as raised:
        ask(str(name), {"PATH": os.defpath}, timeout=0.5)

    assert str(raised.value) == problem.format(name=name)


def test_a_missing_build_says_so(tmp_path: Path) -> None:
    with pytest.raises(Unanswered, match="does not start: No such file or directory"):
        ask(str(tmp_path / "bellhop"), {})


def test_a_build_from_before_handovers_is_told_from_a_broken_one(tmp_path: Path) -> None:
    refusal = "bellhop: argument COMMAND: invalid choice: '_drain' (choose from 'send')"
    name = program(tmp_path / "bellhop", f'echo "{refusal}" >&2; exit 2')

    answer = ask(str(name), {})

    assert (answer.argv, answer.takes_lock, answer.installed) == (
        (str(name), "_drain"),
        False,
        False,
    )


def test_the_question_ignores_a_callers_python_path(tmp_path: Path) -> None:
    answer = json.dumps({"build": "b", "argv": ["/py"], "launcher": None, "installed": True})
    name = program(tmp_path / "bellhop", f"test -z \"$PYTHONPATH\" && echo '{answer}'")

    assert ask(str(name), {"PYTHONPATH": "/worktree/src"}).build == "b"


def test_a_candidate_from_path_must_be_an_installed_build(tmp_path: Path) -> None:
    answer = json.dumps({"build": "b", "argv": ["/py"], "launcher": None, "installed": False})
    name = program(tmp_path / "bellhop", f"echo '{answer}'")
    followed_link = successor_of(Followed(name), {})

    assert followed_link is not None and followed_link.build == "b"
    with pytest.raises(Refused, match="is not known to be an installed build"):
        successor_of(Followed(name, from_path=True), {})
    assert successor_of(Followed(None), {}) is None


@dataclass
class Eye:
    build: str | None = "/main-1/bellhop aaa"
    known: Look | None = BEFORE
    seen: Look = BEFORE
    answer: Callable[[], Successor | None] = lambda: NEXT
    looks: int = 0
    asked: int = 0
    reports: list[str | None] = field(default_factory=list)

    def look(self) -> Look:
        self.looks += 1
        return self.seen

    def ask(self) -> Successor | None:
        self.asked += 1
        return self.answer()

    def watch(self) -> Watch:
        return Watch(
            self.build, self.look, self.ask, self.reports.append, known=self.known, now=NOW
        )


def answers(watch: Watch, seconds: int) -> list[Successor | None]:
    return [watch.successor(NOW + timedelta(seconds=second)) for second in range(1, seconds + 1)]


def test_nothing_is_asked_while_nothing_was_installed() -> None:
    eye = Eye()

    assert set(answers(eye.watch(), 600)) == {None}

    assert (eye.asked, eye.looks) == (0, 600 // LOOK_EVERY.seconds)


def test_a_new_build_is_asked_once_it_has_stayed_the_same_for_one_more_look() -> None:
    eye = Eye()
    watch = eye.watch()
    eye.seen = AFTER

    found = answers(watch, 2 * LOOK_EVERY.seconds)

    assert (found[-1], set(found[:-1]), eye.asked) == (NEXT, {None}, 1)


def test_an_install_still_in_progress_is_not_asked() -> None:
    eye = Eye()
    watch = eye.watch()
    stamps = iter(range(10, 1000))

    def changing() -> Look:
        return (("/opt/bin/bellhop", (1, 1, next(stamps), 1)),)

    watch.looking = changing

    assert set(answers(watch, 120)) == {None}
    assert eye.asked == 0


def test_a_drainer_that_cannot_tell_its_own_build_stays() -> None:
    eye = Eye(build=None, seen=AFTER)

    assert set(answers(eye.watch(), 120)) == {None}
    assert eye.asked == 0


def test_the_same_build_behind_another_name_is_asked_once() -> None:
    same = Successor("/main-1/bellhop aaa", ("/py",))
    eye = Eye(known=None, answer=lambda: same)

    assert set(answers(eye.watch(), 600)) == {None}
    assert eye.asked == 1


def test_a_build_that_does_not_answer_is_asked_again_each_minute_until_it_does() -> None:
    replies: list[Successor | None] = [None, None, NEXT]

    def answer() -> Successor:
        reply = replies.pop(0)
        if reply is None:
            raise Unanswered("it does not start")
        return reply

    eye = Eye(seen=AFTER, answer=answer)
    found = answers(eye.watch(), 10 + 2 * ASK_AGAIN.seconds)

    assert (found[-1], eye.asked) == (NEXT, 3)
    assert eye.reports == ["it does not start", "it does not start", None]


def test_putting_the_old_build_back_clears_the_reported_problem() -> None:
    def broken() -> Successor:
        raise Unanswered("it does not start")

    eye = Eye(seen=AFTER, answer=broken)
    watch = eye.watch()
    answers(watch, 10)
    eye.seen = BEFORE

    watch.successor(NOW + timedelta(minutes=5))

    assert eye.reports == ["it does not start", None]


def test_a_refused_build_is_not_asked_again_until_something_changes() -> None:
    def refuse() -> Successor:
        raise Refused("a checkout")

    eye = Eye(seen=AFTER, answer=refuse)

    assert set(answers(eye.watch(), 600)) == {None}
    assert (eye.asked, eye.reports[0]) == (1, "a checkout")
