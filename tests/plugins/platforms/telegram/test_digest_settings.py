"""Digest (Beta) settings screen: badge, time line, buttons, edit flow."""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.digest import digest_time, set_digest_time
from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Owner"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None


class FakeAdapter:
    def __init__(self):
        self._client = object()
        self.edits = []

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        self.edits.append(request)
        return SimpleNamespace(id=99)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)


def _ui(tmp_path):
    (tmp_path / "config.yaml").write_text("digest: {}\n")
    adapter = FakeAdapter()
    adapter.gateway_runner = SimpleNamespace(
        _resolve_profile_home_for_source=lambda _source: tmp_path)
    ui = TelegramPersonalSettingsUI(adapter)
    state = ui._new_state(Source(), tmp_path, message_id=55)
    state["is_owner"] = True
    state["user_name"] = "Owner"
    captured = {}

    async def fake_edit(state, text, markup, **kwargs):
        captured["text"] = text
        captured["markup"] = markup

    ui._edit = fake_edit
    return ui, state, captured


def _button_labels(markup):
    return [getattr(getattr(w, "button", w), "text", "")
            for row in markup.rows for w in row.buttons]


@pytest.mark.asyncio
async def test_digest_screen_disabled_then_enabled(tmp_path):
    ui, state, captured = _ui(tmp_path)
    await ui._show_digest(state)
    assert "Disabled" in captured["text"]
    assert "Not set" in captured["text"]
    assert "/digest" in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Edit time", "Log summary now", "‹ Back", "Close"]

    set_digest_time(tmp_path, "09:00")
    await ui._show_digest(state)
    assert "Enabled" in captured["text"] and "09:00" in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Disable", "Edit time", "Log summary now", "‹ Back", "Close"]


@pytest.mark.asyncio
async def test_digest_edit_time_message_flow(tmp_path, monkeypatch):
    ui, state, captured = _ui(tmp_path)
    synced = []

    async def fake_sync(state):
        synced.append(digest_time(tmp_path))

    ui._sync_digest_job = fake_sync
    await ui._edit_digest_time(state, Source())
    assert state["pending_mode"] == "digest-time"
    event = SimpleNamespace(message=None)
    assert await ui.handle_message(event, Source(), "21:30") is True
    assert digest_time(tmp_path) == "21:30"
    assert synced == ["21:30"]
    assert "Enabled" in captured["text"]


@pytest.mark.asyncio
async def test_digest_home_row_beta(tmp_path):
    ui, state, _captured = _ui(tmp_path)
    text, _markup = ui._home_view(state)
    assert "Digest" in text and "beta" in text
