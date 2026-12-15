import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
import shutil
import requests
import yt_dlp

from src.config import PipelineConfig


@dataclass
class VideoMetadata:
    source_path: Path
    title: str
    duration_seconds: float
    license_type: str
    source_url: str


def _cookie_opts() -> dict:
    opts = {
        "extractor_args": {
            "youtube": {
                "player_client": ["android", "web", "tv"],
            },
            "youtubepot-bgutilhttp": {
                "base_url": ["http://127.0.0.1:4416"],
            },
        }
    }
    cookie_file = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
    if cookie_file and Path(cookie_file).is_file():
        opts["cookiefile"] = cookie_file
    return opts


def _is_youtube_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    return any(domain in host for domain in ("youtube.com", "youtu.be"))


def _check_youtube_api_license(video_id: str, api_key: str) -> str | None:
    if not api_key or not video_id:
        return None
    endpoint = "https://www.googleapis.com/youtube/v3/videos"
    params = {"part": "status,snippet", "id": video_id, "key": api_key}
    resp = requests.get(endpoint, params=params, timeout=15)
    resp.raise_for_status()
    items = resp.json().get("items", [])
    if not items:
        raise ValueError(f"YouTube video ID {video_id} not found via YouTube Data API.")
    return items[0].get("status", {}).get("license")


def fetch_authorized_video(config: PipelineConfig) -> VideoMetadata:
    if not config.video_source:
        raise ValueError("VIDEO_SOURCE is empty. Provide a YouTube URL, direct video URL, or local file path.")

    if not config.is_authorized:
        raise PermissionError(
            "Execution blocked: IS_AUTHORIZED must be true to confirm ownership or valid license permission."
        )

    source = config.video_source

    local_candidate = Path(source)
    if local_candidate.exists() and local_candidate.is_file():
        dest_path = config.raw_dir / local_candidate.name
        if local_candidate.resolve() != dest_path.resolve():
            shutil.copy2(local_candidate, dest_path)
        print(f"Loaded local authorized file: {dest_path}")
        return VideoMetadata(
            source_path=dest_path,
            title=local_candidate.stem,
            duration_seconds=0.0,
            license_type="local-authorized",
            source_url=str(local_candidate),
        )

    if _is_youtube_url(source):
        print("Inspecting YouTube video metadata before downloading...")
        probe_opts = {"format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best", "quiet": True, "no_warnings": True, "skip_download": True, "js_runtimes": {"node": {}}, **_cookie_opts()}
        with yt_dlp.YoutubeDL(probe_opts) as ydl:
            info = ydl.extract_info(source, download=False)

        video_id = info.get("id", "source_video")
        title = info.get("title", video_id)
        duration = float(info.get("duration") or 0.0)
        license_type = info.get("license") or "Standard YouTube License"

        api_license = _check_youtube_api_license(video_id, config.youtube_api_key)
        if api_license:
            license_type = api_license

        print(f"Video Title    : {title}")
        print(f"Duration (sec) : {duration:.1f}s")
        print(f"License        : {license_type}")
        print(f"Max Source Res : {info.get("width")}x{info.get("height")} @ {info.get("fps")}fps")

        output_template = str(config.raw_dir / f"{video_id}.%(ext)s")
        download_opts = {
            "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
            "format_sort": ["res:1080", "fps:60", "vcodec:h264", "br"],
            "js_runtimes": {"node": {}},
            "merge_output_format": "mp4",
            "outtmpl": output_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            **_cookie_opts(),
        }
        print("Downloading 1080p YouTube video to output/raw/...")
        with yt_dlp.YoutubeDL(download_opts) as ydl:
            ydl.download([source])

        downloaded_path = config.raw_dir / f"{video_id}.mp4"
        if not downloaded_path.exists():
            raise FileNotFoundError(f"Expected downloaded video at {downloaded_path}, but file was not found.")

        return VideoMetadata(
            source_path=downloaded_path,
            title=title,
            duration_seconds=duration,
            license_type=license_type,
            source_url=source,
        )

    if source.startswith(("http://", "https://")):
        dest_path = config.raw_dir / "direct_source.mp4"
        print(f"Downloading direct authorized media URL to {dest_path}...")
        headers = {"User-Agent": "AIVideoAutomationBot/1.0 (https://github.com/manidhar54/ai-video-automation)"}
        with requests.get(source, headers=headers, stream=True, timeout=120) as response:
            response.raise_for_status()
            with dest_path.open("wb") as f:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

        return VideoMetadata(
            source_path=dest_path,
            title="direct_source",
            duration_seconds=0.0,
            license_type="direct-url-authorized",
            source_url=source,
        )

    raise ValueError(f"Unsupported VIDEO_SOURCE format or missing local file: {source}")
