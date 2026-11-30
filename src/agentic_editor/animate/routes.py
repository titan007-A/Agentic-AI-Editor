"""The studio's HTTP routes (feature "animation_studio"), installed by api.create_app.

An animation is its owner's; the primary account sees everyone's, like renders. Work on
one (a draft, a change, the voice) is queued (jobs.animate); while it runs the animation
can't be changed again. Rendering makes an ordinary Job.
"""

import asyncio
import hashlib
import logging
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Literal

from fastapi import HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agentic_editor import features, instagram, jobs, limits
from agentic_editor.animate import (
    images,
    maps,
    mapwriter,
    render,
    schedule,
    singer,
    studio,
    voice,
)
from agentic_editor.animate.plan import MAX_SCENES, Plan, Song, song_spans
from agentic_editor.db import Animation, AnimationAutopilot, InstagramChannel, Job, Output
from agentic_editor.db import User as Account
from agentic_editor.render import fonts

log = logging.getLogger(__name__)

FEATURE = "animation_studio"
PLAYER_FILES = {
    "player.html": "text/html",
    "player.js": "text/javascript",
    "player.css": "text/css",
    "singer.js": "text/javascript",
}
FONT_NAMES = {
    "Montserrat-ExtraBold", "Montserrat-Bold", "Inter-SemiBold", "Inter-Bold", "Inter-Medium",
    "Anton-Regular", "SourceSerif4-Bold", "SourceSerif4-Semibold", "Rubik-ExtraBold",
    "Rubik-Bold", "Rubik-SemiBold", "PatrickHand-Regular", "Poppins-SemiBold", "Poppins-Regular",
    "Poppins-Bold", "AbrilFatface-Regular", "Kalam-Bold", "Martel-Heavy", "PermanentMarker-Regular",
    "PlayfairDisplay-BoldItalic", "Inter-Light",
}  # fmt: skip
# The player page only runs its own script and shows what it is sent as text.
PLAYER_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; img-src 'self' data: blob:; frame-ancestors 'self'"
)


class AnimationRequest(BaseModel):
    idea: str = Field(min_length=3, max_length=300)
    kind: Literal["auto", "facts", "lesson", "story", "news"] = "auto"
    style: Literal[
        "auto", "glow", "paper", "story", "kinetic", "stick", "map", "song", "singer"
    ] = "auto"
    voice: str = Field(default="auto", max_length=32)
    length: Literal["auto", "short", "medium", "long"] = "auto"
    images: bool = True  # painted pictures behind the scenes
    # A singer edit's photos of the singer (names from POST /api/animation-photos); its
    # idea is the song's name.
    photos: list[str] = Field(default_factory=list, max_length=singer.MAX_PHOTOS)


class PlanEdit(BaseModel):
    plan: dict


class ChangeRequest(BaseModel):
    request: str = Field(default="", max_length=500)
    scene: int | None = Field(default=None, ge=0, le=MAX_SCENES)
    # A Song story: play another of the parts of the song it offered (Song.choices), or two
    # of them joined into one reel, the first first.
    choice: int | None = Field(default=None, ge=0, le=10)
    join: list[int] | None = Field(default=None, min_length=2, max_length=2)


class StudioChoice(BaseModel):
    """Changes the studio's own controls make at once (no writing): style, voice, the
    painted pictures and a World map reel's look."""

    style: Literal["glow", "paper", "story", "kinetic", "stick", "map"] | None = None
    voice: str | None = Field(default=None, max_length=32)
    images: bool | None = None
    look: Literal["cards", "horror", "neon"] | None = None


class AutopilotSettings(BaseModel):
    active: bool = True
    niche: str = Field(default="", max_length=300)
    topics: list[str] = Field(default_factory=list, max_length=200)
    hour: int = Field(default=10, ge=0, le=23)
    per_day: int = Field(default=1, ge=1, le=3)
    kind: Literal["auto", "facts", "lesson", "story", "news"] = "auto"
    style: Literal["auto", "glow", "paper", "story", "kinetic", "stick", "map"] = "auto"
    voice: str = Field(default="auto", max_length=32)
    length: Literal["auto", "short", "medium", "long"] = "auto"
    channel_id: str | None = Field(default=None, max_length=32)
    auto_post: bool = False
    images: bool = True


MAX_PHOTO_BYTES = 25 * 1024 * 1024

_versions: dict[str, tuple[float, int, str]] = {}


def asset_version(name: str) -> str:
    """A short hash of a player file's content, worked out again only when it changes."""
    path = render.PLAYER / name
    stat = path.stat()
    known = _versions.get(name)
    if known and known[:2] == (stat.st_mtime, stat.st_size):
        return known[2]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    _versions[name] = (stat.st_mtime, stat.st_size, digest)
    return digest


# The studio's routes: method, path and the operation (in `operations`) answering it.
ROUTES = (
    ("GET", "/api/animations", "list_animations"),
    ("POST", "/api/animations", "create_animation"),
    ("GET", "/api/animations/{animation_id}", "get_animation"),
    ("PUT", "/api/animations/{animation_id}", "edit_animation"),
    ("PATCH", "/api/animations/{animation_id}", "set_animation"),
    ("POST", "/api/animations/{animation_id}/change", "change_animation"),
    ("POST", "/api/animations/{animation_id}/retry", "retry_animation"),
    ("POST", "/api/animations/{animation_id}/undo", "undo_animation"),
    ("POST", "/api/animations/{animation_id}/render", "render_animation"),
    ("POST", "/api/animations/{animation_id}/parts", "make_parts"),
    ("DELETE", "/api/animations/{animation_id}", "delete_animation"),
    ("GET", "/api/animations/{animation_id}/sound", "animation_sound"),
    ("GET", "/api/animation-voices", "animation_voices"),
    ("GET", "/api/animation-voices/{voice_id}/sample", "voice_sample"),
    ("GET", "/api/animation-player/{name}", "player_file"),
    ("GET", "/api/animation-autopilot", "get_autopilot"),
    ("PUT", "/api/animation-autopilot", "set_autopilot"),
    ("POST", "/api/animation-autopilot/now", "autopilot_now"),
    ("POST", "/api/animations/{animation_id}/approve", "approve_animation"),
    ("POST", "/api/animations/{animation_id}/skip", "skip_animation"),
    ("GET", "/api/animation-images/{name}", "animation_image"),
    ("POST", "/api/animation-photos", "upload_photo"),
    ("GET", "/api/animation-ideas", "animation_ideas"),
    ("GET", "/api/animation-map/v{version}/{level}/{name}", "map_tile"),
)


def own_only(account, owner_id: str | None, session: Session) -> bool:
    """`renders_of` for a caller who sees only their own animations, whoever they are."""
    return owner_id == account.id


def nobody_elses(account, session: Session) -> bool:
    """`sees_every_render` for the same caller: never anyone else's."""
    return False


def install(app, *, renders_of, sees_every_render, **deps) -> None:
    """Puts the studio's routes on the app (`deps` as `operations` takes them)."""
    ops = operations(renders_of=renders_of, sees_every_render=sees_every_render, **deps)
    for method, path, name in ROUTES:
        app.add_api_route(path, getattr(ops, name), methods=[method])


def operations(
    *, User, DB, renders_of, sees_every_render, enqueue, settings, public_base
) -> SimpleNamespace:
    """The studio's operations, each a route's function: called by FastAPI for the web,
    and by Claude's connection (mcp_tools) with `own_only`/`nobody_elses`, so both go
    through the same checks and refusals (HTTPException)."""

    def studio_user(account, session: Session) -> None:
        if not features.enabled(account, FEATURE, session):
            raise HTTPException(403, "the animation studio isn't on for this account yet")

    def allowed_style(account, style: str) -> str:
        """The style an animation of `account` is made in (limits.style_for), or 422."""
        try:
            return limits.style_for(account, style)
        except limits.LimitReached as exc:
            raise HTTPException(422, str(exc)) from exc

    def within_limit(owner_id: str | None, session: Session) -> None:
        """409 when the animation's owner has made all the videos it may make today."""
        owner = session.get(Account, owner_id) if owner_id else None
        try:
            limits.check(session, owner)
        except limits.LimitReached as exc:
            raise HTTPException(409, str(exc)) from exc

    def find(animation_id: str, session: Session, account) -> Animation:
        studio_user(account, session)
        found = session.get(Animation, animation_id)
        if found is None or not renders_of(account, found.owner_id, session):
            raise HTTPException(404, "no such animation")
        return found

    def idle(found: Animation) -> None:
        if found.status in ("queued", *studio.BUSY):
            raise HTTPException(409, "it is still being worked on; wait a moment")

    def render_of(found: Animation, session: Session) -> dict | None:
        if not found.job_id:
            return None
        job = session.get(Job, found.job_id)
        if job is None:
            return None
        output = session.scalar(
            select(Output).where(Output.job_id == job.id).order_by(Output.id.desc())
        )
        return {
            "job_id": job.id, "status": job.status, "stage": job.stage, "progress": job.progress,
            "error": job.error, "output_id": output.id if output else None,
        }  # fmt: skip

    def view(found: Animation, session: Session, full: bool = False) -> dict:
        plan = found.plan or {}
        out = {
            "id": found.id, "idea": found.idea, "kind": found.kind, "style": found.style,
            "voice": found.voice, "length": found.length, "images": found.images,
            "status": found.status,
            "message": found.message, "error": found.error, "notes": found.notes or [],
            "title": plan.get("title") or found.idea, "scenes": len(plan.get("scenes", [])),
            "duration": (found.player or {}).get("duration"), "can_undo": bool(found.history),
            "created_at": found.created_at, "updated_at": found.updated_at,
            "render": render_of(found, session),
            "autopilot_id": found.autopilot_id, "post_status": found.post_status,
            "post_error": found.post_error, "post_id": found.post_id, "doubts": found.doubts or [],
            "made_from": found.made_from,
        }  # fmt: skip
        if full:
            out["plan"] = found.plan
            out["player"] = found.player
            out["parts"] = parts_of(found, session) if found.style == "song" else []
        return out

    def parts_of(found: Animation, session: Session) -> list[dict]:
        """The other reels of a Song story's song (made for its other parts): what each
        plays, how far along it is and its render."""
        reels = studio.family(session, found.made_from or found.id)
        out = []
        for a in reels:
            if a.id == found.id:  # the reels of a song are all its owner's
                continue
            song = (a.plan or {}).get("song")
            if song:
                spans = song_spans(Song.model_validate(song))
            else:
                choices = ((a.part or {}).get("song") or {}).get("choices") or []
                n = int((a.part or {}).get("choice", -1))
                spans = [(choices[n]["start"], choices[n]["end"])] if 0 <= n < len(choices) else []
            out.append({
                "id": a.id, "title": (a.plan or {}).get("title") or "", "status": a.status,
                "message": a.message, "error": a.error, "first": a.made_from is None,
                "spans": [[round(x, 2), round(y, 2)] for x, y in spans],
                "render": render_of(a, session),
            })  # fmt: skip
        return out

    def queue(found: Animation, session: Session, task: dict, message: str) -> None:
        found.task, found.status, found.message, found.error = task, "queued", message, None
        session.commit()
        jobs.animate(found.id)
        session.refresh(found)  # as it is now (the queue may have taken it up already)

    def list_animations(account: User, session: DB) -> list[dict]:
        studio_user(account, session)
        query = select(Animation).order_by(Animation.created_at.desc()).limit(100)
        if not sees_every_render(account, session):
            query = query.where(Animation.owner_id == account.id)
        return [view(a, session) for a in session.scalars(query)]

    def create_animation(body: AnimationRequest, account: User, session: DB) -> dict:
        studio_user(account, session)
        if body.voice not in ("auto", *voice.GROUPS, *voice.BY_ID):
            raise HTTPException(422, f"no voice {body.voice!r}")
        style = allowed_style(account, body.style)
        within_limit(account.id, session)
        idea = " ".join(body.idea.split())
        found = Animation(
            owner_id=account.id, idea=idea, kind=body.kind,
            style=style, voice=body.voice, length=body.length, images=body.images,
        )  # fmt: skip
        if style == singer.STYLE:
            photos = list(dict.fromkeys(body.photos))
            if not photos:
                raise HTTPException(422, "a singer edit needs at least one photo of the singer")
            folder = images.folder(settings)
            if any(not re.fullmatch(r"[0-9a-f]{24}\.png", n) or not (folder / n).is_file()
                   for n in photos):  # fmt: skip
                raise HTTPException(422, "a photo is missing; send it again")
            found.kind, found.voice, found.length = "story", "auto", "auto"
            found.plan = singer.skeleton(idea, photos)
        elif body.photos:
            raise HTTPException(422, "photos are only for a singer edit")
        session.add(found)
        session.flush()
        queue(found, session, {"op": "draft"}, "waiting for a free slot")
        return view(found, session, full=True)

    def get_animation(animation_id: str, account: User, session: DB) -> dict:
        return view(find(animation_id, session, account), session, full=True)

    def edit_animation(animation_id: str, body: PlanEdit, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        idle(found)
        try:
            plan = studio.edited(found, Plan.model_validate(body.plan))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, f"that reel isn't valid: {exc}") from exc
        if found.plan:
            found.history = [found.plan, *(found.history or [])][: studio.HISTORY]
        found.plan = plan.model_dump(mode="json")
        queue(found, session, {"op": "voice"}, "recording the voice-over")
        return view(found, session, full=True)

    def set_animation(animation_id: str, body: StudioChoice, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        idle(found)
        if not found.plan:
            raise HTTPException(409, "there is no draft yet")
        plan = Plan.model_validate(found.plan)
        update: dict = {}
        # A Song story and a singer edit are made from a song: no other style can take
        # their place, nor they another's.
        if body.style and "song" in (body.style, plan.style) and body.style != plan.style:
            raise HTTPException(422, "a Song story is drawn to its song: it keeps its style")
        if body.style and singer.STYLE in (body.style, found.style) and body.style != found.style:
            raise HTTPException(
                422, "a singer edit is made from a song and photos; it can't change style"
            )
        if body.style:
            owner = session.get(Account, found.owner_id) if found.owner_id else None
            update["style"] = found.style = allowed_style(owner, body.style)
        if body.voice:
            if body.voice not in (*voice.GROUPS, *voice.BY_ID):
                raise HTTPException(422, f"no voice {body.voice!r}")
            update["voice"] = voice.resolve(body.voice, plan.kind, plan.mood)
            found.voice = body.voice
        if body.look and body.look != plan.look:
            update["look"] = body.look  # its cards are painted (or cut out) for it again
        changed_pictures = body.images is not None and body.images != found.images
        if changed_pictures:
            found.images = body.images
        if not update and not changed_pictures:
            return view(found, session, full=True)
        found.history = [found.plan, *(found.history or [])][: studio.HISTORY]
        found.plan = plan.model_copy(update=update).model_dump(mode="json")
        queue(found, session, {"op": "voice"}, "recording the voice-over")
        return view(found, session, full=True)

    def change_animation(
        animation_id: str, body: ChangeRequest, account: User, session: DB
    ) -> dict:
        found = find(animation_id, session, account)
        idle(found)
        if not found.plan:
            raise HTTPException(409, "there is no draft to change yet")
        choices = (found.plan.get("song") or {}).get("choices") or []
        if body.join is not None:
            first, second = body.join
            if (
                found.plan.get("style") != "song"
                or max(first, second) >= len(choices)
                or min(first, second) < 0
            ):
                raise HTTPException(422, "there are no such parts of the song to join")
            if first == second:
                raise HTTPException(422, "choose two different parts to join")
            task = {"op": "hook", "join": [first, second]}
        elif body.choice is not None:
            if found.plan.get("style") != "song" or body.choice >= len(choices):
                raise HTTPException(422, f"there is no part {body.choice + 1} of the song to play")
            task = {"op": "hook", "choice": body.choice}
        elif body.scene is None:
            if not body.request.strip():
                raise HTTPException(422, "say what to change")
            task = {"op": "change", "request": body.request.strip()}
        else:
            if body.scene >= len(found.plan.get("scenes", [])):
                raise HTTPException(422, f"there is no scene {body.scene + 1}")
            task = {"op": "scene", "scene": body.scene, "request": body.request.strip()}
        queue(found, session, task, "waiting for a free slot")
        return view(found, session, full=True)

    def retry_animation(animation_id: str, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        if found.status != "failed":
            raise HTTPException(409, "only a failed draft can be tried again")
        queue(found, session, {"op": "voice" if found.plan else "draft"}, "waiting for a free slot")
        return view(found, session, full=True)

    def undo_animation(animation_id: str, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        idle(found)
        if not studio.undo(found):
            raise HTTPException(409, "nothing to undo")
        plan = found.plan or {}
        found.style = plan.get("style", found.style)
        queue(found, session, {"op": "voice"}, "going back")
        return view(found, session, full=True)

    def render_animation(animation_id: str, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        if found.status != "ready" or not found.plan:
            raise HTTPException(409, "it isn't ready to render yet")
        current = render_of(found, session)
        if current and current["status"] in ("queued", "running"):
            raise HTTPException(409, "it is already rendering")
        job = enqueue(
            session, source=studio.SOURCE + found.id, title=(found.plan or {}).get("title", ""),
            presets=[], notes=None, trim=False, owner_id=found.owner_id or account.id,
        )  # fmt: skip
        found.job_id = job.id
        session.commit()
        session.expire_all()  # the job as it is now (the queue may have taken it up already)
        return view(found, session, full=True)

    def make_parts(animation_id: str, account: User, session: DB) -> dict:
        """Make every part: a reel for each part of the song this Song story offers that no
        reel of its song plays yet, drafted one after another through the queue and each
        rendered once drafted."""
        found = find(animation_id, session, account)
        idle(found)
        owner = session.get(Account, found.owner_id) if found.owner_id else None
        room = limits.left(session, owner)
        try:
            made = studio.new_parts(session, found)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if room is not None and len(made) > room:
            session.rollback()
            raise HTTPException(
                409,
                f"that makes {len(made)} reels and {owner.username} can make {room} more "
                f"today (limit {owner.daily_videos} a day)",
            )
        session.commit()
        turns = sessionmaker(session.get_bind(), expire_on_commit=False)
        studio.next_part(made[0].made_from, turns)
        session.expire_all()  # as they are now (the queue may have taken the first already)
        return view(found, session, full=True)

    def delete_animation(animation_id: str, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        # A part still waiting for its turn isn't in the queue yet: it can go.
        if (found.task or {}).get("turn") != studio.WAITING or found.status != "queued":
            idle(found)
        session.delete(found)
        session.commit()
        return {"ok": True}

    def animation_sound(animation_id: str, account: User, session: DB) -> FileResponse:
        found = find(animation_id, session, account)
        if not found.plan or not found.player:
            raise HTTPException(409, "there is no draft to hear yet")
        return FileResponse(
            studio.preview_sound(Plan.model_validate(found.plan), found.player, settings),
            media_type="audio/wav",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    def animation_voices(account: User, session: DB) -> list[dict]:
        studio_user(account, session)
        return [
            {"id": v.id, "name": v.name, "group": v.group, "about": v.about} for v in voice.VOICES
        ]

    def voice_sample(voice_id: str, account: User, session: DB) -> FileResponse:
        studio_user(account, session)
        chosen = voice.BY_ID.get(voice_id)
        if chosen is None:
            raise HTTPException(404, "no such voice")
        spoken = voice.speak(voice.sample_text(chosen), chosen.id, studio.voice_dir(settings))
        return FileResponse(
            spoken.path, media_type="audio/wav", headers={"Cache-Control": "private, max-age=86400"}
        )

    def player_file(name: str, account: User, v: str = "") -> Response:
        """The player and its fonts. The page names its script and style with their
        content's hash (?v=), so a new player is never taken from a cache: Cloudflare
        gives static files four hours in the browser whatever the server says, and the
        old player without the newer styles drew them all as Neon Glow."""
        if name == "player.html":
            html = (render.PLAYER / name).read_text(encoding="utf-8")
            for asset in ("player.js", "player.css", "singer.js"):
                html = html.replace(f'"{asset}"', f'"{asset}?v={asset_version(asset)}"')
            headers = {"Cache-Control": "no-store", "Content-Security-Policy": PLAYER_CSP}
            return Response(html, media_type="text/html", headers=headers)
        if name in PLAYER_FILES:
            current = v == asset_version(name)
            cache = "private, max-age=31536000, immutable" if current else "no-store"
            return FileResponse(
                render.PLAYER / name,
                media_type=PLAYER_FILES[name],
                headers={"Cache-Control": cache},
            )
        stem = name.removesuffix(".ttf")
        if name.endswith(".ttf") and stem in FONT_NAMES:
            path = settings.fonts_dir / name
        elif name == fonts.COLOR_EMOJI:
            path = render.emoji_font(settings.models_dir)
        else:
            raise HTTPException(404, "no such file")
        if not path.is_file():
            raise HTTPException(404, "no such file")
        return FileResponse(
            path, media_type="font/ttf", headers={"Cache-Control": "private, max-age=604800"}
        )

    # ---- the autopilot -------------------------------------------------------------------

    def pilot_view(pilot: AnimationAutopilot | None, account, session: Session) -> dict:
        channels = session.scalars(
            select(InstagramChannel).where(InstagramChannel.owner_id == account.id)
        ).all()
        base = AutopilotSettings().model_dump()
        if pilot is not None:
            base |= {k: getattr(pilot, k) for k in AutopilotSettings.model_fields}
        waiting = 0
        if pilot is not None:
            waiting = len(session.scalars(
                select(Animation.id).where(
                    Animation.autopilot_id == pilot.id, Animation.post_status == "awaiting"
                )
            ).all())  # fmt: skip
        return base | {
            "exists": pilot is not None,
            "approved": pilot.approved if pilot else 0,
            "needs": pilot.needs if pilot else 10,
            "used": (pilot.used or [])[-20:] if pilot else [],
            "last_on": pilot.last_on if pilot else None,
            "waiting": waiting,
            "channels": [{"id": c.id, "username": c.username} for c in channels],
        }

    def pilot_of(account, session: Session) -> AnimationAutopilot | None:
        return session.scalar(
            select(AnimationAutopilot).where(AnimationAutopilot.owner_id == account.id)
        )

    def get_autopilot(account: User, session: DB) -> dict:
        studio_user(account, session)
        return pilot_view(pilot_of(account, session), account, session)

    def set_autopilot(
        body: AutopilotSettings, account: User, session: DB, request: Request
    ) -> dict:
        studio_user(account, session)
        if body.voice not in ("auto", *voice.GROUPS, *voice.BY_ID):
            raise HTTPException(422, f"no voice {body.voice!r}")
        if body.channel_id:
            channel = session.get(InstagramChannel, body.channel_id)
            if channel is None or channel.owner_id != account.id:
                raise HTTPException(404, "that Instagram page isn't connected to this account")
        pilot = pilot_of(account, session)
        if pilot is None:
            pilot = AnimationAutopilot(owner_id=account.id)
            session.add(pilot)
        if body.auto_post and not pilot.auto_post and (pilot.approved or 0) < (pilot.needs or 10):
            raise HTTPException(
                409,
                f"approve {pilot.needs or 10} of its reels first ({pilot.approved or 0} so far)",
            )
        for key, value in body.model_dump().items():
            setattr(pilot, key, value)
        pilot.style = allowed_style(account, body.style)
        pilot.topics = [" ".join(t.split())[:200] for t in body.topics if t.strip()]
        pilot.niche = " ".join(body.niche.split())
        pilot.base_url = public_base(request)
        session.commit()
        return pilot_view(pilot, account, session)

    def autopilot_now(account: User, session: DB) -> dict:
        """One of the autopilot's reels now, whatever the hour."""
        studio_user(account, session)
        pilot = pilot_of(account, session)
        if pilot is None or (not pilot.topics and not pilot.niche.strip() and pilot.style != "map"):
            raise HTTPException(409, "give the autopilot a niche or some topics first")
        allowed_style(account, pilot.style)
        within_limit(account.id, session)
        found = schedule.new_animation(session, pilot, datetime.now().date())
        session.commit()
        jobs.animate(found.id)
        session.refresh(found)
        return view(found, session, full=True)

    def approve_animation(animation_id: str, account: User, session: DB, request: Request) -> dict:
        found = find(animation_id, session, account)
        if found.post_status not in ("awaiting", "failed") or not found.job_id:
            raise HTTPException(409, "it isn't waiting for approval")
        try:
            schedule.approve(session, found, public_base(request), settings)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except instagram.InstagramError as exc:
            found.post_error = str(exc)
            session.commit()
            raise HTTPException(502, str(exc)) from exc
        session.commit()
        return view(found, session, full=True)

    def skip_animation(animation_id: str, account: User, session: DB) -> dict:
        found = find(animation_id, session, account)
        if found.post_status not in ("awaiting", "failed"):
            raise HTTPException(409, "it isn't waiting for approval")
        found.post_status = "skipped"
        session.commit()
        return view(found, session, full=True)

    def animation_ideas(account: User, session: DB, style: str = "map", count: int = 6) -> dict:
        """Topics for a new reel in a style's own kind (World map reels: "Most famous X
        from every country"), leaving out those this account has made."""
        studio_user(account, session)
        if style != "map":
            return {"ideas": []}
        made = session.scalars(select(Animation.idea).where(Animation.owner_id == account.id)).all()
        pilot = pilot_of(account, session)
        used = [*made, *((pilot.used or []) if pilot else [])]
        return {"ideas": mapwriter.ideas(used, max(1, min(count, 12)))}

    def map_tile(version: int, level: int, name: str, account: User, session: DB) -> FileResponse:
        """A tile of the World map style's picture of the Earth (animate/maps.py)."""
        studio_user(account, session)
        if version != maps.VERSION or not 0 <= level < maps.LEVELS:
            raise HTTPException(404, "no such tile")
        if not re.fullmatch(r"\d{1,3}_\d{1,3}\.jpg", name):
            raise HTTPException(404, "no such tile")
        path = maps.tiles_dir(settings.models_dir) / str(level) / name
        if not path.is_file():
            raise HTTPException(404, "no such tile")
        kept = {"Cache-Control": "private, max-age=31536000, immutable"}
        return FileResponse(path, media_type="image/jpeg", headers=kept)

    async def upload_photo(file: UploadFile, account: User, session: DB) -> dict:
        """A photo of the singer for a singer edit: kept with the pictures by its content
        and made ready at once (singer.prepare_photo), so the form shows what will be used.
        A refused one is logged with why and what kind of file it was."""
        studio_user(account, session)
        data = await file.read(MAX_PHOTO_BYTES + 1)
        if len(data) > MAX_PHOTO_BYTES:
            log.warning("singer photo refused for %s: over 25 MB (%s, %s)",
                        account.username, file.content_type, file.filename)  # fmt: skip
            raise HTTPException(413, "that photo is too big; send one under 25 MB")
        try:
            taken = await asyncio.to_thread(singer.take_photo, data, settings)
        except singer.PhotoRefused as exc:
            d = exc.details
            log.warning(
                "singer photo refused for %s: %s (format %s, %d bytes, %s px, sent as %s)",
                account.username, exc, d["format"], d["bytes"], d["pixels"], file.content_type,
            )  # fmt: skip
            raise HTTPException(422, str(exc)) from exc
        notes = list(taken.notes)
        try:
            name, prepared = await asyncio.to_thread(singer.prepare_photo, taken.name, settings)
            notes += prepared
        except Exception:
            log.exception("singer photo %s couldn't be made ready; used as sent", taken.name)
            name = taken.name
        return {"name": name, "notes": notes}

    def animation_image(name: str, account: User, session: DB) -> FileResponse:
        """A painted picture (images.name_of: named by what it shows, so kept for good)."""
        studio_user(account, session)
        if not re.fullmatch(r"[0-9a-f]{24}\.png", name):
            raise HTTPException(404, "no such picture")
        path = images.folder(settings) / name
        if not path.is_file():
            raise HTTPException(404, "no such picture")
        kept = {"Cache-Control": "private, max-age=31536000, immutable"}
        return FileResponse(path, media_type="image/png", headers=kept)

    defined = locals()
    return SimpleNamespace(**{name: defined[name] for _, _, name in ROUTES})
