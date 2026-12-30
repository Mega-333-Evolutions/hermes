"""Digest settings screen for the Telegram personal settings UI (V3 item 6).

The Beta row on the settings home card opens this screen: card header,
simple lines, an Enabled/Disabled badge, the configured time line, an
italic footer pointing at ``/digest``, and Disable / Edit time /
Log summary now / Back / Close (red) buttons. A configured time means
enabled; Disable clears it. Edit time takes the owner's next message
as ``HH:MM``. Saving syncs the cron job (daily, last-used model, DM
delivery) through :func:`gateway.digest.sync_digest_job`.
"""
from __future__ import annotations

import asyncio
import logging
from html import escape
from pathlib import Path
from typing import Any

from plugins.platforms.telegram.mtproto_rich import inline_markup, rich_button

logger = logging.getLogger(__name__)


class DigestSettingsMixin:
    """Digest screen methods for ``TelegramPersonalSettingsUI`` (duck-typed host)."""

    @staticmethod
    def _digest_time(home: str):
        from gateway.digest import digest_time

        return digest_time(home)

    def _digest_origin(self, state: dict[str, Any]) -> dict:
        return {
            "platform": "telegram",
            "chat_id": str(state.get("chat_id") or state.get("user_id") or ""),
            "chat_name": None,
            "thread_id": None,
            "user_id": str(state.get("user_id") or ""),
            "scope_id": None,
        }

    async def _sync_digest_job(self, state: dict[str, Any]) -> None:
        from gateway.digest import sync_digest_job

        await asyncio.to_thread(
            sync_digest_job, state["home"], origin=self._digest_origin(state))

    async def _open_digest(self, state: dict[str, Any], source: Any) -> None:
        if not state.get("is_owner"):
            await self._render_home(state, note="Only the profile owner can change the digest.")
            return
        self._push_control_frame(source, state)
        await self._show_digest(state)

    async def _show_digest(self, state: dict[str, Any], note: str = "") -> None:
        state["control_action"] = "digest"
        state["control_page"] = 0
        configured = self._digest_time(state["home"])
        badge = rich_button("Enabled" if configured else "Disabled",
                            kind="disabled",
                            style="success" if configured else "danger")
        lines = [
            f"<h1>Digest {badge}</h1>",
            "<p>A short daily digest of everything you should know: "
            "warnings and errors, kanban activity and comments, scheduled-job "
            "failures, provider cooldowns, sessions and usage, and sync or "
            "deploy events. It arrives in this DM at the configured time, "
            "written by the last-used model.</p>",
            f"<p>Time: <b>{escape(configured) if configured else 'Not set'}</b>"
            + (" daily." if configured else
               ". Set a time to enable the digest; a configured time means enabled.")
            + "</p>",
        ]
        if note:
            lines.append(f"<p>{escape(note)}</p>")
        lines.append("<p><i>Use /digest any time for an instant digest, "
                     "or /digest logs for the log summary.</i></p>")
        action = lambda value: f"ps:{state['id']}:{value}"
        rows = []
        if configured:
            rows.append([("Disable", action("digest-disable"), "danger"),
                         ("Edit time", action("digest-edit-time"), "primary")])
        else:
            rows.append([("Edit time", action("digest-edit-time"), "primary")])
        rows.append([("Log summary now", action("digest-logs"), None)])
        rows.append([("‹ Back", action("home"), "primary")])
        rows.append([("Close", action("close"), "danger")])
        await self._edit(state, "".join(lines), inline_markup(rows))

    async def _disable_digest(self, state: dict[str, Any]) -> None:
        if not state.get("is_owner"):
            await self._render_home(state, note="Only the profile owner can change the digest.")
            return
        from gateway.digest import set_digest_time

        await asyncio.to_thread(set_digest_time, state["home"], None)
        await self._sync_digest_job(state)
        await self._show_digest(state, "Digest disabled. The daily job was removed.")

    async def _edit_digest_time(self, state: dict[str, Any], source: Any) -> None:
        if not state.get("is_owner"):
            await self._render_home(state, note="Only the profile owner can change the digest.")
            return
        self._push_control_frame(source, state)
        state["pending_mode"] = "digest-time"
        self._pending[self._pending_key(Path(state["home"]), source)] = {
            "state_id": state["id"], "mode": "digest-time"}
        text = ("# Digest time\n\n"
                "*Send the daily digest time as HH:MM (24-hour), for example 09:00. "
                "The digest will arrive in this DM at that time every day. "
                "Choose Cancel or send `/cancel` to keep the current setting.*")
        await self._edit(state, text, inline_markup(
            [[("Cancel", f"ps:{state['id']}:digest", "danger")]]))

    async def _save_digest_time(self, state: dict[str, Any], source: Any,
                                text: str) -> bool:
        """Consume the owner's HH:MM reply; True when handled."""
        from gateway.digest import parse_digest_time, set_digest_time

        configured = parse_digest_time(text)
        if configured is None:
            await self._edit(
                state,
                "# Digest time\n\n*That is not a valid time. Send HH:MM "
                "(24-hour), for example 09:00, or `/cancel`.*",
                inline_markup([[("Cancel", f"ps:{state['id']}:digest", "danger")]]))
            return True
        await asyncio.to_thread(set_digest_time, state["home"], configured)
        await self._sync_digest_job(state)
        self._cancel_pending(state, source)
        await self._show_digest(
            state, f"Digest enabled daily at {configured}, delivered to this DM.")
        return True

    async def _show_digest_log_summary(self, state: dict[str, Any]) -> None:
        """One-click offline log summary over the current logs (item 12)."""
        from agent.log_summarizer import render_summary, summarize_log_files

        summary = await asyncio.to_thread(
            summarize_log_files, state["home"], top_n=15)
        text = render_summary(summary, title="Log summary (current logs)")
        body = "<h1>Log summary</h1>" + "".join(
            f"<p>{escape(line)}</p>" for line in text.splitlines()[1:])
        action = lambda value: f"ps:{state['id']}:{value}"
        await self._edit(state, body, inline_markup([
            [("‹ Back", action("digest"), "primary")],
            [("Close", action("close"), "danger")],
        ]))
