import os
import re
from collections.abc import Mapping
from pathlib import Path

PASSTHROUGH_VAR = "CULTIVAR_SANDBOX_ENV_PASSTHROUGH"
TOKEN_VAR = "ANTHROPIC_IDENTITY_TOKEN"
TOKEN_FILE_VAR = "ANTHROPIC_IDENTITY_TOKEN_FILE"
FEDERATION_RULE_VAR = "ANTHROPIC_FEDERATION_RULE_ID"

CLAUDE_CODE_VERSION_VAR = "CULTIVAR_CLAUDE_CODE_VERSION"
# Oldest Claude Code confirmed to read the workload identity federation env vars.
CLAUDE_CODE_FEDERATION_FLOOR = "2.1.318"
_EXACT_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.]+)?")


class SandboxEnvError(RuntimeError):
    pass


def _passthrough_names(env: Mapping[str, str]) -> list[str]:
    return [n.strip() for n in env.get(PASSTHROUGH_VAR, "").split(",") if n.strip()]


def unset_passthrough_names(environ: Mapping[str, str] | None = None) -> list[str]:
    """Names listed in CULTIVAR_SANDBOX_ENV_PASSTHROUGH that are unset or empty here."""
    env = os.environ if environ is None else environ
    return [n for n in _passthrough_names(env) if not env.get(n)]


def sandbox_passthrough_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy the variables named in CULTIVAR_SANDBOX_ENV_PASSTHROUGH from this process's env.

    A passed-through ANTHROPIC_IDENTITY_TOKEN_FILE names a path on this machine that
    the sandbox doesn't have, so its contents are sent as ANTHROPIC_IDENTITY_TOKEN
    instead, replacing any passed-through literal token, as the Anthropic SDK does.
    The file is read at every call, so each sandbox command gets the token as it
    stands when that command starts.
    """
    env = os.environ if environ is None else environ
    passed = {n: env[n] for n in _passthrough_names(env) if env.get(n)}

    token_file = passed.pop(TOKEN_FILE_VAR, None)
    if token_file:
        try:
            token = Path(token_file).read_text().strip()
        except OSError as e:
            raise SandboxEnvError(f"can't read {TOKEN_FILE_VAR} ({token_file}): {e.strerror}") from None
        if not token:
            raise SandboxEnvError(f"{TOKEN_FILE_VAR} ({token_file}) is empty")
        passed[TOKEN_VAR] = token
    return passed


def _pinned_claude_code(env: Mapping[str, str]) -> re.Match[str] | None:
    version = env.get(CLAUDE_CODE_VERSION_VAR, "").strip()
    if not version:
        return None
    match = _EXACT_VERSION.fullmatch(version)
    if not match:
        raise SandboxEnvError(
            f"{CLAUDE_CODE_VERSION_VAR} must be an exact version such as {CLAUDE_CODE_FEDERATION_FLOOR}, got {version!r}"
        )
    return match


def claude_code_package(environ: Mapping[str, str] | None = None) -> str:
    """npm spec for the sandbox's Claude Code: the pinned version, else the federation floor."""
    env = os.environ if environ is None else environ
    pinned = _pinned_claude_code(env)
    if pinned:
        return f"@anthropic-ai/claude-code@{pinned.group(0)}"
    return f"@anthropic-ai/claude-code@>={CLAUDE_CODE_FEDERATION_FLOOR}"


def claude_code_pin_warning(environ: Mapping[str, str] | None = None) -> str | None:
    """Warn when federation env is passed through but the pinned Claude Code predates it."""
    env = os.environ if environ is None else environ
    pinned = _pinned_claude_code(env)
    if not pinned or FEDERATION_RULE_VAR not in _passthrough_names(env):
        return None
    floor = tuple(int(n) for n in CLAUDE_CODE_FEDERATION_FLOOR.split("."))
    if tuple(int(n) for n in pinned.groups()) >= floor:
        return None
    return (
        f"{CLAUDE_CODE_VERSION_VAR}={pinned.group(0)} is older than {CLAUDE_CODE_FEDERATION_FLOOR}, "
        "the oldest Claude Code confirmed to support workload identity federation"
    )
