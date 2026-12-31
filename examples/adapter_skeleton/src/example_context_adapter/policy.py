"""Synthetic policy wiring; the core owns ranking semantics."""


def policy_descriptor() -> dict[str, object]:
    return {
        "profile_id": "generic-v1",
        "sessions_enabled": False,
        "reduction_enabled": False,
        "transport": "stdio",
    }
