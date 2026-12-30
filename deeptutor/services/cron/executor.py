"""Run a due cron job for its owner (chat session or partner conversation)."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any
import uuid

from deeptutor.services.cron.service import CronJob

logger = logging.getLogger(__name__)


async def execute_job(job: CronJob) -> tuple[str, str | None]:
    """Returns ``(status, error)`` — status is ok/error/skipped."""
    if job.owner.kind == "partner":
        return await _execute_partner_job(job)
    return await _execute_chat_job(job)


def _reminder_prompt(job: CronJob) -> str:
    return (
        "The scheduled time has arrived. Deliver this reminder to the user now, "
        "as a brief and natural message in their language. Speak directly to them; "
        "do not narrate scheduler status or mention internal job ids.\n\n"
        f"Reminder: {job.message}"
    )


def _notification_text(text: str, *, limit: int = 240) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


async def _forward_delivery(job: CronJob, final_text: str) -> str | None:
    """Push the finished reply to the job's optional delivery target.

    Returns ``None`` on success or when no delivery is configured; a non-empty
    string is a human-readable failure reason. This is a one-way notification:
    the text never enters the target partner's session history.
    """
    from deeptutor.services.partners import get_partner_manager

    delivery = job.delivery
    if delivery is None or not delivery.partner_id:
        return None
    if delivery.mode != "notify":
        return f"unsupported delivery mode {delivery.mode!r}"
    if not final_text.strip():
        return None

    manager = get_partner_manager()
    instance = manager.get_partner(delivery.partner_id)
    if not instance or not instance.running:
        return f"delivery target partner {delivery.partner_id!r} is not running"

    channel_name = delivery.channel or "web"
    channel = (instance.channel_manager.channels or {}).get(channel_name) if instance.channel_manager else None
    if channel is None:
        return f"channel {channel_name!r} is not enabled on partner {delivery.partner_id!r}"
    if channel_name == "web":
        # The web surface reads turns from the partner's session, so a bare
        # notification with nowhere to land would only confuse it.
        return None

    chat_id = delivery.chat_id or await _resolve_sole_contact(channel, delivery.partner_id)
    if not chat_id:
        return (
            f"no recipient for channel {channel_name!r} — pick one from the "
            "partner's known contacts"
        )

    # A partner-owned job that already rode this channel+chat must not be
    # sent twice; chat- and web-owned jobs always forward.
    if (
        job.owner.kind == "partner"
        and (job.owner.channel or "web") == channel_name
        and job.owner.chat_id == chat_id
    ):
        return None

    content = final_text
    notify_prefix = getattr(channel.config, "notify_source_prefix", True)
    if notify_prefix:
        content = f"⏰ {job.name}\n\n{content}"

    from deeptutor.partners.bus.events import OutboundMessage

    msg = OutboundMessage(
        channel=channel_name,
        chat_id=chat_id,
        content=content,
        metadata={
            "_cron_job_id": job.id,
            "_scheduled_description": job.message,
            "_cron_forwarded": True,
        },
    )
    send = getattr(instance.channel_manager, "send_with_retry", None)
    if send is None:
        from deeptutor.partners.channels.base import deliver_outbound

        send = lambda channel_obj, msg_obj: deliver_outbound(channel_obj, msg_obj)  # noqa: E731
    try:
        await send(channel, msg)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Cron delivery for job %s to %s/%s failed", job.id, delivery.partner_id, channel_name)
        return f"{type(exc).__name__}: {exc}"
    return None


async def _resolve_sole_contact(channel: Any, partner_id: str) -> str:
    """When no recipient was pinned, accept the channel's only known contact.

    Asking the model or UI to name a recipient for a one-contact channel is
    busywork; anything ambiguous (zero or several contacts) stays an error.
    """
    known = getattr(type(channel), "known_contacts", None)
    if known is None:
        return ""
    try:
        contacts = known(partner_id) or []
    except Exception:  # noqa: BLE001
        logger.debug("known_contacts lookup failed for %s", partner_id, exc_info=True)
        return ""
    ids = [str(c.get("id") or "") for c in contacts if str(c.get("id") or "").strip()]
    if len(ids) == 1:
        return ids[0]
    return ""


async def _maybe_send_desktop_notification(job: CronJob, text: str) -> None:
    """Best-effort local desktop notification for interactive reminders.

    DeepTutor still persists/delivers through its normal chat or partner
    channel. This is only a convenience for local macOS runs; failures are
    deliberately non-fatal because launchd/headless servers often cannot
    show notifications.
    """
    if sys.platform != "darwin":
        return
    if not text.strip():
        return
    if job.owner.kind == "partner" and (job.owner.channel or "web") != "web":
        return

    title = f"DeepTutor: {job.name or 'Reminder'}"
    body = _notification_text(text)
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            "on run argv",
            "-e",
            "display notification (item 1 of argv) with title (item 2 of argv)",
            "-e",
            "end run",
            body,
            title,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
        if proc.returncode:
            logger.debug("macOS notification failed: %s", stderr.decode(errors="ignore"))
    except Exception:
        logger.debug("macOS notification failed", exc_info=True)


async def _execute_partner_job(job: CronJob) -> tuple[str, str | None]:
    """Run the partner turn and publish the reply through the original channel."""
    from deeptutor.modules.catalog import require_module

    require_module("partners")
    from deeptutor.partners.bus.events import InboundMessage
    from deeptutor.services.partners import get_partner_manager

    instance = get_partner_manager().get_partner(job.owner.partner_id)
    if not instance or not instance.running or not instance.runner:
        return "skipped", "partner not running"

    metadata = dict(job.owner.channel_meta or {})
    metadata["_cron_job_id"] = job.id
    metadata["_scheduled_description"] = job.message
    msg = InboundMessage(
        channel=job.owner.channel or "web",
        sender_id="cron",
        chat_id=job.owner.chat_id or "cron",
        content=_reminder_prompt(job),
        metadata=metadata,
        session_key_override=job.owner.session_key or None,
    )
    delivery_meta: dict[str, Any] = dict(job.owner.channel_meta or {})
    try:
        final = await instance.runner.process_message(msg, delivery_meta=delivery_meta)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Partner cron job %s failed", job.id)
        return "error", f"{type(exc).__name__}: {exc}"

    final = final.strip()
    if not final:
        return "error", "turn produced no answer"

    if not delivery_meta.get("_streamed"):
        from deeptutor.partners.bus.events import OutboundMessage

        delivery_meta["_cron_job_id"] = job.id
        delivery_meta["_scheduled_description"] = job.message
        delivery_meta["_cron_session_key"] = msg.session_key
        await instance.runner.bus.publish_outbound(
            OutboundMessage(
                channel=msg.channel,
                chat_id=msg.chat_id,
                content=final,
                metadata=delivery_meta,
            )
        )
    await _maybe_send_desktop_notification(job, final)
    forward_error = await _forward_delivery(job, final)
    if forward_error:
        return "error", f"delivered to the original surface but forward failed: {forward_error}"
    return "ok", None


async def _execute_chat_job(job: CronJob) -> tuple[str, str | None]:
    """Run one chat turn in the owner's scope and append the exchange to the
    originating session, so the result is waiting in their chat history."""
    from deeptutor.multi_user.models import CurrentUser
    from deeptutor.multi_user.paths import local_admin_user, scope_for_user, user_context
    from deeptutor.services.workspace.context import resolve_workspace_scope, workspace_context
    from deeptutor.services.workspace.models import WorkspaceError

    if job.owner.is_admin:
        user = local_admin_user()
    else:
        user = CurrentUser(
            id=job.owner.user_id,
            username=job.owner.user_id,
            role="user",
            scope=scope_for_user(job.owner.user_id, is_admin=False),
        )

    prompt = _reminder_prompt(job)
    with user_context(user):
        # The session lives in the store of the workspace it was scheduled from.
        try:
            scope = resolve_workspace_scope(job.owner.workspace_id)
        except WorkspaceError:
            return "error", "workspace no longer exists"
        with workspace_context(scope):
            return await _run_chat_turn(job, prompt)


async def _run_chat_turn(job: CronJob, prompt: str) -> tuple[str, str | None]:
    from deeptutor.core.context import UnifiedContext
    from deeptutor.core.stream import StreamEventType
    from deeptutor.runtime.turn_engine import get_turn_engine
    from deeptutor.services.session import get_sqlite_session_store

    store = get_sqlite_session_store()
    session = await store.get_session(job.owner.session_id)
    if session is None:
        return "error", "session no longer exists"

    history = await store.get_messages_for_context(job.owner.session_id)
    context = UnifiedContext(
        session_id=job.owner.session_id,
        user_message=prompt,
        conversation_history=[
            {"role": m.get("role"), "content": m.get("content")}
            for m in history
            if m.get("role") in {"user", "assistant"} and m.get("content")
        ],
        active_capability="chat",
        language=job.owner.language or "en",
        metadata={
            "turn_id": f"cron-{job.id}-{uuid.uuid4().hex[:8]}",
            "source": "cron",
            "cron_job_id": job.id,
        },
    )

    final_text = ""
    errors: list[str] = []
    async for event in get_turn_engine().execute(context):
        meta: dict[str, Any] = event.metadata or {}
        if event.type == StreamEventType.RESULT and event.source == "chat":
            final_text = str(meta.get("response") or "")
        elif event.type == StreamEventType.ERROR and event.content:
            errors.append(event.content)

    if not final_text.strip():
        return "error", (errors[-1] if errors else "turn produced no answer")

    await store.add_message(
        session_id=job.owner.session_id,
        role="user",
        content=prompt,
        capability="chat",
        metadata={"cron_job_id": job.id},
    )
    await store.add_message(
        session_id=job.owner.session_id,
        role="assistant",
        content=final_text,
        capability="chat",
        metadata={"cron_job_id": job.id},
    )
    await _maybe_send_desktop_notification(job, final_text)
    forward_error = await _forward_delivery(job, final_text)
    if forward_error:
        return "error", f"delivered to the chat but forward failed: {forward_error}"
    return "ok", None


__all__ = ["execute_job"]
