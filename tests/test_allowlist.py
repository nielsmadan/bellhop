import pytest

from bellhop.allowlist import passed

DOCUMENTED = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "SHELL",
    "LANG",
    "TMPDIR",
    "SOPS_SECRETS",
    "SOPS_AGE_KEY_FILE",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "BELLHOP_RUNTIME_DIR",
    "BELLHOP_HOOKLINESINKER",
)
SECRETS = {
    "GIT_CONFIG_GLOBAL": "/synthetic/gitconfig",
    "GH_TOKEN": "synthetic-gh-token",
    "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-oauth-token",
}


@pytest.mark.parametrize("name", DOCUMENTED)
def test_documented_name_passes_with_its_value(name: str) -> None:
    assert passed({name: f"value-of-{name}", **SECRETS}) == {name: f"value-of-{name}"}


def test_caller_environment_keeps_documented_and_locale_names() -> None:
    documented = {name: f"value-of-{name}" for name in DOCUMENTED}
    locale = {"LC_ALL": "en_US.UTF-8", "LC_CTYPE": "UTF-8"}
    noise = {"TERM": "xterm", "TMUX": "/tmp/tmux-501/default,1,0", "CODEX_HOME": "/c", **SECRETS}

    assert passed(documented | locale | noise) == documented | locale


@pytest.mark.parametrize("name", ["LC_ALL", "LC_MESSAGES", "LC_SYNTHETIC"])
def test_locale_prefix_passes(name: str) -> None:
    assert passed({name: "C", "LCX": "x", "MY_LC_ALL": "y"}) == {name: "C"}


def test_extra_names_pass_alongside_the_allowlist() -> None:
    env = {"HOME": "/home/u", "PROJECT_TOKEN_DIR": "/run/p", "OTHER": "o", **SECRETS}

    assert passed(env, extra={"PROJECT_TOKEN_DIR", "ABSENT"}) == {
        "HOME": "/home/u",
        "PROJECT_TOKEN_DIR": "/run/p",
    }


def test_extra_can_admit_a_name_otherwise_dropped() -> None:
    assert passed(SECRETS, extra=("GH_TOKEN",)) == {"GH_TOKEN": "synthetic-gh-token"}


def test_credential_names_are_dropped() -> None:
    assert passed({"PATH": "/usr/bin", **SECRETS}) == {"PATH": "/usr/bin"}
