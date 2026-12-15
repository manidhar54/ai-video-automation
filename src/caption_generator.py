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
    youtube_title: str
    youtube_description: str
    youtube_tags: list[str]
    instagram_caption: str
    facebook_description: str


def _fallback_metadata(highlight: HighlightClip, source_title: str) -> SocialMetadata:
    clean_hook = re.sub(r"\s+", " ", highlight.hook_title).strip() or source_title
    yt_title = f"{clean_hook[:85]} #Shorts"
    summary = (highlight.transcript_text[:280] + "...") if len(highlight.transcript_text) > 280 else highlight.transcript_text
    if not summary:
        summary = f"Highlight clip from {source_title}."

    tags = ["Shorts", "Highlights", "Clips", "Reels"]
    hashtag_str = "#Shorts #Reels #Highlights #ContentCreator"

    return SocialMetadata(
        clip_index=highlight.clip_index,
        youtube_title=yt_title,
        youtube_description=f"{summary}\n\nSource: {source_title}\n{hashtag_str}",
        youtube_tags=tags,
        instagram_caption=f"{clean_hook}\n\n{summary}\n\n{hashtag_str}",
        facebook_description=f"{clean_hook} — {summary}\n\n{hashtag_str}",
    )


def generate_social_metadata(
    highlight: HighlightClip,
    source_title: str,
    config: PipelineConfig,
) -> tuple[SocialMetadata, Path]:
    metadata: SocialMetadata | None = None

    if config.gemini_api_key and highlight.transcript_text:
        try:
            prompt = (
                "Generate social media publishing metadata for a vertical short-form video clip.\n"
                f"Source Title: {source_title}\n"
                f"Hook: {highlight.hook_title}\n"
                f"Transcript: {highlight.transcript_text}\n\n"
                "Return ONLY valid JSON with keys:\n"
                "- youtube_title (string, max 95 chars, include #Shorts)\n"
                "- youtube_description (string, engaging summary + 3-5 hashtags)\n"
                "- youtube_tags (list of 5-8 short keyword strings without #)\n"
                "- instagram_caption (string, punchy hook + spacing + 5-8 hashtags)\n"
                "- facebook_description (string, conversational hook + 3-5 hashtags)"
            )
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={config.gemini_api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
            resp = requests.post(url, json=payload, timeout=30)
            resp.raise_for_status()
            parsed = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
            metadata = SocialMetadata(
                clip_index=highlight.clip_index,
                youtube_title=str(parsed["youtube_title"])[:100],
                youtube_description=str(parsed["youtube_description"]),
                youtube_tags=[str(t).lstrip("#") for t in parsed.get("youtube_tags", [])],
                instagram_caption=str(parsed["instagram_caption"]),
                facebook_description=str(parsed["facebook_description"]),
            )
        except Exception as exc:
            print(f"Warning: Gemini caption generation failed ({exc}); using deterministic metadata.")

    if metadata is None:
        metadata = _fallback_metadata(highlight, source_title)

    meta_path = config.final_dir / f"short_{highlight.clip_index:02d}_metadata.json"
    meta_path.write_text(json.dumps(asdict(metadata), indent=2, ensure_ascii=False), encoding="utf-8")
    return metadata, meta_path
