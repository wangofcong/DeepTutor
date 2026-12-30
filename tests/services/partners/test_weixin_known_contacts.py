"""WeChat known_contacts: pushable recipients read from on-disk channel state."""

from __future__ import annotations

import json

import pytest

from deeptutor.partners.channels.weixin import WeixinChannel


@pytest.fixture
def weixin_state(monkeypatch, tmp_path):
    """Point the state dir at a temp tree and seed an account.json."""
    import deeptutor.partners.config.paths as paths

    state_dir = tmp_path / "partners" / "ada" / "channels" / "weixin"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(
        paths, "get_partner_channel_dir", lambda partner_id, channel: state_dir
    )
    return state_dir


def _write_state(state_dir, payload):
    (state_dir / "account.json").write_text(json.dumps(payload, ensure_ascii=False))


def test_lists_contacts_with_alias_and_last_active(weixin_state, monkeypatch):
    _write_state(
        weixin_state,
        {
            "context_tokens": {"wxid_1": "tok", "wxid_2": "tok2", "": "dropped"},
            "context_token_at": {"wxid_1": 100.0, "wxid_2": 200.0},
        },
    )
    monkeypatch.setattr(
        WeixinChannel,
        "contact_aliases",
        classmethod(lambda cls, partner_id: {"wxid_2": "Frank"}),
    )

    contacts = WeixinChannel.known_contacts("ada")

    assert [c["id"] for c in contacts] == ["wxid_2", "wxid_1"]  # most recent first
    by_id = {c["id"]: c for c in contacts}
    assert by_id["wxid_2"]["alias"] == "Frank"
    assert by_id["wxid_1"]["alias"] == ""
    assert by_id["wxid_2"]["last_active_ms"] == 200000


def test_missing_state_file_yields_no_contacts(weixin_state):
    assert WeixinChannel.known_contacts("ada") == []


def test_stale_alias_entries_are_ignored(weixin_state, monkeypatch):
    _write_state(weixin_state, {"context_tokens": {"wxid_1": "tok"}})
    monkeypatch.setattr(
        WeixinChannel,
        "contact_aliases",
        classmethod(lambda cls, partner_id: {"wxid_1": "", "wxid_9": "ghost"}),
    )
    contacts = WeixinChannel.known_contacts("ada")
    assert len(contacts) == 1 and contacts[0]["alias"] == ""
