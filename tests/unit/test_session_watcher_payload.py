"""Wire-contract checks for mobile session-row updates."""

from types import SimpleNamespace

from csm.modules.session_manager.watcher import push_payload


def test_push_payload_includes_title_provenance():
    row = SimpleNamespace(
        id="session-1",
        title="A title chosen by the user",
        title_manual=True,
    )

    payload = push_payload(row)

    assert payload["title"] == "A title chosen by the user"
    assert payload["title_manual"] is True
