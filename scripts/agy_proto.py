import argparse
import http.client
import ipaddress
import json
import math
import os
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

CONVERSATION_SERVICE = "product.v1.ConversationService"
LANGUAGE_SERVER_SERVICE = "exa.language_server_pb.LanguageServerService"

type DeliveryMode = Literal["idle", "now"]

DELIVERY_STRATEGIES: Mapping[DeliveryMode, str] = {
    "idle": "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE",
    "now": "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
}

RUN_STATE_BUSY: Mapping[str, bool] = {
    "RUN_STATE_IDLE": False,
    "RUN_STATE_RUNNING": True,
    "RUN_STATE_CANCELLING": True,
}

DEFAULT_TIMEOUT_SECONDS = 5.0
SEND_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 3600.0
MAX_SERVER_JSON_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ERROR_PREVIEW = 500
MAX_PORT = 65535
HTTP_OK = 200
ASCII_SPACE = 0x20
ASCII_DEL = 0x7F
C1_MIN = 0x80
C1_MAX = 0x9F


class ProtoError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


@dataclass(frozen=True)
class ServerEndpoint:
    address: str
    csrf_token: str = field(repr=False)
    source: str
    pid: int | None = None


@dataclass(frozen=True)
class Conversation:
    id: str
    title: str
    summary: str
    run_state: str
    update_time: str


def is_busy(run_state: str) -> bool | None:
    return RUN_STATE_BUSY.get(run_state)


def _as_dict(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProtoError(f"expected JSON object for {label}")
    return {str(k): v for k, v in value.items()}


def _optional_dict(data: Mapping[str, object], key: str) -> dict[str, object]:
    value = data.get(key)
    if value is None:
        return {}
    return _as_dict(value, key)


def _optional_str(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _first_str(data: Mapping[str, object], keys: Sequence[str]) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _first_int(
    data: Mapping[str, object], keys: Sequence[str], *, min_value: int | None = None
) -> int | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            if min_value is not None and value < min_value:
                continue
            return value
    return None


def _is_control(ch: str) -> bool:
    code = ord(ch)
    return code < ASCII_SPACE or code == ASCII_DEL or C1_MIN <= code <= C1_MAX


def _has_control_or_space(text: str) -> bool:
    return any(_is_control(ch) or ch.isspace() for ch in text)


def _is_loopback_host(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    if lowered == "localhost":
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def _strip_scheme(address: str) -> str:
    if any(_is_control(ch) for ch in address):
        raise ProtoError(f"invalid server address: {address!r}")
    cleaned = address.strip()
    if not cleaned:
        raise ProtoError("empty server address")
    if "://" in cleaned:
        scheme, rest = cleaned.split("://", 1)
        if scheme.lower() != "http":
            raise ProtoError(f"unsupported scheme in server address: {cleaned}")
        return rest.rstrip("/")
    return cleaned.rstrip("/")


def _split_host_port(address: str) -> tuple[str, int]:
    stripped = _strip_scheme(address)
    if _has_control_or_space(stripped):
        raise ProtoError(f"invalid server address: {address}")
    try:
        parsed = urlsplit(f"http://{stripped}")
    except ValueError as exc:
        raise ProtoError(f"invalid server address: {address}") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ProtoError(f"userinfo is not allowed in server address: {address}")
    host = parsed.hostname
    if not host or parsed.path or parsed.query or parsed.fragment:
        raise ProtoError(f"invalid server address: {address}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ProtoError(f"invalid port in server address: {address}") from exc
    if port is None:
        raise ProtoError(f"missing port in server address: {address}")
    if not (1 <= port <= MAX_PORT):
        raise ProtoError(f"invalid port in server address: {address}")
    if not _is_loopback_host(host):
        raise ProtoError(f"refusing non-loopback server address: {address}")
    return host, port


def _normalize_address(address: str) -> str:
    host, port = _split_host_port(address)
    formatted_host = f"[{host}]" if ":" in host else host
    return f"{formatted_host}:{port}"


def _validate_csrf_token(token: str) -> str:
    if any(_is_control(ch) for ch in token):
        raise ProtoError("invalid CSRF token: contains control characters")
    try:
        token.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise ProtoError("invalid CSRF token: must be latin-1 encodable") from exc
    return token


def _validate_timeout(timeout: float) -> float:
    if not math.isfinite(timeout) or not (0 < timeout <= MAX_TIMEOUT_SECONDS):
        raise ProtoError(f"timeout must be in (0, {MAX_TIMEOUT_SECONDS}], got {timeout}")
    return timeout


def _read_server_file(path: Path, *, check_owner: bool) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ProtoError(f"cannot read {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ProtoError(f"not a regular file: {path}")
        if check_owner and st.st_uid != os.getuid():
            raise ProtoError(f"refusing file owned by uid {st.st_uid}: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SERVER_JSON_BYTES:
                raise ProtoError(f"{path} exceeds {MAX_SERVER_JSON_BYTES} bytes")
            chunks.append(chunk)
    except OSError as exc:
        raise ProtoError(f"cannot read {path}: {exc}") from exc
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtoError(f"invalid UTF-8 in {path}: {exc}") from exc


def _parse_server_json(path: Path, *, check_owner: bool = False) -> ServerEndpoint:
    raw = _read_server_file(path, check_owner=check_owner)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtoError(f"invalid JSON in {path}: {exc}") from exc
    data = _as_dict(parsed, str(path))
    address = _first_str(
        data,
        ("address", "httpAddress", "http_address", "lsAddress", "ls_address", "url"),
    )
    if address is None:
        port = _first_int(
            data,
            ("port", "httpPort", "http_port", "lsPort", "ls_port"),
            min_value=1,
        )
        if port is not None:
            host = _first_str(data, ("host", "hostname")) or "127.0.0.1"
            formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            address = f"{formatted_host}:{port}"
    if address is None:
        keys = ", ".join(sorted(data)) or "<empty>"
        raise ProtoError(f"no server address/port in {path}; keys: {keys}")
    token = _first_str(data, ("csrfToken", "csrf_token", "token")) or ""
    pid = _first_int(data, ("pid", "serverPid", "server_pid"), min_value=1)
    return ServerEndpoint(
        address=_normalize_address(address),
        csrf_token=_validate_csrf_token(token),
        source=str(path),
        pid=pid,
    )


def candidate_server_files(env: Mapping[str, str]) -> tuple[Path, ...]:
    paths: list[Path] = []
    runtime = env.get("XDG_RUNTIME_DIR", "").strip()
    if runtime and Path(runtime).is_absolute():
        paths.append(Path(runtime) / "antigravity-cli" / "cli-server.json")
    home_raw = env.get("HOME", "").strip()
    home = Path(home_raw) if home_raw else Path.home()
    paths.append(home / ".gemini" / "antigravity-cli" / "cli-server.json")
    paths.append(home / ".gemini" / "antigravity" / "cli-server.json")
    return tuple(paths)


def _discover_base(
    env: Mapping[str, str],
    *,
    address: str | None,
    server_json: Path | None,
) -> ServerEndpoint:
    if address is not None:
        return ServerEndpoint(address=_normalize_address(address), csrf_token="", source="flag")
    if server_json is not None:
        try:
            return _parse_server_json(server_json, check_owner=False)
        except FileNotFoundError as exc:
            raise ProtoError(f"cannot read {server_json}: {exc}") from exc
    env_address = env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    if env_address:
        return ServerEndpoint(
            address=_normalize_address(env_address),
            csrf_token="",
            source="env:ANTIGRAVITY_LS_ADDRESS",
        )
    candidates = candidate_server_files(env)
    errors: list[str] = []
    for path in candidates:
        try:
            return _parse_server_json(path, check_owner=True)
        except FileNotFoundError:
            continue
        except ProtoError as exc:
            errors.append(str(exc))
    checked = ", ".join(str(p) for p in candidates)
    detail = f"; errors: {'; '.join(errors)}" if errors else ""
    raise ProtoError(
        f"no agy server found (set ANTIGRAVITY_LS_ADDRESS or start `agy server`; checked {checked}{detail})"
    )


def discover(
    env: Mapping[str, str],
    *,
    address: str | None = None,
    token: str | None = None,
    server_json: Path | None = None,
) -> ServerEndpoint:
    base = _discover_base(env, address=address, server_json=server_json)
    env_token = env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    effective_token = token.strip() if token is not None else (base.csrf_token or env_token)
    return replace(base, csrf_token=_validate_csrf_token(effective_token))


def _csrf_header(service: str) -> str:
    if service.startswith("product.v1."):
        return "x-antigravity-csrf-token"
    return "x-codeium-csrf-token"


def _build_headers(endpoint: ServerEndpoint, service: str, timeout: float) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "Connect-Timeout-Ms": str(max(1, int(timeout * 1000))),
    }
    if endpoint.csrf_token:
        headers[_csrf_header(service)] = _validate_csrf_token(endpoint.csrf_token)
    return headers


def _decode_rpc_response(
    service: str,
    method: str,
    status: int,
    raw: str,
) -> dict[str, object]:
    if status != HTTP_OK:
        preview = raw.strip()
        if len(preview) > MAX_ERROR_PREVIEW:
            preview = f"{preview[:MAX_ERROR_PREVIEW]}..."
        raise ProtoError(
            f"rpc {service}/{method} returned HTTP {status}: {preview or '<empty>'}",
            status=status,
            body=raw,
        )
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtoError(f"rpc {service}/{method} returned invalid JSON: {exc}", body=raw) from exc
    return _as_dict(parsed, f"{service}/{method} response")


def call_rpc(
    endpoint: ServerEndpoint,
    service: str,
    method: str,
    payload: Mapping[str, object],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    validated_timeout = _validate_timeout(timeout)
    host, port = _split_host_port(endpoint.address)
    headers = _build_headers(endpoint, service, validated_timeout)
    encoded = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=validated_timeout)
    try:
        conn.request("POST", f"/{service}/{method}", body=encoded, headers=headers)
        resp = conn.getresponse()
        raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
        status = resp.status
    except (OSError, http.client.HTTPException) as exc:
        raise ProtoError(f"rpc {service}/{method} failed: {exc}") from exc
    finally:
        conn.close()
    if len(raw_bytes) > MAX_RESPONSE_BYTES:
        raise ProtoError(f"rpc {service}/{method} response exceeded {MAX_RESPONSE_BYTES} bytes")
    raw = raw_bytes.decode("utf-8", errors="replace")
    return _decode_rpc_response(service, method, status, raw)


def parse_conversation(raw: object) -> Conversation:
    data = _as_dict(raw, "conversation")
    inner = data.get("conversation")
    if inner is not None:
        data = _as_dict(inner, "conversation")
    annotations = _optional_dict(data, "annotations")
    state = _optional_dict(data, "state")
    return Conversation(
        id=_optional_str(data, "id"),
        title=_optional_str(annotations, "title"),
        summary=_optional_str(state, "summary"),
        run_state=_optional_str(state, "runState"),
        update_time=_optional_str(state, "updateTime"),
    )


def parse_conversations(raw: Mapping[str, object]) -> tuple[Conversation, ...]:
    items = raw.get("conversations")
    if items is None:
        return ()
    if not isinstance(items, list):
        raise ProtoError("expected list for conversations")
    return tuple(parse_conversation(item) for item in items)


def heartbeat(
    endpoint: ServerEndpoint,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    return call_rpc(endpoint, LANGUAGE_SERVER_SERVICE, "Heartbeat", {}, timeout=timeout)


def list_conversations_raw(
    endpoint: ServerEndpoint,
    *,
    page_size: int = 20,
    include_archived: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    return call_rpc(
        endpoint,
        CONVERSATION_SERVICE,
        "ListConversations",
        {"pageSize": page_size, "includeArchived": include_archived},
        timeout=timeout,
    )


def list_conversations(
    endpoint: ServerEndpoint,
    *,
    page_size: int = 20,
    include_archived: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[Conversation, ...]:
    return parse_conversations(
        list_conversations_raw(
            endpoint,
            page_size=page_size,
            include_archived=include_archived,
            timeout=timeout,
        )
    )


def get_conversation_raw(
    endpoint: ServerEndpoint,
    conversation_id: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    return call_rpc(
        endpoint,
        CONVERSATION_SERVICE,
        "GetConversation",
        {"conversationId": conversation_id},
        timeout=timeout,
    )


def get_conversation(
    endpoint: ServerEndpoint,
    conversation_id: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Conversation:
    return parse_conversation(get_conversation_raw(endpoint, conversation_id, timeout=timeout))


def send_message(
    endpoint: ServerEndpoint,
    conversation_id: str,
    text: str,
    *,
    mode: DeliveryMode = "idle",
    blocking: bool = False,
    timeout: float = SEND_TIMEOUT_SECONDS,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "cascadeId": conversation_id,
        "items": [{"text": text}],
        "deliveryStrategy": DELIVERY_STRATEGIES[mode],
        "blocking": blocking,
    }
    return call_rpc(
        endpoint,
        LANGUAGE_SERVER_SERVICE,
        "SendUserCascadeMessage",
        payload,
        timeout=timeout,
    )


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw}") from exc
    if not math.isfinite(value) or not (0 < value <= MAX_TIMEOUT_SECONDS):
        raise argparse.ArgumentTypeError(f"must be in (0, {MAX_TIMEOUT_SECONDS}]: {raw}")
    return value


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {raw}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1: {raw}")
    return value


def _escape_text(text: str) -> str:
    return "".join(f"\\x{ord(ch):02x}" if _is_control(ch) else ch for ch in text)


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def _timeout_for(args: argparse.Namespace, default: float) -> float:
    return default if args.timeout is None else float(args.timeout)


def _cmd_status(args: argparse.Namespace, endpoint: ServerEndpoint) -> None:
    raw = heartbeat(endpoint, timeout=_timeout_for(args, DEFAULT_TIMEOUT_SECONDS))
    if args.raw:
        _print_json(raw)
        return
    pid_part = f" pid={endpoint.pid}" if endpoint.pid is not None else ""
    print(f"ok address={endpoint.address}{pid_part} source={_escape_text(endpoint.source)}")


def _cmd_list(args: argparse.Namespace, endpoint: ServerEndpoint) -> None:
    raw = list_conversations_raw(
        endpoint,
        page_size=args.limit,
        include_archived=args.archived,
        timeout=_timeout_for(args, DEFAULT_TIMEOUT_SECONDS),
    )
    if args.raw:
        _print_json(raw)
        return
    for conv in parse_conversations(raw):
        label = conv.title or conv.summary or "<untitled>"
        print(
            f"{_escape_text(conv.id)}\t{_escape_text(conv.run_state or 'UNKNOWN')}\t{_escape_text(label)}"
        )


def _cmd_get(args: argparse.Namespace, endpoint: ServerEndpoint) -> None:
    raw = get_conversation_raw(
        endpoint,
        args.conversation_id,
        timeout=_timeout_for(args, DEFAULT_TIMEOUT_SECONDS),
    )
    if args.raw:
        _print_json(raw)
        return
    conv = parse_conversation(raw)
    busy = is_busy(conv.run_state)
    label = conv.title or conv.summary or "<untitled>"
    print(
        f"id={_escape_text(conv.id)} run_state={_escape_text(conv.run_state)} "
        f"busy={busy} title={_escape_text(label)}"
    )


def _cmd_send(args: argparse.Namespace, endpoint: ServerEndpoint) -> None:
    raw = send_message(
        endpoint,
        args.conversation_id,
        args.text,
        mode=args.mode,
        blocking=args.blocking,
        timeout=_timeout_for(args, SEND_TIMEOUT_SECONDS),
    )
    _print_json(raw)


def _add_connection_flags(parser: argparse.ArgumentParser, *, suppress_default: bool) -> None:
    default = argparse.SUPPRESS if suppress_default else None
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--address", default=default, help="language server host:port")
    source.add_argument("--server-json", type=Path, default=default, help="path to cli-server.json")
    parser.add_argument("--token", default=default, help="CSRF token override")
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=default,
        help="HTTP timeout in seconds",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agy-proto", allow_abbrev=False)
    _add_connection_flags(parser, suppress_default=False)

    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    _add_connection_flags(common, suppress_default=True)

    raw_parent = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    raw_parent.add_argument("--raw", action="store_true", help="print raw JSON response")

    sub = parser.add_subparsers(dest="command", required=True)

    status_cmd = sub.add_parser(
        "status",
        parents=[common, raw_parent],
        allow_abbrev=False,
        help="discover server and send Heartbeat",
    )
    status_cmd.set_defaults(run=_cmd_status)

    list_cmd = sub.add_parser(
        "list",
        parents=[common, raw_parent],
        allow_abbrev=False,
        help="list conversations",
    )
    list_cmd.add_argument("--limit", type=_positive_int, default=20)
    list_cmd.add_argument("--archived", action="store_true")
    list_cmd.set_defaults(run=_cmd_list)

    get_cmd = sub.add_parser(
        "get",
        parents=[common, raw_parent],
        allow_abbrev=False,
        help="inspect one conversation",
    )
    get_cmd.add_argument("conversation_id")
    get_cmd.set_defaults(run=_cmd_get)

    send_cmd = sub.add_parser(
        "send",
        parents=[common],
        allow_abbrev=False,
        help="deliver a message into a conversation",
    )
    send_cmd.add_argument("conversation_id")
    send_cmd.add_argument("text")
    strategy = send_cmd.add_mutually_exclusive_group()
    strategy.add_argument("--idle", action="store_const", const="idle", dest="mode")
    strategy.add_argument("--now", action="store_const", const="now", dest="mode")
    send_cmd.set_defaults(mode="idle", run=_cmd_send)
    send_cmd.add_argument("--blocking", action="store_true")
    return parser


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.address is not None and args.server_json is not None:
        parser.error("argument --server-json: not allowed with argument --address")
    effective_env = os.environ if env is None else env
    try:
        endpoint = discover(
            effective_env,
            address=args.address,
            token=args.token,
            server_json=args.server_json,
        )
        handler: Callable[[argparse.Namespace, ServerEndpoint], None] = args.run
        handler(args, endpoint)
    except ProtoError as exc:
        print(f"agy-proto: {_escape_text(str(exc))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
