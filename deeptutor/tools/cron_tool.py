"""Implementation behind the built-in ``cron`` tool."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from deeptutor.services.cron import (
    CronDelivery,
    CronJob,
    CronOwner,
    CronSchedule,
    get_cron_service,
)


@dataclass
class CronActionOutcome:
    ok: bool
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


def _fmt_ms(ms: int | None) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def _describe_schedule(schedule: CronSchedule) -> str:
    if schedule.kind == "at":
        return f"once at {_fmt_ms(schedule.at_ms)}"
    if schedule.kind == "every":
        return f"every {schedule.every_seconds}s"
    tz_part = f" ({schedule.tz})" if schedule.tz else ""
    return f"cron `{schedule.expr}`{tz_part}"


def _render_job(job: CronJob) -> str:
    status = job.state.last_status or "pending"
    return (
        f"- `{job.id}` **{job.name}** — {_describe_schedule(job.schedule)}; "
        f"next run {_fmt_ms(job.state.next_run_at_ms)}; last: {status}"
    )


def _parse_at(value: str) -> int:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"could not parse time {value!r} — use ISO 8601, e.g. 2026-06-12T09:00"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()  # interpret naive times as server-local
    return int(parsed.timestamp() * 1000)


def _build_schedule(kwargs: dict[str, Any]) -> CronSchedule:
    at_raw = str(kwargs.get("at") or "").strip()
    every_raw = kwargs.get("every_seconds")
    expr = str(kwargs.get("cron_expr") or "").strip()
    chosen = [bool(at_raw), every_raw is not None, bool(expr)]
    if sum(chosen) != 1:
        raise ValueError(
            "provide exactly one of: at (one-shot), every_seconds (interval), "
            "or cron_expr (cron expression)"
        )
    if at_raw:
        return CronSchedule(kind="at", at_ms=_parse_at(at_raw))
    if every_raw is not None:
        return CronSchedule(kind="every", every_seconds=int(every_raw))
    return CronSchedule(kind="cron", expr=expr, tz=str(kwargs.get("tz") or "").strip() or None)


def _resolve_delivery(kwargs: dict[str, Any], owner: CronOwner) -> CronDelivery | None:
    """Build the optional forward target from ``notify_partner``/``notify_chat``.

    The partner may be named by id or display name; the requesting chat user
    must own (or be an admin of) the target partner. Raises ValueError with a
    model-readable message when the target cannot work.
    """
    partner_ref = str(kwargs.get("notify_partner") or "").strip()
    if not partner_ref:
        return None

    from deeptutor.services.partners import get_partner_manager

    manager = get_partner_manager()
    candidates = [p for p in manager.list_partners() if isinstance(p.get("partner_id"), str)]
    matched = [p for p in candidates if p["partner_id"] == partner_ref]
    if not matched:
        matched = [
            p for p in candidates if (p.get("name") or "").strip().lower() == partner_ref.lower()
        ]
    if not matched:
        known = ", ".join(
            f"{p['partner_id']}" + (f" ({p.get('name')})" if p.get("name") and p.get("name") != p["partner_id"] else "")
            for p in candidates
        )
        raise ValueError(
            f"no partner matches {partner_ref!r}. Available partners: {known or '(none)'}"
        )
    partner = matched[0]
    partner_id = partner["partner_id"]

    # A chat user may only point deliveries at a partner they own; admins
    # (and partner-owned conversations) may reach any partner.
    if owner.kind == "chat" and not owner.is_admin:
        config = manager.load_config(partner_id)
        if config and config.owner_id and config.owner_id != owner.user_id:
            raise ValueError(f"partner {partner_ref!r} belongs to another user")

    channel = str(kwargs.get("notify_channel") or "").strip()
    chat_id = str(kwargs.get("notify_chat") or "").strip()
    if chat_id and not channel:
        raise ValueError("notify_chat needs notify_channel to name the channel")

    if channel and channel != "web" and not chat_id:
        # Un-pinned recipient: accept the channel's sole known contact, and
        # otherwise say why nobody qualifies. Pushable = has a session token.
        from deeptutor.partners.channels.registry import (
            NotAChannelModule,
            load_channel_class,
        )

        try:
            channel_cls = load_channel_class(channel)
        except (ImportError, NotAChannelModule) as exc:
            raise ValueError(f"unknown channel {channel!r}: {exc}") from None
        known = getattr(channel_cls, "known_contacts", None)
        contacts = known(partner_id) if callable(known) else []
        ids = [str(c.get("id") or "") for c in contacts if str(c.get("id") or "").strip()]
        if not ids:
            raise ValueError(
                f"no known contacts on channel {channel!r} for partner "
                f"{partner_id!r} — someone must message the partner there "
                "once before tasks can be delivered"
            )
        if len(ids) > 1:
            labeled = [
                f"{c.get('alias') or c.get('id')} (id: {c.get('id')})" for c in contacts
            ]
            raise ValueError(
                f"several known contacts on channel {channel!r}; pass notify_chat "
                f"with one of: {', '.join(labeled)}"
            )
        chat_id = ids[0]

    return CronDelivery(partner_id=partner_id, channel=channel, chat_id=chat_id, mode="notify")


def run_cron_action(kwargs: dict[str, Any]) -> CronActionOutcome:
    owner_raw = kwargs.get("_cron_owner")
    if not isinstance(owner_raw, dict) or not owner_raw.get("kind"):
        return CronActionOutcome(
            ok=False,
            text="Scheduling is not available in this context.",
        )
    owner = CronOwner(**owner_raw)
    service = get_cron_service()
    action = str(kwargs.get("action") or "").strip().lower()
    if action == "add":
        action = "schedule"
    elif action == "remove":
        action = "cancel"

    if action == "list":
        jobs = service.list_jobs(owner_key=owner.key)
        if not jobs:
            return CronActionOutcome(ok=True, text="No scheduled tasks for this conversation.")
        lines = [f"{len(jobs)} scheduled task(s):"] + [_render_job(job) for job in jobs]
        return CronActionOutcome(ok=True, text="\n".join(lines), meta={"count": len(jobs)})

    if action == "cancel":
        job_id = str(kwargs.get("job_id") or "").strip()
        if not job_id:
            return CronActionOutcome(ok=False, text="cancel needs a job_id (see action='list').")
        if service.cancel_job(job_id, owner_key=owner.key):
            return CronActionOutcome(ok=True, text=f"Task `{job_id}` cancelled.")
        return CronActionOutcome(ok=False, text=f"No task `{job_id}` found for this conversation.")

    if action == "schedule":
        if bool(kwargs.get("_cron_in_context")):
            return CronActionOutcome(
                ok=False,
                text="Cannot schedule new tasks from inside a running scheduled task.",
            )
        message = str(kwargs.get("message") or "").strip()
        if not message:
            return CronActionOutcome(
                ok=False, text="schedule needs a message — the instruction to run when due."
            )
        try:
            schedule = _build_schedule(kwargs)
            delivery = _resolve_delivery(kwargs, owner)
            delete_after_run = kwargs.get("delete_after_run")
            job = service.add_job(
                name=str(kwargs.get("name") or "").strip(),
                message=message,
                schedule=schedule,
                owner=owner,
                delete_after_run=(bool(delete_after_run) if delete_after_run is not None else None),
                delivery=delivery,
            )
        except (ValueError, TypeError) as exc:
            return CronActionOutcome(ok=False, text=f"Could not schedule: {exc}")
        destination = "this conversation"
        if job.delivery:
            target = job.delivery.partner_id
            if job.delivery.channel and job.delivery.channel != "web":
                target = f"{job.delivery.partner_id} via {job.delivery.channel}"
                if job.delivery.chat_id:
                    target += f" ({job.delivery.chat_id})"
            destination = f"this conversation, with a copy sent to {target}"
        return CronActionOutcome(
            ok=True,
            text=(
                f"Scheduled **{job.name}** (`{job.id}`) — {_describe_schedule(job.schedule)}; "
                f"first run {_fmt_ms(job.state.next_run_at_ms)}. The result will be "
                f"delivered to {destination}."
            ),
            meta={"job_id": job.id},
        )

    return CronActionOutcome(ok=False, text=f"Unknown action {action!r}.")


__all__ = ["CronActionOutcome", "run_cron_action"]
