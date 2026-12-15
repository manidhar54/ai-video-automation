from pathlib import Path
import time
import requests

from src.caption_generator import SocialMetadata
from src.config import PipelineConfig


def _refresh_youtube_token(config: PipelineConfig) -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": config.youtube_client_id,
            "client_secret": config.youtube_client_secret,
            "refresh_token": config.youtube_refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def _publish_youtube_short(video_path: Path, meta: SocialMetadata, config: PipelineConfig) -> str:
    if not (config.youtube_client_id and config.youtube_client_secret and config.youtube_refresh_token):
        return "skipped (missing YOUTUBE_CLIENT_ID / SECRET / REFRESH_TOKEN)"

    access_token = _refresh_youtube_token(config)
    init_url = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(video_path.stat().st_size),
        "X-Upload-Content-Type": "video/mp4",
    }
    body = {
        "snippet": {
            "title": meta.youtube_title,
            "description": meta.youtube_description,
            "tags": meta.youtube_tags,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    init_resp = requests.post(init_url, headers=headers, json=body, timeout=30)
    init_resp.raise_for_status()
    upload_url = init_resp.headers["Location"]

    with video_path.open("rb") as f:
        upload_resp = requests.put(
            upload_url,
            headers={"Content-Type": "video/mp4"},
            data=f,
            timeout=180,
        )
    upload_resp.raise_for_status()
    video_id = upload_resp.json().get("id", "unknown")
    return f"published (https://youtube.com/shorts/{video_id})"


def _publish_facebook_reel(video_path: Path, meta: SocialMetadata, config: PipelineConfig) -> str:
    if not (config.facebook_page_id and config.meta_access_token):
        return "skipped (missing FACEBOOK_PAGE_ID or META_ACCESS_TOKEN)"

    graph_base = f"https://graph.facebook.com/v21.0/{config.facebook_page_id}/video_reels"
    start_resp = requests.post(
        graph_base,
        data={"upload_phase": "start", "access_token": config.meta_access_token},
        timeout=30,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data["upload_url"]

    file_size = video_path.stat().st_size
    with video_path.open("rb") as f:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {config.meta_access_token}",
                "offset": "0",
                "file_size": str(file_size),
            },
            data=f,
            timeout=180,
        )
    up_resp.raise_for_status()

    fin_resp = requests.post(
        graph_base,
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": meta.facebook_description,
            "access_token": config.meta_access_token,
        },
        timeout=30,
    )
    fin_resp.raise_for_status()
    return f"published (video_id={video_id})"


def _publish_instagram_reel(video_path: Path, meta: SocialMetadata, config: PipelineConfig) -> str:
    if not (config.instagram_user_id and config.meta_access_token):
        return "skipped (missing INSTAGRAM_USER_ID or META_ACCESS_TOKEN)"
    if not config.public_video_base_url:
        return "skipped (PUBLIC_VIDEO_BASE_URL required by Instagram Graph API for HTTPS media ingestion)"

    public_mp4_url = f"{config.public_video_base_url}/{video_path.name}"
    media_endpoint = f"https://graph.facebook.com/v21.0/{config.instagram_user_id}/media"
    create_resp = requests.post(
        media_endpoint,
        data={
            "media_type": "REELS",
            "video_url": public_mp4_url,
            "caption": meta.instagram_caption,
            "share_to_feed": "true",
            "access_token": config.meta_access_token,
        },
        timeout=30,
    )
    create_resp.raise_for_status()
    creation_id = create_resp.json()["id"]

    status_url = f"https://graph.facebook.com/v21.0/{creation_id}"
    for _ in range(12):
        st = requests.get(
            status_url,
            params={"fields": "status_code", "access_token": config.meta_access_token},
            timeout=15,
        ).json()
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") == "ERROR":
            raise RuntimeError(f"Instagram Reels container processing failed: {st}")
        time.sleep(5)

    pub_resp = requests.post(
        f"https://graph.facebook.com/v21.0/{config.instagram_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": config.meta_access_token},
        timeout=30,
    )
    pub_resp.raise_for_status()
    media_id = pub_resp.json().get("id", "unknown")
    return f"published (media_id={media_id})"


def publish_short_video(
    video_path: Path,
    meta: SocialMetadata,
    config: PipelineConfig,
) -> dict[str, str]:
    if not config.enable_publish:
        return {
            "youtube_shorts": "disabled (ENABLE_PUBLISH=false)",
            "instagram_reels": "disabled (ENABLE_PUBLISH=false)",
            "facebook_reels": "disabled (ENABLE_PUBLISH=false)",
        }

    results: dict[str, str] = {}
    for platform, fn in (
        ("youtube_shorts", _publish_youtube_short),
        ("instagram_reels", _publish_instagram_reel),
        ("facebook_reels", _publish_facebook_reel),
    ):
        try:
            results[platform] = fn(video_path, meta, config)
        except Exception as exc:
            results[platform] = f"error ({exc})"
    return results
