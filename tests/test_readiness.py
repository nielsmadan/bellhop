import re

import pytest

from bellhop import readiness
from bellhop.models import AgentHarness
from bellhop.readiness import Screen, classify
from bellhop.testing import screens
from test_testing_screens import (
    ANTIGRAVITY_AUTH,
    ANTIGRAVITY_READY,
    ANTIGRAVITY_TRUST,
    CLAUDE_READY,
    CODEX_HOOKS,
    CODEX_READY,
    PI_READY,
)

SAMPLES: list[tuple[AgentHarness, str]] = [
    ("claude", CLAUDE_READY),
    ("codex", CODEX_READY),
    ("pi", PI_READY),
    ("antigravity", ANTIGRAVITY_READY),
    ("codex", CODEX_HOOKS),
    ("claude", "Do you trust the files in this folder?\n❯ 1. Yes, proceed\n"),
    ("claude", "Choose the text style that looks best\n"),
    ("codex", "Do you trust the contents of this directory?\n"),
    ("codex", "Working directory · resume\n  1. Use session directory\n"),
    ("antigravity", ANTIGRAVITY_TRUST),
    ("claude", "Select login method:\n"),
    ("codex", "Sign in with ChatGPT\n"),
    ("pi", "No API key found for openrouter\n"),
    ("antigravity", ANTIGRAVITY_AUTH),
    ("codex", CODEX_READY + "Waiting for startup\n"),
    ("claude", ""),
]


def test_ready_screens_are_ready() -> None:
    assert [classify(h, pane) for h, pane in SAMPLES[:4]] == [Screen("ready")] * 4


@pytest.mark.parametrize(
    ("harness", "pane", "expected"),
    [
        ("codex", CODEX_HOOKS, Screen("dialog", "hooks-review")),
        ("claude", "Select login method:\n", Screen("auth", "Select login method")),
        ("claude", "Do you want to proceed?\n", Screen("permission", "permission")),
        (
            "codex",
            "Would you like to run the following command?\n",
            Screen("permission", "permission"),
        ),
        ("codex", CODEX_READY + "Waiting for startup\n", Screen("starting")),
        ("pi", "", Screen("starting")),
        ("antigravity", ANTIGRAVITY_READY, Screen("ready")),
        ("antigravity", ANTIGRAVITY_TRUST, Screen("dialog", "trust-folder")),
        ("antigravity", ANTIGRAVITY_AUTH, Screen("auth", "You are currently not signed in")),
    ],
)
def test_screens_are_classified(harness: AgentHarness, pane: str, expected: Screen) -> None:
    assert classify(harness, pane) == expected


@pytest.mark.parametrize(("harness", "pane"), SAMPLES)
def test_the_launcher_reads_startup_screens_as_the_smoke_helper_does(
    harness: AgentHarness, pane: str
) -> None:
    product = classify(harness, pane)
    smoke = screens.classify(harness, pane)

    assert (product.state, product.detail) == (smoke.state, smoke.detail)


def shape(pattern: re.Pattern[str]) -> tuple[str, int]:
    return pattern.pattern, pattern.flags


def test_the_launcher_and_the_smoke_helper_share_every_startup_pattern() -> None:
    harnesses: tuple[AgentHarness, ...] = ("claude", "codex", "pi", "antigravity")
    product = {
        h: (
            [(label, shape(p)) for label, p in readiness.DIALOGS[h]],
            shape(readiness.AUTH[h]),
            [shape(p) for p in readiness.READY[h]],
            shape(readiness.STARTING[h]) if h in readiness.STARTING else None,
        )
        for h in harnesses
    }
    smoke = {
        h: (
            [(d.label, shape(d.pattern)) for d in screens.DIALOGS[h] if d.label != "permission"],
            shape(screens.AUTH[h]),
            [shape(p) for p in screens.READY[h]],
            shape(screens.STARTING[h]) if h in screens.STARTING else None,
        )
        for h in harnesses
    }

    assert product == smoke
