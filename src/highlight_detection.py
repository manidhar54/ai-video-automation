from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import requests

from src.config import PipelineConfig
from src.transcription import TranscriptSegment


@dataclass
class HighlightClip:
    clip_index: int
    start: float
    end: float
    duration: float
    hook_title: str
    reason: str
    transcript_text: str


HOOK_KEYWORDS = (
    "why", "how", "secret", "mistake", "truth", "never", "always",
    "stop", "best", "worst", "biggest", "most important", "here is",
    "the key", "lesson", "rule", "step", "percent", "%", "million", "billion",
)


def _build_candidate_windows(
    segments: list[TranscriptSegment],
    min_duration: float,
    max_duration: float,
) -> list[dict]:
    if not segments:
        return []

    total_span = segments[-1].end - segments[0].start
    target_share = total_span / 7.0
    effective_min = min(min_duration, max(15.0, min(total_span * 0.8, target_share * 0.85)))

    candidates: list[dict] = []
    n = len(segments)

    for i in range(n):
        start_time = segments[i].start
        collected_texts: list[str] = []
        end_time = segments[i].end

        for j in range(i, n):
            end_time = segments[j].end
            collected_texts.append(segments[j].text)
            duration = end_time - start_time

            if duration > max_duration and len(collected_texts) > 1:
                # Step back one segment so we stay <= max_duration
                end_time = segments[j - 1].end
                collected_texts.pop()
                duration = end_time - start_time
                break

            if duration >= effective_min and segments[j].text.endswith((".", "!", "?")):
                break

        duration = round(end_time - start_time, 3)
        if duration >= effective_min or (i == 0 and total_span < effective_min):
            candidates.append(
                {
                    "start": round(start_time, 3),
                    "end": round(end_time, 3),
                    "duration": duration,
                    "text": " ".join(collected_texts).strip(),
                }
            )

    return candidates


def _score_candidate(window: dict) -> float:
    text = window["text"]
    lower = text.lower()
    duration = max(window["duration"], 1.0)
    words = text.split()
    wps = len(words) / duration

    score = 0.0
    # Ideal conversational pace (~2.0 - 3.2 words/sec)
    score += min(wps * 10.0, 32.0)

    # Strong opening hook in first 120 characters
    opening = lower[:120]
    if "?" in opening:
        score += 18.0
    for kw in HOOK_KEYWORDS:
        if kw in opening:
            score += 8.0
        elif kw in lower:
            score += 3.0

    # Clean sentence ending bonus
    if text.endswith((".", "!", "?")):
        score += 10.0

    return round(score, 2)


def _select_with_gemini(
    segments: list[TranscriptSegment],
    config: PipelineConfig,
) -> list[HighlightClip]:
    formatted_lines = [
        f"[{seg.start:.2f} - {seg.end:.2f}] {seg.text}" for seg in segments
    ]
    prompt = (
        f"You are an expert short-form video editor for YouTube Shorts, Instagram Reels, and TikTok.\n"
        f"Select up to {config.max_clips} non-overlapping, high-retention highlight clips from the transcript below.\n"
        f"Each clip MUST be between {int(config.min_clip_seconds)} and {int(config.max_clip_seconds)} seconds long "
        f"(unless the entire video is shorter than {int(config.min_clip_seconds)}s), start with a strong hook, and end on a complete thought.\n"
        f"Return ONLY valid JSON as a list of objects with keys: start (float), end (float), hook_title (string), reason (string).\n\n"
        f"TRANSCRIPT:\n" + "\n".join(formatted_lines)
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={config.gemini_api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    resp = requests.post(url, json=payload, timeout=45)
    resp.raise_for_status()
    raw_text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    items = json.loads(raw_text)

    clips: list[HighlightClip] = []
    for idx, item in enumerate(items[: config.max_clips], start=1):
        start = round(float(item["start"]), 3)
        end = round(float(item["end"]), 3)
        clip_text = " ".join(
            s.text for s in segments if s.end > start and s.start < end
        ).strip()
        clips.append(
            HighlightClip(
                clip_index=idx,
                start=start,
                end=end,
                duration=round(end - start, 3),
                hook_title=str(item.get("hook_title", f"Highlight #{idx}")).strip(),
                reason=str(item.get("reason", "Selected by Gemini AI")).strip(),
                transcript_text=clip_text,
            )
        )
    return clips


def detect_highlights(
    segments: list[TranscriptSegment],
    config: PipelineConfig,
    total_video_duration: float = 0.0,
) -> tuple[list[HighlightClip], Path]:
    clips: list[HighlightClip] = []
    target_clips = max(1, config.max_clips)

    if segments and config.gemini_api_key:
        try:
            print("Running AI highlight detection via Gemini API...")
            clips = _select_with_gemini(segments, config)
        except Exception as exc:
            print(f"Warning: Gemini highlight detection failed ({exc}); falling back to heuristic scorer.")
            clips = []

    if not clips and segments:
        print("Running deterministic hook & pacing highlight detection...")
        total_span = max(0.0, segments[-1].end - segments[0].start)
        adaptive_min = min(
            config.min_clip_seconds,
            max(12.0, (total_span / target_clips) * 0.65),
        )
        candidates = _build_candidate_windows(
            segments,
            min_duration=adaptive_min,
            max_duration=config.max_clip_seconds,
        )
        ranked = sorted(candidates, key=_score_candidate, reverse=True)

        chosen: list[dict] = []
        for cand in ranked:
            overlaps = any(
                not (cand["end"] <= prev["start"] or cand["start"] >= prev["end"])
                for prev in chosen
            )
            if not overlaps:
                chosen.append(cand)
            if len(chosen) >= target_clips:
                break

        chosen.sort(key=lambda c: c["start"])
        for idx_num, cand in enumerate(chosen, start=1):
            first_sentence = re.split(r"[.!?]", cand["text"])[0].strip()
            hook_title = (first_sentence[:60] + "...") if len(first_sentence) > 60 else (first_sentence or f"Clip {idx_num}")
            clips.append(
                HighlightClip(
                    clip_index=idx_num,
                    start=cand["start"],
                    end=cand["end"],
                    duration=cand["duration"],
                    hook_title=hook_title,
                    reason=f"High hook & pacing score ({_score_candidate(cand)})",
                    transcript_text=cand["text"],
                )
            )

    # Top up remaining slots up to target_clips using evenly distributed non-overlapping scenes
    if len(clips) < target_clips and total_video_duration > 20.0:
        needed = target_clips - len(clips)
        print(f"Topping up {needed} additional non-overlapping highlight window(s) across full video duration...")
        slot_len = min(config.max_clip_seconds, max(20.0, (total_video_duration * 0.85) / target_clips))
        step = total_video_duration / target_clips
        for slot_idx in range(target_clips):
            if len(clips) >= target_clips:
                break
            start_t = round(slot_idx * step, 3)
            end_t = round(min(total_video_duration, start_t + slot_len), 3)
            if end_t - start_t < 10.0:
                continue
            overlaps = any(not (end_t <= c.start or start_t >= c.end) for c in clips)
            if not overlaps:
                slot_text = " ".join(
                    s.text.strip() for s in segments if s.end >= start_t and s.start <= end_t
                ).strip()
                first_line = re.split(r"[.!?]", slot_text)[0].strip() if slot_text else ""
                hook_title = (first_line[:60] + "...") if len(first_line) > 60 else (first_line or f"Scene Highlight {len(clips) + 1}")
                clips.append(
                    HighlightClip(
                        clip_index=len(clips) + 1,
                        start=start_t,
                        end=end_t,
                        duration=round(end_t - start_t, 3),
                        hook_title=hook_title,
                        reason="Balanced scene pacing window",
                        transcript_text=slot_text,
                    )
                )

    clips.sort(key=lambda c: c.start)
    for re_idx, c in enumerate(clips, start=1):
        c.clip_index = re_idx

    # Fallback when video has no spoken transcript segments and unknown duration
    if not clips:
        fallback_end = round(min(config.max_clip_seconds, total_video_duration if total_video_duration > 0 else 10.0), 3)
        print(f"No speech segments found; creating fallback full-range clip (0.0s -> {fallback_end}s).")
        clips.append(
            HighlightClip(
                clip_index=1,
                start=0.0,
                end=fallback_end,
                duration=fallback_end,
                hook_title="Featured Clip",
                reason="Fallback range for non-speech media",
                transcript_text="",
            )
        )

    highlights_path = config.raw_dir / "highlights.json"
    highlights_path.write_text(
        json.dumps([asdict(c) for c in clips], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"Selected {len(clips)} highlight clip(s) -> saved to {highlights_path}")
    return clips, highlights_path
