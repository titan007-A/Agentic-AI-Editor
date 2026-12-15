import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
PROXY = r"(socks5h?|socks4a?|https?)://[^\s/]+:\d+"  # what yt-dlp takes as a proxy


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    media_dir: Path = Path("media")
    cache_dir: Path = Path("cache")
    models_dir: Path = Path("models")
    presets_dir: Path = Path("presets")
    fonts_dir: Path = Path("fonts")

    # A cookies.txt of a browser signed in to YouTube (and only YouTube), for yt-dlp: a
    # machine that looks up many videos is asked to "confirm you're not a bot", and every
    # YouTube download fails until it signs in. Relative to the repository like the rest.
    # None: the one the primary account saved on the System page (download.login_path),
    # when there is one.
    cookies_file: Path | None = None
    # A cookies.txt of a browser signed in to Instagram, for the reels Instagram shows only to
    # people signed in (marked sensitive or not for everyone). None: the one the primary
    # account saved on the System page (download.login_path), when there is one.
    instagram_cookies_file: Path | None = None

    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"

    transcribe_backend: Literal["auto", "faster-whisper", "mlx", "cpu"] = "auto"
    encoder: Literal["auto", "nvenc", "videotoolbox", "x264"] = "auto"
    video_codec: Literal["h264", "hevc"] = "h264"

    whisper_model: str = "large-v3-turbo"
    mlx_whisper_model: str = "mlx-community/whisper-large-v3-turbo"
    # UVR-MDX-NET-Voc_FT, run twice per chunk (denoise) with 0.75 overlap: the owner's
    # earlier tool, whose vocals sound better to them than the MelBand Roformer's, which
    # scores higher on MUSDB18 (11.9 dB median vocal SDR against 8.5). Any
    # audio-separator model name works.
    separation_model: str = "UVR-MDX-NET-Voc_FT.onnx"

    ollama_url: str = "http://127.0.0.1:11434"
    # Named by build: on Apple Silicon the bare tags fetch MLX builds, which Ollama can't
    # hold to a JSON schema, and every answer here is one.
    llm_model: str = "qwen3.5:9b-q4_K_M"
    vision_model: str = "qwen3.5:4b-q4_K_M"
    # The animation studio's painted backgrounds (animate/images.py): an image model run by
    # mflux in its own environment (models/image-venv unless named here), on Apple Silicon.
    image_python: Path | None = None
    image_model: str = "filipstrand/Z-Image-Turbo-mflux-4bit"
    # A singer edit's singer painted into its scenes from their photos (animate/images.py
    # paint_likeness): FLUX.2 [klein] 4B (Apache-2.0) by mflux, in the same environment.
    # Empty: off (the singer is cut out of the photos and stood in the scenes instead). Set
    # it once scripts/mac_singer_identity_test.py has painted on this Mac, e.g.
    # mflux-community/flux2-klein-4b-mflux-q8.
    identity_model: str = ""
    # Model layers Ollama puts on the GPU (99: all). Unset, Ollama decides and on an 8 GB
    # card runs part of the 9b planner on the CPU at about two thirds the speed.
    llm_gpu_layers: int | None = Field(default=None, ge=0)

    # Jobs in progress at once. They take turns on the GPU and the encoder, so a second
    # one uses the GPU while the first encodes.
    max_concurrent_jobs: int = Field(default=2, ge=1)

    host: str = "0.0.0.0"
    port: int = 8000
    password_hash: str = ""
    secret_key: str = ""
    # The https address the editor is reached at from outside (https://example.com), for
    # links other services fetch, such as Buffer's; empty: the address of the request.
    public_url: str = ""

    # Meta App credentials for direct Instagram posting (instagram.py).
    # Create a Meta App at developers.facebook.com, add the Instagram product,
    # then copy App ID and App Secret from App Settings → Basic.
    meta_app_id: str = ""
    meta_app_secret: str = ""
    # Facebook Login for Business configuration ID (from Meta App → Facebook Login for
    # Business → Settings). When set, Business Login OAuth is used instead of Instagram
    # Platform API direct flow.
    meta_config_id: str = ""
    # A SearXNG server asked before the other search engines (websearch.py); empty: none.
    searxng_url: str = ""
    # A key of serper.dev (Google's results, paid by the search; 2,500 come free with an
    # account): story carousels look for their second sources there first (carousel.py).
    # Empty: the engines above only.
    serper_api_key: str = ""
    # The PO token server YouTube calls take proof-of-origin tokens from (bgutil, set up by
    # scripts/setup-pot-provider-mac.sh, http://127.0.0.1:4416); empty: none (download.py).
    pot_provider_url: str = ""
    # The proxy TikTok is reached through (gateway.py): TikTok is blocked from India, so a
    # second Mac on a VPN carries it, through an SSH tunnel on this machine
    # (scripts/macos-tiktok-gateway.sh), as socks5h://127.0.0.1:1080. Empty: no gateway,
    # and TikTok links are refused unless the System page has a backup for it (tiktok.py);
    # "direct": TikTok is reached without one.
    tiktok_proxy: str = ""
    database: Path = Path("media/app.db")
    queue_database: Path = Path("media/queue.db")
    web_dir: Path = Path("web/out")

    @field_validator(
        "media_dir",
        "cache_dir",
        "models_dir",
        "presets_dir",
        "fonts_dir",
        "database",
        "queue_database",
        "web_dir",
    )
    @classmethod
    def _relative_to_repo(cls, path: Path) -> Path:
        path = path.expanduser()
        return path if path.is_absolute() else ROOT / path

    @field_validator("tiktok_proxy")
    @classmethod
    def _a_proxy(cls, value: str) -> str:
        value = value.strip()
        if value in ("", "direct") or re.fullmatch(PROXY, value):
            return value
        raise ValueError(f"not a proxy (socks5h://127.0.0.1:1080, or empty): {value!r}")


@lru_cache
def get_settings() -> Settings:
    return Settings()
