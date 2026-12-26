"""Connector network guard tests."""

from __future__ import annotations

import socket
import subprocess
from unittest.mock import patch

import pytest

from unified_context_core.connectors import base
from unified_context_core.connectors.conversation_archive import (
    ConversationArchiveConnector,
)
from unified_context_core.connectors.git import GitConnector
from unified_context_core.connectors.markdown_kb import MarkdownKBConnector
from unified_context_core.connectors.workstream import WorkstreamConnector
from unified_context_core.errors import CoreError


def test_guard_rejects_false_declared_network_attempt_even_when_caught() -> None:
    for connector in (
        MarkdownKBConnector(),
        GitConnector(),
        WorkstreamConnector(),
        ConversationArchiveConnector(),
    ):
        descriptor = connector.describe()
        assert descriptor.network_access is False
        assert descriptor.mutates_sources is False
    with patch("socket.create_connection", side_effect=OSError("blocked")):
        with pytest.raises(base.NetworkAccessViolation):
            with base.network_guard(False):
                try:
                    socket.create_connection(("127.0.0.1", 9), timeout=0.01)
                except OSError:
                    raise
    with pytest.raises(CoreError) as excinfo:
        with base.network_guard(True):
            pass
    assert excinfo.value.reason == "NETWORK_ACCESS_UNDECLARED"
    with base.network_guard(False) as guard:
        pass
    assert guard.attempts == 0


def test_subprocess_network_commands_are_rejected() -> None:
    commands = (
        ["curl", "http://example.invalid/"],
        ["ssh", "host", "true"],
        "wget http://example.invalid/",
        ["git", "fetch", "origin"],
        ["bash", "-c", "curl http://example.invalid/"],
        ["python3", "-c", "import socket"],
    )
    with base.network_guard(False) as guard:
        for command in commands:
            with pytest.raises((base.NetworkAccessViolation, CoreError)):
                subprocess.run(command, check=False, timeout=1)
        assert guard.attempts == len(commands)
