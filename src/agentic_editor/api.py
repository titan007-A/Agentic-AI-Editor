"""HTTP API and static frontend, served as one process together with the job worker."""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import signal
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
import yaml
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, selectinload, sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from agentic_editor import (
    accounts,
    assets,
    autopilot,
    buffer,
    buffer_posts,
    cleanup,
    comments,
    eta,
    features,
    fun,
    hosting,
    instagram,
    jobs,
    limits,
    mcp_access,
    niche,
    posts,
    research,
    songfacts,
    songlist,
    songs,
    strikes,
    tiktok,
)
from agentic_editor.animate import mcp_tools, studio
from agentic_editor.animate import routes as animate_routes
from agentic_editor.animate import schedule as animate_schedule
from agentic_editor.auth import LoginGuard, verify_password
from agentic_editor.backends import get_backends
from agentic_editor.channel import pilot as channel_pilot
from agentic_editor.channel import routes as channel_routes
from agentic_editor.clipper import daily as kick_daily
from agentic_editor.clipper import hunt as kick_hunt
from agentic_editor.clipper import routes as kick_routes
from agentic_editor.db import (
    AccountSnapshot,
    Event,
    Feed,
    FeedItem,
    HiddenAccount,
    HostedFile,
    InstagramChannel,
    InstagramComment,
    Job,
    NicheAccount,
    NicheSchedule,
    NicheSearch,
    Output,
    PileFolder,
    PresetBuffer,
    Research,
    ResearchAccount,
    ResearchItem,
    ResearchMessage,
    Setting,
    ShareLink,
    StyleDraft,
)
from agentic_editor.db import BufferKey as BufferKeyRow
from agentic_editor.db import User as Account
from agentic_editor.download import (
    INSTAGRAM,
    YOUTUBE,
    Login,
    forget_login,
    login_state,
    save_login,
    token_server,
    update_ytdlp,
    youtube_rest,
)
from agentic_editor.ffmpeg import probe as ffmpeg_probe
from agentic_editor.llm import LLMError
from agentic_editor.pipeline import UPLOAD_PREFIX
from agentic_editor.posts import StoryIdeasRequest, StoryRequest
from agentic_editor.presets import (
    PARTS_CHOICES,
    PARTS_TAB,
    PARTS_TAB_LABEL,
    PARTS_TABS,
    Preset,
    hidden,
    load_presets,
    parts_base,
    parts_tab,
    pickable,
    save_preset,
)
from agentic_editor.render import preview
from agentic_editor.render.fonts import MissingGlyphs
from agentic_editor.router import ModelRouter
from agentic_editor.settings import Settings

log = logging.getLogger(__name__)

VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
# Files a preset uses (logo, intro/outro, music, LUT), by what they are for.
ASSET_SUFFIXES = {
    "image": {".png", ".jpg", ".jpeg", ".webp"},
    "video": VIDEO_SUFFIXES,
    "audio": {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"},
    "lut": {".cube"},
}
ASSET_LIMIT = 300 * 1024 * 1024
PUB_NAME = re.compile(r"[\w-]{32}\.mp4")
ASSET_NAME = re.compile(r"[0-9a-f]{12}-\w[\w-]*\.[a-z0-9]+")
NOTICE_KEY = "usage_notice_accepted"
ORIGINAL_NAME = ".name"  # next to an upload: the file name it was sent with
UPLOAD_REF = re.compile(r"[0-9a-f]{20}/\w[\w-]*\.[a-z0-9]+")
SCAN_SECONDS = 300  # how often the autopilot looks at its feeds
KICK_LIVE_SECONDS = 120  # how often followed Kick streamers are looked at (clipper/)
PDF_BYTES = 10 * 1024 * 1024  # the largest PDF of songs a research takes
# How long a shutdown waits for running jobs; any still running are failed at the next start.
SHUTDOWN_SECONDS = 30
PILE_LIMIT = 100
# A shared folder's link: a random token this many bytes long, and the videos it shows.
SHARE_BYTES = 18
SHARE_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,32}")
SHARED_LIMIT = 300
# Comments that still want something done: a reply to send, a person's answer, a draft.
OPEN_COMMENTS = ("new", "drafted", "look", "failed")
COMMENTS_SHOWN = 200
FAILED_LOGIN_DELAY = 1.0


class LoginRequest(BaseModel):
    username: str = ""
    password: str


class BufferKeyRequest(BaseModel):
    label: str = Field(default="", max_length=80)
    key: str = Field(min_length=8, max_length=4000)


class BufferLabelRequest(BaseModel):
    label: str = Field(min_length=1, max_length=80)


class PresetChannelsRequest(BaseModel):
    channels: list[str] = Field(max_length=100)


class BufferPostRequest(BaseModel):
    channels: list[str] = Field(min_length=1)
    text: str = ""
    mode: buffer.Mode = "addToQueue"
    due_at: datetime | None = None
    first_comment: str = ""
    # Keep these channels as the reel's preset's from now on.
    remember: bool = False
    # An Instagram trial reel: Buffer's API can't say so, so it goes in as a draft tagged
    # buffer.TRIAL_TAG, for the person to turn Trial on in Buffer (feature trial_reel).
    trial: bool = False


class RetryRequest(BaseModel):
    # None: send it now.
    due_at: datetime | None = None


class AutoRetryRequest(BaseModel):
    on: bool


class HostingRequest(BaseModel):
    account_id: str = Field(min_length=8, max_length=64, pattern=r"^[0-9a-fA-F]+$")
    access_key_id: str = Field(min_length=8, max_length=128)
    # Empty: keep the one saved before.
    secret_access_key: str = Field(default="", max_length=256)
    bucket: str = Field(min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")
    public_url: str = Field(min_length=9, max_length=300)


class ShareRequest(BaseModel):
    to: list[str] | None = None  # employees' account ids; none given: every employee


class AssignRequest(BaseModel):
    names: list[str]  # the admin's presets the employee should have
    # True: the ones they already have are replaced by the admin's current version too.
    replace: bool = False


class ChooseWordsRequest(BaseModel):
    words: str = Field(min_length=3, max_length=1000)


class ChooseRequest(BaseModel):
    keep: list[int] = Field(max_length=5000)  # positions in the research's listing
    swap: bool = False
    line: Literal["top", "bottom", "none"] = "top"
    presets: dict[str, str] = {}  # section -> preset
    per_research: int = Field(default=30, ge=1, le=60)
    kind: str = Field(default="", max_length=60)  # what the list is of; "" keeps the guess


class AccountRequest(BaseModel):
    username: str
    password: str
    role: Literal["member", "admin"] = "member"
    # The admin's own password, typed again to make another admin.
    my_password: str = ""


class PasswordRequest(BaseModel):
    password: str
    # The admin's own password, typed again to change another admin's.
    my_password: str = ""


class RoleRequest(BaseModel):
    role: Literal["member", "admin"]
    # The primary account's own password, typed again.
    my_password: str = ""


class RemoveRequest(BaseModel):
    # The primary account's own password, typed again to remove an admin.
    my_password: str = ""


# The DM queue's message until the person writes their own.
DM_MESSAGE = "Are you interested in selling your page?"


class NicheMessage(BaseModel):
    message: str = Field(max_length=1000)


class PrivateRequest(BaseModel):
    on: bool
    # For an employee: the admin (by id) their presets are for, with the primary account.
    by: str | None = None


class AccountView(BaseModel):
    id: str
    username: str
    role: str
    # The one admin who makes, changes and removes the other admins.
    primary: bool = False
    # An admin whose presets only they and the primary account see; for an employee, whose
    # presets only one admin (presets_by, their id) and the primary account see.
    private_presets: bool = False
    presets_by: str | None = None
    created_at: datetime
    last_seen_at: datetime | None
    jobs: int
    presets: int
    # Videos it may make a day (None: no limit), how many it made today, and the animation
    # styles it may use (None: every one); see limits.py.
    daily_videos: int | None = None
    made_today: int = 0
    animation_styles: list[str] | None = None


class LimitsRequest(BaseModel):
    daily_videos: int | None = Field(default=None, ge=0, le=limits.MOST)


# One preset a job (and a feed): the owner wants each video edited one way at a time.
class JobRequest(BaseModel):
    sources: list[str] = Field(min_length=1)
    presets: list[str] = Field(min_length=1, max_length=1)
    notes: str | None = None
    # False keeps the whole video instead of cutting it to the preset's length.
    trim: bool = True


class PartsRequest(BaseModel):
    """A job started on the Parts tab: the videos, and what the tab lets a person choose
    (presets.PARTS_CHOICES). What isn't sent is as the shipped parts preset has it; the
    values are checked as a preset's parts are (presets.Parts)."""

    sources: list[str] = Field(min_length=1)
    shortest: int | None = None
    longest: int | None = None
    label: str | None = None
    last_label: str | None = None
    position: str | None = None
    page_name: str | None = None


class RegenerateRequest(BaseModel):
    preset: str
    notes: str | None = None
    # For a preset that cuts into parts: make just this one again.
    part: int | None = Field(default=None, ge=1)


class LabelsRequest(BaseModel):
    # Preset (file) name -> the name shown for it, for the admin and every employee.
    labels: dict[str, str]


class LoginCookies(BaseModel):
    # A cookies.txt (or JSON) exported from the site (instagram.com, youtube.com) signed in.
    cookies: str = Field(min_length=20, max_length=500_000)


class TikTokBackup(BaseModel):
    # NordVPN's service credentials (Nord Account), not the email one signs in with.
    username: str = Field(min_length=4, max_length=255)
    password: str = Field(min_length=4, max_length=255)


class KeepRequest(BaseModel):
    # Days a finished job and its videos are kept; 0 keeps them until deleted by hand.
    keep_days: int = Field(ge=0, le=cleanup.MAX_KEEP_DAYS)


class LearnRequest(BaseModel):
    source: str = Field(min_length=1)
    name: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]*$")


class StyleDraftView(BaseModel):
    id: str
    source: str
    status: str
    message: str
    preset: dict | None
    notes: list[str]
    error: str | None
    created_at: datetime


class ResearchRequest(BaseModel):
    # What to find; for an account, an optional focus.
    description: str = Field(default="", max_length=1000)
    account_id: str | None = None
    # Search at once, without the questions the researcher asks first.
    skip_questions: bool = False
    # Where to search: Instagram reels, YouTube Shorts, posts on X with a video, TikTok (with
    # the TikTok gateway), whole songs' YouTube videos (for accounts with the youtube_songs
    # feature); any of them.
    sites: list[Literal["instagram", "shorts", "x", "tiktok", "songs"]] = Field(
        default=["instagram", "shorts"], min_length=1, max_length=5
    )


class NicheRequest(BaseModel):
    """A niche account search: who to find, what kind of account, and how big they must be."""

    niche: str = Field(min_length=3, max_length=1000)
    # Pages (theme, fan, meme, news pages), people's own accounts, or any account.
    kind: Literal["pages", "people", "any"] = "pages"
    min_followers: int = Field(default=0, ge=0, le=1_000_000_000)
    max_followers: int | None = Field(default=None, ge=0, le=1_000_000_000)
    language: str = Field(default="", max_length=60)
    country: str = Field(default="", max_length=60)


class NicheScheduleRequest(NicheRequest):
    hour: int = Field(ge=0, le=23)
    days: list[int] = Field(default=[], max_length=7)  # Monday 0; none: every day

    @model_validator(mode="after")
    def _days(self):
        if any(d < 0 or d > 6 for d in self.days):
            raise ValueError("days are 0 (Monday) to 6 (Sunday)")
        self.days = sorted(set(self.days))
        return self


class NicheScheduleChange(BaseModel):
    active: bool | None = None
    hour: int | None = Field(default=None, ge=0, le=23)
    days: list[int] | None = Field(default=None, max_length=7)


class NicheVote(BaseModel):
    vote: Literal[-1, 0, 1]
    reason: str = Field(default="", max_length=300)


class Answer(BaseModel):
    question: str = Field(max_length=300)
    answer: str = Field(default="", max_length=500)


class AnswersRequest(BaseModel):
    answers: list[Answer] = Field(default=[], max_length=12)  # none: the questions skipped


class ChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class ResearchMessageView(BaseModel):
    id: int
    role: str
    text: str
    answered: bool
    follow_up_id: str | None
    created_at: datetime


class ResearchAccountRequest(BaseModel):
    handle: str = Field(min_length=1, max_length=200)  # "@name", "name" or its link
    presets: list[str] = Field(min_length=1, max_length=50)


class ResearchAccountUpdate(BaseModel):
    presets: list[str] = Field(min_length=1, max_length=50)


class SourcesRequest(BaseModel):
    # Instagram @names or profile links, YouTube channel links.
    sources: list[str] = Field(max_length=research.MAX_SOURCES)


class DailyRequest(BaseModel):
    # The hour of the morning research, server time; None turns it off.
    hour: int | None = Field(ge=0, le=23)


class ResearchAccountView(BaseModel):
    id: str
    handle: str
    presets: list[str]
    summary: str
    learned_at: datetime | None
    own: int  # its own reels found
    best: list[dict]
    learn_status: str
    learn_message: str
    learn_error: str | None
    sources: list[str]  # pages it takes reels from: "instagram:name", "youtube:@name"
    daily_hour: int | None  # a research every day at this hour; None when off
    daily_on: date | None  # the day the last one started
    created_at: datetime


class ResearchItemView(BaseModel):
    id: int
    rank: int
    code: str
    url: str
    query: str
    account: str  # its display name
    handle: str  # its Instagram name
    caption: str
    likes: int | None
    comments: int | None
    views: int | None  # a YouTube Short's
    width: int | None  # the best version the site offers
    height: int | None
    bitrate: float | None  # kbit/s
    duration: float | None  # seconds, when the site says (YouTube does)
    posted_at: datetime | None
    thumbnail: str
    relevance: float | None
    why: str
    song: str
    matches: str
    preset: str
    preset_why: str
    per_day: float | None
    virality: float
    score: float
    seen: bool  # shown by an earlier research
    entry: int | None  # in a PDF research, the number of the song it is for
    used: bool  # edited since, by a job of the research's owner
    verdict: str | None  # the person's feedback: "good", "bad" or none yet
    verdict_reason: str
    hidden: bool  # its account is one the research's owner hid
    # Its song's year and label as found (songfacts), "" when not known; whether that year
    # is a new song's, and the strike list's entry for its song (a PDF's songs may be on it).
    year: str = ""
    label: str = ""
    label_group: str = ""
    new: bool = False
    blocked: strikes.Blocked | None = None


class FeedbackRequest(BaseModel):
    verdict: Literal["good", "bad"] | None  # None takes the feedback back
    reason: str = Field(default="", max_length=300)
    # Leave its account out of later researches too.
    hide_account: bool = False


class OwnReelView(BaseModel):
    code: str
    url: str
    caption: str
    likes: int | None
    comments: int | None
    posted_at: datetime | None
    per_day: float | None  # likes and comments a day since it was posted
    gained: int | None  # likes since the snapshot before; None when it wasn't in that one


class PerformanceView(BaseModel):
    # How the account's own reels found were doing when it was last learned, and before.
    taken_at: datetime | None
    previous_at: datetime | None
    reels: list[OwnReelView]  # most liked first
    average: float | None  # likes a reel
    previous_average: float | None


class SongTrendView(BaseModel):
    song: str
    reels: int
    accounts: int
    per_day: float


class TrendsView(BaseModel):
    # Reels posted in the last two weeks, spreading fastest first, and songs several
    # accounts posted lately: from what the person's researches found.
    reels: list[ResearchItemView]
    songs: list[SongTrendView]


class HiddenAccountView(BaseModel):
    handle: str
    created_at: datetime


class ResearchView(BaseModel):
    id: str
    description: str
    account_id: str | None
    handle: str
    sites: list[str]
    daily: bool  # the account's morning research started it
    mode: str  # "search", or "pdf": songs from a PDF, each with its words above and below
    entries: list[dict]  # a PDF's songs: {"singer", "song", "top", "bottom"}
    # Every song the PDF lists, to choose from: shown with the research alone, not in lists.
    listing: list[dict] = []
    kind: str = "songs"  # what a PDF lists
    parent_id: str | None
    status: str
    message: str
    progress: float
    questions: list[dict]
    answers: list[dict]
    brief: str
    queries: list[str]
    used: int
    considered: int
    left_out: dict[str, int]
    cutoff: float | None
    error: str | None
    created_at: datetime
    found: int
    # Shown to the admin: the employee who asked for it.
    owner: str | None = None
    items: list[ResearchItemView] = []
    messages: list[ResearchMessageView] = []


class FeedRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["folder", "link"]
    location: str = Field(min_length=1)
    presets: list[str] = Field(min_length=1, max_length=1)
    notes: str | None = None
    enabled: bool = True
    active_from: int | None = Field(default=None, ge=0, le=23)
    active_to: int | None = Field(default=None, ge=0, le=23)
    batch: int = Field(default=3, ge=1, le=20)
    include_existing: bool = False
    # Start from the latest videos already there, newest first, after passing over the
    # `skip_newest` newest (autopilot: Feed.from_latest).
    from_latest: bool = False
    skip_newest: int = Field(default=0, ge=0, le=1000)
    # Only videos about this are edited ("GTA 5"); None: every video.
    topic: str | None = Field(default=None, max_length=200)
    # The folder on the piles its videos go in; None: straight in the preset's folder.
    folder: str | None = Field(default=None, max_length=80)
    # Each day's videos in a folder of that day inside it ("23-NOV").
    dated: bool = True


class FeedItemView(BaseModel):
    title: str
    source: str
    job_id: str | None
    status: str  # the job's, skipped, or passed over
    created_at: datetime
    reason: str | None = None  # why it was passed over


class FeedView(FeedRequest):
    id: int
    last_checked: datetime | None
    last_result: str | None
    counts: dict[str, int]
    recent: list[FeedItemView]


class CaptionRequest(BaseModel):
    # The song, when the video doesn't say which it is or the model named the wrong one;
    # or a topic, for a post that isn't about a song.
    song: str = Field(default="", max_length=200)
    artist: str = Field(default="", max_length=200)
    topic: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def one_subject(self) -> "CaptionRequest":
        if self.song.strip() and self.topic.strip():
            raise ValueError("name a song or a topic, not both")
        # Many songs share a name; the artist tells Wikipedia's articles apart.
        if self.song.strip() and not self.artist.strip():
            raise ValueError("name the artist too")
        return self


class VerdictRequest(BaseModel):
    verdict: Literal["approved", "posted", "dismissed"] | None


class PileFolderRequest(BaseModel):
    """A new folder inside a preset's folder on the Autopilot piles, or inside one of its
    folders (parent_id)."""

    preset: str = Field(min_length=1, max_length=64)
    parent_id: int | None = None
    name: str = Field(min_length=1, max_length=60)


class PileFolderRename(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class PileFolderView(BaseModel):
    id: int
    preset: str
    parent_id: int | None
    name: str
    # The token of the link showing its videos to anyone who has it (ShareLink), if shared.
    share: str | None = None


class SharedClip(BaseModel):
    id: int
    title: str
    duration: float
    caption: str  # the post's caption, when written
    made: datetime


class SharedFolder(BaseModel):
    name: str
    clips: list[SharedClip]


class PasteRequest(BaseModel):
    """Videos and folders cut inside one preset's folder, pasted into another of its
    folders (to; None: straight into the preset's folder)."""

    preset: str = Field(min_length=1, max_length=64)
    output_ids: list[int] = Field(default=[], max_length=500)
    folder_ids: list[int] = Field(default=[], max_length=200)
    to: int | None = None


class MoveRequest(BaseModel):
    folder_id: int | None  # None: back straight into the preset's folder


class OutputView(BaseModel):
    id: int
    preset: str
    # The preset's name as its owner sees it ("Iconic Spanish"), not its file name.
    preset_label: str = ""
    duration: float
    title: str
    planner: str
    renders: int
    issues: list[str]
    has_thumbnail: bool
    has_subtitles: bool
    confidence: float
    doubts: list[str]
    verdict: str | None = None
    pile: str | None = None
    # The folder it was put in inside its preset's folder on the piles; None: none.
    folder_id: int | None = None
    edl: dict
    caption: str = ""
    caption_status: str | None = None
    caption_sources: list[dict] = []
    caption_notes: list[str] = []
    caption_song: str = ""
    caption_artist: str = ""
    caption_topic: str = ""
    # The reel's posts in Buffer and how each went (buffer_posts.view).
    posts: list[dict] = []


# The Parts tab lists this many of a person's jobs.
PARTS_LISTED = 30
# A failure line in a job's error (pipeline.edit): "<preset>: UnnamedSong: ...".
UNNAMED = re.compile(r"([a-z0-9][a-z0-9-]*): UnnamedSong:")


class JobView(BaseModel):
    id: str
    source: str
    title: str
    presets: list[str]
    notes: str | None
    status: str
    stage: str
    progress: float
    error: str | None
    parent_id: str | None
    created_at: datetime
    # False when the person chose to keep the whole video (JobRequest.trim).
    trim: bool = True
    # What was chosen on the Parts tab, for a job started there (Job.parts); else None.
    parts: dict | None = None
    # For a job of the Parts tab made part 1 first (Job.parts_phase): "trial" until
    # Produce more asks for the others, then "rest". None: every part at once.
    parts_phase: str | None = None
    # How many parts are planned and wait for Produce more (jobs.parts_waiting); 0: none.
    parts_waiting: int = 0
    outputs: list[OutputView] = []
    # Presets that couldn't name the song: the job page asks for it, then regenerates.
    unnamed: list[str] = []
    # The employee who started it, shown to the admin; None on a member's own list.
    owner: str | None = None
    # Roughly how long a queued or running job still has, in seconds (eta.py); None when
    # it can't be told or the job is over.
    eta_seconds: int | None = None
    # Its song, once known, and what to know before posting it (strikes.notice).
    song: strikes.Notice | None = None
    # Queued but waiting until then: YouTube asked this computer to wait (jobs.waiting).
    waiting_until: datetime | None = None


def job_view(
    job: Job,
    only: int | None = None,
    owner: str | None = None,
    labels: dict[str, str] | None = None,
    eta_seconds: int | None = None,
    posts: dict[int, list[dict]] | None = None,
    listed: list | None = None,
) -> JobView:
    outputs = [
        OutputView(
            id=o.id,
            preset=o.preset,
            preset_label=(labels or {}).get(o.preset) or studio.label(o.preset),
            duration=o.duration,
            title=o.title,
            planner=o.planner,
            renders=o.renders,
            issues=o.issues,
            has_thumbnail=bool(o.thumbnail),
            has_subtitles=Path(o.path).with_suffix(".srt").exists(),
            confidence=o.confidence,
            doubts=o.doubts,
            verdict=o.verdict,
            pile=o.pile,
            folder_id=o.folder_id,
            edl=o.edl,
            caption=o.caption or "",
            caption_status=o.caption_status,
            caption_sources=o.caption_sources or [],
            caption_notes=o.caption_notes or [],
            caption_song=o.caption_song or "",
            caption_artist=o.caption_artist or "",
            caption_topic=o.caption_topic or "",
            posts=(posts or {}).get(o.id, []),
        )
        for o in job.outputs
        if only is None or o.id == only
    ]
    return JobView(
        id=job.id,
        source=job.source,
        title=job.title,
        presets=job.presets,
        notes=job.notes,
        status=job.status,
        stage=job.stage,
        progress=job.progress,
        error=job.error,
        parent_id=job.parent_id,
        created_at=job.created_at,
        trim=job.trim,
        parts=job.parts,
        parts_phase=job.parts_phase,
        parts_waiting=jobs.parts_waiting(job),
        outputs=outputs,
        owner=owner,
        unnamed=UNNAMED.findall(job.error or ""),
        eta_seconds=eta_seconds,
        song=strikes.notice(job.song_facts, listed or []),
        waiting_until=jobs._utc(job.wait_until) if jobs.waiting(job) else None,
    )


def feed_view(feed: Feed) -> FeedView:
    def status(item: FeedItem) -> str:
        if item.reason:
            return "passed over"
        if item.skipped:
            return "skipped"
        return item.job.status if item.job else "removed"

    counts: dict[str, int] = {}
    for item in feed.items:
        counts[status(item)] = counts.get(status(item), 0) + 1
    recent = [
        FeedItemView(
            title=i.title,
            source=i.source,
            job_id=i.job_id,
            status=status(i),
            created_at=i.created_at,
            reason=i.reason,
        )
        for i in feed.items
        if not i.skipped or i.reason
    ][:10]
    fields = FeedRequest.model_fields.keys()
    return FeedView(
        **{k: getattr(feed, k) for k in fields},
        id=feed.id,
        last_checked=feed.last_checked,
        last_result=feed.last_result,
        counts=counts,
        recent=recent,
    )


# instagram.com/<name> (or its reels tab): a page, which yt-dlp can't download from.
INSTAGRAM_PAGE = re.compile(
    r"^https?://(?:www\.)?instagram\.com/(?!(?:p|reel|reels|tv|share|stories|explore)(?:[/?#]|$))"
    r"[\w.]+(?:/reels)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)


def create_app(
    settings: Settings, session_factory: sessionmaker | None = None, start_worker: bool = True
) -> FastAPI:
    make_session = session_factory or jobs.sessions()
    with make_session() as session:
        strikes.seed(session)

    async def scan_feeds() -> None:
        while True:
            try:
                await asyncio.to_thread(autopilot.check_all, make_session, jobs.process)
            except Exception:
                log.exception("checking the feeds failed")
            try:
                await asyncio.to_thread(jobs.start_daily, make_session)
            except Exception:
                log.exception("starting the morning researches failed")
            try:
                await asyncio.to_thread(jobs.start_niche_schedules, make_session)
            except Exception:
                log.exception("starting the scheduled niche searches failed")
            try:
                await asyncio.to_thread(kick_daily.start_due, make_session)
            except Exception:
                log.exception("starting the morning Kick clips failed")
            try:
                await asyncio.to_thread(animate_schedule.start_due, make_session)
            except Exception:
                log.exception("starting the animation autopilots failed")
            try:
                await asyncio.to_thread(jobs.start_comment_turns, make_session)
            except Exception:
                log.exception("starting the comment answering failed")
            try:
                await asyncio.to_thread(channel_pilot.tick, make_session)
            except Exception:
                log.exception("running the channel autopilots failed")
            try:
                await asyncio.to_thread(cleanup.sweep, make_session, settings)
            except Exception:
                log.exception("deleting old videos failed")
            try:
                await asyncio.to_thread(buffer_posts.watch, make_session, settings)
            except Exception:
                log.exception("following the Buffer posts failed")
            await asyncio.sleep(SCAN_SECONDS)

    async def clip_live() -> None:
        while True:
            try:
                await asyncio.to_thread(kick_hunt.check_live, make_session)
            except Exception:
                log.exception("clipping the live Kick streams failed")
            await asyncio.sleep(KICK_LIVE_SECONDS)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Claude's MCP endpoint (animate/mcp_tools) answers only while its manager runs.
        async with app.state.mcp_server.session_manager.run(), work_running(app):
            yield

    @asynccontextmanager
    async def work_running(app: FastAPI) -> AsyncIterator[None]:
        consumer = None
        if start_worker:
            await asyncio.to_thread(jobs.recover, make_session)
            await asyncio.to_thread(jobs.settle_parts, make_session)
            consumer = jobs.huey.create_consumer(
                workers=settings.max_concurrent_jobs,
                worker_type="thread",
                periodic=False,
                shutdown_timeout=SHUTDOWN_SECONDS,
            )
            # Consumer.start() installs its own SIGINT/SIGTERM/SIGHUP handlers, which would
            # stop uvicorn from ever seeing a shutdown request. Put uvicorn's back.
            handled = [signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)]
            saved = {sig: signal.getsignal(sig) for sig in handled if sig is not None}
            consumer.start()
            for sig, handler in saved.items():
                signal.signal(sig, handler)
            log.info("job worker started with %d slot(s)", settings.max_concurrent_jobs)
            scanner = asyncio.create_task(scan_feeds())
            live_clipper = asyncio.create_task(clip_live())
        yield
        if consumer is not None:
            scanner.cancel()
            live_clipper.cancel()
            consumer.stop(graceful=True)

    app = FastAPI(title="Agentic AI Editor", lifespan=lifespan)
    secret = settings.secret_key or secrets.token_hex(32)
    app.add_middleware(
        SessionMiddleware, secret_key=secret, same_site="strict", max_age=30 * 24 * 3600
    )

    def db() -> Iterator[Session]:
        with make_session() as session:
            yield session

    def user(request: Request) -> Account:
        uid, version = request.session.get("uid"), request.session.get("v")
        if not uid:
            raise HTTPException(401, "log in first")
        with make_session() as session:
            account = session.get(Account, uid)
        # A changed password or a removed account ends the sessions signed in before it.
        if account is None or account.session_version != version:
            request.session.clear()
            raise HTTPException(401, "log in first")
        return account

    def admin(account: Annotated[Account, Depends(user)]) -> Account:
        if account.role != accounts.ADMIN:
            raise HTTPException(403, "only the admin can do that")
        return account

    DB = Annotated[Session, Depends(db)]
    User = Annotated[Account, Depends(user)]
    Admin = Annotated[Account, Depends(admin)]

    def mine(account: Account, owner_id: str | None) -> bool:
        """The admin sees everything; an employee only their own."""
        return account.role == accounts.ADMIN or owner_id == account.id

    def sees_every_render(account: Account, session: Session) -> bool:
        """The primary account sees everyone's renders (jobs, videos, piles, feeds, parts),
        and so does an account given "all_work"; everyone else, the other admins too,
        sees their own."""
        return accounts.is_primary(session, account) or features.enabled(
            account, "all_work", session
        )

    def renders_of(account: Account, owner_id: str | None, session: Session) -> bool:
        """Whether `account` may see a render of `owner_id`'s (None: from before accounts,
        the primary account's)."""
        return owner_id == account.id or sees_every_render(account, session)

    def render_names(account: Account, session: Session) -> dict[str | None, str]:
        """Who made each render, by owner id, for the primary account; nobody else sees
        anyone else's, so theirs carry no name."""
        return owners(session) if sees_every_render(account, session) else {}

    def owners(session: Session) -> dict[str | None, str]:
        names: dict[str | None, str] = {a.id: a.username for a in session.scalars(select(Account))}
        first = next((a for a in accounts.admins(session)), None)
        names[None] = first.username if first else "admin"
        return names

    def preset_labels(
        owner_id: str | None, session: Session, cache: dict | None = None
    ) -> dict[str, str]:
        """The names the job's owner gave their presets, by file name. A list passes
        `cache`, so each owner's presets are read once."""
        if cache is not None and owner_id in cache:
            return cache[owner_id]
        owner = session.get(Account, owner_id) if owner_id else None
        found = {name: p.label for name, p in presets(owner).items()}
        if cache is not None:
            cache[owner_id] = found
        return found

    def view(
        job: Job,
        account: Account,
        session: Session,
        only: int | None = None,
        names: dict[str | None, str] | None = None,
        labels: dict | None = None,
        etas: dict[str, int] | None = None,
        posts: dict[int, list[dict]] | None = None,
        listed: list | None = None,
    ) -> JobView:
        """The job as its viewer sees it: the primary account with who started it. A list passes
        `names`, `labels` (a cache), `etas`, its outputs' Buffer `posts` and the strike list
        (`listed`) worked out once, so a long one doesn't look each owner up again."""
        shown = preset_labels(job.owner_id, session, labels)
        if job.parts is not None:  # the tab's name, not that of a preset they may have
            shown = {**shown, **dict.fromkeys(PARTS_TABS, PARTS_TAB_LABEL)}
        left = None
        if job.status in ("queued", "running"):
            if etas is None:
                etas = eta.estimates(session, settings.max_concurrent_jobs)
            left = etas.get(job.id)
        if posts is None:
            posts = buffer_posts.for_outputs(session, [o.id for o in job.outputs])
        if names is None:
            names = render_names(account, session)
        if listed is None:
            listed = strikes.listed(session) if job.song_facts else []
        return job_view(job, only, names.get(job.owner_id), shown, left, posts, listed)

    def find_job(job_id: str, session: Session, account: Account) -> Job:
        job = session.get(Job, job_id)
        if job is None or not renders_of(account, job.owner_id, session):
            raise HTTPException(404, "no such job")
        return job

    def find_output(output_id: int, session: Session, account: Account) -> Output:
        output = session.get(Output, output_id)
        if output is None or not renders_of(account, output.job.owner_id, session):
            raise HTTPException(404, "no such output")
        return output

    def whose(account: Account, owner: str | None, session: Session) -> Account | None:
        """The account whose presets a request is about: the caller's own, or, for the
        admin, any employee's named by id; an admin's private presets only for the primary
        account."""
        if not owner or owner == account.id:
            return account
        if account.role != accounts.ADMIN:
            raise HTTPException(403, "only the admin can see someone else's presets")
        target = session.get(Account, owner)
        if target is None:
            raise HTTPException(404, "no such account")
        if not accounts.can_see_presets(session, account, target):
            raise HTTPException(403, "these presets are private to another admin")
        return target

    def presets_dir(account: Account | None) -> Path:
        folder = accounts.presets_dir(account, settings.presets_dir)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def presets(account: Account | None) -> dict[str, Preset]:
        return load_presets(presets_dir(account))

    def bootstrap() -> None:
        """Before any account exists, the password in .env signs in as the admin, so
        nobody is locked out by the upgrade to accounts."""
        with make_session() as session:
            if session.scalar(select(func.count()).select_from(Account)):
                return
            if settings.password_hash:
                accounts.create(
                    session, "admin", None, accounts.ADMIN, settings.presets_dir,
                    password_hash=settings.password_hash,
                )  # fmt: skip

    def within_limit(account: Account | None, session: Session, wanted: int = 1) -> None:
        """409 when `wanted` more videos would take the account past its daily limit."""
        try:
            limits.check(session, account, wanted)
        except limits.LimitReached as exc:
            raise HTTPException(409, str(exc)) from exc

    def enqueue(session: Session, **fields) -> Job:
        job = Job(**fields)
        session.add(job)
        session.commit()
        jobs.process(job.id)
        return job

    bootstrap()
    logins = app.state.logins = LoginGuard()

    @app.post("/api/login")
    async def login(body: LoginRequest, request: Request) -> dict:
        client = request.client.host if request.client else ""
        wait = math.ceil(logins.wait(client))
        if wait:
            raise HTTPException(
                429,
                f"too many wrong passwords; try again in {wait} s",
                headers={"Retry-After": str(wait)},
            )
        # Counted before the check, so that many guesses sent at once are limited too.
        logins.failed(client)

        def check() -> Account | None:
            with make_session() as session:
                name = body.username
                if not name.strip():  # the old login form, with only a password
                    first = next(iter(accounts.admins(session)), None)
                    name = first.username if first else ""
                account = accounts.authenticate(session, name, body.password)
                if account is not None:
                    accounts.seen(session, account)
                return account

        account = await asyncio.to_thread(check)
        if account is None:
            await asyncio.sleep(FAILED_LOGIN_DELAY)
            raise HTTPException(401, "wrong username or password")
        logins.succeeded(client)
        request.session.clear()
        request.session.update({"uid": account.id, "v": account.session_version})
        return {"ok": True}

    @app.post("/api/logout")
    def logout(request: Request) -> dict:
        request.session.clear()
        return {"ok": True}

    @app.get("/api/me")
    def me(account: User, session: DB) -> dict:
        accepted = session.get(Setting, f"{NOTICE_KEY}:{account.id}") is not None
        return {
            "user": account.username,
            "id": account.id,
            "role": account.role,
            "primary": accounts.is_primary(session, account),
            "notice_accepted": accepted,
            "features": features.of(account, session),
            # {limit, made} today, or None (limits.py); the studio's styles, or None: all.
            "daily_videos": limits.usage(session, account),
            "animation_styles": limits.styles_allowed(account),
            "buffer_failed": buffer_posts.failed_count(session, account.id),
            # TikTok links and research, with the TikTok gateway set (tiktok.py).
            "tiktok": tiktok.available(settings),
        }

    @app.get("/api/fun")
    def fun_stats(me: User, session: DB) -> dict:
        """The leaderboard, streak and badges, for accounts trying the fun feature."""
        if not features.enabled(me, "fun", session):
            raise HTTPException(403, "not on for this account yet")
        if fun.backfill(session):
            session.commit()
        return fun.stats(session, me)

    @app.get("/api/fun/wrapped")
    def fun_wrapped(
        me: User,
        session: DB,
        month: Annotated[str | None, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")] = None,
    ) -> dict:
        """The person's month in numbers, for the Wrapped slides (fun feature)."""
        if not features.enabled(me, "fun", session):
            raise HTTPException(403, "not on for this account yet")
        return fun.wrapped(session, me, month)

    @app.post("/api/notice")
    def accept_notice(account: User, session: DB) -> dict:
        key = f"{NOTICE_KEY}:{account.id}"
        session.merge(Setting(key=key, value=datetime.now().isoformat()))
        session.commit()
        return {"ok": True}

    @app.get("/api/system")
    def system(_: Admin) -> dict:
        import yt_dlp.version

        backends = get_backends()
        return {
            "accelerator": backends.accelerator,
            "transcriber": backends.transcriber,
            "encoder": backends.encoder_name,
            "llm_model": settings.llm_model,
            "vision_model": settings.vision_model,
            "whisper_model": settings.whisper_model,
            "yt_dlp": yt_dlp.version.__version__,
        }

    def login_routes(name: str, login: Login) -> None:
        """/api/system/<name>-login: whether downloads can sign in to `login`'s site, and
        until when (admins; never the cookies), and its cookies set or removed (only the
        primary account: they are a sign-in to someone's account)."""
        url = f"/api/system/{name}-login"

        def owner(me: Account, session: Session) -> None:
            if not accounts.is_primary(session, me):
                raise HTTPException(403, f"only the primary account sets the {login.site} login")

        @app.get(url, name=f"get_{name}_login")
        def get_login(_: Admin) -> dict:
            state = login_state(login, settings)
            if login is YOUTUBE:  # until when YouTube asked this computer to wait, if it did
                state["resting_until"] = youtube_rest()
                state["tokens"] = token_server(settings)
            return state

        @app.put(url, name=f"set_{name}_login")
        def set_login(body: LoginCookies, me: Admin, session: DB) -> dict:
            owner(me, session)
            try:
                return save_login(login, body.cookies, settings)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @app.delete(url, name=f"delete_{name}_login")
        def delete_login(me: Admin, session: DB) -> dict:
            owner(me, session)
            return forget_login(login, settings)

    # Instagram: the reels it shows only to people signed in. YouTube: every video, once it
    # asks this machine to "confirm you're not a bot".
    login_routes("instagram", INSTAGRAM)
    login_routes("youtube", YOUTUBE)

    @app.get("/api/system/tiktok-gateway")
    async def tiktok_gateway(_: Admin) -> dict:
        """The TikTok gateway: whether one is set, its tunnel is up, and TikTok answers
        through it (asked now, so it takes up to tiktok.TIMEOUT)."""
        return await asyncio.to_thread(tiktok.status, settings)

    @app.put("/api/system/tiktok-backup")
    def set_tiktok_backup(body: TikTokBackup, me: Admin, session: DB) -> dict:
        """A NordVPN login that carries TikTok while the gateway Mac is off: kept once TikTok
        answers through it, and never given back."""
        if not accounts.is_primary(session, me):
            raise HTTPException(403, "only the primary account sets the TikTok backup")
        try:
            tiktok.save_backup(body.username, body.password, settings)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return tiktok.status(settings)

    @app.delete("/api/system/tiktok-backup")
    def delete_tiktok_backup(me: Admin, session: DB) -> dict:
        if not accounts.is_primary(session, me):
            raise HTTPException(403, "only the primary account sets the TikTok backup")
        tiktok.forget_backup(settings)
        return tiktok.status(settings)

    @app.get("/api/thumbs/{name}")
    def kept_picture(name: str, _: User) -> FileResponse:
        """A TikTok video's picture kept for the Researcher (tiktok.keep_picture)."""
        path = settings.cache_dir / "thumbs" / name
        if not tiktok.PICTURE.fullmatch(name) or not path.is_file():
            raise HTTPException(404, "no such picture")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/system/update-ytdlp")
    async def ytdlp_update(_: Admin) -> dict:
        version = await asyncio.to_thread(update_ytdlp)
        return {"yt_dlp": version, "note": "restart the server to load the new version"}

    @app.get("/api/fonts")
    def fonts(_: User) -> list[str]:
        return sorted(p.stem for p in settings.fonts_dir.glob("*.[ot]tf"))

    @app.get("/api/presets")
    def list_presets(
        account: User, session: DB, owner: str | None = None, hidden: bool = False
    ) -> list[dict]:
        """The presets to pick one from. `hidden` adds the ones left out of every such list
        (presets.hidden), for an admin's preset editor."""
        found = presets(whose(account, owner, session))
        if not (hidden and account.role == accounts.ADMIN):
            found = pickable(found)
        return [p.model_dump(mode="json") for p in found.values()]

    @app.get("/api/presets/schema")
    def preset_schema(_: User) -> dict:
        return Preset.model_json_schema()

    def everyone(session: Session) -> list[Account]:
        """The admins and every employee: whose preset folders a rename reaches."""
        return list(session.scalars(select(Account).order_by(Account.created_at)))

    def relabel(session: Session, name: str, label: str) -> list[str]:
        """Shows the preset `name` as `label` for everyone who has it: who that is. Only the
        name shown changes; each one's copy keeps its own settings."""
        renamed, folders = [], set()
        for account in everyone(session):
            folder = presets_dir(account)
            if folder in folders:
                continue  # every admin shares one folder
            folders.add(folder)
            found = load_presets(folder).get(name)
            if found is not None and found.label != label:
                save_preset(found.model_copy(update={"label": label}), folder)
                renamed.append(account.username)
        return renamed

    @app.get("/api/presets/names")
    def preset_names(_: Admin, session: DB) -> list[dict]:
        """Every preset anyone has, once: its name shown (the admin's, else the first
        employee's) and who has it."""
        found: dict[str, dict] = {}
        seen = set()
        for account in everyone(session):
            folder = presets_dir(account)
            if folder in seen:
                continue
            seen.add(folder)
            for name, preset in load_presets(folder).items():
                entry = found.setdefault(name, {"name": name, "label": preset.label, "who": []})
                entry["who"].append(account.username)
        return sorted(found.values(), key=lambda e: e["label"].casefold())

    @app.put("/api/presets/names")
    def rename_presets(body: LabelsRequest, _: Admin, session: DB) -> list[dict]:
        labels = {name: " ".join(label.split()) for name, label in body.labels.items()}
        if any(not label or len(label) > 120 for label in labels.values()):
            raise HTTPException(422, "a preset's name can't be empty or over 120 letters")
        for name, label in labels.items():
            relabel(session, name, label)
        return preset_names(_, session)

    @app.put("/api/presets/{name}")
    def put_preset(
        name: str, body: dict, account: User, session: DB, owner: str | None = None
    ) -> dict:
        target = whose(account, owner, session)
        try:
            preset = Preset.model_validate({**body, "name": name})
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json(include_url=False))) from exc
        before = presets(target).get(name)
        save_preset(preset, presets_dir(target))
        # The admin renaming one of their own presets renames it for every employee too.
        own = target is not None and target.role == accounts.ADMIN
        if own and before is not None and before.label != preset.label:
            relabel(session, name, preset.label)
        return preset.model_dump(mode="json")

    @app.post("/api/presets/preview")
    async def preview_preset(body: dict, account: User, shape: preview.Shape = "16:9") -> Response:
        """A still of what the preset being edited makes, unsaved changes and all."""
        try:
            preset = Preset.model_validate({"label": "preview", **body, "name": "preview"})
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json(include_url=False))) from exc
        try:
            image, notes = await asyncio.to_thread(preview.render_checked, preset, settings, shape)
        except MissingGlyphs as exc:
            raise HTTPException(422, f"The text has letters no font here can draw: {exc}") from exc
        return Response(
            image,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                # ASCII JSON, so it fits in a header.
                "X-Preview-Notes": json.dumps(notes),
                "Access-Control-Expose-Headers": "X-Preview-Notes",
            },
        )

    @app.delete("/api/presets/{name}")
    def delete_preset(name: str, account: User, session: DB, owner: str | None = None) -> dict:
        target = whose(account, owner, session)
        if name not in presets(target):
            raise HTTPException(404, "no such preset")
        folder = presets_dir(target)
        # The tab's own and the one its earlier jobs were made with (a part made again).
        if (folder / f"{name}.yaml").resolve() in {parts_base(n).resolve() for n in PARTS_TABS}:
            raise HTTPException(409, "the Parts tab makes its videos with this preset")
        (folder / f"{name}.yaml").unlink()
        # Its Buffer channels go with it, for everyone who had it (admins share one folder).
        for account in everyone(session):
            if presets_dir(account) == folder:
                found = session.get(PresetBuffer, (account.id, name))
                if found is not None:
                    session.delete(found)
        session.commit()
        return {"ok": True}

    @app.post("/api/presets/{name}/share")
    def share_preset(name: str, me: Admin, session: DB, body: ShareRequest | None = None) -> dict:
        """Copy one of the admin's presets to the chosen employees (all of them when none are
        named), replacing theirs of that name: employees' presets are their own copies, so
        the admin's later changes don't reach them otherwise."""
        preset = presets(me).get(name)
        if preset is None:
            raise HTTPException(404, "no such preset")
        query = select(Account).where(Account.role == accounts.MEMBER)
        if body is not None and body.to is not None:
            wanted = set(body.to)
            if not wanted:
                raise HTTPException(422, "choose who gets it")
            query = query.where(Account.id.in_(wanted))
        members = list(session.scalars(query.order_by(Account.username)))
        if body is not None and body.to is not None and len(members) != len(set(body.to)):
            raise HTTPException(422, "send presets only to employees")
        mine = [m for m in members if accounts.can_see_presets(session, me, m)]
        if body is not None and body.to is not None and len(mine) != len(members):
            raise HTTPException(403, "these presets are private to another admin")
        members = mine  # "all": not those whose presets are another admin's alone
        for member in members:
            save_preset(preset, presets_dir(member))
        return {"sent_to": [m.username for m in members]}

    @app.get("/api/presets/{name}/yaml")
    def preset_yaml(name: str, account: User, session: DB, owner: str | None = None) -> dict:
        preset = presets(whose(account, owner, session)).get(name)
        if preset is None:
            raise HTTPException(404, "no such preset")
        return {
            "yaml": yaml.safe_dump(
                preset.model_dump(mode="json"), sort_keys=False, allow_unicode=True
            )
        }

    @app.post("/api/uploads")
    async def upload(file: UploadFile, _: User) -> dict:
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in VIDEO_SUFFIXES:
            raise HTTPException(400, f"unsupported file type {suffix or '(none)'}")
        uploads = settings.media_dir / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        partial = uploads / f".{secrets.token_hex(8)}.part"
        digest = hashlib.sha256()
        with partial.open("wb") as out:
            while chunk := await file.read(4 * 1024 * 1024):
                digest.update(chunk)
                out.write(chunk)
        # The folder is the content hash, so re-uploading a file overwrites it in place;
        # the original name is kept because it becomes the job title.
        stem = re.sub(r"[^\w-]+", "-", Path(file.filename or "").stem).strip("-") or "video"
        name = f"{digest.hexdigest()[:20]}/{stem[:80]}{suffix}"
        (uploads / name).parent.mkdir(exist_ok=True)
        partial.replace(uploads / name)
        # The stored name is made safe for a path; the title, which can carry a song and its
        # artist ("Song — Artist"), is read from the name as it was.
        (uploads / name).parent.joinpath(ORIGINAL_NAME).write_text(
            Path(file.filename or name).name[:200], encoding="utf-8"
        )
        return {"source": f"{UPLOAD_PREFIX}{name}", "name": file.filename}

    assets_dir = assets.folder(settings.media_dir)

    def check_asset(path: Path, kind: str) -> None:
        if kind == "image":
            try:
                with Image.open(path) as image:
                    image.verify()
            except Exception as exc:
                raise ValueError("this isn't a picture the editor can read") from exc
        elif kind == "lut":
            head = path.read_text(encoding="utf-8", errors="replace")[:20000]
            if "LUT_3D_SIZE" not in head:
                raise ValueError("this isn't a 3D .cube LUT (no LUT_3D_SIZE line)")
        else:
            try:
                info = ffmpeg_probe(path)
            except Exception as exc:
                raise ValueError("this file can't be read as video or sound") from exc
            if kind == "video" and not info.has_video:
                raise ValueError("this file has no picture")
            if kind == "audio" and not info.has_audio:
                raise ValueError("this file has no sound")

    @app.post("/api/assets")
    async def upload_asset(
        file: UploadFile, _: User, kind: Literal["image", "video", "audio", "lut"] = Form()
    ) -> dict:
        """A logo, intro/outro clip, music or LUT for a preset, kept under media/assets by
        its content, so the same file sent twice is stored once."""
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in ASSET_SUFFIXES[kind]:
            allowed = ", ".join(sorted(ASSET_SUFFIXES[kind]))
            raise HTTPException(400, f"unsupported file type {suffix or '(none)'}; use {allowed}")
        assets_dir.mkdir(parents=True, exist_ok=True)
        partial = assets_dir / f".{secrets.token_hex(8)}.part"
        digest = hashlib.sha256()
        size = 0
        try:
            with partial.open("wb") as out:
                while chunk := await file.read(4 * 1024 * 1024):
                    size += len(chunk)
                    if size > ASSET_LIMIT:
                        raise HTTPException(413, "files for presets can be up to 300 MB")
                    digest.update(chunk)
                    out.write(chunk)
            try:
                await asyncio.to_thread(check_asset, partial, kind)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            dest = assets_dir / assets.name_for(digest.hexdigest(), file.filename or "", kind)
            partial.replace(dest)
        finally:
            partial.unlink(missing_ok=True)
        return {"path": assets.preset_value(dest), "name": file.filename}

    @app.get("/api/assets/{name}")
    def asset_file(name: str, _: User) -> FileResponse:
        """An uploaded preset file, for the editor to show."""
        path = assets_dir / name
        if not ASSET_NAME.fullmatch(name) or not path.is_file():
            raise HTTPException(404, "no such file")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})

    def check_source(source: str) -> None:
        if source.startswith(UPLOAD_PREFIX):
            if not UPLOAD_REF.fullmatch(source.removeprefix(UPLOAD_PREFIX)):
                raise HTTPException(422, "bad upload reference")
        elif not source.startswith(("http://", "https://")):
            raise HTTPException(422, f"not a link or upload: {source}")
        elif tiktok.is_link(source) and not tiktok.available(settings):
            raise HTTPException(422, tiktok.REFUSED)
        elif INSTAGRAM_PAGE.match(source):
            raise HTTPException(
                422,
                "That is the link of an Instagram page, not of one video. Open a reel, tap "
                "Share, then Copy link, and paste that.",
            )

    @app.post("/api/jobs")
    def create_jobs(body: JobRequest, account: User, session: DB) -> list[JobView]:
        unknown = set(body.presets) - presets(account).keys()
        if unknown:
            raise HTTPException(422, f"unknown preset(s): {', '.join(sorted(unknown))}")
        sources = list(dict.fromkeys(s.strip() for s in body.sources if s.strip()))
        for source in sources:  # all of them before any job starts
            check_source(source)
        if (compared := presets(account)[body.presets[0]]).songs.enabled:
            count = compared.songs.count
            if len(sources) != count:
                raise HTTPException(
                    422, f"{compared.label} plays {count} songs: give it {count} different links"
                )
            sources = [songs.together(sources)]  # one reel, so one job
        within_limit(account, session, len(sources))
        created = []
        for source in sources:
            one = source.startswith("http") and "\n" not in source
            title = source if one else ""
            created.append(
                enqueue(
                    session,
                    source=source,
                    title=title,
                    presets=body.presets,
                    notes=body.notes,
                    trim=body.trim,
                    owner_id=account.id,
                )
            )
        return [view(j, account, session) for j in created]

    def parts_on(account: Account, session: Session) -> None:
        if not features.enabled(account, "parts_tab", session):
            raise HTTPException(403, "not on for this account yet")

    @app.post("/api/parts")
    def create_parts(body: PartsRequest, account: User, session: DB) -> list[JobView]:
        """Each video as consecutive parts: a job like any other, made with the shipped
        parts preset and the tab's choices (Job.parts) instead of a preset of the person's.
        The cuts are planned for the whole video, but only part 1 is made, as a trial; the
        others wait for Produce more (more_parts)."""
        parts_on(account, session)
        asked = body.model_dump(exclude={"sources"}, exclude_none=True)
        try:
            spec = parts_tab(asked).parts
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json(include_url=False))) from exc
        # All of them kept with the job, so a part made again later is cut as these were.
        chosen = {name: getattr(spec, name) for name in PARTS_CHOICES}
        sources = list(dict.fromkeys(s.strip() for s in body.sources if s.strip()))
        for source in sources:  # all of them before any job starts
            check_source(source)
        within_limit(account, session, len(sources))
        created = [
            enqueue(
                session,
                source=source,
                title=source if source.startswith("http") else "",
                presets=[PARTS_TAB],
                parts=chosen,
                parts_phase=jobs.TRIAL,
                owner_id=account.id,
            )
            for source in sources
        ]
        return [view(j, account, session) for j in created]

    @app.get("/api/parts")
    def list_parts(account: User, session: DB) -> list[JobView]:
        """The account's own jobs that cut a video into parts, newest first: the tab's, and
        the ones made earlier with a parts preset of theirs. Who sees everyone's renders
        sees everyone's here too, the earlier ones by the shipped parts preset's name."""
        parts_on(account, session)
        earlier = {name for name, preset in presets(account).items() if hidden(preset)}
        query = select(Job).options(selectinload(Job.outputs))
        if sees_every_render(account, session):
            earlier.update(PARTS_TABS)
        else:
            query = query.where(Job.owner_id == account.id)
        rows = [
            job
            for job in session.scalars(query.order_by(Job.created_at.desc()).limit(500))
            if job.parts is not None or earlier.intersection(job.presets)
        ][:PARTS_LISTED]
        names = render_names(account, session)
        labels: dict = {}
        etas = eta.estimates(session, settings.max_concurrent_jobs)
        posts = buffer_posts.for_outputs(session, [o.id for j in rows for o in j.outputs])
        listed = strikes.listed(session)
        return [
            view(j, account, session, names=names, labels=labels, etas=etas, posts=posts,
                 listed=listed)
            for j in rows
        ]  # fmt: skip

    @app.post("/api/parts/{job_id}/more")
    def more_parts(job_id: str, account: User, session: DB) -> JobView:
        """Produce more: every part after the trial one, made by the same job, into the
        same folder, cut where the trial planned them. Asked twice, the second is refused."""
        parts_on(account, session)
        job = find_job(job_id, session, account)
        if job.parts_phase == jobs.REST:
            raise HTTPException(409, "the other parts are already made or being made")
        if job.parts_phase != jobs.TRIAL or job.status != "done":
            raise HTTPException(409, "only a video whose trial part is ready has more to make")
        left = jobs.parts_waiting(job)
        if not left:
            raise HTTPException(409, "this video is one part; there are no more to make")
        # Only the first of two requests at once finds it still a trial.
        taken = session.execute(
            update(Job)
            .where(Job.id == job.id, Job.parts_phase == jobs.TRIAL, Job.status == "done")
            .values(parts_phase=jobs.REST, status="queued", stage="queued", progress=0.0,
                    error=None, started_at=None)
        ).rowcount  # fmt: skip
        if not taken:
            session.rollback()
            raise HTTPException(409, "the other parts are already made or being made")
        message = f"making the other {left} part{'s' if left != 1 else ''}"
        session.add(Event(job_id=job.id, stage="queued", message=message, progress=0.0))
        session.commit()
        session.refresh(job)
        jobs.process(job.id)
        return view(job, account, session)

    def draft_view(draft: StyleDraft) -> StyleDraftView:
        return StyleDraftView(**{k: getattr(draft, k) for k in StyleDraftView.model_fields})

    @app.post("/api/styles")
    def start_learning(body: LearnRequest, account: User, session: DB) -> StyleDraftView:
        source = body.source.strip()
        check_source(source)
        draft = StyleDraft(source=source, name=body.name, owner_id=account.id)
        session.add(draft)
        session.commit()
        jobs.learn_style(draft.id)
        return draft_view(draft)

    @app.get("/api/styles/{draft_id}")
    def get_style(draft_id: str, account: User, session: DB) -> StyleDraftView:
        draft = session.get(StyleDraft, draft_id)
        if draft is None or not mine(account, draft.owner_id):
            raise HTTPException(404, "no such draft")
        return draft_view(draft)

    def find_research(research_id: str, session: Session, account: Account) -> Research:
        found = session.get(Research, research_id)
        if found is None or not mine(account, found.owner_id):
            raise HTTPException(404, "no such research")
        return found

    def item_views(
        items: list[ResearchItem], owner: str | None, account: Account, session: Session
    ) -> list[ResearchItemView]:
        """Reels researches gave, each marked when `owner` edited it since or hid its
        account."""
        used = jobs.reel_codes(session.scalars(select(Job.source).where(Job.owner_id == owner)))
        hidden = set(
            session.scalars(
                select(HiddenAccount.handle).where(HiddenAccount.owner_id == (owner or account.id))
            )
        )
        names = ResearchItemView.model_fields.keys() - {"used", "hidden", "new", "blocked"}
        listed = strikes.listed(session) if items else []
        this_year = datetime.now(UTC).year

        def blocked(item: ResearchItem) -> strikes.Blocked | None:
            entry = strikes.on_list(listed, research.song_title(item), item.artist)
            return strikes.blocked_view(entry) if entry else None

        return [
            ResearchItemView(
                **{k: getattr(i, k) for k in names},
                used=i.code in used,
                hidden=bool(i.handle) and i.handle in hidden,
                new=songfacts.is_new(i.year, this_year),
                blocked=blocked(i),
            )
            for i in items
        ]

    def research_view(
        found: Research, account: Account, session: Session, items: bool = False
    ) -> ResearchView:
        fields = ResearchView.model_fields.keys() - {
            "found",
            "owner",
            "items",
            "messages",
            "listing",
        }
        view = ResearchView(
            **{k: getattr(found, k) for k in fields},
            found=len(found.items),
            owner=owners(session).get(found.owner_id) if account.role == accounts.ADMIN else None,
        )
        if items:
            view.listing = list(found.listing or []) if found.status == "choosing" else []
            view.items = item_views(found.items, found.owner_id, account, session)
            view.messages = [
                ResearchMessageView(**{k: getattr(m, k) for k in ResearchMessageView.model_fields})
                for m in found.messages
            ]
        return view

    # A person's Instagram accounts are theirs alone, the admin's too: each has its own
    # researcher, knowing their presets.
    def find_instagram(account_id: str, session: Session, account: Account) -> ResearchAccount:
        found = session.get(ResearchAccount, account_id)
        if found is None or found.owner_id != account.id:
            raise HTTPException(404, "no such Instagram account")
        return found

    def instagram_view(found: ResearchAccount) -> ResearchAccountView:
        fields = ResearchAccountView.model_fields.keys() - {"own"}
        return ResearchAccountView(**{k: getattr(found, k) for k in fields}, own=len(found.own))

    def checked_presets(names: list[str], account: Account) -> list[str]:
        mine_ = presets(account)
        if unknown := [n for n in names if n not in mine_]:
            raise HTTPException(422, f"unknown preset {', '.join(unknown)}")
        if several := [mine_[n].label for n in names if mine_[n].songs.enabled]:
            raise HTTPException(422, f"{several[0]} needs several songs: start it from New edit")
        return list(dict.fromkeys(names))

    def learn_again(found: ResearchAccount, session: Session) -> None:
        found.learn_status, found.learn_message, found.learn_error = "queued", "", None
        session.commit()
        jobs.read_account(found.id)

    @app.get("/api/research/accounts")
    def list_instagram(account: User, session: DB) -> list[ResearchAccountView]:
        rows = session.scalars(
            select(ResearchAccount)
            .where(ResearchAccount.owner_id == account.id)
            .order_by(ResearchAccount.created_at)
        )
        return [instagram_view(a) for a in rows]

    @app.post("/api/research/accounts")
    def add_instagram(
        body: ResearchAccountRequest, account: User, session: DB
    ) -> ResearchAccountView:
        handle = research.handle_of(body.handle)
        if handle is None:
            raise HTTPException(422, "give the account as @name or its Instagram link")
        taken = select(ResearchAccount).where(
            ResearchAccount.owner_id == account.id, ResearchAccount.handle == handle
        )
        if session.scalars(taken).first() is not None:
            raise HTTPException(409, f"@{handle} is already one of your accounts")
        found = ResearchAccount(
            owner_id=account.id, handle=handle, presets=checked_presets(body.presets, account)
        )
        session.add(found)
        learn_again(found, session)
        return instagram_view(found)

    @app.put("/api/research/accounts/{account_id}")
    def update_instagram(
        account_id: str, body: ResearchAccountUpdate, account: User, session: DB
    ) -> ResearchAccountView:
        found = find_instagram(account_id, session, account)
        found.presets = checked_presets(body.presets, account)
        session.commit()
        return instagram_view(found)

    @app.get("/api/research/accounts/{account_id}/performance")
    def performance(account_id: str, account: User, session: DB) -> PerformanceView:
        found = find_instagram(account_id, session, account)
        snapshots = session.scalars(
            select(AccountSnapshot)
            .where(AccountSnapshot.account_id == found.id)
            .order_by(AccountSnapshot.taken_at.desc(), AccountSnapshot.id.desc())
            .limit(2)
        ).all()
        latest, previous = [*snapshots, None, None][:2]
        if latest is None:
            return PerformanceView(
                taken_at=None, previous_at=None, reels=[], average=None, previous_average=None
            )

        def average(reels: list[dict]) -> float | None:
            likes = [r["likes"] for r in reels if r.get("likes") is not None]
            return round(sum(likes) / len(likes), 1) if likes else None

        before = {r["code"]: r.get("likes") for r in previous.reels} if previous else {}
        now = datetime.now(UTC)
        reels = []
        for r in latest.reels:
            posted = datetime.fromisoformat(r["posted"]) if r.get("posted") else None
            reactions = (r.get("likes") or 0) + 2 * (r.get("comments") or 0)
            days = max(1.0, (now - posted).total_seconds() / 86400) if posted else None
            old = before.get(r["code"])
            reels.append(
                OwnReelView(
                    code=r["code"],
                    url=research.reel_url(r["code"]),
                    caption=r.get("caption") or "",
                    likes=r.get("likes"),
                    comments=r.get("comments"),
                    posted_at=posted,
                    per_day=round(reactions / days, 1) if days and reactions else None,
                    gained=r["likes"] - old
                    if old is not None and r.get("likes") is not None
                    else None,
                )
            )
        reels.sort(key=lambda r: r.likes or 0, reverse=True)
        return PerformanceView(
            taken_at=latest.taken_at,
            previous_at=previous.taken_at if previous else None,
            reels=reels,
            average=average(latest.reels),
            previous_average=average(previous.reels) if previous else None,
        )

    @app.put("/api/research/accounts/{account_id}/sources")
    def set_sources(
        account_id: str, body: SourcesRequest, account: User, session: DB
    ) -> ResearchAccountView:
        found = find_instagram(account_id, session, account)
        stored = []
        for given in body.sources:
            source = research.source_of(given)
            if source is None:
                raise HTTPException(
                    422, f"{given!r} isn't an Instagram @name or a YouTube channel link"
                )
            stored.append(source)
        found.sources = list(dict.fromkeys(stored))
        session.commit()
        return instagram_view(found)

    @app.put("/api/research/accounts/{account_id}/daily")
    def set_daily(
        account_id: str, body: DailyRequest, account: User, session: DB
    ) -> ResearchAccountView:
        found = find_instagram(account_id, session, account)
        found.daily_hour = body.hour
        session.commit()
        return instagram_view(found)

    @app.post("/api/research/accounts/{account_id}/learn")
    def relearn_instagram(account_id: str, account: User, session: DB) -> ResearchAccountView:
        found = find_instagram(account_id, session, account)
        if found.learn_status in ("queued", "running"):
            raise HTTPException(409, "it is being learned already")
        learn_again(found, session)
        return instagram_view(found)

    @app.delete("/api/research/accounts/{account_id}")
    def remove_instagram(account_id: str, account: User, session: DB) -> dict:
        found = find_instagram(account_id, session, account)
        if found.learn_status in ("queued", "running"):
            raise HTTPException(409, "it is being learned; try again in a minute")
        session.delete(found)
        session.commit()
        return {"ok": True}

    def allowed_sites(sites: list[str], account: Account, session: Session) -> list[str]:
        """The sites asked for, each once; whole songs only for accounts that have them,
        TikTok only with the TikTok gateway."""
        if research.SONGS in sites and not features.enabled(account, "youtube_songs", session):
            raise HTTPException(403, "whole YouTube songs aren't on for this account")
        if research.TIKTOK_SITE in sites and not tiktok.available(settings):
            raise HTTPException(422, tiktok.REFUSED)
        return list(dict.fromkeys(sites))

    @app.post("/api/research")
    def start_research(body: ResearchRequest, account: User, session: DB) -> ResearchView:
        sites = allowed_sites(body.sites, account, session)
        description = body.description.strip()
        handle = ""
        if body.account_id:
            handle = find_instagram(body.account_id, session, account).handle
        elif len(description) < 3:
            raise HTTPException(422, "say what to find, or choose one of your accounts")
        found = Research(
            description=description,
            owner_id=account.id,
            account_id=body.account_id or None,
            handle=handle,
            sites=sites,
        )
        if not body.skip_questions:
            found.status, found.message = "asking", "thinking of a few questions"
        session.add(found)
        session.commit()
        if body.skip_questions:
            jobs.find_reels(found.id)
        else:
            jobs.ask_questions(found.id)
        return research_view(found, account, session)

    async def pdf_text(file: UploadFile) -> str:
        if Path(file.filename or "").suffix.lower() != ".pdf":
            raise HTTPException(400, "give a PDF file")
        data = await file.read(PDF_BYTES + 1)
        if len(data) > PDF_BYTES:
            raise HTTPException(413, "the PDF is larger than 10 MB")
        try:
            text = await asyncio.to_thread(research.read_pdf, data)
        except Exception as exc:
            raise HTTPException(422, f"couldn't read the PDF: {exc}") from exc
        if len(text) < 3:
            raise HTTPException(422, "the PDF has no text to read (a scanned page is a picture)")
        return text

    @app.post("/api/research/pdf")
    async def research_pdf(
        file: UploadFile,
        account: User,
        session: DB,
        sites: Annotated[str, Form()] = "instagram,shorts",
    ) -> ResearchView:
        """A research of the songs a PDF lists, laid out any way: a numbered list is read
        by rule at once (see songlist.py), anything else by the model in the background
        ("reading"). Then it waits, "choosing", for the person to pick the songs and how
        (POST .../choose, or .../choose-by-words first), and only then searches."""
        chosen = [s for s in dict.fromkeys(sites.split(",")) if s in research.SITES]
        if not chosen:
            raise HTTPException(422, "search Instagram, YouTube Shorts, X or more of them")
        chosen = allowed_sites(chosen, account, session)
        text = await pdf_text(file)
        listing = [e.as_dict() for e in research.listed(text)]
        found = Research(
            description=f"PDF: {Path(file.filename or 'songs.pdf').name[:120]}",
            owner_id=account.id, mode="pdf", pdf_text=text, sites=chosen, listing=listing,
            kind=research.guess_kind(text),
            status="choosing" if listing else "reading",
            message=(f"{len(listing)} songs found: choose which to research" if listing
                     else "reading the PDF"),
        )  # fmt: skip
        session.add(found)
        session.commit()
        if not listing:
            jobs.read_pdf_list(found.id)
        return research_view(found, account, session, items=True)

    def choosing(research_id: str, session: Session, account: Account) -> Research:
        found = find_research(research_id, session, account)
        if found.status != "choosing":
            raise HTTPException(409, "the research isn't waiting for songs to be chosen")
        return found

    @app.post("/api/research/{research_id}/choose-by-words")
    async def choose_by_words(
        research_id: str, body: ChooseWordsRequest, account: User, session: DB
    ) -> dict:
        """The songs and choices the person's words ask for (research.pdf_choose), for them
        to check and change before starting; nothing is started."""
        found = choosing(research_id, session, account)
        listing = list(found.listing)
        own = {name: p.label for name, p in presets(account).items()}

        def read() -> dict:
            router = ModelRouter(settings, get_backends(), lambda *args: None)
            with router.planner() as llm:
                return research.pdf_choose(llm, body.words, listing, own, found.kind)

        try:
            return await asyncio.to_thread(read)
        except (LLMError, httpx.HTTPError) as exc:
            raise HTTPException(
                503, f"the planning model couldn't read your words ({exc}); tick the songs"
            ) from exc

    @app.post("/api/research/{research_id}/choose")
    def choose_songs(
        research_id: str, body: ChooseRequest, account: User, session: DB
    ) -> ResearchView:
        """Start the research of the songs chosen (`keep`, positions in its listing), with
        the words under each song going `line`, song and singer swapped if `swap`, and a
        preset for each section: `per_research` songs a research, the first in this one,
        the rest in new ones, run one after another."""
        found = choosing(research_id, session, account)
        listing = list(found.listing)
        keep = list(dict.fromkeys(body.keep))
        if not keep:
            raise HTTPException(422, "choose at least one song")
        if any(not 0 <= i < len(listing) for i in keep):
            raise HTTPException(422, "a chosen song isn't in the PDF")
        known = presets(account)
        unknown = sorted({p for p in body.presets.values() if p and p not in known})
        if unknown:
            raise HTTPException(422, f"no such preset: {', '.join(unknown)}")
        kind = " ".join(body.kind.split()) or found.kind
        picked = songlist.entries_for(listing, keep, body.swap, body.line, body.presets)
        for e in picked:
            e["kind"] = kind
        parts = [
            picked[i : i + body.per_research] for i in range(0, len(picked), body.per_research)
        ]
        name = found.description
        researches = [found] + [
            Research(
                owner_id=found.owner_id,
                mode="pdf",
                pdf_text=found.pdf_text,
                sites=list(found.sites),
                description=name,
                kind=kind,
            )
            for _ in parts[1:]
        ]
        for one, part in zip(researches, parts, strict=True):
            spans: dict[str, tuple[int, int]] = {}
            for e in part:
                a, b = spans.get(e["section"], (e["number"], e["number"]))
                spans[e["section"]] = (min(a, e["number"]), max(b, e["number"]))
            what = ", ".join(f"{s} {a}-{b}" for s, (a, b) in spans.items())
            one.description = f"{name} · {what}"[:1000]
            one.entries, one.status, one.message = part, "queued", "waiting for a free slot"
            one.kind = kind
            session.add(one)
        session.commit()
        for one in researches:
            jobs.find_reels(one.id)
        return research_view(found, account, session, items=True)

    @app.post("/api/research/{research_id}/answers")
    def answer_questions(
        research_id: str, body: AnswersRequest, account: User, session: DB
    ) -> ResearchView:
        found = find_research(research_id, session, account)
        if found.status != "asking" or not found.questions:
            raise HTTPException(409, "the research isn't waiting for answers")
        asked = {q["question"] for q in found.questions}
        found.answers = [
            a.model_dump() for a in body.answers if a.question in asked and a.answer.strip()
        ]
        found.status, found.message = "queued", "waiting for a free slot"
        session.commit()
        jobs.find_reels(found.id)
        return research_view(found, account, session)

    @app.post("/api/research/{research_id}/chat")
    def chat_on_research(
        research_id: str, body: ChatRequest, account: User, session: DB
    ) -> ResearchView:
        found = find_research(research_id, session, account)
        if found.status != "done":
            raise HTTPException(409, "chat opens once the research is done")
        if any(m.role == "user" and not m.answered for m in found.messages):
            raise HTTPException(409, "the researcher is still answering")
        said = ResearchMessage(research_id=found.id, role="user", text=body.text.strip())
        session.add(said)
        session.commit()
        jobs.answer_chat(said.id)
        session.refresh(found)
        return research_view(found, account, session, items=True)

    @app.post("/api/research/items/{item_id}/feedback")
    def give_feedback(
        item_id: int, body: FeedbackRequest, account: User, session: DB
    ) -> ResearchView:
        """A thumbs up or down on a reel a research gave, which later researches of its
        owner learn from (see jobs.taste)."""
        item = session.get(ResearchItem, item_id)
        if item is None:
            raise HTTPException(404, "no such reel")
        found = find_research(item.research_id, session, account)
        item.verdict = body.verdict
        item.verdict_reason = body.reason.strip() if body.verdict == "bad" else ""
        if body.hide_account:
            if not item.handle:
                raise HTTPException(422, "its account isn't known, so it can't be hidden")
            owner = found.owner_id or account.id  # a research from before accounts: the admin's
            hidden = select(HiddenAccount).where(
                HiddenAccount.owner_id == owner, HiddenAccount.handle == item.handle
            )
            if session.scalars(hidden).first() is None:
                session.add(HiddenAccount(owner_id=owner, handle=item.handle))
        session.commit()
        session.refresh(found)
        return research_view(found, account, session, items=True)

    @app.get("/api/research/hidden")
    def list_hidden(account: User, session: DB) -> list[HiddenAccountView]:
        rows = session.scalars(
            select(HiddenAccount)
            .where(HiddenAccount.owner_id == account.id)
            .order_by(HiddenAccount.handle)
        )
        return [HiddenAccountView(handle=h.handle, created_at=h.created_at) for h in rows]

    @app.delete("/api/research/hidden/{handle}")
    def unhide(handle: str, account: User, session: DB) -> dict:
        found = session.scalars(
            select(HiddenAccount).where(
                HiddenAccount.owner_id == account.id, HiddenAccount.handle == handle
            )
        ).first()
        if found is None:
            raise HTTPException(404, "that account isn't hidden")
        session.delete(found)
        session.commit()
        return {"ok": True}

    @app.get("/api/research/trends")
    def research_trends(account: User, session: DB) -> TrendsView:
        since = datetime.now(UTC) - timedelta(days=research.TREND_DAYS)
        items = session.scalars(
            select(ResearchItem)
            .join(Research)
            .where(Research.owner_id == account.id, Research.created_at >= since)
            .order_by(Research.created_at.desc(), ResearchItem.rank)
        ).all()
        reels, songs = research.trends(items)
        return TrendsView(
            reels=item_views(reels, account.id, account, session),
            songs=[SongTrendView(**vars(t)) for t in songs],
        )

    @app.get("/api/research")
    def list_research(account: User, session: DB) -> list[ResearchView]:
        query = select(Research).options(selectinload(Research.items))
        if account.role != accounts.ADMIN:
            query = query.where(Research.owner_id == account.id)
        rows = session.scalars(query.order_by(Research.created_at.desc()).limit(50))
        return [research_view(r, account, session) for r in rows]

    @app.get("/api/research/{research_id}")
    def get_research(research_id: str, account: User, session: DB) -> ResearchView:
        found = find_research(research_id, session, account)
        return research_view(found, account, session, items=True)

    @app.delete("/api/research/{research_id}")
    def delete_research(research_id: str, account: User, session: DB) -> dict:
        found = find_research(research_id, session, account)
        if found.status in ("queued", "running"):
            raise HTTPException(409, "the research is still running")
        session.delete(found)
        session.commit()
        return {"ok": True}

    story = posts.operations(settings=settings)

    @app.get("/api/posts")
    def list_posts(account: User, session: DB) -> dict:
        return story.list_posts(account, session)

    @app.post("/api/posts")
    def make_post(body: StoryRequest, account: User, session: DB) -> dict:
        return story.make_post(body, account, session)

    @app.post("/api/posts/ideas")
    def make_ideas(body: StoryIdeasRequest, account: User, session: DB) -> dict:
        return story.make_ideas(body, account, session)

    @app.get("/api/posts/{post_id}/slides/{number}")
    def post_slide(
        post_id: str, number: int, account: User, session: DB, download: bool = False
    ) -> FileResponse:
        path = story.slide(post_id, number, account, session)
        name = f"slide-{number + 1}.jpg" if download else None
        return FileResponse(path, media_type="image/jpeg", filename=name)

    @app.get("/api/posts/{post_id}/zip")
    def post_zip(post_id: str, account: User, session: DB) -> Response:
        found, packed = story.packed(post_id, account, session)
        return Response(
            packed,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="post-{found}.zip"'},
        )

    @app.delete("/api/posts/{post_id}")
    def delete_post(post_id: str, account: User, session: DB) -> dict:
        return story.delete_post(post_id, account, session)

    def niche_user(account: Account, session: Session) -> None:
        if not features.enabled(account, "niche_finder", session):
            raise HTTPException(403, "not on for this account yet")

    def team_dms(session: Session, handles: list[str]) -> dict[str, tuple[int, datetime | None]]:
        """Messages opened to these accounts from the finder by everyone, and the last time."""
        if not handles:
            return {}
        rows = session.execute(
            select(
                NicheAccount.handle,
                func.sum(NicheAccount.dm_opens),
                func.max(NicheAccount.dm_opened_at),
            )
            .where(NicheAccount.handle.in_(handles), NicheAccount.dm_opens > 0)
            .group_by(NicheAccount.handle)
        )
        return {h: (int(n or 0), at) for h, n, at in rows}

    def niche_account_view(a: NicheAccount, dms: dict | None = None) -> dict:
        opened, last = (dms or {}).get(a.handle, (a.dm_opens or 0, a.dm_opened_at))
        last = last.replace(tzinfo=UTC) if last is not None and last.tzinfo is None else last
        return {
            "id": a.id, "handle": a.handle, "name": a.name, "followers": a.followers,
            "posts": a.posts, "about": a.about, "fit": a.fit, "why": a.why, "kind": a.kind,
            "vote": a.vote,
            "reason": a.reason, "url": f"https://www.instagram.com/{a.handle}/",
            "message_url": niche.message_link(a.handle),
            # Everyone's opened messages to it, theirs, and the last one's time.
            "dm_opens": opened, "my_dm_opens": a.dm_opens or 0, "dm_opened_at": last,
            "times_shown": a.times_shown or 1,
        }  # fmt: skip

    def niche_view(found: NicheSearch, with_accounts: bool = False, session=None) -> dict:
        view = {
            "id": found.id, "niche": found.niche, "filters": found.filters,
            "status": found.status, "message": found.message, "progress": found.progress,
            "notes": found.notes or [], "error": found.error, "created_at": found.created_at,
            "count": len(found.accounts), "schedule_id": found.schedule_id,
        }  # fmt: skip
        if with_accounts:
            ordered = sorted(found.accounts, key=lambda a: (-(a.fit or 0), -(a.followers or 0)))
            dms = team_dms(session, [a.handle for a in ordered]) if session is not None else {}
            view["accounts"] = [niche_account_view(a, dms) for a in ordered]
        return view

    def find_niche(search_id: str, session: Session, account: Account) -> NicheSearch:
        found = session.get(NicheSearch, search_id)
        if found is None or found.owner_id != account.id:
            raise HTTPException(404, "no such search")
        return found

    @app.get("/api/niche")
    def list_niche(account: User, session: DB) -> list[dict]:
        niche_user(account, session)
        rows = session.scalars(
            select(NicheSearch)
            .where(NicheSearch.owner_id == account.id)
            .options(selectinload(NicheSearch.accounts))
            .order_by(NicheSearch.created_at.desc())
            .limit(50)
        )
        return [niche_view(r) for r in rows]

    @app.post("/api/niche")
    def start_niche(body: NicheRequest, account: User, session: DB) -> dict:
        niche_user(account, session)
        if body.max_followers is not None and body.max_followers < body.min_followers:
            raise HTTPException(422, "the most followers is below the fewest")
        found = NicheSearch(
            owner_id=account.id, niche=body.niche.strip(),
            filters=body.model_dump(exclude={"niche"}),
        )  # fmt: skip
        session.add(found)
        session.commit()
        jobs.find_accounts(found.id)
        return niche_view(found)

    def schedule_view(found: NicheSchedule) -> dict:
        return {
            "id": found.id, "niche": found.niche, "filters": found.filters, "hour": found.hour,
            "days": found.days or [], "active": found.active, "last_on": found.last_on,
            "created_at": found.created_at,
        }  # fmt: skip

    def find_schedule(schedule_id: str, session: Session, account: Account) -> NicheSchedule:
        found = session.get(NicheSchedule, schedule_id)
        if found is None or found.owner_id != account.id:
            raise HTTPException(404, "no such schedule")
        return found

    @app.get("/api/niche/schedules")
    def list_schedules(account: User, session: DB) -> list[dict]:
        niche_user(account, session)
        rows = session.scalars(
            select(NicheSchedule)
            .where(NicheSchedule.owner_id == account.id)
            .order_by(NicheSchedule.created_at.desc())
        )
        return [schedule_view(r) for r in rows]

    @app.post("/api/niche/schedules")
    def add_schedule(body: NicheScheduleRequest, account: User, session: DB) -> dict:
        niche_user(account, session)
        if body.max_followers is not None and body.max_followers < body.min_followers:
            raise HTTPException(422, "the most followers is below the fewest")
        found = NicheSchedule(
            owner_id=account.id, niche=body.niche.strip(), hour=body.hour, days=body.days,
            filters=body.model_dump(exclude={"niche", "hour", "days"}),
        )  # fmt: skip
        session.add(found)
        session.commit()
        return schedule_view(found)

    @app.patch("/api/niche/schedules/{schedule_id}")
    def change_schedule(
        schedule_id: str, body: NicheScheduleChange, account: User, session: DB
    ) -> dict:
        niche_user(account, session)
        found = find_schedule(schedule_id, session, account)
        if body.active is not None:
            found.active = body.active
        if body.hour is not None:
            found.hour = body.hour
        if body.days is not None:
            if any(d < 0 or d > 6 for d in body.days):
                raise HTTPException(422, "days are 0 (Monday) to 6 (Sunday)")
            found.days = sorted(set(body.days))
        session.commit()
        return schedule_view(found)

    @app.delete("/api/niche/schedules/{schedule_id}")
    def delete_schedule(schedule_id: str, account: User, session: DB) -> dict:
        niche_user(account, session)
        session.delete(find_schedule(schedule_id, session, account))
        session.commit()
        return {"ok": True}

    @app.get("/api/niche/{search_id}")
    def get_niche(search_id: str, account: User, session: DB) -> dict:
        niche_user(account, session)
        return niche_view(find_niche(search_id, session, account), True, session)

    @app.delete("/api/niche/{search_id}")
    def delete_niche(search_id: str, account: User, session: DB) -> dict:
        """The search goes; its accounts stay known, so they are never shown again."""
        niche_user(account, session)
        found = find_niche(search_id, session, account)
        if found.status in ("queued", "running"):
            raise HTTPException(409, "the search is still running")
        for a in found.accounts:
            a.search_id = None
        session.delete(found)
        session.commit()
        return {"ok": True}

    @app.post("/api/niche/accounts/{account_id}/vote")
    def vote_niche(account_id: int, body: NicheVote, account: User, session: DB) -> dict:
        niche_user(account, session)
        found = session.get(NicheAccount, account_id)
        if found is None or found.owner_id != account.id:
            raise HTTPException(404, "no such account")
        found.vote, found.reason = body.vote, body.reason.strip()
        session.commit()
        return niche_account_view(found, team_dms(session, [found.handle]))

    @app.get("/api/niche-message")
    def niche_message(account: User, session: DB) -> dict:
        """The message the person sends found accounts (the DM queue), {handle} and {name}
        filled per account by the page."""
        niche_user(account, session)
        row = session.get(Setting, f"niche_message:{account.id}")
        return {"message": row.value if row else DM_MESSAGE}

    @app.put("/api/niche-message")
    def set_niche_message(body: NicheMessage, account: User, session: DB) -> dict:
        niche_user(account, session)
        text = body.message.strip() or DM_MESSAGE
        session.merge(Setting(key=f"niche_message:{account.id}", value=text))
        session.commit()
        return {"message": text}

    @app.post("/api/niche/accounts/{account_id}/dm")
    def niche_dm_opened(account_id: int, account: User, session: DB) -> dict:
        """The person opened a message to the account: counted, and it isn't shown to them
        again for niche.REPEAT_AFTER_DAYS (others still see it)."""
        niche_user(account, session)
        found = session.get(NicheAccount, account_id)
        if found is None or found.owner_id != account.id:
            raise HTTPException(404, "no such account")
        found.dm_opens = (found.dm_opens or 0) + 1
        found.dm_opened_at = datetime.now(UTC)
        session.commit()
        return niche_account_view(found, team_dms(session, [found.handle]))

    @app.get("/api/jobs")
    def list_jobs(account: User, session: DB) -> list[JobView]:
        query = select(Job).options(selectinload(Job.outputs))
        if not sees_every_render(account, session):
            query = query.where(Job.owner_id == account.id)
        rows = session.scalars(query.order_by(Job.created_at.desc()).limit(200)).all()
        names = render_names(account, session)
        labels: dict = {}
        etas = eta.estimates(session, settings.max_concurrent_jobs)
        posts = buffer_posts.for_outputs(session, [o.id for j in rows for o in j.outputs])
        listed = strikes.listed(session)
        return [
            view(j, account, session, names=names, labels=labels, etas=etas, posts=posts,
                 listed=listed)
            for j in rows
        ]  # fmt: skip

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str, account: User, session: DB) -> JobView:
        return view(find_job(job_id, session, account), account, session)

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str, account: User, session: DB) -> dict:
        job = find_job(job_id, session, account)
        # One waiting for YouTube or TikTok isn't being worked on: it may go.
        waiting = [job.id] if jobs.waiting(job) else []
        if job.status in ("queued", "running") and not waiting:
            raise HTTPException(409, "the job is still running")
        cleanup.delete_jobs(session, [job], settings.media_dir, waiting)
        return {"ok": True}

    @app.post("/api/jobs/clear")
    def clear_jobs(account: User, session: DB) -> dict:
        """Every finished job of the account's (the primary account: everyone's) with its
        videos; ones still being edited stay. Seeing everyone's work ("all_work") doesn't
        make this clear theirs."""
        query = select(Job).options(selectinload(Job.outputs))
        if not accounts.is_primary(session, account):
            query = query.where(Job.owner_id == account.id)
        found = session.scalars(query.where(Job.status.in_(cleanup.FINISHED))).all()
        deleted, freed = cleanup.delete_jobs(session, found, settings.media_dir)
        return {"deleted": deleted, "freed_mb": round(freed / 1e6, 1)}

    @app.get("/api/system/storage")
    def storage(_: Admin, session: DB) -> dict:
        return {"keep_days": cleanup.keep_days(session)}

    @app.put("/api/system/storage")
    def set_storage(body: KeepRequest, _: Admin, session: DB) -> dict:
        cleanup.set_keep_days(session, body.keep_days)
        return {"keep_days": body.keep_days}

    @app.post("/api/jobs/{job_id}/regenerate")
    def regenerate(job_id: str, body: RegenerateRequest, account: User, session: DB) -> JobView:
        job = find_job(job_id, session, account)
        # The job's owner's presets: an admin regenerating an employee's job uses theirs.
        owner = session.get(Account, job.owner_id) if job.owner_id else None
        # A job from the Parts tab is made again with what was chosen there.
        from_tab = job.parts is not None and body.preset in PARTS_TABS
        if body.preset not in presets(owner) and not from_tab:
            raise HTTPException(422, f"unknown preset {body.preset}")
        within_limit(owner, session)
        # The new notes say what should change; the earlier instruction still stands.
        part = f"part: {body.part}" if body.part else None
        notes = "\n".join(n.strip() for n in (job.notes, part, body.notes) if n and n.strip())
        # The tab's whole video again starts with a trial part, as a new one does; one
        # part again is only that part.
        whole = jobs.pipeline.part_from_notes(notes)[0] is None
        new = enqueue(
            session,
            source=job.source,
            title=job.title,
            presets=[body.preset],
            notes=notes or None,
            trim=job.trim,
            parts=job.parts if from_tab else None,
            parts_phase=jobs.TRIAL if from_tab and whole else None,
            parent_id=job.id,
            owner_id=job.owner_id,
        )
        return view(new, account, session)

    @app.post("/api/jobs/{job_id}/retry")
    def retry(job_id: str, account: User, session: DB) -> JobView:
        """A failed job back in the queue, as it was asked for: same video, presets, notes."""
        job = find_job(job_id, session, account)
        if job.status != "failed":
            raise HTTPException(409, "only a failed job can be tried again")
        job.status, job.stage, job.progress, job.error = "queued", "queued", 0.0, None
        # Its turn comes as a job asked for now, after the ones already waiting.
        job.created_at, job.started_at = datetime.now(UTC), None
        session.add(Event(job_id=job.id, stage="queued", message="tried again", progress=0.0))
        session.commit()
        jobs.process(job.id)
        return view(job, account, session)

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str, request: Request, account: User):
        with make_session() as session:
            find_job(job_id, session, account)

        async def stream() -> AsyncIterator[str]:
            last = 0
            while not await request.is_disconnected():
                with make_session() as session:
                    events = session.scalars(
                        select(Event)
                        .where(Event.job_id == job_id, Event.id > last)
                        .order_by(Event.id)
                    ).all()
                    status = session.get(Job, job_id).status
                for e in events:
                    last = e.id
                    payload = {
                        "stage": e.stage,
                        "message": e.message,
                        "progress": e.progress,
                        "time": e.created_at.isoformat(),
                    }
                    yield f"id: {e.id}\ndata: {json.dumps(payload)}\n\n"
                if status in ("done", "failed"):
                    yield f"event: end\ndata: {json.dumps({'status': status})}\n\n"
                    return
                await asyncio.sleep(0.5)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    def download_name(output) -> str:
        part = (output.edl or {}).get("part")
        tail = f"-{output.preset}" + (f"-part-{part:02d}" if part else "")
        return re.sub(r"[^\w.-]+", "-", output.job.title or "video")[: 100 - len(tail)] + tail

    @app.get("/api/outputs/{output_id}/video")
    def video(output_id: int, account: User, session: DB, download: bool = False) -> FileResponse:
        output = find_output(output_id, session, account)
        name = download_name(output)
        return FileResponse(
            output.path, media_type="video/mp4", filename=f"{name}.mp4" if download else None
        )

    # Posting to Buffer: everyone adds their own Buffer API keys, named, and links each preset
    # to Buffer channels. Buffer's limits are per Buffer account, so the editor asks it as
    # little as it can: channels are kept from when a key was added or refreshed.
    def buffer_rows(account: Account, session: Session) -> list[BufferKeyRow]:
        old = session.get(Setting, f"buffer_key:{account.id}")
        if old is not None:  # the one key of before, kept as a named key
            session.add(BufferKeyRow(owner_id=account.id, label="My Buffer", key=old.value))
            session.delete(old)
            session.commit()
        query = select(BufferKeyRow).where(BufferKeyRow.owner_id == account.id)
        return list(session.scalars(query.order_by(BufferKeyRow.created_at)))

    spent = buffer_posts.spent

    async def refresh_key(row: BufferKeyRow) -> None:
        count = buffer.Count()
        try:
            found = await asyncio.to_thread(buffer.channels, row.key, None, count)
        except buffer.BufferError as exc:
            row.error = str(exc)
        else:
            row.channels = [vars(c) for c in found]
            row.error = ""
            row.refreshed_at = datetime.now(UTC)
        spent(row, count)

    def key_view(row: BufferKeyRow) -> dict:
        today = date.today().isoformat()
        return {
            "id": row.id,
            "label": row.label,
            "tail": row.key[-4:],
            "channels": [c | {"personal": buffer.personal(c)} for c in row.channels],
            "error": row.error,
            "refreshed_at": row.refreshed_at,
            "used_today": row.used if row.used_on == today else 0,
        }

    def find_key(key_id: str, account: Account, session: Session) -> BufferKeyRow:
        row = session.get(BufferKeyRow, key_id)
        if row is None or row.owner_id != account.id:
            raise HTTPException(404, "no such key")
        return row

    def preset_links(account: Account, session: Session) -> dict[str, list[str]]:
        query = select(PresetBuffer).where(PresetBuffer.owner_id == account.id)
        return {link.preset: link.channels for link in session.scalars(query)}

    def link_preset(account: Account, name: str, channels: list[str], session: Session) -> None:
        found = session.get(PresetBuffer, (account.id, name))
        if not channels:
            if found is not None:
                session.delete(found)
        elif found is None:
            session.add(PresetBuffer(owner_id=account.id, preset=name, channels=channels))
        else:
            found.channels = channels
        session.commit()

    def linkable(account: Account, session: Session) -> dict[str, str]:
        """What channels can be kept for, by name, with the name shown: the account's
        presets, and the Parts tab's videos for an account that has the tab."""
        found = {name: p.label for name, p in presets(account).items()}
        if features.enabled(account, "parts_tab", session):
            found[PARTS_TAB] = PARTS_TAB_LABEL
        return found

    def reachable(rows: list[BufferKeyRow]) -> dict[str, BufferKeyRow]:
        """Each channel and the key to post to it with: a working key first, else the one
        added first."""
        found: dict[str, BufferKeyRow] = {}
        for row in sorted(rows, key=lambda r: bool(r.error)):
            for channel in row.channels:
                found.setdefault(channel["id"], row)
        return found

    async def buffer_state(account: Account, session: Session) -> dict:
        rows = buffer_rows(account, session)
        for row in rows:
            if row.refreshed_at is None and not row.error:  # a key from before, never asked
                await refresh_key(row)
        session.commit()
        links = preset_links(account, session)
        return {
            "keys": [key_view(row) for row in rows],
            "presets": [
                {"name": name, "label": label, "channels": links.get(name, [])}
                for name, label in sorted(
                    linkable(account, session).items(), key=lambda item: item[1].casefold()
                )
            ],
        }

    @app.get("/api/buffer")
    async def buffer_status(me: User, session: DB) -> dict:
        return await buffer_state(me, session)

    @app.post("/api/buffer/keys")
    async def add_buffer_key(body: BufferKeyRequest, me: User, session: DB) -> dict:
        key = body.key.strip()
        rows = buffer_rows(me, session)
        same = next((r for r in rows if r.key == key), None)
        if same is not None:
            raise HTTPException(422, f"you added this key already, as {same.label}")
        label = " ".join(body.label.split()) or f"Buffer {len(rows) + 1}"
        row = BufferKeyRow(owner_id=me.id, label=label, key=key)
        await refresh_key(row)
        if row.error:
            raise HTTPException(422, row.error)
        session.add(row)
        session.commit()
        return await buffer_state(me, session)

    @app.patch("/api/buffer/keys/{key_id}")
    async def rename_buffer_key(
        key_id: str, body: BufferLabelRequest, me: User, session: DB
    ) -> dict:
        label = " ".join(body.label.split())
        if not label:
            raise HTTPException(422, "give the key a name")
        find_key(key_id, me, session).label = label
        session.commit()
        return await buffer_state(me, session)

    @app.post("/api/buffer/keys/{key_id}/refresh")
    async def refresh_buffer_key(key_id: str, me: User, session: DB) -> dict:
        await refresh_key(find_key(key_id, me, session))
        session.commit()
        return await buffer_state(me, session)

    @app.delete("/api/buffer/keys/{key_id}")
    async def remove_buffer_key(key_id: str, me: User, session: DB) -> dict:
        session.delete(find_key(key_id, me, session))
        session.commit()
        return await buffer_state(me, session)

    @app.put("/api/buffer/presets/{name}")
    async def link_preset_channels(
        name: str, body: PresetChannelsRequest, me: User, session: DB
    ) -> dict:
        if name not in linkable(me, session):
            raise HTTPException(404, "no such preset")
        wanted = list(dict.fromkeys(body.channels))
        known = reachable(buffer_rows(me, session))
        if any(c not in known for c in wanted):
            raise HTTPException(422, "none of your keys shows that channel; refresh the keys")
        link_preset(me, name, wanted, session)
        return await buffer_state(me, session)

    def poster(output: Output, me: Account, session: Session) -> Account:
        """Whose keys and preset links a reel is posted with: its owner's, also when an
        admin posts it for them."""
        owner = output.job.owner_id
        found = session.get(Account, owner) if owner else None
        return found or me

    @app.get("/api/outputs/{output_id}/buffer")
    async def output_buffer(output_id: int, me: User, session: DB) -> dict:
        output = find_output(output_id, session, me)
        who = poster(output, me, session)
        state = await buffer_state(who, session)
        if hosting.usable(hosting.load(session)) and Path(output.path).is_file():
            # Up to R2 while the person writes the post; the post waits for it if needed.
            pub = prepared_pub(output)
            threading.Thread(
                target=buffer_posts.ensure_hosted,
                args=(make_session, settings, pub),
                daemon=True,
            ).start()
        label = (
            PARTS_TAB_LABEL
            if output.job.parts is not None
            else linkable(who, session).get(output.preset, output.preset)
        )
        return {
            "keys": state["keys"],
            "preset": output.preset,
            "preset_label": label,
            "linked": preset_links(who, session).get(output.preset, []),
            "owner": None if who.id == me.id else who.username,
        }

    pub_dir = settings.media_dir / "pub"
    # The file in media/pub each reel opened in the Buffer dialog got, by output: its copy
    # goes up to R2 while the person writes the post, and the post uses that same file.
    prepared: dict[int, tuple[int, str]] = {}
    prepared_lock = threading.Lock()

    def prepared_pub(output: Output) -> str:
        with prepared_lock:
            inode = Path(output.path).stat().st_ino
            found = prepared.get(output.id)
            if found and found[0] == inode and (pub_dir / found[1]).is_file():
                return found[1]
            pub = buffer_posts.make_pub(settings, Path(output.path))
            prepared[output.id] = (inode, pub)
            return pub

    def public_base(request: Request) -> str:
        return (settings.public_url or str(request.base_url)).rstrip("/")

    class TrackedFile(FileResponse):
        """A /api/pub download, noted on the posts using the file once it ended: how much of
        it went out, to whom (Instagram or another address) and how long it took."""

        def __init__(self, path: Path, name: str, ip: str) -> None:
            super().__init__(path, media_type="video/mp4", headers={"Cache-Control": hosting.CACHE})
            self.name, self.ip = name, ip

        async def __call__(self, scope, receive, send) -> None:
            sent, whole, began = 0, False, time.monotonic()

            async def counted(message) -> None:
                nonlocal sent, whole
                await send(message)
                if message["type"] == "http.response.body":
                    sent += len(message.get("body", b""))
                    whole = whole or not message.get("more_body", False)

            await super().__call__(scope, receive, counted)
            if scope.get("method") == "HEAD":
                return
            size = int(self.headers.get("content-length", 0) or 0)
            entry = {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "by": buffer_posts.who(self.ip),
                "bytes": sent,
                "of": size,
                "seconds": round(time.monotonic() - began, 1),
                "whole": whole and sent >= size,
            }
            log.info(
                "pub %s: %s of %s bytes to %s in %.1f s%s",
                self.name, sent, size, self.ip, entry["seconds"],
                "" if entry["whole"] else " (stopped before the end)",
            )  # fmt: skip
            await asyncio.to_thread(buffer_posts.fetched, make_session, self.name, entry)

    @app.get("/api/pub/{name}")
    def public_video(name: str, request: Request) -> FileResponse:
        """A video handed to another service; open to anyone with the link."""
        path = pub_dir / name
        if not PUB_NAME.fullmatch(name) or not path.is_file():
            raise HTTPException(404, "no such video")
        return TrackedFile(path, name, request.client.host if request.client else "")

    @app.post("/api/outputs/{output_id}/buffer")
    async def post_to_buffer(
        output_id: int, body: BufferPostRequest, request: Request, me: User, session: DB
    ) -> dict:
        output = find_output(output_id, session, me)
        who = poster(output, me, session)
        if body.mode == "customScheduled" and body.due_at is None:
            raise HTTPException(422, "pick a time to post it")
        if body.trial and not features.enabled(me, "trial_reel", session):
            raise HTTPException(403, "trial reels aren't on for this account yet")
        rows = buffer_rows(who, session)
        if not rows:
            raise HTTPException(409, "add a Buffer key on the Buffer page first")
        keys = reachable(rows)
        wanted = list(dict.fromkeys(body.channels))
        if any(c not in keys for c in wanted):
            raise HTTPException(
                422, "none of the keys shows that channel any more; refresh them on the Buffer page"
            )
        base = public_base(request)
        pub = prepared_pub(output)
        hosted, host_note = await asyncio.to_thread(
            buffer_posts.ensure_hosted, make_session, settings, pub
        )
        try:
            link = buffer_posts.link_of(session, hosted, pub, base)
        except buffer.BufferError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not hosted:
            buffer_posts.remember_base(session, base)
        due = body.due_at
        if due is not None and due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        title = output.title or output.job.title or ""
        results = []
        for channel_id in wanted:
            row = keys[channel_id]
            channel = buffer.Channel(**next(c for c in row.channels if c["id"] == channel_id))
            count = buffer.Count()
            # A trial is an Instagram reel's; other channels get the post as asked.
            trial = body.trial and channel.service == "instagram"
            try:
                tags, note = [], ""
                if trial:
                    try:
                        tag = await asyncio.to_thread(
                            buffer.trial_tag, row.key, channel, None, count
                        )
                        tags = [tag]
                    except buffer.BufferError as exc:
                        if "refused the API key" in str(exc):
                            raise
                        note = f"saved without the {buffer.TRIAL_TAG} tag ({exc})"
                data = buffer.post_input(
                    channel, link, body.text, body.mode, due, body.first_comment,
                    draft=trial, tags=tags,
                )  # fmt: skip
                made = await asyncio.to_thread(buffer.create, row.key, data, None, count)
                kept = buffer_posts.record(
                    session,
                    owner_id=who.id,
                    key=row,
                    channel=channel,
                    made=made,
                    link=link,
                    pub=pub,
                    hosted=hosted or "",
                    text=body.text,
                    first_comment=body.first_comment,
                    draft=trial,
                    output_id=output.id,
                    title=title,
                    due_at=due,
                )
                result = {"channel": channel.name, "ok": True, "post": made.id}
                if trial:
                    result |= {"draft": True, "tagged": bool(tags), "note": note}
                if host_note:
                    result["note"] = "; ".join(n for n in (result.get("note"), host_note) if n)
                results.append(result)
                session.flush()
                result["followed"] = kept.id
            except buffer.BufferError as exc:
                if "refused the API key" in str(exc):
                    row.error = str(exc)
                results.append({"channel": channel.name, "ok": False, "error": str(exc)})
            spent(row, count)
        if any(r["ok"] for r in results):
            fun.mark(session, output.id, posted=1)
        # Only the preset's own person changes its links, not an admin posting for them.
        mine_now = who.id == me.id
        if body.remember and mine_now and output.preset in linkable(who, session):
            link_preset(who, output.preset, wanted, session)
        session.commit()
        log.info(
            "buffer: output %s by %s -> %s (%s)",
            output_id,
            who.username,
            [r | {"key": keys[c].label} for r, c in zip(results, wanted, strict=True)],
            "R2" if hosted else "editor's link",
        )
        return {"results": results, "link": link, "hosted": bool(hosted)}

    # Posts made here, followed until they went out (buffer_posts).
    @app.get("/api/buffer/posts")
    def buffer_post_list(me: User, session: DB) -> dict:
        return {
            "posts": [buffer_posts.view(r) for r in buffer_posts.shown(session, me.id)],
            "auto_retry": buffer_posts.auto_retry_on(session, me.id),
            "hosted": hosting.usable(hosting.load(session)),
        }

    @app.post("/api/buffer/posts/{post_id}/retry")
    async def retry_buffer_post(post_id: str, body: RetryRequest, me: User) -> dict:
        due = body.due_at
        if due is not None and due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        try:
            return await asyncio.to_thread(
                buffer_posts.retry_by_id, make_session, settings, post_id, me.id, due
            )
        except LookupError as exc:
            raise HTTPException(404, "no such post") from exc
        except (buffer.BufferError, hosting.HostingError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/buffer/posts/{post_id}")
    async def dismiss_buffer_post(post_id: str, me: User) -> dict:
        try:
            await asyncio.to_thread(buffer_posts.dismiss, make_session, post_id, me.id)
        except LookupError as exc:
            raise HTTPException(404, "no such post") from exc
        except buffer.BufferError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"ok": True}

    @app.put("/api/buffer/auto-retry")
    def set_buffer_auto_retry(body: AutoRetryRequest, me: User, session: DB) -> dict:
        buffer_posts.set_auto_retry(session, me.id, body.on)
        session.commit()
        return {"auto_retry": body.on}

    # Cloudflare R2 for the videos Buffer fetches (hosting.py), set up by an admin.
    def hosting_view(session: Session) -> dict:
        config = hosting.load(session)
        files = session.scalars(select(HostedFile).where(HostedFile.deleted_at.is_(None))).all()
        if config is None:
            return {"configured": False, "enabled": False, "files": len(files)}
        return {
            "configured": True,
            "enabled": config.enabled,
            "account_id": config.account_id,
            "access_key_id": config.access_key_id,
            "secret_tail": config.secret_access_key[-4:],
            "bucket": config.bucket,
            "public_url": config.public_url,
            "files": len(files),
            "bytes": buffer_posts.hosted_bytes(session),
            "cap": hosting.CAP,
        }

    @app.get("/api/admin/hosting")
    def hosting_status(_: Admin, session: DB) -> dict:
        return hosting_view(session)

    @app.put("/api/admin/hosting")
    async def set_hosting(body: HostingRequest, _: Admin, session: DB) -> dict:
        old = hosting.load(session)
        secret = body.secret_access_key.strip() or (old.secret_access_key if old else "")
        if not secret:
            raise HTTPException(422, "give the secret access key")
        config = hosting.R2(
            account_id=body.account_id.strip().lower(),
            access_key_id=body.access_key_id.strip(),
            secret_access_key=secret,
            bucket=body.bucket.strip(),
            public_url=body.public_url.strip().rstrip("/"),
            endpoint=os.environ.get("R2_ENDPOINT", ""),
        )
        try:
            await asyncio.to_thread(hosting.check, config)
        except hosting.HostingError as exc:
            raise HTTPException(422, f"not saved: {exc}") from exc
        hosting.save(session, config)
        session.commit()
        log.info("R2 hosting set up: bucket %s at %s", config.bucket, config.public_url)
        return hosting_view(session)

    @app.post("/api/admin/hosting/{state}")
    def switch_hosting(state: Literal["on", "off"], _: Admin, session: DB) -> dict:
        config = hosting.load(session)
        if config is None:
            raise HTTPException(409, "set R2 up first")
        config.enabled = state == "on"
        hosting.save(session, config)
        session.commit()
        return hosting_view(session)

    # ------------------------------------------------------------------ Instagram direct
    # OAuth: redirect to Instagram, handle callback, manage channels, post reels.
    # App must be configured: META_APP_ID + META_APP_SECRET in .env, and
    # https://<host>/auth/instagram/callback in the Meta App's Instagram product
    # "Valid OAuth redirect URIs".

    def _ig_redirect_uri(request: Request) -> str:
        base = (
            settings.public_url.rstrip("/")
            if settings.public_url
            else str(request.base_url).rstrip("/")
        )
        return f"{base}/auth/instagram/callback"

    def _ig_channel_view(ch: InstagramChannel, session: Session) -> dict:
        waiting = session.scalar(
            select(func.count()).where(
                InstagramComment.channel_id == ch.id,
                InstagramComment.status.in_(OPEN_COMMENTS),
            )
        )
        return {
            "id": ch.id,
            "username": ch.username,
            "name": ch.name,
            "avatar": ch.avatar,
            "connected_at": ch.connected_at.isoformat() if ch.connected_at else None,
            "token_expires_at": ch.token_expires_at.isoformat() if ch.token_expires_at else None,
            "reply_mode": ch.reply_mode,
            "reply_style": ch.reply_style,
            "reply_limit": ch.reply_limit,
            "reply_wait_min": ch.reply_wait_min,
            "reply_wait_max": ch.reply_wait_max,
            "paused_until": ch.paused_until.isoformat() if ch.paused_until else None,
            "paused": ch.paused_until is not None
            and ch.paused_until > datetime.now(UTC).replace(tzinfo=None),
            "checked_at": ch.checked_at.isoformat() if ch.checked_at else None,
            "check_note": ch.check_note,
            "waiting": waiting,
        }

    def _ig_comment_view(c: InstagramComment, username: str) -> dict:
        return {
            "id": c.id, "channel_id": c.channel_id, "channel": username, "post_id": c.post_id,
            "post_caption": c.post_caption, "post_url": c.post_url, "username": c.username,
            "text": c.text, "status": c.status, "draft": c.draft, "why": c.why,
            "error": c.error, "sent_by": c.sent_by,
            "commented_at": c.commented_at.isoformat() if c.commented_at else None,
            "sent_at": c.sent_at.isoformat() if c.sent_at else None,
        }  # fmt: skip

    def my_ig_channel(channel_id: str, session: Session, account: Account) -> InstagramChannel:
        ch = session.get(InstagramChannel, channel_id)
        if ch is None or ch.owner_id != account.id:
            raise HTTPException(404, "Instagram account not found")
        return ch

    @app.get("/auth/instagram")
    def instagram_auth(request: Request, account: User, session: DB) -> RedirectResponse:
        if not settings.meta_app_id:
            raise HTTPException(503, "Meta App not configured (META_APP_ID missing in .env)")
        if not settings.meta_config_id:
            raise HTTPException(
                503, "META_CONFIG_ID missing in .env: the Unified Login configuration's ID"
            )
        from secrets import token_urlsafe

        state = token_urlsafe(16)
        key = f"ig_oauth_state:{account.id}"
        existing = session.get(Setting, key)
        if existing:
            existing.value = state
        else:
            session.add(Setting(key=key, value=state))
        session.commit()
        url = instagram.auth_url(
            settings.meta_app_id, _ig_redirect_uri(request), state, settings.meta_config_id
        )
        return RedirectResponse(url)

    @app.get("/auth/instagram/callback")
    async def instagram_callback(
        request: Request,
        session: DB,
        code: str = "",
        state: str = "",
        error: str = "",
    ) -> RedirectResponse:
        if error:
            return RedirectResponse("/instagram?ig_error=" + quote(error))
        rows = list(session.scalars(select(Setting).where(Setting.key.like("ig_oauth_state:%"))))
        matched = next((r for r in rows if state and r.value == state), None)
        if not matched:
            return RedirectResponse("/instagram?ig_error=invalid_state")
        owner_id = matched.key.split(":", 1)[1]
        session.delete(matched)
        session.commit()
        try:
            found = await asyncio.to_thread(
                instagram.connect,
                settings.meta_app_id,
                settings.meta_app_secret,
                _ig_redirect_uri(request),
                code,
            )
        except instagram.InstagramError as exc:
            log.warning("instagram oauth failed: %s", exc)
            return RedirectResponse("/instagram?ig_error=" + quote(str(exc)[:160]))
        if not found.channels:
            return RedirectResponse("/instagram?ig_error=no_accounts_shared")
        for channel in found.channels:
            row = session.get(InstagramChannel, channel.id)
            if row is None:
                row = InstagramChannel(id=channel.id, owner_id=owner_id)
                session.add(row)
            row.owner_id = owner_id  # the latest person to connect it
            row.username, row.name, row.avatar = channel.username, channel.name, channel.avatar
            row.access_token, row.token_expires_at = found.token, found.expires_at
            row.business_id = found.business_id
            row.connected_at = datetime.now(UTC).replace(tzinfo=None)
        session.commit()
        names = ",".join(c.username for c in found.channels)
        log.info("instagram: connected %s for user %s", names, owner_id)
        return RedirectResponse("/instagram?ig_connected=" + quote(names))

    @app.get("/api/instagram/channels")
    def list_ig_channels(account: User, session: DB) -> list[dict]:
        rows = session.scalars(
            select(InstagramChannel)
            .where(InstagramChannel.owner_id == account.id)
            .order_by(InstagramChannel.username)
        )
        return [_ig_channel_view(ch, session) for ch in rows]

    @app.delete("/api/instagram/channels/{channel_id}")
    def remove_ig_channel(channel_id: str, account: User, session: DB) -> dict:
        """The account goes, with its token and every comment and reply kept for it."""
        ch = my_ig_channel(channel_id, session, account)
        session.execute(delete(InstagramComment).where(InstagramComment.channel_id == ch.id))
        session.delete(ch)
        session.commit()
        return {"ok": True}

    class IgReplySettings(BaseModel):
        reply_mode: Literal["off", "review", "auto"] | None = None
        reply_style: str | None = Field(default=None, max_length=1000)
        reply_limit: int | None = Field(default=None, ge=1, le=60)
        reply_wait_min: int | None = Field(default=None, ge=0, le=720)
        reply_wait_max: int | None = Field(default=None, ge=0, le=720)

    @app.patch("/api/instagram/channels/{channel_id}")
    def change_ig_channel(
        channel_id: str, body: IgReplySettings, account: User, session: DB
    ) -> dict:
        """How the account's comments are answered. Turning answering on answers only
        comments made from then on."""
        ch = my_ig_channel(channel_id, session, account)
        if body.reply_mode is not None:
            if ch.reply_mode == "off" and body.reply_mode != "off":
                ch.reply_since = datetime.now(UTC).replace(tzinfo=None)
            ch.reply_mode = body.reply_mode
        if body.reply_style is not None:
            ch.reply_style = body.reply_style.strip()
        if body.reply_limit is not None:
            ch.reply_limit = body.reply_limit
        if body.reply_wait_min is not None:
            ch.reply_wait_min = body.reply_wait_min
        if body.reply_wait_max is not None:
            ch.reply_wait_max = body.reply_wait_max
        if ch.reply_wait_max < ch.reply_wait_min:
            raise HTTPException(422, "the most minutes to wait can't be fewer than the least")
        session.commit()
        return _ig_channel_view(ch, session)

    @app.post("/api/instagram/channels/{channel_id}/check")
    def check_ig_comments(channel_id: str, account: User, session: DB) -> dict:
        """Look at the account's comments now rather than at the next scan."""
        ch = my_ig_channel(channel_id, session, account)
        if ch.reply_mode == "off":
            raise HTTPException(409, "turn answering on first")
        ch.paused_until = None  # a person asks: try Meta again now
        session.commit()
        jobs.answer_comments(ch.id)
        return {"ok": True}

    @app.get("/api/instagram/comments")
    def list_ig_comments(
        account: User, session: DB, show: Literal["open", "sent", "skipped"] = "open"
    ) -> list[dict]:
        """The person's accounts' comments: open ones (drafted, for a person, not drafted
        yet, failed) oldest first; sent or skipped ones newest first."""
        names = dict(
            session.execute(
                select(InstagramChannel.id, InstagramChannel.username).where(
                    InstagramChannel.owner_id == account.id
                )
            ).all()
        )
        statuses = {"open": OPEN_COMMENTS, "sent": ("sent",), "skipped": ("skipped",)}[show]
        order = (
            InstagramComment.commented_at
            if show == "open"
            else InstagramComment.commented_at.desc()
        )
        rows = session.scalars(
            select(InstagramComment)
            .where(
                InstagramComment.channel_id.in_(list(names)),
                InstagramComment.status.in_(statuses),
            )
            .order_by(order)
            .limit(COMMENTS_SHOWN)
        )
        return [_ig_comment_view(c, names[c.channel_id]) for c in rows]

    def my_ig_comment(
        comment_id: str, session: Session, account: Account
    ) -> tuple[InstagramComment, InstagramChannel]:
        comment = session.get(InstagramComment, comment_id)
        ch = session.get(InstagramChannel, comment.channel_id) if comment else None
        if comment is None or ch is None or ch.owner_id != account.id:
            raise HTTPException(404, "comment not found")
        return comment, ch

    class IgSendRequest(BaseModel):
        text: str = Field(min_length=1, max_length=comments.REPLY_CHARS)

    @app.post("/api/instagram/comments/{comment_id}/send")
    def send_ig_reply(comment_id: str, body: IgSendRequest, account: User, session: DB) -> dict:
        """Send a reply (the draft, as the person changed it) now."""
        comment, ch = my_ig_comment(comment_id, session, account)
        if comment.status in ("sent", "sending"):
            raise HTTPException(409, "already answered")
        try:
            comments.send(session, ch, comment, body.text, "person")
        except instagram.InstagramError as exc:
            raise HTTPException(502, str(exc)) from exc
        return _ig_comment_view(comment, ch.username)

    @app.post("/api/instagram/comments/{comment_id}/skip")
    def skip_ig_comment(comment_id: str, account: User, session: DB) -> dict:
        comment, ch = my_ig_comment(comment_id, session, account)
        if comment.status in ("sent", "sending"):
            raise HTTPException(409, "already answered")
        comment.status = "skipped"
        session.commit()
        return _ig_comment_view(comment, ch.username)

    class IgPostRequest(BaseModel):
        channel_id: str
        caption: str = ""
        share_to_feed: bool = True

    @app.post("/api/outputs/{output_id}/instagram")
    async def post_to_instagram(
        output_id: int, body: IgPostRequest, account: User, session: DB, request: Request
    ) -> dict:
        output = find_output(output_id, session, account)
        ch = session.get(InstagramChannel, body.channel_id)
        if ch is None or ch.owner_id != account.id:
            raise HTTPException(404, "Instagram channel not found")
        if not Path(output.path).is_file():
            raise HTTPException(404, "the video file is gone; render it again")
        # Instagram downloads the video itself, from a link open to anyone (a copy in
        # media/pub, as for Buffer): the reel's own file is behind the login.
        pub = await asyncio.to_thread(prepared_pub, output)
        video_url = f"{public_base(request)}/api/pub/{pub}"
        chan = instagram.Channel(
            id=ch.id,
            username=ch.username,
            access_token=ch.access_token,
        )
        try:
            loop = asyncio.get_event_loop()
            post_id = await loop.run_in_executor(
                None,
                lambda: instagram.post_reel(chan, video_url, body.caption, body.share_to_feed),
            )
        except instagram.InstagramError as exc:
            log.warning(
                "instagram: posting output %s to @%s failed: %s", output_id, ch.username, exc
            )
            raise HTTPException(502, str(exc)) from exc
        ch.last_post_at = datetime.now(UTC).replace(tzinfo=None)
        session.commit()
        log.info("instagram: posted output %s to @%s -> %s", output_id, ch.username, post_id)
        return {"post_id": post_id, "channel": ch.username}

    @app.get("/api/outputs/{output_id}/subtitles")
    def subtitles(output_id: int, account: User, session: DB) -> FileResponse:
        output = find_output(output_id, session, account)
        srt = Path(output.path).with_suffix(".srt")
        if not srt.exists():
            raise HTTPException(404, "no subtitles for this video")
        return FileResponse(
            srt, media_type="application/x-subrip", filename=f"{download_name(output)}.srt"
        )

    @app.get("/api/outputs/{output_id}/thumbnail")
    def thumbnail(
        output_id: int,
        account: User,
        session: DB,
        width: Annotated[int | None, Query(ge=120, le=1080)] = None,
    ) -> FileResponse:
        """The thumbnail, or a copy `width` px wide for a card, made once. Through a relay
        a dozen full 1080x1920 images is what makes a long list slow to appear, and asking
        again on every refresh only to hear they haven't changed costs a round trip each."""
        return thumbnail_file(find_output(output_id, session, account), width)

    def thumbnail_file(output: Output, width: int | None) -> FileResponse:
        if not output.thumbnail:
            raise HTTPException(404, "no thumbnail")
        path = Path(output.thumbnail)
        if width:
            small = path.with_name(f"{path.stem}-{width}w.jpg")
            if not small.exists() or small.stat().st_mtime < path.stat().st_mtime:
                with Image.open(path) as image:
                    image.thumbnail((width, 4 * width))
                    image.convert("RGB").save(small, quality=82)
            path = small
        return FileResponse(
            path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"}
        )

    def find_feed(feed_id: int, session: Session, account: Account) -> Feed:
        feed = session.get(Feed, feed_id)
        if feed is None or not renders_of(account, feed.owner_id, session):
            raise HTTPException(404, "no such feed")
        return feed

    def checked_feed(body: FeedRequest, owner: Account | None) -> FeedRequest:
        available = presets(owner)
        unknown = set(body.presets) - available.keys()
        if unknown:
            raise HTTPException(422, f"unknown preset(s): {', '.join(sorted(unknown))}")
        if several := [available[n].label for n in body.presets if available[n].songs.enabled]:
            raise HTTPException(
                422, f"{several[0]} needs several songs and a feed gives one video at a time"
            )
        location = body.location.strip()
        if body.kind == "folder":
            # A folder feed reads this computer's disk, which only the admin may.
            if owner is not None and owner.role != accounts.ADMIN:
                raise HTTPException(403, "only the admin can watch a folder on this computer")
            folder = Path(location).expanduser()
            if not folder.is_dir():
                raise HTTPException(422, f"no such folder on this computer: {location}")
            location = str(folder.resolve())
        elif not location.startswith(("http://", "https://")):
            raise HTTPException(422, "a playlist or channel feed needs a link")
        elif tiktok.is_link(location) and not tiktok.available(settings):
            raise HTTPException(422, tiktok.REFUSED)
        if (body.active_from is None) != (body.active_to is None):
            raise HTTPException(422, "give both hours, or neither for any time")
        if body.active_from is not None and body.active_from == body.active_to:
            raise HTTPException(
                422, "the hours start and end at the same time; leave both out for any time"
            )
        notes = body.notes.strip() if body.notes else None
        topic = " ".join((body.topic or "").split())
        folder = " ".join((body.folder or "").split())
        if "/" in folder:
            raise HTTPException(422, "a folder name can't have a /; name one folder")
        update = {"location": location, "notes": notes or None, "topic": topic or None}
        return body.model_copy(update={**update, "folder": folder or None})

    @app.get("/api/feeds")
    def list_feeds(account: User, session: DB) -> list[FeedView]:
        feeds = select(Feed).options(selectinload(Feed.items).selectinload(FeedItem.job))
        if not sees_every_render(account, session):
            feeds = feeds.where(Feed.owner_id == account.id)
        return [feed_view(f) for f in session.scalars(feeds.order_by(Feed.id))]

    def look_now(feed: Feed, session: Session) -> None:
        """Check a feed now. An Instagram account takes a minute to look through (see
        autopilot.instagram_entries), and a topic feed downloads and looks at its new
        videos, so their checks run on their own while the page polls."""
        instagram = feed.kind == "link" and autopilot.instagram_handle(feed.location)
        if instagram or feed.topic:
            feed.last_result = (
                "looking for the account's reels; this takes a minute"
                if instagram
                else "looking at the feed; this takes a few minutes"
            )
            session.commit()
            threading.Thread(
                target=autopilot.check, args=(feed.id, make_session, jobs.process), daemon=True
            ).start()
        else:
            autopilot.check(feed.id, make_session, jobs.process)
        session.expire_all()

    @app.post("/api/feeds")
    def create_feed(body: FeedRequest, account: User, session: DB) -> FeedView:
        feed = Feed(**checked_feed(body, account).model_dump(), owner_id=account.id)
        session.add(feed)
        session.commit()
        # Look at once: what is already there is noted now, before anything new arrives.
        look_now(feed, session)
        return feed_view(find_feed(feed.id, session, account))

    @app.put("/api/feeds/{feed_id}")
    def update_feed(feed_id: int, body: FeedRequest, account: User, session: DB) -> FeedView:
        feed = find_feed(feed_id, session, account)
        owner = session.get(Account, feed.owner_id) if feed.owner_id else None
        updated = checked_feed(body, owner)
        if (updated.kind, updated.location) != (feed.kind, feed.location):
            feed.looked = False  # somewhere new: what is already there is noted first
        if updated.from_latest and (
            not feed.from_latest or updated.skip_newest != feed.skip_newest
        ):
            feed.restart = True  # start again from the latest, as now set
        elif feed.from_latest and not updated.from_latest:
            # Back to new videos only: what is there now is noted again, not edited.
            feed.looked, feed.restart = updated.include_existing, False
        for key, value in updated.model_dump().items():
            setattr(feed, key, value)
        session.commit()
        return feed_view(feed)

    @app.delete("/api/feeds/{feed_id}")
    def delete_feed(feed_id: int, account: User, session: DB) -> dict:
        session.delete(find_feed(feed_id, session, account))
        session.commit()
        return {"ok": True}

    @app.post("/api/feeds/{feed_id}/check")
    def check_feed(feed_id: int, account: User, session: DB) -> FeedView:
        look_now(find_feed(feed_id, session, account), session)
        return feed_view(find_feed(feed_id, session, account))

    @app.get("/api/piles")
    def pile_counts(account: User, session: DB) -> dict[str, int]:
        counts = {"ready": 0, "look": 0}
        query = select(Output.pile, func.count()).join(Output.job)
        if not sees_every_render(account, session):
            query = query.where(Job.owner_id == account.id)
        rows = session.execute(query.group_by(Output.pile))
        counts.update({pile: n for pile, n in rows if pile})
        return counts

    @app.get("/api/piles/{pile}")
    def pile(pile: Literal["ready", "look"], account: User, session: DB) -> list[JobView]:
        """The outputs in a pile, newest first, each with its job."""
        query = select(Output).join(Output.job).where(Output.pile == pile)
        if not sees_every_render(account, session):
            query = query.where(Job.owner_id == account.id)
        outputs = session.scalars(
            query.options(selectinload(Output.job).selectinload(Job.outputs))
            .order_by(Output.id.desc())
            .limit(PILE_LIMIT)
        ).all()
        names = render_names(account, session)
        labels: dict = {}
        posts = buffer_posts.for_outputs(session, [o.id for o in outputs])
        return [
            view(o.job, account, session, only=o.id, names=names, labels=labels, posts=posts)
            for o in outputs
        ]

    def folder_view(folder: PileFolder, share: str | None = None) -> PileFolderView:
        return PileFolderView(
            id=folder.id, preset=folder.preset, parent_id=folder.parent_id, name=folder.name,
            share=share,
        )  # fmt: skip

    def share_of(folder: PileFolder, session: Session) -> str | None:
        return session.scalar(select(ShareLink.token).where(ShareLink.folder_id == folder.id))

    def find_folder(folder_id: int, session: Session, account: Account) -> PileFolder:
        folder = session.get(PileFolder, folder_id)
        if folder is None or not renders_of(account, folder.owner_id, session):
            raise HTTPException(404, "no such folder")
        return folder

    def folder_name(name: str, preset: str, parent_id: int | None, session: Session,
                    account: Account, renaming: int | None = None) -> str:  # fmt: skip
        """A folder's name, tidied; two folders side by side can't share one."""
        name = " ".join(name.split())
        if not name:
            raise HTTPException(422, "name the folder")
        place = PileFolder.parent_id
        beside = place.is_(None) if parent_id is None else place == parent_id
        query = select(PileFolder).where(PileFolder.preset == preset, beside)
        for other in session.scalars(query):
            same = other.name.casefold() == name.casefold()
            if same and other.id != renaming and renders_of(account, other.owner_id, session):
                raise HTTPException(409, f"there is already a folder called {other.name} here")
        return name

    @app.get("/api/pile-folders")
    def pile_folders(account: User, session: DB) -> list[PileFolderView]:
        """The folders made inside presets' folders on the piles: the primary account sees
        everyone's, everyone else their own."""
        query = select(PileFolder).order_by(PileFolder.name)
        if not sees_every_render(account, session):
            query = query.where(PileFolder.owner_id == account.id)
        shares = dict(session.execute(select(ShareLink.folder_id, ShareLink.token)).all())
        return [folder_view(f, shares.get(f.id)) for f in session.scalars(query)]

    @app.post("/api/pile-folders")
    def make_pile_folder(body: PileFolderRequest, account: User, session: DB) -> PileFolderView:
        if body.parent_id is not None:
            parent = find_folder(body.parent_id, session, account)
            if parent.preset != body.preset:
                raise HTTPException(422, "that folder is in another preset's folder")
        name = folder_name(body.name, body.preset, body.parent_id, session, account)
        folder = PileFolder(
            owner_id=account.id, preset=body.preset, parent_id=body.parent_id, name=name
        )
        session.add(folder)
        session.commit()
        return folder_view(folder)

    @app.patch("/api/pile-folders/{folder_id}")
    def rename_pile_folder(
        folder_id: int, body: PileFolderRename, account: User, session: DB
    ) -> PileFolderView:
        folder = find_folder(folder_id, session, account)
        folder.name = folder_name(
            body.name, folder.preset, folder.parent_id, session, account, renaming=folder.id
        )
        session.commit()
        return folder_view(folder, share_of(folder, session))

    @app.delete("/api/pile-folders/{folder_id}")
    def delete_pile_folder(folder_id: int, account: User, session: DB) -> dict:
        """The folder goes; its videos and folders move up into the folder it was in."""
        folder = find_folder(folder_id, session, account)
        for output in session.scalars(select(Output).where(Output.folder_id == folder.id)):
            output.folder_id = folder.parent_id
        for child in session.scalars(select(PileFolder).where(PileFolder.parent_id == folder.id)):
            child.parent_id = folder.parent_id
        session.execute(delete(ShareLink).where(ShareLink.folder_id == folder.id))
        session.flush()
        session.delete(folder)
        session.commit()
        return {"ok": True}

    # A folder shared with a client: a link anyone can open to watch and download its
    # videos, without logging in. The link holds a long random token; taking it away (or
    # deleting the folder) stops it.
    @app.post("/api/pile-folders/{folder_id}/share")
    def share_folder(folder_id: int, account: User, session: DB) -> PileFolderView:
        folder = find_folder(folder_id, session, account)
        token = share_of(folder, session)
        if token is None:
            token = secrets.token_urlsafe(SHARE_BYTES)
            session.add(ShareLink(token=token, owner_id=account.id, folder_id=folder.id))
            session.commit()
        return folder_view(folder, token)

    @app.delete("/api/pile-folders/{folder_id}/share")
    def unshare_folder(folder_id: int, account: User, session: DB) -> PileFolderView:
        folder = find_folder(folder_id, session, account)
        session.execute(delete(ShareLink).where(ShareLink.folder_id == folder.id))
        session.commit()
        return folder_view(folder)

    def shared_folder(token: str, session: Session) -> PileFolder:
        link = session.get(ShareLink, token) if SHARE_TOKEN.fullmatch(token) else None
        folder = session.get(PileFolder, link.folder_id) if link else None
        if folder is None:
            raise HTTPException(404, "this link isn't shared any more")
        return folder

    def shared_outputs(folder: PileFolder, session: Session) -> list[Output]:
        """The videos in the folder and in the folders inside it, newest first; not the
        ones dismissed, nor any whose file is gone."""
        ids, todo = {folder.id}, [folder.id]
        while todo:
            inside = session.scalars(select(PileFolder.id).where(PileFolder.parent_id.in_(todo)))
            todo = [i for i in inside if i not in ids]
            ids.update(todo)
        query = (
            select(Output)
            .where(Output.folder_id.in_(ids), func.coalesce(Output.verdict, "") != "dismissed")
            .order_by(Output.id.desc())
            .limit(SHARED_LIMIT)
        )
        return [o for o in session.scalars(query) if Path(o.path).is_file()]

    def shared_output(token: str, output_id: int, session: Session) -> Output:
        found = [o for o in shared_outputs(shared_folder(token, session), session)
                 if o.id == output_id]  # fmt: skip
        if not found:
            raise HTTPException(404, "no such video in this folder")
        return found[0]

    @app.get("/api/shared/{token}")
    def shared(token: str, session: DB) -> SharedFolder:
        """A shared folder's videos, for anyone with its link."""
        folder = shared_folder(token, session)

        def clip(o: Output) -> SharedClip:
            caption = o.caption if o.caption_status == "done" else ""
            title = o.title or o.job.title or "Clip"
            return SharedClip(
                id=o.id, title=title, duration=o.duration, caption=caption, made=o.job.created_at
            )

        return SharedFolder(
            name=folder.name, clips=[clip(o) for o in shared_outputs(folder, session)]
        )

    @app.get("/api/shared/{token}/{output_id}/video")
    def shared_video(
        token: str, output_id: int, session: DB, download: bool = False
    ) -> FileResponse:
        output = shared_output(token, output_id, session)
        name = download_name(output)
        return FileResponse(
            output.path, media_type="video/mp4", filename=f"{name}.mp4" if download else None
        )

    @app.get("/api/shared/{token}/{output_id}/thumbnail")
    def shared_thumbnail(
        token: str,
        output_id: int,
        session: DB,
        width: Annotated[int | None, Query(ge=120, le=1080)] = None,
    ) -> FileResponse:
        return thumbnail_file(shared_output(token, output_id, session), width)

    @app.post("/api/pile-folders/paste")
    def paste_into_folder(body: PasteRequest, account: User, session: DB) -> dict:
        """Move cut videos and folders into a folder, all or none: a folder can't go
        inside itself, and two folders side by side can't share a name."""
        if not body.output_ids and not body.folder_ids:
            raise HTTPException(422, "nothing to paste")
        other = "that is in another preset's folder"
        target = find_folder(body.to, session, account) if body.to is not None else None
        if target is not None and target.preset != body.preset:
            raise HTTPException(422, f"the folder to paste into {other}")
        outputs = [find_output(i, session, account) for i in dict.fromkeys(body.output_ids)]
        if any(o.preset != body.preset for o in outputs):
            raise HTTPException(422, f"a video {other}")
        moving = [find_folder(i, session, account) for i in dict.fromkeys(body.folder_ids)]
        if any(f.preset != body.preset for f in moving):
            raise HTTPException(422, f"a folder {other}")
        # The folders the target sits in, itself included: none of them can move into it.
        above, at = set(), target
        while at is not None and at.id not in above:
            above.add(at.id)
            at = session.get(PileFolder, at.parent_id) if at.parent_id is not None else None
        for folder in moving:
            if folder.id in above:
                raise HTTPException(422, f"{folder.name} can't go inside itself")
        ids = {f.id for f in moving}
        place = PileFolder.parent_id
        beside = place.is_(None) if body.to is None else place == body.to
        there = {
            f.name.casefold(): f.name
            for f in session.scalars(
                select(PileFolder).where(PileFolder.preset == body.preset, beside)
            )
            if f.id not in ids and renders_of(account, f.owner_id, session)
        }
        seen: set[str] = set()
        for folder in moving:
            key = folder.name.casefold()
            if key in there or key in seen:
                raise HTTPException(409, f"there is already a folder called {folder.name} there")
            seen.add(key)
        for output in outputs:
            output.folder_id = body.to
        for folder in moving:
            folder.parent_id = body.to
        session.commit()
        return {"videos": len(outputs), "folders": len(moving)}

    @app.post("/api/outputs/{output_id}/folder")
    def move_output(output_id: int, body: MoveRequest, account: User, session: DB) -> JobView:
        """Put a finished video in a folder inside its preset's folder, or back out of it."""
        output = find_output(output_id, session, account)
        if body.folder_id is not None:
            folder = find_folder(body.folder_id, session, account)
            if folder.preset != output.preset:
                raise HTTPException(422, "that folder is in another preset's folder")
        output.folder_id = body.folder_id
        session.commit()
        return view(output.job, account, session, only=output.id)

    @app.get("/api/outputs/{output_id}")
    def output_detail(output_id: int, account: User, session: DB) -> JobView:
        output = find_output(output_id, session, account)
        return view(output.job, account, session, only=output.id)

    @app.post("/api/outputs/{output_id}/caption")
    def write_caption(
        output_id: int, account: User, session: DB, body: CaptionRequest | None = None
    ) -> JobView:
        """Write the post's caption in the background; the output shows how it goes. A
        song named here is the one it is about from now on."""
        output = find_output(output_id, session, account)
        if output.caption_status not in ("queued", "writing"):
            if body and body.topic.strip():
                output.caption_topic = body.topic.strip()
                output.caption_song = output.caption_artist = ""
            elif body and body.song.strip():
                output.caption_song = body.song.strip(" \"'“”")
                output.caption_artist = body.artist.strip()
                output.caption_topic = ""
            output.caption_status, output.caption_notes = "queued", []
            output.caption_queued_at = datetime.now(UTC)
            session.commit()
            jobs.write_caption(output.id)
        return view(output.job, account, session, only=output.id)

    @app.post("/api/outputs/{output_id}/verdict")
    def verdict(output_id: int, body: VerdictRequest, account: User, session: DB) -> JobView:
        output = find_output(output_id, session, account)
        output.verdict = body.verdict
        session.commit()
        return view(output.job, account, session, only=output.id)

    @app.get("/api/admin/users")
    def list_accounts(_: Admin, session: DB) -> list[AccountView]:
        counts = dict(
            session.execute(select(Job.owner_id, func.count()).group_by(Job.owner_id)).all()
        )
        first = next(iter(accounts.admins(session)), None)
        boss = accounts.primary(session)
        rows = session.scalars(select(Account).order_by(Account.created_at))
        return [
            AccountView(
                id=a.id,
                username=a.username,
                role=a.role,
                primary=boss is not None and a.id == boss.id,
                private_presets=a.private_presets or a.presets_by is not None,
                presets_by=a.presets_by,
                created_at=a.created_at,
                last_seen_at=a.last_seen_at,
                jobs=counts.get(a.id, 0) + (counts.get(None, 0) if a is first else 0),
                presets=len(list(presets_dir(a).glob("*.yaml"))),
                daily_videos=a.daily_videos,
                made_today=limits.made_today(session, a.id),
                animation_styles=limits.styles_allowed(a),
            )
            for a in rows
        ]

    @app.put("/api/admin/users/{account_id}/limits")
    def set_limits(account_id: str, body: LimitsRequest, me: Admin, session: DB) -> dict:
        """How many videos a day the account may make (None: no limit): for the admins
        with the feature, on anyone but themselves; another admin's by the primary only."""
        if not features.enabled(me, limits.FEATURE, session):
            raise HTTPException(403, "setting daily video limits isn't on for this account")
        target = find_account(account_id, session)
        if target.id == me.id:
            raise HTTPException(422, "you can't set your own limit")
        if target.role == accounts.ADMIN:
            primary_only(me, session)
        target.daily_videos = body.daily_videos
        session.commit()
        return {
            "daily_videos": target.daily_videos,
            "made_today": limits.made_today(session, target.id),
        }

    def confirm(me: Account, password: str, request: Request) -> None:
        """Making an admin, or changing an admin's password, takes the admin's own password
        typed again, so a session left open or stolen can't hand out the keys. Wrong ones
        count with wrong logins from the same address and wait the same way."""
        client = request.client.host if request.client else ""
        wait = math.ceil(logins.wait(client))
        if wait:
            raise HTTPException(
                429,
                f"too many wrong passwords; try again in {wait} s",
                headers={"Retry-After": str(wait)},
            )
        logins.failed(client)
        if not password or not verify_password(password, me.password_hash):
            time.sleep(FAILED_LOGIN_DELAY)
            # 403, not 401: the session is fine, and a 401 sends the page to the login.
            raise HTTPException(403, "that isn't your password; type your own to do this")
        logins.succeeded(client)

    def primary_only(me: Account, session: Session) -> None:
        """Other admins are made, changed and removed only by the primary account."""
        if not accounts.is_primary(session, me):
            boss = accounts.primary(session)
            who = f" ({boss.username})" if boss else ""
            raise HTTPException(403, f"only the primary account{who} manages the admins")

    @app.post("/api/admin/users")
    def create_account(
        body: AccountRequest, me: Admin, session: DB, request: Request
    ) -> AccountView:
        if body.role == accounts.ADMIN:
            primary_only(me, session)
            confirm(me, body.my_password, request)
        try:
            account = accounts.create(
                session, body.username, body.password, body.role, settings.presets_dir
            )
        except accounts.AccountError as exc:
            raise HTTPException(422, str(exc)) from exc
        return AccountView(
            id=account.id, username=account.username, role=account.role,
            created_at=account.created_at, last_seen_at=None, jobs=0,
            presets=len(list(presets_dir(account).glob("*.yaml"))),
        )  # fmt: skip

    def managed(account_id: str, me: Account, session: Session) -> Account:
        """An employee whose presets this admin may see and change."""
        target = employee(account_id, session)
        if not accounts.can_see_presets(session, me, target):
            raise HTTPException(403, "these presets are private to another admin")
        return target

    def find_account(account_id: str, session: Session) -> Account:
        account = session.get(Account, account_id)
        if account is None:
            raise HTTPException(404, "no such account")
        return account

    def assigned(target: Account, me: Account) -> dict:
        """The admin's presets, each marked if the employee has it, and the presets only
        the employee has (theirs alone; assigning never touches them)."""
        theirs = pickable(presets(target))
        mine = pickable(presets(me))
        return {
            "presets": [{"name": n, "label": p.label, "has": n in theirs} for n, p in mine.items()],
            "own": [{"name": n, "label": p.label} for n, p in theirs.items() if n not in mine],
        }

    def employee(account_id: str, session: Session) -> Account:
        target = find_account(account_id, session)
        if target.role != accounts.MEMBER:
            raise HTTPException(422, "admins share one set of presets: assign to employees")
        return target

    @app.get("/api/admin/users/{account_id}/presets")
    def assigned_presets(account_id: str, me: Admin, session: DB) -> dict:
        return assigned(managed(account_id, me, session), me)

    @app.put("/api/admin/users/{account_id}/presets")
    def assign_presets(account_id: str, body: AssignRequest, me: Admin, session: DB) -> dict:
        """Set which of the admin's presets one employee has: the ticked ones they lack are
        copied to them (and, with replace, the ones they have are refreshed), and the
        unticked ones they have are removed. Presets only they have are left alone."""
        target = managed(account_id, me, session)
        # Not the ones out of the lists (presets.hidden): a copy an employee has stays.
        mine = pickable(presets(me))
        unknown = sorted(set(body.names) - set(mine))
        if unknown:
            raise HTTPException(422, f"no such preset: {', '.join(unknown)}")
        folder = presets_dir(target)
        theirs = presets(target)
        for name, preset in mine.items():
            if name in body.names and (body.replace or name not in theirs):
                save_preset(preset, folder)
            elif name not in body.names and name in theirs:
                (folder / f"{name}.yaml").unlink(missing_ok=True)
        return assigned(target, me)

    @app.post("/api/admin/users/{account_id}/password")
    def reset_password(
        account_id: str, body: PasswordRequest, me: Admin, session: DB, request: Request
    ) -> dict:
        target = find_account(account_id, session)
        if target.role == accounts.ADMIN:
            if target.id != me.id:
                primary_only(me, session)
            confirm(me, body.my_password, request)
        try:
            accounts.set_password(session, target, body.password)
        except accounts.AccountError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"ok": True}

    @app.post("/api/admin/users/{account_id}/role")
    def change_role(
        account_id: str, body: RoleRequest, me: Admin, session: DB, request: Request
    ) -> AccountView:
        """Make an employee an admin or an admin an employee: the primary account only, with
        its own password typed again."""
        target = find_account(account_id, session)
        if target.id == me.id:
            raise HTTPException(422, "you can't change your own role")
        primary_only(me, session)
        confirm(me, body.my_password, request)
        try:
            accounts.set_role(session, target, body.role, settings.presets_dir)
        except accounts.AccountError as exc:
            raise HTTPException(422, str(exc)) from exc
        return AccountView(
            id=target.id, username=target.username, role=target.role,
            created_at=target.created_at, last_seen_at=target.last_seen_at,
            jobs=session.scalar(select(func.count()).where(Job.owner_id == target.id)) or 0,
            presets=len(list(presets_dir(target).glob("*.yaml"))),
        )  # fmt: skip

    @app.put("/api/admin/users/{account_id}/private-presets")
    def private_presets(account_id: str, body: PrivateRequest, me: Admin, session: DB) -> dict:
        """Give an admin presets of their own that the other admins can't see, or put them
        back on the shared ones: the primary account only."""
        target = find_account(account_id, session)
        primary_only(me, session)
        by = find_account(body.by, session) if body.by else None
        try:
            count = accounts.set_private_presets(session, target, settings.presets_dir, body.on, by)
        except accounts.AccountError as exc:
            raise HTTPException(422, str(exc)) from exc
        private = target.private_presets or target.presets_by is not None
        return {"private_presets": private, "presets_by": target.presets_by, "presets": count}

    @app.delete("/api/admin/users/{account_id}")
    def remove_account(
        account_id: str,
        me: Admin,
        session: DB,
        request: Request,
        delete_work: bool = False,
        body: RemoveRequest | None = None,
    ) -> dict:
        target = find_account(account_id, session)
        if target.id == me.id:
            raise HTTPException(422, "you can't remove your own account")
        if target.role == accounts.ADMIN:
            primary_only(me, session)
            confirm(me, body.my_password if body else "", request)
        busy = session.scalar(
            select(func.count())
            .select_from(Job)
            .where(Job.owner_id == target.id, Job.status.in_(("queued", "running")))
        )
        if busy:
            raise HTTPException(409, "their jobs are still running; wait or delete them first")
        keeper = None if delete_work else session.get(Account, me.id)
        accounts.remove(session, target, settings.presets_dir, keep_work_for=keeper)
        return {"ok": True}

    studio_deps = dict(
        User=User, DB=DB, enqueue=enqueue, settings=settings, public_base=public_base
    )  # fmt: skip
    animate_routes.install(
        app, renders_of=renders_of, sees_every_render=sees_every_render, **studio_deps
    )

    # Claude, over MCP (animate/mcp_tools, mcp_access): the studio's own operations, but
    # only ever the account's own reels, the primary account's too; and the Posts tab's.
    async def post_reel(output_id, channel_id, caption, account, session, request) -> dict:
        body = IgPostRequest(channel_id=channel_id, caption=caption)
        return await post_to_instagram(output_id, body, account, session, request)

    def reached_at(request: Request) -> str:
        """The site's address as this caller reached it (through Cloudflare: the public one),
        for Claude's links and sign-in details: an app checks they match the address it was
        given. Posting still gives Instagram PUBLIC_URL (public_base)."""
        return str(request.base_url).rstrip("/")

    tools = app.state.mcp_tools = mcp_tools.Studio(
        animate_routes.operations(
            renders_of=animate_routes.own_only,
            sees_every_render=animate_routes.nobody_elses,
            **studio_deps,
        ),
        make_session=make_session,
        settings=settings,
        base_of=reached_at,
        post_reel=post_reel,
    )
    posts.add_tools(tools, story)  # the Posts tab's, on the same server
    app.state.mcp_server = tools.server
    mcp_access.install(
        app, User=User, DB=DB, make_session=make_session, base_of=reached_at,
        endpoint=mcp_tools.http_endpoint(tools.server),
    )  # fmt: skip
    kick_routes.install(
        app, User=User, DB=DB, renders_of=renders_of, sees_every_render=sees_every_render,
        presets_of=presets,
    )  # fmt: skip
    channel_routes.install(
        app, User=User, DB=DB, presets_of=presets, public_base=public_base, settings=settings
    )
    strikes.install(app, User=User, DB=DB, find_job=find_job)

    if settings.web_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")
    return app
