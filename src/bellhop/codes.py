from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

Code = Literal[
    "already_running",
    "attempt_expired",
    "attempt_mismatch",
    "attempt_settled",
    "attempt_unknown",
    "binding_conflict",
    "caller_unknown",
    "doctor_failed",
    "export_failed",
    "hls_unavailable",
    "internal_error",
    "interrupted",
    "invalid_config",
    "invalid_environment",
    "launch_failed",
    "no_route",
    "push_rejected",
    "runtime_dir_unsafe",
    "start_ambiguous",
    "start_in_progress",
    "start_not_ready",
    "store_error",
    "target_ambiguous",
    "target_not_found",
    "usage",
    "wake_command_configured",
]

ALREADY_RUNNING: Code = "already_running"
ATTEMPT_EXPIRED: Code = "attempt_expired"
ATTEMPT_MISMATCH: Code = "attempt_mismatch"
ATTEMPT_SETTLED: Code = "attempt_settled"
ATTEMPT_UNKNOWN: Code = "attempt_unknown"
BINDING_CONFLICT: Code = "binding_conflict"
CALLER_UNKNOWN: Code = "caller_unknown"
DOCTOR_FAILED: Code = "doctor_failed"
EXPORT_FAILED: Code = "export_failed"
HLS_UNAVAILABLE: Code = "hls_unavailable"
INTERNAL_ERROR: Code = "internal_error"
INTERRUPTED: Code = "interrupted"
INVALID_CONFIG: Code = "invalid_config"
INVALID_ENVIRONMENT: Code = "invalid_environment"
LAUNCH_FAILED: Code = "launch_failed"
NO_ROUTE: Code = "no_route"
PUSH_REJECTED: Code = "push_rejected"
RUNTIME_DIR_UNSAFE: Code = "runtime_dir_unsafe"
START_AMBIGUOUS: Code = "start_ambiguous"
START_IN_PROGRESS: Code = "start_in_progress"
START_NOT_READY: Code = "start_not_ready"
STORE_ERROR: Code = "store_error"
TARGET_AMBIGUOUS: Code = "target_ambiguous"
TARGET_NOT_FOUND: Code = "target_not_found"
USAGE: Code = "usage"
WAKE_COMMAND_CONFIGURED: Code = "wake_command_configured"

FAILURE_EXIT = 1
USAGE_EXIT = 2
TARGET_EXIT = 3
NO_ROUTE_EXIT = 4
HLS_UNAVAILABLE_EXIT = 5
INTERRUPTED_EXIT = 130

EXIT_CODES: Mapping[Code, int] = MappingProxyType(
    {
        ALREADY_RUNNING: FAILURE_EXIT,
        ATTEMPT_EXPIRED: FAILURE_EXIT,
        ATTEMPT_MISMATCH: FAILURE_EXIT,
        ATTEMPT_SETTLED: FAILURE_EXIT,
        ATTEMPT_UNKNOWN: TARGET_EXIT,
        BINDING_CONFLICT: FAILURE_EXIT,
        CALLER_UNKNOWN: TARGET_EXIT,
        DOCTOR_FAILED: FAILURE_EXIT,
        EXPORT_FAILED: FAILURE_EXIT,
        HLS_UNAVAILABLE: HLS_UNAVAILABLE_EXIT,
        INTERNAL_ERROR: FAILURE_EXIT,
        INTERRUPTED: INTERRUPTED_EXIT,
        INVALID_CONFIG: USAGE_EXIT,
        INVALID_ENVIRONMENT: FAILURE_EXIT,
        LAUNCH_FAILED: FAILURE_EXIT,
        NO_ROUTE: NO_ROUTE_EXIT,
        PUSH_REJECTED: FAILURE_EXIT,
        RUNTIME_DIR_UNSAFE: FAILURE_EXIT,
        START_AMBIGUOUS: FAILURE_EXIT,
        START_IN_PROGRESS: FAILURE_EXIT,
        START_NOT_READY: FAILURE_EXIT,
        STORE_ERROR: FAILURE_EXIT,
        TARGET_AMBIGUOUS: TARGET_EXIT,
        TARGET_NOT_FOUND: TARGET_EXIT,
        USAGE: USAGE_EXIT,
        WAKE_COMMAND_CONFIGURED: FAILURE_EXIT,
    }
)


def exit_code_for(code: Code) -> int:
    return EXIT_CODES[code]
