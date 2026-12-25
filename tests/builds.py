import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import venv
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.metadata import distribution
from pathlib import Path
from typing import Any

import bellhop
from bellhop.store import connect
from conftest import FAKE_HLS, FakeHls

SOURCE = Path(bellhop.__file__).resolve().parent
WAIT_SECONDS = 20.0
QUICK_LOOKS = {"LOOK_EVERY = timedelta(seconds=5)": "LOOK_EVERY = timedelta(seconds=0.2)"}
QUICK_PASSES = {"TICK_SECONDS = 1.0": "TICK_SECONDS = 0.1"}
SCRIPT = "#!{python}\nimport sys\n\nfrom bellhop.cli import main\n\nsys.exit(main())\n"
BEFORE_HANDOVERS = {
    'if arguments[:1] == ["_drain"]:': 'if arguments == ["_drain"]:',
    "drain_main(os.environ, arguments[1:])": "drain_main(os.environ)",
}


def rewrite(path: Path, changes: Mapping[str, str]) -> None:
    text = path.read_text()
    for old, new in changes.items():
        assert text.count(old) == 1, f"{path}: {old!r}"
        text = text.replace(old, new)
    path.write_text(text)


@dataclass(frozen=True)
class Build:
    root: Path

    @property
    def script(self) -> Path:
        return self.root / "bin" / "bellhop"

    @property
    def package(self) -> Path:
        return next(self.root.glob("lib/python*/site-packages")) / "bellhop"

    def change(self, module: str, changes: Mapping[str, str]) -> None:
        rewrite(self.package / module, changes)


def make_build(root: Path) -> Build:
    venv.create(root, symlinks=True)
    site = next(root.glob("lib/python*/site-packages"))
    shutil.copytree(SOURCE, site / "bellhop", ignore=shutil.ignore_patterns("__pycache__"))
    info = site / "bellhop-0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Name: bellhop\nVersion: {distribution('bellhop').version}\n")
    script = root / "bin" / "bellhop"
    script.write_text(SCRIPT.format(python=root / "bin" / "python"))
    script.chmod(0o755)
    build = Build(root)
    build.change("build.py", QUICK_LOOKS)
    build.change("drain.py", QUICK_PASSES)
    return build


def make_checkout(root: Path) -> Build:
    build = make_build(root / ".venv")
    source = root / "src" / "bellhop"
    source.parent.mkdir()
    build.package.rename(source)
    (next((root / ".venv").glob("lib/python*/site-packages")) / "bellhop.pth").write_text(
        f"{source.parent}\n"
    )
    return build


def point(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    fresh = link.with_name(f".{link.name}.new")
    fresh.symlink_to(target)
    os.replace(fresh, link)


def eventually(check: Callable[[], object], seconds: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return bool(check())


@dataclass(frozen=True)
class Machine:
    home: Path
    state_home: Path

    @property
    def state(self) -> Path:
        return self.state_home / "bellhop"

    @property
    def link(self) -> Path:
        return self.home / "opt" / "bin" / "bellhop"

    @property
    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.state_home),
            "PATH": f"{self.link.parent}{os.pathsep}{os.defpath}",
            "BELLHOP_RUNTIME_DIR": os.environ["BELLHOP_RUNTIME_DIR"],
            "BELLHOP_HOOKLINESINKER": str(FAKE_HLS),
            "FAKE_HLS_OUTPUT": str(self.home / "sessions.json"),
            "BELLHOP_FAKE_ROUTES": str(self.home / "routes.json"),
        }

    def install(self, build: Build) -> None:
        point(self.link, build.script)

    def reachable(self, answer: bool) -> None:
        path = self.home / "routes.json"
        fresh = path.with_suffix(".new")
        settings = {"reachable": answer}
        fresh.write_text(json.dumps({"log": str(self.home / "pushes.jsonl"), "default": settings}))
        os.replace(fresh, path)

    def run(
        self, program: Path, *arguments: str, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [program, *arguments],
            env=self.env | dict(env or {}),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def store(self) -> sqlite3.Connection:
        return connect(self.state / "bellhop.sqlite")

    def status(self) -> dict[str, Any]:
        try:
            raw: dict[str, Any] = json.loads((self.state / "drain.status.json").read_text())
        except FileNotFoundError:
            return {}
        return raw

    def drains(self, build: Build) -> bool:
        return str(self.status().get("build")).startswith(f"{build.package.resolve()} ")

    def events(self, event: str) -> list[dict[str, Any]]:
        path = self.state / "trace.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if (row["src"], row["event"]) == ("drain", event)]

    def pushed(self) -> list[str]:
        path = self.home / "pushes.jsonl"
        texts = (
            [json.loads(line)["text"] for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )
        return [re.sub(r"^\[bellhop .*?\] ", "", text) for text in texts]


def make_machine(home: Path, state_home: str = "state") -> Machine:
    home.mkdir()
    process = {"pid": os.getpid(), "startedAt": "2026-11-13T09:00:00Z"}
    sessions = [FakeHls.record("claude", "s1", process=process)]
    (home / "sessions.json").write_text(
        json.dumps({"protocol": 1, "sessions": sessions, "problems": []})
    )
    machine = Machine(home, home / state_home)
    machine.reachable(False)
    return machine
