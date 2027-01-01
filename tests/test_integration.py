import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from bellhop.cli import main
from bellhop.routes.unix import deliver_header, exchange
from conftest import check_golden

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "src" / "bellhop" / "_integrations" / "pi" / "bellhop.ts"
OPENCODE_PLUGIN = ROOT / "src" / "bellhop" / "_integrations" / "opencode" / "bellhop.ts"
TYPES = ROOT / ".cache" / "typescript" / "node_modules"
TSC = TYPES / "typescript" / "bin" / "tsc"
NODE = shutil.which("node")
UV = shutil.which("uv")
SEND_BUFFER = 2048
UV_CACHE = os.environ.get("UV_CACHE_DIR", str(ROOT / ".cache" / "uv"))

FAKE_PI = """
const mod = await import(process.argv[2]);
const calls = [];
const handlers = {};
const pi = {
  on: (name, fn) => { handlers[name] = fn; },
  sendUserMessage: (text, options) => calls.push({ text, options: options ?? null }),
};
mod.default(pi);
const net = await import("node:net");
const fs = await import("node:fs");
const socket = `${process.env.BELLHOP_RUNTIME_DIR}/pi-${process.pid}.sock`;
const ask = (payload) => new Promise((resolve, reject) => {
  const c = net.connect(socket, () => c.end(payload));
  let buf = "";
  c.on("data", (d) => (buf += d));
  c.on("end", () => resolve(buf));
  c.on("error", reject);
});
let sid = "s1";
const ctx = { sessionManager: { getSessionId: () => sid, getSessionFile: () => "/t/s1.jsonl" } };
await handlers.session_start({}, ctx);
for (let i = 0; i < 50 && !fs.existsSync(socket); i++) await new Promise((r) => setTimeout(r, 20));
const mode = fs.statSync(socket).mode & 0o777;
const replies = [];
const send = (when, id, body, count) =>
  ask(`deliver ${when} ${id} ${count ?? Buffer.byteLength(body)}\\n${body}`);
replies.push(await ask("ping\\n"));
replies.push(await send("boundary", "s1", "hello \\u00e9"));
replies.push(await send("interrupt", "s1", "now"));
replies.push(await send("boundary", "s1", ""));
replies.push(await send("boundary", "s0", "for the old session"));
replies.push(await ask("deliver boundary s1\\nno byte count"));
replies.push(await send("boundary", "s1", "cut short", 4000));
await handlers.session_before_compact({}, ctx);
replies.push(await send("boundary", "s1", "while compacting"));
await handlers.session_compact({}, ctx);
sid = null;
replies.push(await send("boundary", "s1", "to a session that has no id"));
await handlers.session_shutdown({ reason: "quit" }, ctx);
console.log(JSON.stringify({ replies, calls, mode, left: fs.existsSync(socket) }));
process.exit(0);
"""


def test_show_prints_the_packaged_file_and_where_pi_loads_it(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "/opt/pi-agent")

    assert main(["integration", "show", "pi", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    fields = payload["integration"]
    assert Path(fields["file"]).read_text() == EXTENSION.read_text()
    assert fields["install_dir"] == "/opt/pi-agent/extensions"
    assert "install: bellhop integration export pi --to /opt/pi-agent/extensions" in fields["lines"]
    check_golden("integration-show", payload, {str(Path(fields["file"])): "<packaged>"})


def test_show_claude_prints_the_mcp_server_line_and_names_no_install_dir(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["integration", "show", "claude", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    fields = payload["integration"]
    assert fields["install_dir"] is None
    assert (
        "install for every session: claude mcp add --scope user bellhop -- bellhop _relay"
        in fields["lines"]
    )
    check_golden("integration-show-claude", payload, {str(Path(fields["file"])): "<packaged>"})


def test_export_claude_writes_an_mcp_config_that_starts_the_relay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "claude"

    assert main(["integration", "export", "claude", "--to", str(target)]) == 0

    config = json.loads((target / "bellhop-mcp.json").read_text())
    assert config == {"mcpServers": {"bellhop": {"command": "bellhop", "args": ["_relay"]}}}
    assert capsys.readouterr().out.startswith("exported the claude integration to ")


def test_export_copies_the_extension_and_writes_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "exts"

    assert main(["integration", "export", "pi", "--to", str(target), "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    exported = target.resolve() / "bellhop.ts"
    assert [path.name for path in target.iterdir()] == ["bellhop.ts"]
    assert exported.read_text() == EXTENSION.read_text()
    assert payload["integration"] == {"harness": "pi", "file": str(exported)}
    check_golden("integration-export", payload, {str(exported): "<exported>"})


def export_pi(target: Path) -> Path:
    assert main(["integration", "export", "pi", "--to", str(target)]) == 0
    return target / "bellhop.ts"


@pytest.mark.parametrize("harness", ["claude", "opencode", "pi", "skill"])
def test_exporting_an_identical_file_again_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], harness: str
) -> None:
    argv = ["integration", "export", harness, "--to", str(tmp_path / "out"), "--json"]
    assert main(argv) == 0
    exported = Path(json.loads(capsys.readouterr().out)["integration"]["file"])
    os.utime(exported, ns=(0, 0))
    os.utime(exported.parent, ns=(0, 0))
    inode = exported.stat().st_ino

    assert main(argv) == 0

    info = exported.stat()
    assert (info.st_ino, info.st_mtime_ns, exported.parent.stat().st_mtime_ns) == (inode, 0, 0)


def edit(path: Path) -> None:
    path.write_text("edited")


def append(path: Path) -> None:
    with path.open("a") as handle:
        handle.write("extra")


def narrow(path: Path) -> None:
    path.chmod(0o600)


def hardlink(path: Path) -> None:
    os.link(path, path.parent.parent / "other-name")


def symlink_to_a_copy(path: Path) -> None:
    copy = path.parent.parent / "copy"
    path.rename(copy)
    path.symlink_to(copy)


def fifo(path: Path) -> None:
    path.unlink()
    os.mkfifo(path)


@pytest.mark.parametrize("change", [edit, append, narrow, hardlink, symlink_to_a_copy, fifo])
def test_export_replaces_anything_but_an_identical_private_copy(
    tmp_path: Path, change: Callable[[Path], None]
) -> None:
    exported = export_pi(tmp_path / "out")
    change(exported)

    export_pi(tmp_path / "out")

    info = exported.lstat()
    assert (stat.S_ISREG(info.st_mode), stat.S_IMODE(info.st_mode), info.st_nlink) == (
        True,
        0o644,
        1,
    )
    assert exported.read_bytes() == EXTENSION.read_bytes()


def test_export_replaces_a_symlink_instead_of_writing_through_it(tmp_path: Path) -> None:
    target = tmp_path / "exts"
    target.mkdir(mode=0o700)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (target / "bellhop.ts").symlink_to(victim)

    assert main(["integration", "export", "pi", "--to", str(target)]) == 0

    assert victim.read_text() == "keep"
    assert (target / "bellhop.ts").is_symlink() is False


def test_export_refuses_a_directory_others_can_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)

    assert main(["integration", "export", "pi", "--to", str(shared)]) == 2

    assert capsys.readouterr().err == (
        f"bellhop: {shared} must be owned by you and writable only by you\n"
    )


def test_export_into_an_unwritable_place_is_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")

    assert main(["integration", "export", "pi", "--to", str(blocker / "sub")]) == 1

    assert capsys.readouterr().err.startswith(f"bellhop: cannot export to {blocker / 'sub'}: ")


def test_integration_needs_an_action(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["integration"]) == 2

    assert "ACTION" in capsys.readouterr().err


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_extension_answers_the_wire_and_cleans_up_its_socket(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    script = tmp_path / "fake-pi.mjs"
    script.write_text(FAKE_PI)
    try:
        result = subprocess.run(
            [str(NODE), str(script), str(EXTENSION)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "BELLHOP_RUNTIME_DIR": str(runtime)},
        )
        assert result.returncode == 0, result.stderr
        outcome = json.loads(result.stdout.strip().splitlines()[-1])
        assert outcome["replies"] == [
            'ok pong {"wire":2,"session":"s1","transcript":"/t/s1.jsonl"}\n',
            "ok followUp\n",
            "ok steer\n",
            "error empty message\n",
            "error session_mismatch s1\n",
            "error wire_version\n",
            "error truncated\n",
            "busy compacting\n",
            "error session_mismatch unknown\n",
        ]
        assert outcome["calls"] == [
            {"text": "hello é", "options": {"deliverAs": "followUp"}},
            {"text": "now", "options": {"deliverAs": "steer"}},
        ]
        assert (outcome["mode"], outcome["left"]) == (0o600, False)
        assert runtime.stat().st_mode & 0o777 == 0o700
    finally:
        shutil.rmtree(runtime, ignore_errors=True)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_extension_will_not_listen_in_a_directory_others_can_read(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    runtime.mkdir(mode=0o755)
    runtime.chmod(0o755)
    script = tmp_path / "start.mjs"
    script.write_text(
        "const mod = await import(process.argv[2]); const h = {};"
        "mod.default({ on: (n, f) => { h[n] = f; }, sendUserMessage: () => {} });"
        "await h.session_start({}, {}); await new Promise((r) => setTimeout(r, 300));"
        "process.exit(0);"
    )

    subprocess.run(
        [str(NODE), str(script), str(EXTENSION)],
        timeout=30,
        check=True,
        env={**os.environ, "BELLHOP_RUNTIME_DIR": str(runtime)},
    )

    assert stat.S_IMODE(runtime.stat().st_mode) == 0o755
    assert list(runtime.iterdir()) == []


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_extension_type_checks_against_pis_types(tmp_path: Path) -> None:
    package = TYPES / "@earendil-works" / "pi-coding-agent"
    assert TSC.exists() and (package / "dist" / "index.d.ts").exists(), "run `just typescript`"
    config = {
        "compilerOptions": {
            "strict": True,
            "noEmit": True,
            "target": "es2022",
            "module": "esnext",
            "moduleResolution": "bundler",
            "skipLibCheck": True,
            "types": ["node"],
            "typeRoots": [str(TYPES / "@types")],
            "paths": {"@earendil-works/pi-coding-agent": [str(package / "dist" / "index.d.ts")]},
        },
        "files": [str(EXTENSION)],
    }
    (tmp_path / "tsconfig.json").write_text(json.dumps(config))

    result = subprocess.run(
        [str(NODE), str(TSC), "-p", str(tmp_path / "tsconfig.json")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.packaging
@pytest.mark.skipif(UV is None, reason="uv not installed")
def test_the_wheel_carries_the_skill_and_the_integrations(tmp_path: Path) -> None:
    assert UV is not None
    result = subprocess.run(
        [UV, "build", "--wheel", "--out-dir", str(tmp_path), str(ROOT)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env={
            **os.environ,
            "UV_CACHE_DIR": UV_CACHE,
        },
    )
    assert result.returncode == 0, result.stderr
    wheel = next(tmp_path.glob("bellhop-*.whl"))

    names = zipfile.ZipFile(wheel).namelist()
    assert "bellhop/_integrations/pi/bellhop.ts" in names
    assert "bellhop/_integrations/opencode/bellhop.ts" in names
    assert "bellhop/_integrations/claude/bellhop-mcp.json" in names
    assert "bellhop/_skills/bellhop/SKILL.md" in names


PARITY = """
const mod = await import(process.argv[2]);
console.log(JSON.stringify(mod.runtimeDir(process.env, process.getuid()) ?? null));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        ('runtime_dir = "/tmp/bh-parity"\n', {}, "/tmp/bh-parity"),
        ("runtime_dir = '/tmp/bh-parity'  # here\n", {}, "/tmp/bh-parity"),
        ('runtime_dir = "rel/dir"\n', {}, None),
        (
            'note = """\nruntime_dir = "/tmp/evil"\n"""\nruntime_dir = "/tmp/good"\n',
            {},
            "/tmp/good",
        ),
        ('runtime_dir = "/tmp/a\\u0062"\n', {}, None),
        ("", {"BELLHOP_RUNTIME_DIR": "rt"}, None),
        ("", {}, "default"),
    ],
)
def test_the_extension_picks_the_runtime_dir_bellhop_does(
    tmp_path: Path, config: str, env: dict[str, str], expected: str | None
) -> None:
    config_home = tmp_path / "config"
    (config_home / "bellhop").mkdir(parents=True)
    (config_home / "bellhop" / "config.toml").write_text(config)
    script = tmp_path / "parity.mjs"
    script.write_text(PARITY)
    base = {k: v for k, v in os.environ.items() if k != "BELLHOP_RUNTIME_DIR"}

    result = subprocess.run(
        [str(NODE), str(script), str(EXTENSION)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env={**base, "XDG_CONFIG_HOME": str(config_home), **env},
    )

    chosen = json.loads(result.stdout)
    assert chosen == (f"/tmp/bellhop-{os.getuid()}" if expected == "default" else expected)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_runtime_dir_entry_in_the_way_does_not_crash_pi(tmp_path: Path) -> None:
    runtime = Path(tempfile.mkdtemp(prefix="bh-way-", dir="/tmp"))
    script = tmp_path / "way.mjs"
    script.write_text(
        "const fs = await import('node:fs');"
        "fs.mkdirSync(`${process.env.BELLHOP_RUNTIME_DIR}/pi-${process.pid}.sock/x`, { recursive: true });"
        "const mod = await import(process.argv[2]); const h = {};"
        "mod.default({ on: (n, f) => { h[n] = f; }, sendUserMessage: () => {} });"
        "await h.session_start({}, {}); await new Promise((r) => setTimeout(r, 300));"
        "console.log(JSON.stringify(fs.readdirSync(process.env.BELLHOP_RUNTIME_DIR).sort()));"
    )
    try:
        runtime.chmod(0o700)
        result = subprocess.run(
            [str(NODE), str(script), str(EXTENSION)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "BELLHOP_RUNTIME_DIR": str(runtime)},
        )
    finally:
        shutil.rmtree(runtime, ignore_errors=True)

    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)) == 1


STALL = """
const mod = await import(process.argv[2]);
const calls = [];
const h = {};
mod.default({ on: (n, f) => { h[n] = f; }, sendUserMessage: (text) => calls.push(text.length) });
const ctx = { sessionManager: { getSessionId: () => "s1", getSessionFile: () => "/t/s1.jsonl" } };
await h.session_start({}, ctx);
const fs = await import("node:fs");
const socket = `${process.env.BELLHOP_RUNTIME_DIR}/pi-${process.pid}.sock`;
for (let i = 0; i < 50 && !fs.existsSync(socket); i++) await new Promise((r) => setTimeout(r, 20));
console.log(socket);
const until = Date.now() + 3500;
while (Date.now() < until) {}
await new Promise((r) => setTimeout(r, 1500));
console.log(JSON.stringify(calls));
process.exit(0);
"""


class SmallSendBuffer(socket.socket):
    def __init__(self, family: int = socket.AF_UNIX) -> None:
        super().__init__(family)
        self.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_body_cut_short_by_a_stalled_pi_is_never_delivered(
    tmp_path: Path, short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = SimpleNamespace(socket=SmallSendBuffer, AF_UNIX=socket.AF_UNIX, SHUT_WR=socket.SHUT_WR)
    monkeypatch.setattr("bellhop.routes.unix.socket", small)
    script = tmp_path / "stall.mjs"
    script.write_text(STALL)
    body = "[bellhop bh_1 from x] " + "日" * 7900
    with subprocess.Popen(
        [str(NODE), str(script), str(EXTENSION)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "BELLHOP_RUNTIME_DIR": str(short_tmp)},
    ) as proc:
        assert proc.stdout is not None
        socket_path = Path(proc.stdout.readline().strip())
        result = exchange(socket_path, deliver_header("boundary", "s1", body), body)
        delivered = json.loads(proc.stdout.readline())

    assert result.outcome == "busy"
    assert result.detail.startswith("the write did not finish")
    assert delivered == []


def test_the_skill_exports_into_a_bellhop_folder_the_same_way_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skills = tmp_path / "skills"

    first = main(["integration", "export", "skill", "--to", str(skills)])
    second = main(["integration", "export", "skill", "--to", str(skills)])

    assert (first, second) == (0, 0)
    assert [p.relative_to(skills) for p in sorted(skills.rglob("*"))] == [
        Path("bellhop"),
        Path("bellhop/SKILL.md"),
    ]
    assert (skills / "bellhop" / "SKILL.md").read_text().startswith("---\nname: bellhop\n")
    capsys.readouterr()
    assert main(["integration", "show", "skill"]) == 0
    assert "export skill --to" in capsys.readouterr().out


def test_show_codex_says_there_is_nothing_to_install(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["integration", "show", "codex", "--json"]) == 0

    integration = json.loads(capsys.readouterr().out)["integration"]
    assert (integration["file"], integration["install_dir"]) == (None, None)
    assert integration["lines"][0].startswith("Codex needs nothing installed")


def test_show_antigravity_says_only_interactive_sessions_are_reachable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["integration", "show", "antigravity", "--json"]) == 0

    integration = json.loads(capsys.readouterr().out)["integration"]
    assert (integration["harness"], integration["file"]) == ("antigravity", None)
    assert integration["lines"][0].startswith("Antigravity needs nothing installed in agy")
    assert "--no-server sessions publish no such file" in integration["lines"][2]


def test_export_lists_what_it_accepts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["integration", "export", "codex", "--to", str(tmp_path)]) == 2

    assert "(choose from claude, opencode, pi, skill)" in capsys.readouterr().err.replace("'", "")


def test_show_and_export_opencode_plugin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert main(["integration", "show", "opencode", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    fields = payload["integration"]
    assert fields["harness"] == "opencode"
    assert Path(fields["file"]).read_text() == OPENCODE_PLUGIN.read_text()
    expected_dir = str(tmp_path / "cfg" / "opencode" / "plugins")
    assert fields["install_dir"] == expected_dir
    assert f"install: bellhop integration export opencode --to {expected_dir}" in fields["lines"]

    target = tmp_path / "plugins"
    assert main(["integration", "export", "opencode", "--to", str(target), "--json"]) == 0
    exported_payload = json.loads(capsys.readouterr().out)
    exported = target.resolve() / "bellhop.ts"
    assert [path.name for path in target.iterdir()] == ["bellhop.ts"]
    assert exported.read_text() == OPENCODE_PLUGIN.read_text()
    assert exported_payload["integration"] == {"harness": "opencode", "file": str(exported)}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_opencode_plugin_type_checks_cleanly(tmp_path: Path) -> None:
    assert TSC.exists(), "run `just typescript`"
    config = {
        "compilerOptions": {
            "strict": True,
            "noEmit": True,
            "target": "es2022",
            "module": "esnext",
            "moduleResolution": "bundler",
            "skipLibCheck": True,
            "types": ["node"],
            "typeRoots": [str(TYPES / "@types")],
        },
        "files": [str(OPENCODE_PLUGIN)],
    }
    (tmp_path / "tsconfig.json").write_text(json.dumps(config))

    result = subprocess.run(
        [str(NODE), str(TSC), "-p", str(tmp_path / "tsconfig.json")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        ('runtime_dir = "/tmp/bh-parity"\n', {}, "/tmp/bh-parity"),
        ("runtime_dir = '/tmp/bh-parity'  # here\n", {}, "/tmp/bh-parity"),
        ('runtime_dir = "rel/dir"\n', {}, None),
        ("", {"BELLHOP_RUNTIME_DIR": "rt"}, None),
        ("", {}, "default"),
    ],
)
def test_the_opencode_plugin_picks_the_runtime_dir_bellhop_does(
    tmp_path: Path, config: str, env: dict[str, str], expected: str | None
) -> None:
    config_home = tmp_path / "config"
    (config_home / "bellhop").mkdir(parents=True)
    (config_home / "bellhop" / "config.toml").write_text(config)
    script = tmp_path / "parity-oc.mjs"
    script.write_text(PARITY)
    base = {k: v for k, v in os.environ.items() if k != "BELLHOP_RUNTIME_DIR"}

    result = subprocess.run(
        [str(NODE), str(script), str(OPENCODE_PLUGIN)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env={**base, "XDG_CONFIG_HOME": str(config_home), **env},
    )
    chosen = json.loads(result.stdout)
    assert chosen == (f"/tmp/bellhop-{os.getuid()}" if expected == "default" else expected)


FAKE_OPENCODE = """
const mod = await import(process.argv[2]);
const net = await import("node:net");
const fs = await import("node:fs");
const dir1 = process.argv[3];
const dir2 = process.argv[4];
const sessions = new Map([
  ["ses_root_a", { id: "ses_root_a", location: { directory: dir1 } }],
  ["ses_root_b", { id: "ses_root_b", location: { directory: dir1 } }],
  ["ses_root_c", { id: "ses_root_c", location: { directory: dir2 } }],
  ["ses_odd_reply", { id: "ses_odd_reply", location: { directory: dir1 } }],
  ["ses_child_a", { id: "ses_child_a", parentID: "ses_root_a", location: { directory: dir1 } }],
  ["ses_arch_a", { id: "ses_arch_a", location: { directory: dir1 }, time: { archived: 1 } }],
  ["ses_unbooted", { id: "ses_unbooted", location: { directory: "/unbooted/dir" } }],
]);
const committed = new Map([
  ["ses_root_a", [{ id: "msg_a0", type: "user", text: "[bellhop bh_dup from s] same" }]],
  ["ses_root_b", [{ id: "msg_b0", type: "user", text: "init B" }]],
  ["ses_root_c", [{ id: "msg_c0", type: "user", text: "init C" }]],
  ["ses_odd_reply", [{ id: "msg_o0", type: "user", text: "init O" }]],
]);
const inbox = new Map([["ses_root_a", []], ["ses_root_b", []], ["ses_root_c", []], ["ses_odd_reply", []]]);
const prompts = [];
let seq = 0;
const makeCtx = (dir) => ({
  location: { directory: dir },
  session: {
    get: async ({ sessionID }) => {
      const found = sessions.get(sessionID);
      if (!found) throw new Error("Session.NotFoundError");
      return found;
    },
    prompt: async ({ sessionID, text, delivery }) => {
      const found = sessions.get(sessionID);
      if (!found) throw new Error("Session.NotFoundError");
      seq += 1;
      const id = `msg_${seq}`;
      prompts.push({ dir, sessionID, text, delivery, id });
      inbox.get(sessionID).push({ id, type: "user", text });
      if (sessionID === "ses_odd_reply") return {};
      return { id, sessionID, delivery };
    },
    context: async ({ sessionID }) => committed.get(sessionID) ?? [],
  },
});
const h1 = await mod.default.setup(makeCtx(dir1));
const h2 = await mod.default.setup(makeCtx(dir2));
const socket = `${process.env.BELLHOP_RUNTIME_DIR}/opencode-${process.pid}.sock`;
for (let i = 0; i < 50 && !fs.existsSync(socket); i++) await new Promise((r) => setTimeout(r, 20));
const ask = (payload) => new Promise((resolve, reject) => {
  const c = net.connect(socket, () => c.end(payload));
  let buf = "";
  c.on("data", (d) => (buf += d));
  c.on("end", () => resolve(buf));
  c.on("error", reject);
});
const deliver = (when, sid, body) =>
  ask(`deliver ${when} ${sid} ${Buffer.byteLength(body)}\\n${body}`);
const confirm = (sid, obj) => {
  const raw = JSON.stringify(obj);
  return ask(`confirm ${sid} ${Buffer.byteLength(raw)}\\n${raw}`);
};

const out = {};
out.mode = fs.statSync(socket).mode & 0o777;
out.signals = {
  SIGTERM: process.listeners("SIGTERM").length,
  SIGINT: process.listeners("SIGINT").length,
  SIGHUP: process.listeners("SIGHUP").length,
};
out.ping = await ask("ping\\n");
out.probeA = await ask("probe ses_root_a\\n");
out.probeB = await ask("probe ses_root_b\\n");
out.probeC = await ask("probe ses_root_c\\n");
out.probeChild = await ask("probe ses_child_a\\n");
out.probeArch = await ask("probe ses_arch_a\\n");
out.probeUnbooted = await ask("probe ses_unbooted\\n");
out.probeStale = await ask("probe ses_missing\\n");
out.ckptA = await ask("checkpoint ses_root_a\\n");
out.deliverA = await deliver("boundary", "ses_root_a", "[bellhop bh_dup from s] same");
out.deliverB = await deliver("interrupt", "ses_root_b", "[bellhop bh_b from s] for B");
out.deliverC = await deliver("boundary", "ses_root_c", "[bellhop bh_c from s] for C");
// Held turn: still in inbox, prior identical text must NOT confirm
out.confirmAHeld = await confirm("ses_root_a", { after_id: "msg_a0", native_id: "msg_1", envelope: "[bellhop bh_dup from s] same" });
// Commit inbox for A and confirm
committed.get("ses_root_a").push(...inbox.get("ses_root_a"));
out.confirmAAbsorbed = await confirm("ses_root_a", { after_id: "msg_a0", native_id: "msg_1", envelope: "[bellhop bh_dup from s] same" });
// Compaction drops after_id: succeeds with native_id, fails closed without native_id
committed.set("ses_root_a", [{ id: "msg_1", type: "user", text: "[bellhop bh_dup from s] same" }]);
out.confirmACompactedWithId = await confirm("ses_root_a", { after_id: "msg_a0", native_id: "msg_1", envelope: "[bellhop bh_dup from s] same" });
out.confirmACompactedNoId = await confirm("ses_root_a", { after_id: "msg_a0", native_id: null, envelope: "[bellhop bh_dup from s] same" });
// Post-prompt unexpected reply shape stays ok with null id/session (Python maps to unknown/sent)
out.deliverOdd = await deliver("boundary", "ses_odd_reply", "[bellhop bh_o from s] odd");
// Replacing dir1: the old cleanup leaves the new setup in place
const h1Replacement = await mod.default.setup(makeCtx(dir1));
h1();
out.probeAAfterReplaced = await ask("probe ses_root_a\\n");
// Clean up dir1: socket stays alive for dir2, dir1 roots become inactive_location
h1Replacement();
out.afterCleanup1Exists = fs.existsSync(socket);
out.probeAAfterCleanup1 = await ask("probe ses_root_a\\n");
out.probeCAfterCleanup1 = await ask("probe ses_root_c\\n");
// Clean up dir2: socket is removed
h2();
out.afterCleanup2Exists = fs.existsSync(socket);
out.prompts = prompts;
console.log(JSON.stringify(out));
process.exit(0);
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_opencode_plugin_handles_multi_root_held_turn_multi_location_and_signals(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    dir1 = tmp_path / "loc1"
    dir2 = tmp_path / "loc2"
    dir1.mkdir()
    dir2.mkdir()
    script = tmp_path / "fake-opencode.mjs"
    script.write_text(FAKE_OPENCODE)
    try:
        result = subprocess.run(
            [str(NODE), str(script), str(OPENCODE_PLUGIN), str(dir1), str(dir2)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "BELLHOP_RUNTIME_DIR": str(runtime)},
        )
        assert result.returncode == 0, result.stderr
        out = json.loads(result.stdout.strip().splitlines()[-1])
        assert out["mode"] == 0o600
        assert out["signals"] == {"SIGTERM": 0, "SIGINT": 0, "SIGHUP": 0}
        assert '"harness":"opencode"' in out["ping"]
        assert '"locations":2' in out["ping"]
        assert out["probeA"].startswith("ok root ")
        assert out["probeB"].startswith("ok root ")
        assert out["probeC"].startswith("ok root ")
        assert out["probeChild"] == "error child_session ses_root_a\n"
        assert out["probeArch"] == "error archived_session ses_arch_a\n"
        assert out["probeUnbooted"].startswith("error inactive_location ")
        assert out["probeStale"] == "error session_not_found ses_missing\n"
        assert out["ckptA"] == 'ok checkpoint {"count":1,"last_id":"msg_a0"}\n'
        assert out["deliverA"] == 'ok {"delivery":"queue","id":"msg_1","session":"ses_root_a"}\n'
        assert out["deliverB"] == 'ok {"delivery":"steer","id":"msg_2","session":"ses_root_b"}\n'
        assert out["deliverC"] == 'ok {"delivery":"queue","id":"msg_3","session":"ses_root_c"}\n'
        assert out["confirmAHeld"] == 'ok {"confirmed":false}\n'
        assert out["confirmAAbsorbed"] == 'ok {"confirmed":true,"id":"msg_1"}\n'
        assert out["confirmACompactedWithId"] == 'ok {"confirmed":true,"id":"msg_1"}\n'
        assert out["confirmACompactedNoId"] == 'ok {"confirmed":false}\n'
        assert out["deliverOdd"] == 'ok {"delivery":"queue","id":null,"session":null}\n'
        assert out["probeAAfterReplaced"].startswith("ok root ")
        assert out["afterCleanup1Exists"] is True
        assert out["probeAAfterCleanup1"].startswith("error inactive_location ")
        assert out["probeCAfterCleanup1"].startswith("ok root ")
        assert out["afterCleanup2Exists"] is False
        assert [(p["dir"], p["sessionID"], p["delivery"]) for p in out["prompts"]] == [
            (str(dir1), "ses_root_a", "queue"),
            (str(dir1), "ses_root_b", "steer"),
            (str(dir2), "ses_root_c", "queue"),
            (str(dir1), "ses_odd_reply", "queue"),
        ]
    finally:
        shutil.rmtree(runtime, ignore_errors=True)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_opencode_plugin_does_not_keep_host_alive_or_alter_sigterm(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    loc = tmp_path / "loc"
    loc.mkdir()
    # 1. Server is unref'd so a host with no other handles exits on its own and unlinks its socket.
    unref_script = tmp_path / "unref.mjs"
    unref_script.write_text(
        "const mod = await import(process.argv[2]);"
        "await mod.default.setup({ location: { directory: process.argv[3] }, "
        "session: { get: async () => ({ id: 'ses_1' }), prompt: async () => ({}), context: async () => [] } });"
        "await new Promise((r) => setTimeout(r, 150));"
    )
    res_unref = subprocess.run(
        [str(NODE), str(unref_script), str(OPENCODE_PLUGIN), str(loc)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={**os.environ, "BELLHOP_RUNTIME_DIR": str(runtime)},
    )
    assert res_unref.returncode == 0, res_unref.stderr
    assert list(runtime.glob("opencode-*.sock")) == []

    # 2. SIGTERM terminates the host with default signal disposition (never swallowed).
    sig_script = tmp_path / "sig.mjs"
    sig_script.write_text(
        "const mod = await import(process.argv[2]);"
        "await mod.default.setup({ location: { directory: process.argv[3] }, "
        "session: { get: async () => ({ id: 'ses_1' }), prompt: async () => ({}), context: async () => [] } });"
        "console.log('ready');"
        "setInterval(() => {}, 1000);"
    )
    with subprocess.Popen(
        [str(NODE), str(sig_script), str(OPENCODE_PLUGIN), str(loc)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "BELLHOP_RUNTIME_DIR": str(runtime)},
    ) as proc:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=10)
    assert code == -signal.SIGTERM
    shutil.rmtree(runtime, ignore_errors=True)
