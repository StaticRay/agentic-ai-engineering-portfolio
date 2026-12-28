"""Test-wide safety net: block all network access.

If any code under test tries to open a socket or resolve a hostname, the test
fails. This is how the suite demonstrates that mock mode needs no network.
"""

from __future__ import annotations

import socket

import pytest


class NetworkAccessError(RuntimeError):
    pass


def _blocked(*_args, **_kwargs):
    raise NetworkAccessError("network access is disabled during tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)


@pytest.fixture
def fixtures_dir():
    from pathlib import Path

    return Path(__file__).parent / "fixtures"
