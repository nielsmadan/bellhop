import errno
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

from bellhop.codes import HLS_UNAVAILABLE, Code, exit_code_for
from bellhop.models import Message

REFUSAL_ERRNOS = frozenset({errno.EPERM, errno.EACCES})


def is_refusal_errno(error: BaseException) -> bool:
    return isinstance(error, OSError) and error.errno in REFUSAL_ERRNOS


def own_path(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        return is_refusal_errno(error)
    return info.st_uid == os.getuid()


def own_unix_socket(path: Path) -> bool:
    try:
        target = path.resolve()
        info = os.lstat(target)
    except FileNotFoundError:
        return False
    except OSError as error:
        return is_refusal_errno(error)
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()


def is_own_socket_refusal(path: Path, error: BaseException) -> bool:
    if is_refusal_errno(error):
        return own_unix_socket(path)
    cause = error.__cause__
    return cause is not None and is_refusal_errno(cause) and own_unix_socket(path)


class BellhopError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: Code,
        candidates: Sequence[str] | None = None,
        stored: Message | None = None,
        fields: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: Code = code
        self.exit_code = exit_code_for(code)
        self.candidates = list(candidates) if candidates is not None else None
        self.stored = stored
        self.fields = dict(fields or {})


class HlsUnavailable(BellhopError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=HLS_UNAVAILABLE)


class RuntimeDirAbsent(FileNotFoundError):
    def __init__(self, path: Path) -> None:
        super().__init__(str(path))
        self.path = path
