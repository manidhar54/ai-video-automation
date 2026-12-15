from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import requests

from src.config import PipelineConfig
from src.highlight_detection import HighlightClip


@dataclass
class SocialMetadata:
    clip_index: int
    on_video_hook: str
    youtube_title: str
    youtube_description: str
    youtube_tags: list[str]
    instagram_caption: str
    facebook_description: str


def _clean_ascii(text: str) -> str:
    cleaned = re.sub(r"[^\x20-\x7E]", " ", text)
    return re.sub(r"\s+", " ", cleaned).strip(" |-:")


def generate_social_metadata(
    highlight: HighlightClip,
    source_title: str,
    config: PipelineConfig,
) -> tuple[SocialMetadata, Path]:
    clean_source = _clean_ascii(source_title) or "Raw Talks With VK Podcast"
    part_match = re.search(r"(Part\s+\d+/\d+)", source_title, re.IGNORECASE)
    part_label = part_match.group(1) if part_match else f"Part {highlight.clip_index}"

    on_video_hook = _clean_ascii(highlight.hook_title).upper()[:46] or f"PODCAST SECRETS {part_label.upper()}"
    yt_title = f"{clean_source[:78]} | {part_label} #Shorts"[:100]
    hashtag_str = "#Shorts #RawTalksWithVK #TeluguPodcast #FlashCutTV #PodcastClips"

    if config.gemini_api_key:
        try:
            prompt = (
                "Create two distinct captions for a 90-second vertical podcast clip from Raw Talks With VK.\n"
                f"Episode Title: {source_title}\n"
                f"Part: {part_label}\n\n"
                "Return ONLY valid JSON with keys:\n"
                "- on_video_hook: 4 to 7 punchy uppercase English words to burn at the top of the video (max 42 chars, no hashtags)\n"
                "- youtube_title: clickable YouTube Shorts title including the part number and #Shorts (max 92 chars, different wording from on_video_hook)\n"
                "- youtube_description: 2 short engaging lines + hashtags"
            )
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={config.gemini_api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
            resp = requests.post(url, json=payload, timeout=25)
            resp.raise_for_status()
            parsed = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
            ai_hook = _clean_ascii(str(parsed.get("on_video_hook", ""))).upper()
            if len(ai_hook) >= 6:
                on_video_hook = ai_hook[:46]
            ai_yt = str(parsed.get("youtube_title", "")).strip()
            if len(ai_yt) >= 8:
                yt_title = ai_yt[:100]
        except Exception as exc:
            print(f"Warning: Gemini dual-caption generation fallback ({exc})")

    description = (
        f"{clean_source} ({part_label})\n\n"
        f"Like & Subscribe to @FlashCutTV-09 for the next part!\n"
        f"Original Podcast: Raw Talks With VK\n\n"
        f"{hashtag_str}"
    )

    metadata = SocialMetadata(
        clip_index=highlight.clip_index,
        on_video_hook=on_video_hook,
        youtube_title=yt_title,
        youtube_description=description,
        youtube_tags=["Shorts", "RawTalksWithVK", "TeluguPodcast", "FlashCutTV", "PodcastClips"],
        instagram_caption=f"{yt_title}\n\nFollow @FlashCutTV for next parts!\n\n{hashtag_str}",
        facebook_description=f"{yt_title}\n\n{hashtag_str}",
    )

    meta_path = config.final_dir / f"short_{highlight.clip_index:02d}_metadata.json"
    meta_path.write_text(json.dumps(asdict(metadata), indent=2, ensure_ascii=False), encoding="utf-8")
    return metadata, meta_path
