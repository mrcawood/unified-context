"""Installed-skeleton smoke test."""

from pathlib import Path

from example_context_adapter.smoke import run_smoke


def test_smoke() -> None:
    payload = run_smoke()
    assert payload["ok"] is True
    assert payload["synthetic"] is True
    assert payload["sessions_enabled"] is False
    assert payload["transport"] == "stdio"
    assert payload["fixture_roots_exist"] == {
        "kb_root": True,
        "workstreams_root": True,
        "git_root": True,
    }
    for root in payload["fixture_roots"].values():
        assert Path(root).is_dir()


def test_smoke_fails_when_fixture_roots_are_missing(
    tmp_path, monkeypatch
) -> None:
    fixtures = tmp_path / "conformance" / "fixtures"
    fixtures.mkdir(parents=True)
    monkeypatch.setenv("UNIFIED_CONTEXT_ROOT", str(tmp_path))
    payload = run_smoke()
    assert payload["ok"] is False
    assert set(payload["fixture_roots_exist"].values()) == {False}
