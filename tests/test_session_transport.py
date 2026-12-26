"""Session transport argv/fake-runner and no-network tests."""

from __future__ import annotations

import socket
import subprocess

from unified_context_core.remote import ArgvTransport, build_ssh_argv


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv):
        self.calls.append(tuple(argv))
        return {"returncode": 0, "stdout": "", "stderr": ""}


def test_transport_uses_argv_and_fake_runner_only() -> None:
    runner = FakeRunner()
    transport = ArgvTransport(runner)
    argv = build_ssh_argv(
        "synthetic-host",
        ["unified-context-session", "--silo", "silo-a", "--session", "s;id"],
    )
    result = transport.run(argv)
    assert result["returncode"] == 0
    assert runner.calls == [tuple(argv)]
    assert "s;id" in runner.calls[0]


def test_transport_never_invokes_real_ssh_or_socket(monkeypatch) -> None:
    def forbidden(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("real process or socket path used")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    runner = FakeRunner()
    transport = ArgvTransport(runner)
    argv = build_ssh_argv("synthetic-host", ["session-get", "session-a"])
    assert transport.run(argv)["returncode"] == 0
    assert len(runner.calls) == 1
    try:
        transport.run("not-an-argv-sequence")
    except TypeError:
        pass
    else:
        raise AssertionError("string command was accepted as argv")
