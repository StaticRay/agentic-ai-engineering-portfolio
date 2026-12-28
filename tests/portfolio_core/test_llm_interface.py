from __future__ import annotations

import socket

import pytest
from portfolio_core.llm import (
    FixtureExhaustedError,
    FixtureFormatError,
    FixtureNotFoundError,
    LLMClient,
    LLMRequest,
    MockLLMClient,
)
from pydantic import ValidationError


@pytest.fixture
def retry_client(fixtures_dir):
    return MockLLMClient.from_file(fixtures_dir / "retry-scenario.json")


def test_mock_client_satisfies_the_shared_interface(retry_client):
    assert isinstance(retry_client, LLMClient)
    assert retry_client.mode == "mock"


def test_responses_are_replayed_in_order_per_agent(retry_client):
    first = retry_client.complete(LLMRequest(agent="planner", prompt="plan it"))
    qa = retry_client.complete(LLMRequest(agent="qa", prompt="check it"))
    second = retry_client.complete(LLMRequest(agent="planner", prompt="plan it again"))

    assert first.text.startswith('{"steps": ["write function", ')
    assert second.text == '{"steps": ["write function", "write tests"]}'
    assert qa.text == '{"passed": true}'
    assert (first.call_index, second.call_index, qa.call_index) == (0, 1, 0)
    assert all(r.mode == "mock" and r.provider == "mock" for r in retry_client.calls)
    assert retry_client.calls[0].model == "fixture:retry-scenario"


def test_same_fixture_and_requests_give_identical_results(fixtures_dir):
    def run():
        client = MockLLMClient.from_file(fixtures_dir / "retry-scenario.json")
        for agent in ("planner", "qa", "planner"):
            client.complete(LLMRequest(agent=agent, prompt=f"prompt for {agent}"))
        return [r.model_dump() for r in client.calls]

    assert run() == run()


def test_exhausted_script_fails_closed(retry_client):
    retry_client.complete(LLMRequest(agent="qa", prompt="x"))
    with pytest.raises(FixtureExhaustedError):
        retry_client.complete(LLMRequest(agent="qa", prompt="x"))


def test_unknown_agent_fails_closed(retry_client):
    with pytest.raises(FixtureNotFoundError):
        retry_client.complete(LLMRequest(agent="implementer", prompt="x"))


@pytest.mark.parametrize(
    "name", ["invalid-empty-agent.json", "invalid-not-json.json", "missing.json"]
)
def test_bad_fixture_files_are_rejected(fixtures_dir, name):
    with pytest.raises(FixtureFormatError):
        MockLLMClient.from_file(fixtures_dir / name)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"agent": "Planner", "prompt": "x"},  # agent names are lowercase identifiers
        {"agent": "planner", "prompt": ""},
        {"agent": "planner", "prompt": "x", "temperature": 0.2},  # unknown field
    ],
)
def test_invalid_requests_are_rejected(kwargs):
    with pytest.raises(ValidationError):
        LLMRequest(**kwargs)


def test_prompt_hash_depends_on_system_and_prompt():
    a = LLMRequest(agent="a", prompt="hello")
    b = LLMRequest(agent="a", prompt="hello", system="be brief")
    assert a.prompt_sha256() != b.prompt_sha256()
    assert len(a.prompt_sha256()) == 64


def test_network_guard_is_active():
    with pytest.raises(RuntimeError, match="network access is disabled"):
        socket.create_connection(("example.com", 443))
