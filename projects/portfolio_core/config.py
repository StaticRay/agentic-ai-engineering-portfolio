"""Environment-based configuration.

Settings are read from environment variables (see ``.env.example``) and are
validated up front. Any unknown or out-of-range value is rejected with a
``ConfigError`` instead of being silently replaced with a default.

Only ``mock`` mode exists in this release. Live provider adapters are planned
but not implemented, and live API spending is not authorized, so selecting a
live provider fails closed with a clear message.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ENV_MODE = "PORTFOLIO_LLM_MODE"
ENV_AUDIT_DIR = "PORTFOLIO_AUDIT_DIR"
ENV_MAX_RETRIES = "PORTFOLIO_MAX_RETRIES"

SUPPORTED_MODES = ("mock",)
PLANNED_LIVE_MODES = ("anthropic", "openai")
DEFAULT_AUDIT_DIR = "runs"
DEFAULT_MAX_RETRIES = 2
MAX_RETRIES_CEILING = 5


class ConfigError(ValueError):
    """A configuration value is missing, unknown or out of range."""


@dataclass(frozen=True)
class Settings:
    llm_mode: str
    audit_dir: Path
    max_retries: int


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build validated settings from ``env`` (defaults to ``os.environ``)."""
    env = os.environ if env is None else env

    mode = env.get(ENV_MODE, "mock").strip().lower() or "mock"
    if mode in PLANNED_LIVE_MODES:
        raise ConfigError(
            f"{ENV_MODE}={mode!r}: live provider adapters are not implemented in this release. "
            "Use 'mock'."
        )
    if mode not in SUPPORTED_MODES:
        raise ConfigError(f"{ENV_MODE}={mode!r} is not recognised; supported: {SUPPORTED_MODES}")

    raw_retries = env.get(ENV_MAX_RETRIES, str(DEFAULT_MAX_RETRIES)).strip()
    try:
        max_retries = int(raw_retries)
    except ValueError as exc:
        raise ConfigError(f"{ENV_MAX_RETRIES}={raw_retries!r} is not an integer") from exc
    if not 0 <= max_retries <= MAX_RETRIES_CEILING:
        raise ConfigError(
            f"{ENV_MAX_RETRIES}={max_retries} must be between 0 and {MAX_RETRIES_CEILING}"
        )

    audit_dir = env.get(ENV_AUDIT_DIR, DEFAULT_AUDIT_DIR).strip()
    if not audit_dir:
        raise ConfigError(f"{ENV_AUDIT_DIR} must not be empty")

    return Settings(llm_mode=mode, audit_dir=Path(audit_dir), max_retries=max_retries)
