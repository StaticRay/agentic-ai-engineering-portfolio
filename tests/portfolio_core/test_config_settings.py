from __future__ import annotations

from pathlib import Path

import pytest
from portfolio_core.config import ConfigError, load_settings


def test_defaults_to_mock_mode():
    settings = load_settings({})
    assert settings.llm_mode == "mock"
    assert settings.audit_dir == Path("runs")
    assert settings.max_retries == 2


def test_reads_values_from_environment():
    settings = load_settings(
        {"PORTFOLIO_LLM_MODE": " MOCK ", "PORTFOLIO_AUDIT_DIR": "out", "PORTFOLIO_MAX_RETRIES": "0"}
    )
    assert (settings.llm_mode, settings.audit_dir, settings.max_retries) == ("mock", Path("out"), 0)


@pytest.mark.parametrize("mode", ["anthropic", "openai"])
def test_live_modes_fail_closed(mode):
    with pytest.raises(ConfigError, match="not implemented"):
        load_settings({"PORTFOLIO_LLM_MODE": mode})


@pytest.mark.parametrize(
    "env",
    [
        {"PORTFOLIO_LLM_MODE": "gpt"},
        {"PORTFOLIO_MAX_RETRIES": "three"},
        {"PORTFOLIO_MAX_RETRIES": "-1"},
        {"PORTFOLIO_MAX_RETRIES": "6"},
        {"PORTFOLIO_AUDIT_DIR": "  "},
    ],
)
def test_invalid_values_are_rejected(env):
    with pytest.raises(ConfigError):
        load_settings(env)
