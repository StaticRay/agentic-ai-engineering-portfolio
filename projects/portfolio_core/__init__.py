"""Shared foundation for the portfolio demonstrations.

Deliberately small: an AI-provider interface with a deterministic mock,
environment-based configuration, and a hash-chained audit log.
"""

from portfolio_core.audit import AuditLog, VerificationResult, verify_log
from portfolio_core.config import ConfigError, Settings, load_settings
from portfolio_core.llm import (
    FixtureExhaustedError,
    FixtureFormatError,
    FixtureNotFoundError,
    LLMClient,
    LLMRequest,
    LLMResponse,
    MockLLMClient,
    ProviderError,
)

__all__ = [
    "AuditLog",
    "ConfigError",
    "FixtureExhaustedError",
    "FixtureFormatError",
    "FixtureNotFoundError",
    "LLMClient",
    "LLMRequest",
    "LLMResponse",
    "MockLLMClient",
    "ProviderError",
    "Settings",
    "VerificationResult",
    "load_settings",
    "verify_log",
]
