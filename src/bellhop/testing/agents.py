import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from bellhop.testing.screens import Agent

MODELS: dict[Agent, str] = {
    "claude": "haiku",
    "codex": "gpt-6-luna",
    "pi": "openrouter/deepseek/deepseek-v4.1-flash",
}
CODEX_EFFORT = "low"
CODEX_FEATURE = re.compile(r"[a-z][a-z0-9_]*")
PINNED_FEATURES = {"shell_snapshot": False}
PI_THINKING = "off"
PASSTHROUGH = (
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SOPS_SECRETS",
    "SOPS_AGE_KEY_FILE",
)
CLAUDE_MD_NAMES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".claude/rules/**")


class AgentSetupError(RuntimeError):
    pass


@dataclass(frozen=True)
class Binary:
    agent: Agent
    path: Path
    version: str


@dataclass(frozen=True)
class PiEntry:
    runtime: Path
    script: Path
    node_path: str


@dataclass(frozen=True)
class Layout:
    root: Path
    runtime_dir: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def claude_dir(self) -> Path:
        return self.home / ".claude"

    @property
    def codex_dir(self) -> Path:
        return self.home / ".codex"

    @property
    def pi_dir(self) -> Path:
        return self.home / ".pi" / "agent"

    @property
    def xdg(self) -> Path:
        return self.root / "xdg"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def hls(self) -> Path:
        return self.xdg / "data" / "hooklinesinker" / "bin" / "hooklinesinker"


def _version(argv: Sequence[str], env: Mapping[str, str]) -> str:
    result = subprocess.run(
        list(argv), capture_output=True, text=True, timeout=60, env=dict(env), check=False
    )
    found = re.search(r"(\d+\.\d+\.\d+\S*)", result.stdout + result.stderr)
    if found is None:
        raise AgentSetupError(f"cannot read a version from {argv[0]}")
    return found.group(1)


def resolve_binary(agent: Agent, env: Mapping[str, str]) -> Binary:
    found = shutil.which(agent, path=env.get("PATH", os.defpath))
    if found is None:
        raise AgentSetupError(f"{agent} not found on PATH")
    path = Path(found)
    return Binary(agent, path, _version([str(path), "--version"], env))


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _resolve_node(token: str, search_path: str) -> Path | None:
    if Path(token).name != "node":
        return None
    if Path(token).is_absolute():
        candidate = Path(token)
        return candidate.resolve() if _is_executable(candidate) else None
    found = shutil.which(token, path=search_path)
    return Path(found).resolve() if found is not None else None


def _pi_from_shim(shim: Path, text: str, search_path: str) -> PiEntry | None:
    found = re.search(r"target=(\S+)", text)
    if found is None:
        return None
    node = _resolve_node("node", search_path)
    if node is None:
        return None
    modules = shim.parent.parent
    return PiEntry(
        node,
        (shim.parent / found.group(1)).resolve(),
        f"{modules}:{modules / '.mise' / 'node_modules'}",
    )


def _pi_from_shebang(shim: Path, text: str, search_path: str) -> PiEntry | None:
    lines = text.splitlines()
    if not lines or not lines[0].startswith("#!"):
        return None
    try:
        tokens = shlex.split(lines[0][2:])
    except ValueError:
        return None
    if not tokens:
        return None
    if Path(tokens[0]).name == "env":
        args = [token for token in tokens[1:] if not token.startswith("-")]
        runtime = _resolve_node(args[0], search_path) if args else None
    else:
        runtime = _resolve_node(tokens[0], search_path)
    if runtime is None:
        return None
    return PiEntry(runtime, shim.resolve(), "")


def _pi_from_exec(shim: Path, text: str, search_path: str) -> PiEntry | None:
    base = shim.resolve().parent
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or not line.startswith("exec "):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            return None
        match tokens:
            case ["exec", runtime_token, script_token, *_]:
                pass
            case _:
                return None
        if any(char in token for token in (runtime_token, script_token) for char in ("$", "`")):
            return None
        if script_token.startswith("-"):
            return None
        runtime = _resolve_node(runtime_token, search_path)
        if runtime is None:
            return None
        return PiEntry(runtime, (base / script_token).resolve(), "")
    return None


def pi_entry(shim: Path, search_path: str) -> PiEntry:
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise AgentSetupError(f"cannot read {shim}: {error.strerror or error}") from error
    for parser in (_pi_from_shebang, _pi_from_shim, _pi_from_exec):
        entry = parser(shim, text, search_path)
        if entry is not None:
            return entry
    raise AgentSetupError(f"cannot find the node script behind {shim}")


def pi_launcher(layout: Layout, entry: PiEntry) -> Path:
    launcher = layout.root / "bin" / "pi"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not launcher.is_symlink():
        launcher.symlink_to(entry.runtime)
    return launcher


def isolated_env(layout: Layout, environ: Mapping[str, str]) -> dict[str, str]:
    kept = {key: environ[key] for key in PASSTHROUGH if key in environ}
    return kept | {
        "HOME": str(layout.home),
        "CLAUDE_CONFIG_DIR": str(layout.claude_dir),
        "CODEX_HOME": str(layout.codex_dir),
        "PI_CODING_AGENT_DIR": str(layout.pi_dir),
        "XDG_DATA_HOME": str(layout.xdg / "data"),
        "XDG_STATE_HOME": str(layout.xdg / "state"),
        "XDG_CONFIG_HOME": str(layout.xdg / "config"),
        "XDG_CACHE_HOME": str(layout.xdg / "cache"),
        "BELLHOP_RUNTIME_DIR": str(layout.runtime_dir),
        "TMPDIR": str(layout.tmp),
        "TERM": "tmux-256color",
        "DISABLE_AUTOUPDATER": "1",
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
    }


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _write_json(path: Path, payload: object) -> None:
    _write_atomic(path, json.dumps(payload, indent=2) + "\n")


def _read_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def claude_md_excludes(work: Path, user_home: Path) -> list[str]:
    dirs = [*work.parents, user_home]
    return list(dict.fromkeys(str(d / name) for d in dirs for name in CLAUDE_MD_NAMES))


def write_claude_home(
    layout: Layout,
    works: Sequence[Path],
    version: str,
    user_home: Path,
    allowed: Sequence[str] = (),
) -> None:
    config_path = layout.claude_dir / ".claude.json"
    existing = _read_json(config_path)
    known = existing.get("projects")
    projects = (known if isinstance(known, dict) else {}) | {
        str(work.resolve()): {
            "hasTrustDialogAccepted": True,
            "hasCompletedProjectOnboarding": True,
            "projectOnboardingSeenCount": 1,
        }
        for work in works
    }
    _write_json(
        config_path,
        existing
        | {
            "hasCompletedOnboarding": True,
            "theme": "dark",
            "numStartups": 1,
            "autoUpdates": False,
            "lastReleaseNotesSeen": version,
            "officialMarketplaceAutoInstallAttempted": True,
            "projects": projects,
        },
    )
    settings_path = layout.claude_dir / "settings.json"
    settings = _read_json(settings_path)
    excludes = claude_md_excludes(layout.work.resolve(), user_home)
    _write_json(
        settings_path,
        settings
        | {
            "autoUpdates": False,
            "claudeMdExcludes": excludes,
            "permissions": {"allow": [f"Bash({command})" for command in allowed]},
        },
    )


def write_codex_home(
    layout: Layout, works: Sequence[Path], user_auth: Path, features: Sequence[str] = ()
) -> None:
    if not user_auth.is_file():
        raise AgentSetupError(f"{user_auth} missing; isolated Codex cannot authenticate")
    odd = [f for f in features if not CODEX_FEATURE.fullmatch(f)]
    if odd:
        raise AgentSetupError(f"not a codex feature name: {', '.join(map(repr, odd))}")
    pinned = [f for f in features if f in PINNED_FEATURES]
    if pinned:
        raise AgentSetupError(f"pinned off for the smoke run: {', '.join(pinned)}")
    switches = PINNED_FEATURES | dict.fromkeys(features, True)
    lines = [
        f"model = {json.dumps(MODELS['codex'])}",
        f"model_reasoning_effort = {json.dumps(CODEX_EFFORT)}",
        "check_for_update_on_startup = false",
        "",
        "[analytics]",
        "enabled = false",
        "",
        "[feedback]",
        "enabled = false",
        "",
        "[features]",
        *(f"{name} = {json.dumps(on)}" for name, on in switches.items()),
        "",
        "[notice]",
        "hide_full_access_warning = true",
        "hide_rate_limit_model_nudge = true",
        "",
    ]
    for work in works:
        lines += [f"[projects.{json.dumps(str(work.resolve()))}]", 'trust_level = "trusted"', ""]
    layout.codex_dir.mkdir(parents=True, exist_ok=True)
    _write_atomic(layout.codex_dir / "config.toml", "\n".join(lines))
    link = layout.codex_dir / "auth.json"
    if not link.is_symlink():
        link.symlink_to(user_auth)


def write_pi_home(layout: Layout, version: str) -> None:
    provider, model = MODELS["pi"].split("/", 1)
    settings_path = layout.pi_dir / "settings.json"
    _write_json(
        settings_path,
        {
            "defaultProvider": provider,
            "defaultModel": model,
            "defaultThinkingLevel": PI_THINKING,
            "defaultProjectTrust": "always",
            "packages": [],
            "enableInstallTelemetry": False,
            "lastChangelogVersion": version,
            "quietStartup": True,
        },
    )


def make_work(layout: Layout, name: str) -> Path:
    work = layout.work / name
    work.mkdir(parents=True, exist_ok=True)
    if not (work / ".git").exists():
        subprocess.run(
            ["git", "init", "-q", str(work)],
            capture_output=True,
            timeout=30,
            check=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(layout.home)},
        )
    return work


CODEX_POLICY = ("-a", "on-request", "-s", "read-only")


def codex_argv(
    program: Sequence[str], policy: Sequence[str], arguments: Sequence[str]
) -> list[str]:
    return [*program, "-m", MODELS["codex"], *policy, *arguments]


def launch_argv(
    binary: Binary,
    sops_exec: Path | None,
    *,
    session_id: str | None = None,
    extra: Sequence[str] = (),
    prompt: str | None = None,
    pi_prefix: Sequence[str] = (),
) -> list[str]:
    tail = [prompt] if prompt is not None else []
    match binary.agent:
        case "claude":
            if sops_exec is None:
                raise AgentSetupError("sops-exec is required to launch claude")
            sid = ["--session-id", session_id] if session_id else []
            return [
                str(sops_exec),
                str(binary.path),
                *sid,
                "--model",
                MODELS["claude"],
                "--permission-mode",
                "default",
                *extra,
                *tail,
            ]
        case "codex":
            return codex_argv([str(binary.path)], CODEX_POLICY, [*extra, *tail])
        case "pi":
            if sops_exec is None:
                raise AgentSetupError("sops-exec is required to launch pi")
            sid = ["--session-id", session_id] if session_id else []
            return [
                str(sops_exec),
                *pi_prefix,
                "--model",
                MODELS["pi"],
                "--thinking",
                PI_THINKING,
                *sid,
                *extra,
                *tail,
            ]
