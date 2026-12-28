"""Shared AI-provider interface and the deterministic mock provider.

Every demonstration talks to an AI model only through ``LLMClient``. That keeps
agent logic independent of any vendor SDK and lets the whole portfolio run in
a deterministic mock mode with no network access, API keys or cost.

The mock provider replays scripted responses from a fixture file. Responses are
keyed by agent name and consumed strictly in order, so a fixture can script a
scenario such as "the first answer is malformed, the retry is valid".
It fails closed: an unknown agent or an exhausted script raises an error
instead of inventing or recycling an answer.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

Mode = Literal["mock", "live"]
_AGENT_PATTERN = r"^[a-z][a-z0-9_]*$"
_AGENT_NAME = re.compile(_AGENT_PATTERN)


class ProviderError(Exception):
    """Base class for AI-provider failures. Callers must treat these as fatal for the step."""


class FixtureFormatError(ProviderError):
    """The fixture file is missing, is not valid JSON, or does not match the schema."""


class FixtureNotFoundError(ProviderError):
    """The fixture has no scripted responses for the requesting agent."""


class FixtureExhaustedError(ProviderError):
    """The agent asked for more responses than the fixture scripts."""


class LLMRequest(BaseModel):
    """One request to an AI model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str = Field(min_length=1, max_length=64, pattern=_AGENT_PATTERN)
    prompt: str = Field(min_length=1, max_length=50_000)
    system: str | None = Field(default=None, max_length=20_000)

    def prompt_sha256(self) -> str:
        """Hash of system + prompt, so audit logs can reference a prompt without storing it."""
        payload = json.dumps([self.system, self.prompt], ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LLMResponse(BaseModel):
    """One response, labelled with how it was produced."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    agent: str
    provider: str
    model: str
    mode: Mode
    call_index: int = Field(ge=0, description="0-based count of calls made by this agent")
    prompt_sha256: str


@runtime_checkable
class LLMClient(Protocol):
    """The interface every provider implements."""

    @property
    def mode(self) -> Mode: ...

    def complete(self, request: LLMRequest) -> LLMResponse: ...


class FixtureSet(BaseModel):
    """Schema for a mock fixture file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fixture_version: Literal[1]
    scenario: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")
    description: str = ""
    responses: dict[str, list[str]]

    @field_validator("responses")
    @classmethod
    def _check_responses(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        if not value:
            raise ValueError("fixture must script at least one agent")
        for agent, scripted in value.items():
            if not _AGENT_NAME.fullmatch(agent):
                raise ValueError(f"invalid agent name {agent!r}")
            if not scripted:
                raise ValueError(f"agent {agent!r} has an empty response list")
        return value


class MockLLMClient:
    """Deterministic provider that replays scripted fixture responses.

    It never touches the network. The same fixture and the same sequence of
    requests always produce the same responses.
    """

    provider = "mock"

    def __init__(self, fixtures: FixtureSet) -> None:
        self._fixtures = fixtures
        self._next_index: defaultdict[str, int] = defaultdict(int)
        self._calls: list[LLMResponse] = []

    @classmethod
    def from_file(cls, path: str | Path) -> MockLLMClient:
        path = Path(path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise FixtureFormatError(f"fixture file not found: {path.name}") from exc
        except json.JSONDecodeError as exc:
            raise FixtureFormatError(f"fixture {path.name} is not valid JSON: {exc}") from exc
        try:
            fixtures = FixtureSet.model_validate(raw)
        except ValidationError as exc:
            raise FixtureFormatError(
                f"fixture {path.name} failed schema validation: {exc}"
            ) from exc
        return cls(fixtures)

    @property
    def mode(self) -> Mode:
        return "mock"

    @property
    def scenario(self) -> str:
        return self._fixtures.scenario

    @property
    def calls(self) -> tuple[LLMResponse, ...]:
        """Every response returned so far, in order."""
        return tuple(self._calls)

    def complete(self, request: LLMRequest) -> LLMResponse:
        scripted = self._fixtures.responses.get(request.agent)
        if scripted is None:
            raise FixtureNotFoundError(
                f"scenario {self.scenario!r} has no responses for agent {request.agent!r}"
            )
        index = self._next_index[request.agent]
        if index >= len(scripted):
            raise FixtureExhaustedError(
                f"scenario {self.scenario!r} scripts {len(scripted)} response(s) for agent "
                f"{request.agent!r}; call {index + 1} was requested"
            )
        self._next_index[request.agent] = index + 1
        response = LLMResponse(
            text=scripted[index],
            agent=request.agent,
            provider=self.provider,
            model=f"fixture:{self.scenario}",
            mode="mock",
            call_index=index,
            prompt_sha256=request.prompt_sha256(),
        )
        self._calls.append(response)
        return response
