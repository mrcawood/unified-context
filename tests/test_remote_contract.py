"""Remote contract argv and version-negotiation tests."""

from __future__ import annotations

from unified_context_core.remote import (
    ArgvTransport,
    build_ssh_argv,
    negotiate_remote_contract,
)


def test_fake_ssh_argv_keeps_metacharacters_as_data() -> None:
    payload = "value; rm -rf / $(touch x) `id` 'quoted' \"double\" | cat"
    argv = build_ssh_argv(
        "synthetic-host",
        ["unified-context", "--label", payload],
        port=2222,
        options=["-o", "UserKnownHostsFile=/dev/null"],
    )
    assert argv[0] == "ssh"
    assert "-o" in argv and "BatchMode=yes" in argv
    assert argv[argv.index("-p") + 1] == "2222"
    assert argv[-3:] == ["unified-context", "--label", payload]
    assert payload in argv
    assert len(argv) == 3 + 2 + 2 + 1 + 3
    # The argv list is data only; there is no shell string to interpolate.
    assert all(isinstance(value, str) for value in argv)


def test_versioned_remote_negotiation_and_skew_matrix() -> None:
    assert negotiate_remote_contract("1.0.0").status == "NEGOTIATED"
    assert negotiate_remote_contract("1.9.7").status == "NEGOTIATED"
    assert negotiate_remote_contract("2.0.0").status == "REMOTE_INCOMPATIBLE"
    assert negotiate_remote_contract("0.9.0").status == "REMOTE_INCOMPATIBLE"
    assert negotiate_remote_contract("bogus").status == "REMOTE_INCOMPATIBLE"
    assert negotiate_remote_contract(None).status == "REMOTE_INCOMPATIBLE"
    fallback = negotiate_remote_contract(
        None, allow_unversioned_legacy=True
    )
    assert fallback.status == "UNNEGOTIATED_LEGACY_FALLBACK"
    assert fallback.remote_major is None
    transport = ArgvTransport(lambda argv: argv)
    assert transport.run(["echo", "x"]) == ("echo", "x")
