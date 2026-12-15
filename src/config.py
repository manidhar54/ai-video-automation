import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class PipelineConfig:
    video_source: str
    is_authorized: bool
    max_clips: int
    enable_publish: bool
    youtube_api_key: str
    gemini_api_key: str
    openai_api_key: str
    whisper_model: str
    min_clip_seconds: float
    max_clip_seconds: float
    youtube_client_id: str
    youtube_client_secret: str
    youtube_refresh_token: str
    meta_access_token: str
    instagram_user_id: str
    facebook_page_id: str
    public_video_base_url: str
    raw_dir: Path
    clips_dir: Path
    final_dir: Path

    @classmethod
    def from_env(cls) -> "PipelineConfig":
        raw_dir = Path("output/raw")
        clips_dir = Path("output/clips")
        final_dir = Path("output/final")

        for directory in (raw_dir, clips_dir, final_dir):
            directory.mkdir(parents=True, exist_ok=True)

        return cls(
            video_source=os.getenv("VIDEO_SOURCE", "").strip(),
            is_authorized=os.getenv("IS_AUTHORIZED", "false").strip().lower() == "true",
            max_clips=max(1, int(os.getenv("MAX_CLIPS", "7"))),
            enable_publish=os.getenv("ENABLE_PUBLISH", "false").strip().lower() == "true",
            youtube_api_key=os.getenv("YOUTUBE_API_KEY", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            whisper_model=os.getenv("WHISPER_MODEL", "base").strip(),
            min_clip_seconds=float(os.getenv("MIN_CLIP_SECONDS", "60.0")),
            max_clip_seconds=float(os.getenv("MAX_CLIP_SECONDS", "90.0")),
            youtube_client_id=os.getenv("YOUTUBE_CLIENT_ID", "").strip(),
            youtube_client_secret=os.getenv("YOUTUBE_CLIENT_SECRET", "").strip(),
            youtube_refresh_token=os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip(),
            meta_access_token=os.getenv("META_ACCESS_TOKEN", "").strip(),
            instagram_user_id=os.getenv("INSTAGRAM_USER_ID", "").strip(),
            facebook_page_id=os.getenv("FACEBOOK_PAGE_ID", "").strip(),
            public_video_base_url=os.getenv("PUBLIC_VIDEO_BASE_URL", "").strip().rstrip("/"),
            raw_dir=raw_dir,
            clips_dir=clips_dir,
            final_dir=final_dir,
        )
