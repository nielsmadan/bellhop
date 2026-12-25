import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from bellhop.paths import default_state
from bellhop.text import first_line, reason

NAME = "bellhop"
PACKAGE = Path(__file__).resolve().parent
INSTALL_FOLDERS = frozenset({"site-packages", "dist-packages"})
DRAIN = "_drain"
DESCRIBE = "--build"
ASK_SECONDS = 10.0
LOOK_EVERY = timedelta(seconds=5)
ASK_AGAIN = timedelta(minutes=1)
DIGEST_LENGTH = 12
PYTHON_PATHS = frozenset({"PYTHONPATH", "PYTHONHOME"})
ENVIRONMENT_MARKS = ("pyvenv.cfg", "conda-meta")
NO_DRAIN_OPTIONS = f"{NAME}: argument COMMAND: invalid choice: '{DRAIN}'"

type Stamp = tuple[int, int, int, int]
type Look = tuple[tuple[str, Stamp | None], ...]


class Unanswered(Exception):
    pass


class Refused(Exception):
    pass


@dataclass(frozen=True)
class Successor:
    build: str
    argv: tuple[str, ...]
    launcher: str | None = None
    installed: bool = False
    takes_lock: bool = True


@dataclass(frozen=True)
class Followed:
    name: Path | None
    from_path: bool = False

    @property
    def shown(self) -> str | None:
        return str(self.name) if self.name is not None else None


def sources(package: Path) -> list[Path]:
    return sorted(
        Path(folder, name)
        for folder, _, names in os.walk(package)
        for name in names
        if name.endswith(".py")
    )


def build_of(package: Path = PACKAGE) -> str | None:
    digest = hashlib.sha256()
    try:
        files = sources(package)
        for path in files:
            content = path.read_bytes()
            digest.update(f"{path.relative_to(package)}\0{len(content)}\0".encode() + content)
    except OSError:
        return None
    return f"{package} {digest.hexdigest()[:DIGEST_LENGTH]}" if files else None


def is_installed(package: Path = PACKAGE) -> bool:
    return package.parent.name in INSTALL_FOLDERS


def runs(path: Path) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def launcher(called_by: str) -> Path | None:
    path = Path(called_by)
    return path.absolute() if path.name == NAME and runs(path) else None


def real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def own_folder(executable: str) -> Path:
    return real(Path(executable).parent)


def in_environment(folder: Path) -> bool:
    return any(os.path.exists(folder.parent / mark) for mark in ENVIRONMENT_MARKS)


def on_path(env: Mapping[str, str]) -> Path | None:
    folders = [Path(entry) for entry in env.get("PATH", "").split(os.pathsep)]
    return next(
        (
            folder / NAME
            for folder in folders
            if folder.is_absolute() and runs(folder / NAME) and not in_environment(folder)
        ),
        None,
    )


def followed(
    env: Mapping[str, str], started_through: Path | None, *, executable: str, installed: bool
) -> Followed:
    own = started_through is None or real(started_through.parent) == own_folder(executable)
    if not own or not default_state(env):
        return Followed(started_through)
    found = on_path(env)
    if found is not None:
        return Followed(found, from_path=True)
    return Followed(started_through if installed else None)


def leads_here(name: Path | None, executable: str) -> bool:
    return name is None or real(name).parent == own_folder(executable)


def stamp(path: Path) -> Stamp | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def look(names: Sequence[Path | None], package: Path = PACKAGE) -> Look:
    paths = [*(name for name in names if name is not None), *sources(package)]
    return tuple((str(path), stamp(path)) for path in paths)


def describe(argv: Sequence[str], called_by: str, package: Path = PACKAGE) -> str:
    through = launcher(called_by)
    return json.dumps(
        {
            "build": build_of(package),
            "argv": list(argv),
            "launcher": str(through) if through is not None else None,
            "installed": is_installed(package),
        }
    )


def described(name: str, text: str) -> Successor:
    try:
        raw = json.loads(text)
        build, argv, through = raw["build"], raw["argv"], raw["launcher"]
        installed = raw["installed"] is True
    except (ValueError, TypeError, KeyError) as error:
        raise Unanswered(f"{name} does not say which build it is") from error
    if not isinstance(build, str):
        raise Unanswered(f"{name} cannot tell which build it is")
    if not isinstance(argv, list) or not argv or not all(isinstance(word, str) for word in argv):
        raise Unanswered(f"{name} does not say how to start its drainer")
    return Successor(build, tuple(argv), through if isinstance(through, str) else name, installed)


def own_modules_only(env: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in env.items() if key not in PYTHON_PATHS}


def ask(name: str, env: Mapping[str, str], *, timeout: float = ASK_SECONDS) -> Successor:
    try:
        done = subprocess.run(
            [name, DRAIN, DESCRIBE],
            env=own_modules_only(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise Unanswered(f"{name} gave no answer within {timeout:g}s") from error
    except OSError as error:
        raise Unanswered(f"{name} does not start: {reason(error)}") from error
    said = first_line(done.stderr)
    if said.startswith(NO_DRAIN_OPTIONS):
        return Successor(f"{name}, from before handovers", (name, DRAIN), takes_lock=False)
    if done.returncode != 0:
        raise Unanswered(f"{name} {DRAIN} {DESCRIBE} exited {done.returncode}: {said}")
    return described(name, done.stdout)


def successor_of(target: Followed, env: Mapping[str, str]) -> Successor | None:
    if target.name is None:
        return None
    answer = ask(str(target.name), env)
    if target.from_path and not answer.installed:
        raise Refused(f"{target.name} on PATH is not known to be an installed build")
    return answer


class Watch:
    def __init__(
        self,
        build: str | None,
        looking: Callable[[], Look],
        asking: Callable[[], Successor | None],
        report: Callable[[str | None], None],
        *,
        known: Look | None,
        now: datetime,
    ) -> None:
        self.build = build
        self.looking = looking
        self.asking = asking
        self.report = report
        self.known = known
        self.last = known
        self.next_look = now + LOOK_EVERY

    def successor(self, now: datetime) -> Successor | None:
        if self.build is None or now < self.next_look:
            return None
        self.next_look = now + LOOK_EVERY
        found = self.looking()
        settled, self.last = found == self.last, found
        if found == self.known:
            self.report(None)
            return None
        if not settled:
            return None
        self.next_look = now + ASK_AGAIN
        problem = None
        try:
            answer = self.asking()
        except Unanswered as error:
            self.report(str(error))
            return None
        except Refused as error:
            answer, problem = None, str(error)
        self.report(problem)
        if answer is not None and answer.build != self.build:
            return answer
        self.known = found
        self.next_look = now + LOOK_EVERY
        return None
