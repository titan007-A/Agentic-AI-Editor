"""How many videos an account may make a day (User.daily_videos; None: as many as it
likes), and which animation styles it may use (User.animation_styles; None: all).

A video is an edit (a Job; an animation's render is not another one) or an animation,
counted on the India day it was asked for, unless it failed: a failure doesn't use up a
place, and a failed job tried again counts on the day it was tried again."""

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentic_editor.db import Animation, Job, User

ZONE = ZoneInfo("Asia/Kolkata")
# The admins who set the limits on the People page (features.py).
FEATURE = "video_limits"
MOST = 1000
ANIMATION_RENDER = "animation:"  # studio.SOURCE, without importing the studio


class LimitReached(Exception):
    pass


def day_start(now: datetime | None = None) -> datetime:
    """When today began in India, as the database keeps times (UTC, no zone)."""
    today = (now or datetime.now(UTC)).astimezone(ZONE).date()
    return datetime.combine(today, time(), ZONE).astimezone(UTC).replace(tzinfo=None)


def made_today(session: Session, owner_id: str, now: datetime | None = None) -> int:
    since = day_start(now)
    edits = session.scalar(
        select(func.count())
        .select_from(Job)
        .where(
            Job.owner_id == owner_id,
            Job.created_at >= since,
            Job.status != "failed",
            Job.source.not_like(ANIMATION_RENDER + "%"),
        )
    )
    animations = session.scalar(
        select(func.count())
        .select_from(Animation)
        .where(
            Animation.owner_id == owner_id,
            Animation.created_at >= since,
            Animation.status != "failed",
        )
    )
    return (edits or 0) + (animations or 0)


def left(session: Session, account: User | None, now: datetime | None = None) -> int | None:
    """Videos the account may still make today; None: no limit."""
    if account is None or account.daily_videos is None:
        return None
    return max(0, account.daily_videos - made_today(session, account.id, now))


def check(session: Session, account: User | None, wanted: int = 1) -> None:
    """Raise LimitReached when `wanted` more videos would go past the account's limit."""
    room = left(session, account)
    if room is None or wanted <= room:
        return
    limit = account.daily_videos
    if room == 0:
        raise LimitReached(
            f"{account.username} can make {limit} video{'s' if limit != 1 else ''} a day and "
            "has made them all today; more from midnight (India time)"
        )
    raise LimitReached(
        f"{account.username} can make {room} more video{'s' if room != 1 else ''} today "
        f"(limit {limit} a day); this asks for {wanted}"
    )


def usage(session: Session, account: User) -> dict | None:
    """The limit and today's count, for the page; None without a limit."""
    if account.daily_videos is None:
        return None
    return {"limit": account.daily_videos, "made": made_today(session, account.id)}


def styles_allowed(account: User | None) -> list[str] | None:
    return list(account.animation_styles) if account and account.animation_styles else None


def style_for(account: User | None, style: str) -> str:
    """The style an animation of this account is made in: `style` when allowed; "auto"
    becomes the first allowed one when the account may use only some (the planner would
    otherwise pick among all). Raises LimitReached for a style it may not use."""
    allowed = styles_allowed(account)
    if allowed is None:
        return style
    if style == "auto":
        return allowed[0]
    if style not in allowed:
        from agentic_editor.animate.studio import STYLE_NAMES

        names = ", ".join(STYLE_NAMES.get(s, s) for s in allowed)
        raise LimitReached(f"this account can make only these animations: {names}")
    return style
