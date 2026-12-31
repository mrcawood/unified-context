"""Synthetic connector inventory; no network or live roots."""


def connector_inventory() -> tuple[dict[str, object], ...]:
    return (
        {"id": "kb-main", "kind": "kb", "network_access": False},
        {"id": "git-main", "kind": "git", "network_access": False},
        {
            "id": "workstreams-main",
            "kind": "workstream",
            "network_access": False,
        },
    )
