"""Portable remote-contract negotiation and argv-only command transport.

Adapters own host names, credentials, and the concrete runner.  Core only
builds argv lists (so shell metacharacters remain data), negotiates the
major contract version, and invokes an injected runner.  Nothing here opens
a socket, imports a network client, or starts a subprocess directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

REMOTE_CONTRACT_VERSION = "1.0.0"
REMOTE_CONTRACT_MAJOR = 1


@dataclass(frozen=True)
class RemoteNegotiation:
    status: str
    version: str | None
    local_major: int = REMOTE_CONTRACT_MAJOR
    remote_major: int | None = None


def build_ssh_argv(
    host: str,
    command: Sequence[str],
    *,
    port: int | None = None,
    options: Sequence[str] = (),
) -> list[str]:
    """Build an argv list without a shell.

    Every element is preserved as one argument even when it contains shell
    metacharacters, whitespace, or quotes.  The caller passes the returned
    list directly to a runner that uses argv, never ``shell=True``.
    """

    if not isinstance(host, str) or not host:
        raise ValueError("remote host must be a non-empty string")
    if any(character in host for character in ("\x00", "\n", "\r")):
        raise ValueError("remote host contains a control character")
    argv = ["ssh", "-o", "BatchMode=yes"]
    if port is not None:
        argv.extend(["-p", str(int(port))])
    for option in options:
        argv.append(str(option))
    argv.append(host)
    argv.extend(str(argument) for argument in command)
    return argv


def _major(version: str) -> int:
    head = version.split(".", 1)[0]
    if not head.isdigit():
        raise ValueError("remote contract version is invalid")
    return int(head)


def negotiate_remote_contract(
    version: str | None, *, allow_unversioned_legacy: bool = False
) -> RemoteNegotiation:
    """Apply the explicit version-skew matrix.

    Same major version negotiates.  An incompatible major is rejected.  An
    unversioned peer is rejected by default and only falls back when the
    caller explicitly allows the legacy path.
    """

    if version is None:
        if allow_unversioned_legacy:
            return RemoteNegotiation(
                status="UNNEGOTIATED_LEGACY_FALLBACK",
                version=None,
                remote_major=None,
            )
        return RemoteNegotiation(
            status="REMOTE_INCOMPATIBLE",
            version=None,
            remote_major=None,
        )
    if not isinstance(version, str) or not version:
        return RemoteNegotiation(
            status="REMOTE_INCOMPATIBLE", version=None, remote_major=None
        )
    try:
        major = _major(version)
    except ValueError:
        return RemoteNegotiation(
            status="REMOTE_INCOMPATIBLE", version=version, remote_major=None
        )
    if major != REMOTE_CONTRACT_MAJOR:
        return RemoteNegotiation(
            status="REMOTE_INCOMPATIBLE", version=version, remote_major=major
        )
    return RemoteNegotiation(
        status="NEGOTIATED", version=version, remote_major=major
    )


class ArgvTransport:
    """Invoke a caller-supplied argv runner; never touches ssh or sockets."""

    def __init__(
        self,
        runner: Callable[[Sequence[str]], object],
        *,
        negotiation: RemoteNegotiation | None = None,
    ) -> None:
        if not callable(runner):
            raise TypeError("runner must be callable")
        if negotiation is not None and negotiation.status == "REMOTE_INCOMPATIBLE":
            raise ValueError("remote contract is incompatible")
        self._runner = runner
        self.negotiation = negotiation

    def run(self, argv: Sequence[str]) -> object:
        if isinstance(argv, (str, bytes)):
            raise TypeError("argv transport requires an argument sequence")
        return self._runner(tuple(str(value) for value in argv))


__all__ = [
    "ArgvTransport",
    "REMOTE_CONTRACT_MAJOR",
    "REMOTE_CONTRACT_VERSION",
    "RemoteNegotiation",
    "build_ssh_argv",
    "negotiate_remote_contract",
]
