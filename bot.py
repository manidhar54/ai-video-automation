import json
import os
import re
import subprocess
import time
from pathlib import Path

import requests
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

HISTORY_FILE = Path("posted_history.txt")
QUEUE_FILE = Path("clip_queue.json")
SOURCES_FILE = Path("sources.txt")
COOKIES_FILE = Path("cookies.txt")
WATERMARK_TEXT = "@FlashCutTV"


def verify_required_secrets() -> None:
    required = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN", "GEMINI_API_KEY"]
    missing = [key for key in required if not os.environ.get(key, "").strip()]
    if missing:
        raise RuntimeError(
            f"Missing GitHub Secrets: {', '.join(missing)}. "
            "Add them in Repo Settings -> Secrets and variables -> Actions."
        )


def setup_cookies_if_provided() -> list[str]:
    raw_cookies = os.environ.get("YT_COOKIES", "").strip()
    if raw_cookies:
        COOKIES_FILE.write_text(raw_cookies, encoding="utf-8")
        return ["--cookies", str(COOKIES_FILE)]
    return []


def load_history() -> set[str]:
    if not HISTORY_FILE.exists():
        return set()
    return {
        line.strip()
        for line in HISTORY_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def save_history(video_id: str) -> None:
    posted = load_history()
    if video_id in posted:
        return
    existing = HISTORY_FILE.read_text(encoding="utf-8") if HISTORY_FILE.exists() else ""
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    HISTORY_FILE.write_text(f"{existing}{prefix}{video_id}\n", encoding="utf-8")


def load_queue_state() -> dict:
    if not QUEUE_FILE.exists():
        return {"turn_index": 0, "active_by_channel": {}}
    try:
        data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"turn_index": 0, "active_by_channel": {}}
        data.setdefault("turn_index", 0)
        data.setdefault("active_by_channel", {})
        return data
    except Exception:
        return {"turn_index": 0, "active_by_channel": {}}


def save_queue_state(state: dict) -> None:
    QUEUE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def get_source_urls() -> list[str]:
    if not SOURCES_FILE.exists():
        raise RuntimeError("sources.txt not found in repository.")
    urls = [
        line.strip()
        for line in SOURCES_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not urls:
        raise RuntimeError("sources.txt has no active channel /videos URLs.")
    return urls


def extract_channel_handle(channel_url: str, entry: dict | None = None) -> str:
    match = re.search(r"youtube\.com/(@[A-Za-z0-9_.-]+)", channel_url)
    if match:
        return match.group(1)
    if entry:
        uploader_id = str(entry.get("uploader_id") or "").strip()
        if uploader_id.startswith("@"):
            return uploader_id
        clean_name = re.sub(r"[^A-Za-z0-9_.-]", "", str(entry.get("channel") or ""))
        if clean_name:
            return f"@{clean_name}"
    return ""


def find_next_video_on_channel(
    channel_url: str, posted: set[str], cookie_args: list[str]
) -> dict | None:
    print(f"Scanning channel: {channel_url}")
    cmd = [
        "yt-dlp",
        *cookie_args,
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        "10",
        channel_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        print(f"Could not fetch {channel_url}: {res.stderr.strip()}")
        return None

    data = json.loads(res.stdout)
    for entry in data.get("entries", []):
        vid = entry.get("id")
        duration = entry.get("duration") or 0
        if not vid or vid in posted:
            continue
        if duration and duration < 60:
            continue
        return {
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": entry.get("title", "Highlight Clip"),
            "duration": duration,
            "handle": extract_channel_handle(channel_url, entry),
        }
    return None


def get_video_duration_seconds(video_path: Path, fallback: int = 180) -> int:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0 and res.stdout.strip():
        try:
            return max(30, int(float(res.stdout.strip())))
        except ValueError:
            pass
    return fallback if fallback and fallback > 0 else 180


def parse_vtt_across_full_video(vtt_path: Path) -> str:
    raw_text = vtt_path.read_text(encoding="utf-8", errors="ignore")
    time_pattern = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})\.\d+\s*-->")

    cues: list[tuple[int, str]] = []
    current_sec = 0
    last_text = ""

    for line in raw_text.splitlines():
        stripped = line.strip()
        if (
            not stripped
            or stripped.startswith("WEBVTT")
            or stripped.startswith("Kind:")
            or stripped.startswith("Language:")
        ):
            continue

        match = time_pattern.match(stripped)
        if match:
            hours = int(match.group(1) or 0)
            minutes = int(match.group(2))
            seconds = int(match.group(3))
            current_sec = hours * 3600 + minutes * 60 + seconds
            continue

        clean = re.sub(r"<[^>]+>", "", stripped).strip()
        if not clean or clean == last_text:
            continue
        last_text = clean
        cues.append((current_sec, clean))

    if len(cues) > 900:
        step = len(cues) / 900
        cues = [cues[int(i * step)] for i in range(900)]

    formatted = []
    for sec, txt in cues:
        mins, rem = divmod(sec, 60)
        formatted.append(f"[{mins:02d}:{rem:02d}] {txt}")
    return "\n".join(formatted)


def download_video(video_url: str, cookie_args: list[str], playlist_dur: int) -> tuple[Path, int]:
    strategies = [
        {
            "label": "720p MP4 (IPv4 + EJS)",
            "args": [
                *cookie_args,
                "--force-ipv4",
                "--remote-components",
                "ejs:github",
                "--retries",
                "8",
                "--fragment-retries",
                "8",
                "--retry-sleep",
                "3",
                "-f",
                "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b",
            ],
        },
        {
            "label": "Fallback client (android_vr/web)",
            "args": [
                "--force-ipv4",
                "--extractor-args",
                "youtube:player_client=android_vr,web",
                "--retries",
                "6",
                "--fragment-retries",
                "6",
                "--retry-sleep",
                "3",
                "-f",
                "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b",
            ],
        },
        {
            "label": "Progressive MP4 fallback (itag 18)",
            "args": [
                *cookie_args,
                "--force-ipv4",
                "--remote-components",
                "ejs:github",
                "--retries",
                "6",
                "-f",
                "18/b[ext=mp4]/b",
            ],
        },
    ]

    last_err = ""
    for attempt in strategies:
        for old in Path(".").glob("raw_source.*"):
            old.unlink()

        video_cmd = [
            "yt-dlp",
            *attempt["args"],
            "--merge-output-format",
            "mp4",
            "-o",
            "raw_source.%(ext)s",
            video_url,
        ]
        res = subprocess.run(video_cmd, capture_output=True, text=True)
        if res.returncode == 0:
            video_path = Path("raw_source.mp4")
            if not video_path.exists():
                video_files = [
                    p
                    for p in Path(".").glob("raw_source.*")
                    if p.suffix in {".mp4", ".mkv", ".webm"}
                ]
                if video_files:
                    video_path = video_files[0]
            if video_path.exists():
                true_duration = get_video_duration_seconds(video_path, playlist_dur)
                print(
                    f"Downloaded full video via {attempt['label']} "
                    f"({true_duration}s / {true_duration // 60}m {true_duration % 60}s)"
                )
                return video_path, true_duration

        last_err = res.stderr.strip()
        if "Sign in to confirm" in last_err:
            raise RuntimeError(
                "YouTube session expired ('Sign in to confirm you're not a bot'). "
                "Refresh your YT_COOKIES secret from an incognito tab."
            )
        print(f"Download attempt '{attempt['label']}' failed, trying next fallback...")
        time.sleep(3)

    raise RuntimeError(f"yt-dlp video download error after all fallbacks:\n{last_err}")


def fetch_subs(video_url: str, cookie_args: list[str]) -> str:
    sub_cmd = [
        "yt-dlp",
        *cookie_args,
        "--skip-download",
        "--write-auto-subs",
        "--write-subs",
        "--sub-langs",
        "en,hi",
        "--sub-format",
        "vtt",
        "-o",
        "raw_source.%(ext)s",
        video_url,
    ]
    subprocess.run(sub_cmd, capture_output=True, text=True)

    for vtt_file in sorted(Path(".").glob("raw_source*.vtt")):
        transcript = parse_vtt_across_full_video(vtt_file)
        if transcript:
            return transcript

    print("Captions unavailable or rate-limited (429) — using full-video audio analysis.")
    return ""


def extract_lightweight_audio(video_path: Path) -> Path | None:
    audio_path = Path("preview_audio.mp3")
    if audio_path.exists():
        audio_path.unlink()
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-t",
        "7200",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "8000",
        "-b:a",
        "16k",
        str(audio_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return audio_path if res.returncode == 0 and audio_path.exists() else None


def sanitize_banner_text(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 ?!.,-]", "", text or "").upper()
    return " ".join(cleaned.split())


def split_banner_lines(headline: str, max_chars: int = 24) -> tuple[str, str]:
    clean = sanitize_banner_text(headline)
    if not clean:
        return "WATCH TILL THE END", ""
    words = clean.split()
    line1_words: list[str] = []
    line2_words: list[str] = []

    for word in words:
        candidate = " ".join(line1_words + [word])
        if len(candidate) <= max_chars and not line2_words:
            line1_words.append(word)
        else:
            candidate2 = " ".join(line2_words + [word])
            if len(candidate2) <= max_chars:
                line2_words.append(word)
            else:
                break

    return " ".join(line1_words), " ".join(line2_words)


def strip_part_markers(text: str) -> str:
    cleaned = re.sub(r"\bpart\s*\d+(?:\s*/\s*\d+)?\s*[:\-—|]?\s*", "", text or "", flags=re.I)
    cleaned = re.sub(
        r"subscribe\s+for\s+part\s*\d+", "LIKE, SHARE AND SUBSCRIBE", cleaned, flags=re.I
    )
    cleaned = re.sub(
        r"Subscribe to @FlashCutTV so you don't miss[^!\n]*!?",
        "Hit Like, Share & Subscribe to @FlashCutTV for daily clips!",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        r"Follow @flashcuttv09 for[^!\n]*!?",
        "Like, Share & Follow @flashcuttv09 for more!",
        cleaned,
        flags=re.I,
    )
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip(" -—|:")


def format_standalone_clips(clips: list[dict], base_title: str, channel_handle: str = "") -> list[dict]:
    creator_name = channel_handle.lstrip("@")
    creator_tag = f"#{creator_name}" if creator_name else ""

    for idx, clip in enumerate(clips, start=1):
        clip["part_num"] = idx

        hook = sanitize_banner_text(strip_part_markers(clip.get("hook_headline", "")))
        if not hook:
            hook = sanitize_banner_text(f"{creator_name} {base_title}"[:42])
        clip["hook_headline"] = hook

        clip["cta_text"] = "LIKE, SHARE AND SUBSCRIBE"

        raw_yt_title = re.sub(r"#shorts", "", clip.get("yt_title", ""), flags=re.I)
        raw_yt_title = strip_part_markers(raw_yt_title)
        if not raw_yt_title:
            prefix_name = f"{creator_name} " if creator_name else ""
            raw_yt_title = f"{prefix_name}{base_title}".strip()[:75]
        clip["yt_title"] = f"{raw_yt_title[:88]} #Shorts"

        yt_desc = strip_part_markers(clip.get("yt_description", "")) or base_title
        if "@flashcuttv" not in yt_desc.lower():
            yt_desc = f"{yt_desc}\n\nHit Like, Share & Subscribe to @FlashCutTV for daily clips!"
        if channel_handle and channel_handle.lower() not in yt_desc.lower():
            yt_desc = f"{yt_desc}\nSource: {channel_handle} {creator_tag}".strip()
        clip["yt_description"] = yt_desc

        ig_cap = strip_part_markers(clip.get("ig_caption", "")) or base_title
        if "@flashcuttv09" not in ig_cap.lower():
            ig_cap = f"{ig_cap}\n\nLike, Share & Follow @flashcuttv09 for more!"
        if channel_handle and channel_handle.lower() not in ig_cap.lower():
            ig_cap = f"{ig_cap}\nCredit: {channel_handle} {creator_tag}".strip()
        clip["ig_caption"] = ig_cap

    return clips


def plan_dynamic_clips_with_gemini(
    title: str, duration: int, transcript: str, video_path: Path, channel_handle: str = ""
) -> list[dict]:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())
    max_dur = max(60, int(duration))
    duration_mins = round(max_dur / 60, 1)
    creator_name = channel_handle.lstrip("@") or "the creator"

    uploaded_audio = None
    audio_path = None
    if not transcript:
        audio_path = extract_lightweight_audio(video_path)
        if audio_path:
            try:
                uploaded_audio = client.files.upload(file=str(audio_path))
            except Exception as exc:
                print(f"Audio upload skipped ({exc}); using timeline fallback.")

    prompt = f"""
You are a viral YouTube Shorts & Instagram Reels growth strategist. Analyze the entire video from 0 seconds to {max_dur} seconds ({duration_mins} minutes) and extract EVERY genuinely high-retention, standalone viral clip that the video's length and content naturally support, in chronological order.

DYNAMIC COUNT & VIRAL PACING RULES (NO FIXED LIMIT):
1. Let the video's actual length ({duration_mins} minutes) and topic density determine the total number of clips:
   - Short videos (1-5 mins): extract 1-2 high-impact clips.
   - Medium videos (5-20 mins): extract every distinct viral story, argument, or punchline (typically 2-5 clips).
   - Long podcasts & shows (20-120+ mins): scan the entire episode from start to finish and extract ALL standout moments, shocking revelations, debates, and funny segments (often 5-12+ clips depending on how packed the episode is).
   - Never pad with weak filler, dead air, or sponsor reads—include a clip only if it can hook a cold viewer on its own.
2. Include the opening cold-open hook at 0 seconds as the first clip when engaging, followed by the strongest moments across the rest of the timeline.
3. Match clip length to the moment type (20 to 50 seconds total, non-overlapping, start_seconds + duration_seconds <= {max_dur}):
   - Comedy roasts, savage comebacks, or shock reactions: 20 to 30 seconds (tight punchline that loops fast).
   - Business breakdowns, geopolitics, mysteries, or emotional stories: 35 to 50 seconds (complete setup + payoff).
4. DO NOT include "Part 1", "Part 2", "Part 1/5", or any part numbers anywhere in "yt_title", "yt_description", or "ig_caption".

CURIOSITY-GAP HOOK & SEO RULES:
- "hook_headline": 3 to 6 punchy English words in ALL CAPS that create a curiosity gap in the first 3 seconds (e.g., "WHY INDIAN AIRLINES GO BANKRUPT" or "HE REGRETTED SAYING THIS LIVE"). Never write generic labels like "PODCAST CLIP". No emojis.
- Front-load high-search keywords ("{creator_name}" + specific topic/story) within the first 45 characters of "yt_title", ending with #Shorts.
- Include the source creator's exact handle "{channel_handle}" (and ONLY guests who actually appear in this video) in "yt_description" and "ig_caption".

Source Channel Handle: {channel_handle or "Unknown"}
Video Title: {title}
Total Duration: {max_dur} seconds ({duration_mins} minutes)
Timestamped Transcript:
{transcript if transcript else f"(Listen to the full attached audio track from 0s to {max_dur}s and extract the opening hook plus all genuinely viral standalone moments across the entire episode.)"}

Return strict JSON with key "clips" containing a chronological list of clip objects, each with:
- "start_seconds": integer (>= 0)
- "duration_seconds": integer (20 to 50)
- "hook_headline": 3-6 word ALL-CAPS curiosity-gap banner (ASCII letters/numbers only)
- "yt_title": standalone search-optimized YouTube Shorts title under 75 chars ending with #Shorts (NO part numbers)
- "yt_description": 2-sentence curiosity hook + {channel_handle} credit + 3-5 hashtags (NO part numbers)
- "ig_caption": engaging Reels hook + {channel_handle} credit + 5 hashtags (NO part numbers)
"""

    contents = [uploaded_audio, prompt] if uploaded_audio else prompt

    try:
        for attempt in range(1, 4):
            try:
                response = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.6,
                    ),
                )
                payload = json.loads(response.text)
                raw_clips = payload.get("clips", []) if isinstance(payload, dict) else payload

                cleaned_clips = []
                last_end = 0
                for item in raw_clips:
                    clip_len = min(50, max(20, int(item.get("duration_seconds", 35))))
                    start = max(last_end, int(item.get("start_seconds", last_end)))
                    if start + clip_len > max_dur:
                        start = max(0, max_dur - clip_len)
                    if start < last_end and len(cleaned_clips) > 0:
                        continue
                    last_end = start + clip_len + 2
                    cleaned_clips.append(
                        {
                            "start_seconds": start,
                            "duration_seconds": clip_len,
                            "hook_headline": item.get("hook_headline", ""),
                            "yt_title": item.get("yt_title", ""),
                            "yt_description": item.get("yt_description", ""),
                            "ig_caption": item.get("ig_caption", ""),
                        }
                    )

                if cleaned_clips:
                    print(f"Gemini (gemini-3.5-flash-lite) planned {len(cleaned_clips)} clips.")
                    return format_standalone_clips(cleaned_clips, title, channel_handle)
            except Exception as exc:
                print(f"Gemini attempt {attempt}/3 failed: {exc}")
                if attempt < 3:
                    time.sleep(10)
    finally:
        if uploaded_audio:
            try:
                client.files.delete(name=uploaded_audio.name)
            except Exception:
                pass
        if audio_path and audio_path.exists():
            audio_path.unlink()

    fallback_count = max(1, max_dur // 480)
    fallback_clips = []
    span = max(60, max_dur - 40)
    for idx in range(fallback_count):
        start = 0 if idx == 0 else int((idx / fallback_count) * span)
        fallback_clips.append(
            {
                "start_seconds": start,
                "duration_seconds": min(38, max_dur - start),
                "hook_headline": f"{creator_name} VIRAL MOMENT",
                "yt_title": "",
                "yt_description": f"{title}\n\n#Shorts #Clips #Trending",
                "ig_caption": f"{title}\n\n#reels #viral #clips #shorts #trending",
            }
        )
    return format_standalone_clips(fallback_clips, title, channel_handle)


def _format_srt_timestamp(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def generate_clip_srt(input_path: Path, start: int, length: int) -> Path | None:
    clip_wav = Path("clip_audio.wav")
    srt_path = Path("clip_subs.srt")
    for temp_file in (clip_wav, srt_path):
        if temp_file.exists():
            temp_file.unlink()

    try:
        from faster_whisper import WhisperModel

        extract_cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(input_path),
            "-t",
            str(length),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(clip_wav),
        ]
        subprocess.run(extract_cmd, capture_output=True, check=True)

        model = WhisperModel("base", device="cpu", compute_type="int8")
        segments, _ = model.transcribe(
            str(clip_wav),
            word_timestamps=True,
            vad_filter=True,
            initial_prompt="Hinglish podcast and comedy conversation written in Roman English script.",
        )

        words_list: list[tuple[float, float, str]] = []
        for seg in segments:
            if getattr(seg, "words", None):
                for w in seg.words:
                    clean_w = re.sub(r"[^A-Za-z0-9'?!.,-]", "", w.word or "").strip()
                    if clean_w:
                        words_list.append((float(w.start), float(w.end), clean_w))
            else:
                clean_seg = re.sub(r"[^A-Za-z0-9' ?!.,-]", "", seg.text or "").strip()
                if clean_seg:
                    words_list.append((float(seg.start), float(seg.end), clean_seg))

        if not words_list:
            return None

        srt_entries: list[str] = []
        idx = 1
        chunk_size = 4
        for i in range(0, len(words_list), chunk_size):
            chunk = words_list[i : i + chunk_size]
            c_start = chunk[0][0]
            c_end = max(c_start + 0.35, chunk[-1][1])
            c_text = " ".join(item[2] for item in chunk).upper()
            srt_entries.append(
                f"{idx}\n{_format_srt_timestamp(c_start)} --> {_format_srt_timestamp(c_end)}\n{c_text}\n"
            )
            idx += 1

        srt_path.write_text("\n".join(srt_entries), encoding="utf-8")
        print(f"Generated {idx - 1} pop-up caption lines for this clip.")
        return srt_path
    except Exception as exc:
        print(f"Caption generation skipped ({exc}); rendering without captions.")
        return None
    finally:
        if clip_wav.exists():
            clip_wav.unlink()


def render_vertical_short_with_watermark(
    input_path: Path,
    start: int,
    length: int,
    hook_headline: str = "",
    cta_text: str = "LIKE, SHARE AND SUBSCRIBE",
    output_path: Path = Path("final_short.mp4"),
    srt_path: Path | None = None,
) -> Path:
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    font_arg = f"fontfile={font_path}:" if Path(font_path).exists() else ""

    line1, line2 = split_banner_lines(hook_headline)
    safe_cta = sanitize_banner_text(strip_part_markers(cta_text)) or "LIKE, SHARE AND SUBSCRIBE"

    draw_filters = [
        f"drawtext={font_arg}text='{line1}':fontcolor=yellow:fontsize=50:"
        "borderw=4:bordercolor=black:x=(w-text_w)/2:y=280"
    ]
    if line2:
        draw_filters.append(
            f"drawtext={font_arg}text='{line2}':fontcolor=white:fontsize=50:"
            "borderw=4:bordercolor=black:x=(w-text_w)/2:y=350"
        )

    if srt_path and srt_path.exists():
        sub_style = (
            "FontName=DejaVu Sans,FontSize=54,Bold=1,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=1,"
            "Outline=4,Shadow=1,Alignment=2,MarginV=500"
        )
        draw_filters.append(
            f"subtitles={srt_path.name}:original_size=1080x1920:force_style='{sub_style}'"
        )

    draw_filters.append(
        f"drawtext={font_arg}text='{safe_cta}':fontcolor=yellow:fontsize=36:"
        "box=1:boxcolor=black@0.65:boxborderw=14:"
        "borderw=2:bordercolor=black:x=(w-text_w)/2:y=1510"
    )
    draw_filters.append(
        f"drawtext={font_arg}text='{WATERMARK_TEXT}':fontcolor=white@0.90:fontsize=32:"
        "borderw=2:bordercolor=black@0.75:x=(w-text_w)/2:y=1580"
    )

    filter_complex = (
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=25:5[bg];"
        "[0:v]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2," + ",".join(draw_filters) + "[outv]"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        str(start),
        "-i",
        str(input_path),
        "-t",
        str(length),
        "-filter_complex",
        filter_complex,
        "-map",
        "[outv]",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    subprocess.run(cmd, check=True)
    return output_path


def upload_to_youtube(video_path: Path, title: str, description: str) -> str:
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"].strip(),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"].strip(),
        client_secret=os.environ["YT_CLIENT_SECRET"].strip(),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    youtube = build("youtube", "v3", credentials=creds)

    body = {
        "snippet": {
            "title": title[:95],
            "description": description,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": os.environ.get("YT_PRIVACY", "public").strip() or "public",
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = request.next_chunk()

    yt_id = response["id"]
    print(f"SUCCESS — Published YouTube Short: https://youtube.com/shorts/{yt_id}")
    return yt_id


def get_instagram_config() -> dict | None:
    ig_env = {
        "IG_USER_ID": os.environ.get("IG_USER_ID", "").strip(),
        "IG_ACCESS_TOKEN": os.environ.get("IG_ACCESS_TOKEN", "").strip(),
        "SUPABASE_URL": os.environ.get("SUPABASE_URL", "").strip().rstrip("/"),
        "SUPABASE_KEY": os.environ.get("SUPABASE_KEY", "").strip(),
    }
    missing = [k for k, v in ig_env.items() if not v]
    if missing:
        print(f"Instagram Reels skipped — missing secrets in environment: {', '.join(missing)}")
        return None
    return ig_env


def publish_instagram_reel(video_path: Path, caption: str, ig_env: dict) -> None:
    ig_user_id = ig_env["IG_USER_ID"]
    ig_token = ig_env["IG_ACCESS_TOKEN"]
    sb_url = ig_env["SUPABASE_URL"]
    sb_key = ig_env["SUPABASE_KEY"]

    object_name = f"clip_{int(time.time())}.mp4"
    upload_endpoint = f"{sb_url}/storage/v1/object/flashcuttv-temp/{object_name}"
    auth_headers = {"apikey": sb_key}
    if not sb_key.startswith("sb_secret_"):
        auth_headers["Authorization"] = f"Bearer {sb_key}"

    upload_headers = {**auth_headers, "Content-Type": "video/mp4"}

    print("Uploading clip to temporary Supabase storage for Instagram Reels...")
    with video_path.open("rb") as f:
        up_res = requests.post(upload_endpoint, headers=upload_headers, data=f, timeout=120)
    if not up_res.ok:
        raise RuntimeError(f"Supabase upload failed ({up_res.status_code}): {up_res.text}")

    public_video_url = f"{sb_url}/storage/v1/object/public/flashcuttv-temp/{object_name}"

    try:
        create_res = requests.post(
            f"https://graph.facebook.com/v27.0/{ig_user_id}/media",
            data={
                "media_type": "REELS",
                "video_url": public_video_url,
                "caption": caption,
                "access_token": ig_token,
            },
            timeout=60,
        )
        if not create_res.ok:
            raise RuntimeError(
                f"Instagram media container failed ({create_res.status_code}): {create_res.text}"
            )
        creation_id = create_res.json()["id"]

        final_status = None
        for _ in range(24):
            time.sleep(5)
            status_res = requests.get(
                f"https://graph.facebook.com/v27.0/{creation_id}",
                params={"fields": "status_code", "access_token": ig_token},
                timeout=30,
            )
            final_status = status_res.json().get("status_code")
            if final_status == "FINISHED":
                break
            if final_status == "ERROR":
                raise RuntimeError(f"Instagram container processing failed: {status_res.text}")

        if final_status != "FINISHED":
            raise RuntimeError(f"Instagram container timed out with status: {final_status}")

        pub_res = requests.post(
            f"https://graph.facebook.com/v27.0/{ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": ig_token},
            timeout=60,
        )
        if not pub_res.ok:
            raise RuntimeError(
                f"Instagram media_publish failed ({pub_res.status_code}): {pub_res.text}"
            )
        print(f"SUCCESS — Published Instagram Reel: {pub_res.json()}")
    finally:
        requests.delete(upload_endpoint, headers=auth_headers, timeout=30)


def main() -> None:
    try:
        print("[1/5] Verifying secrets, sources, and rotation state...")
        verify_required_secrets()
        cookie_args = setup_cookies_if_provided()
        posted = load_history()
        sources = get_source_urls()
        state = load_queue_state()

        num_sources = len(sources)
        start_idx = state.get("turn_index", 0) % num_sources
        active_map: dict = state["active_by_channel"]

        chosen_idx = None
        chosen_channel = None
        channel_bundle = None
        raw_video = None
        true_duration = 180

        for step in range(num_sources):
            idx = (start_idx + step) % num_sources
            channel_url = sources[idx]
            existing = active_map.get(channel_url)

            if existing and existing.get("remaining_clips"):
                candidate_bundle = existing
                print(
                    f"[2/5] Channel turn ({channel_url}) — continuing queued video: "
                    f"{existing['title']}"
                )
            else:
                target = find_next_video_on_channel(channel_url, posted, cookie_args)
                if not target:
                    continue
                candidate_bundle = {
                    "video_id": target["id"],
                    "url": target["url"],
                    "title": target["title"],
                    "channel_handle": target.get("handle") or extract_channel_handle(channel_url),
                    "playlist_duration": target["duration"],
                    "remaining_clips": None,
                }
                print(f"[2/5] Channel turn ({channel_url}) — new video: {target['title']}")

            print(f"[3/5] Downloading source video: {candidate_bundle['url']}")
            try:
                raw_video, true_duration = download_video(
                    candidate_bundle["url"],
                    cookie_args,
                    candidate_bundle.get("playlist_duration", 180),
                )
                chosen_idx = idx
                chosen_channel = channel_url
                channel_bundle = candidate_bundle
                break
            except RuntimeError as exc:
                if "Sign in to confirm" in str(exc):
                    raise
                print(
                    f"Skipping {candidate_bundle['url']} temporarily due to CDN error; "
                    "trying next channel..."
                )
                state["turn_index"] = (idx + 1) % num_sources
                save_queue_state(state)

        if not channel_bundle or chosen_channel is None or chosen_idx is None or raw_video is None:
            print("No downloadable videos available right now across sources.txt.")
            return

        channel_handle = channel_bundle.get("channel_handle") or extract_channel_handle(chosen_channel)

        if not channel_bundle.get("remaining_clips"):
            print("[4/5] Analyzing full video with Gemini to plan standalone clips...")
            transcript = fetch_subs(channel_bundle["url"], cookie_args)
            planned_clips = plan_dynamic_clips_with_gemini(
                channel_bundle["title"], true_duration, transcript, raw_video, channel_handle
            )
            channel_bundle["total_parts"] = len(planned_clips)
            channel_bundle["remaining_clips"] = planned_clips
            print(f"Planned {len(planned_clips)} standalone clips based on video length and content.")
        else:
            print("[4/5] Loaded next queued clip from clip_queue.json...")

        next_clip = channel_bundle["remaining_clips"].pop(0)
        clip_num = next_clip.get("part_num", 1)
        total_clips = channel_bundle.get("total_parts", clip_num)

        clean_yt_title = strip_part_markers(next_clip["yt_title"])
        clean_yt_desc = strip_part_markers(next_clip["yt_description"])
        clean_ig_cap = strip_part_markers(next_clip["ig_caption"])

        print(
            f"[5/5] Rendering & uploading clip {clip_num}/{total_clips} "
            f"({next_clip['start_seconds']}s to "
            f"{next_clip['start_seconds'] + next_clip['duration_seconds']}s)..."
        )
        srt_path = generate_clip_srt(
            raw_video,
            next_clip["start_seconds"],
            next_clip["duration_seconds"],
        )

        yt_video = render_vertical_short_with_watermark(
            raw_video,
            next_clip["start_seconds"],
            next_clip["duration_seconds"],
            next_clip.get("hook_headline", ""),
            "LIKE, SHARE AND SUBSCRIBE",
            output_path=Path("final_youtube.mp4"),
            srt_path=srt_path,
        )
        try:
            upload_to_youtube(yt_video, clean_yt_title, clean_yt_desc)
        except Exception as yt_exc:
            print(f"YouTube upload skipped/failed (IG will still run): {yt_exc}")

        if channel_bundle["remaining_clips"]:
            active_map[chosen_channel] = channel_bundle
            state["turn_index"] = chosen_idx
        else:
            active_map.pop(chosen_channel, None)
            save_history(channel_bundle["video_id"])
            state["turn_index"] = (chosen_idx + 1) % num_sources

        save_queue_state(state)

        ig_env = get_instagram_config()
        if ig_env:
            ig_video = render_vertical_short_with_watermark(
                raw_video,
                next_clip["start_seconds"],
                next_clip["duration_seconds"],
                next_clip.get("hook_headline", ""),
                "LIKE, SHARE AND FOLLOW",
                output_path=Path("final_instagram.mp4"),
                srt_path=srt_path,
            )
            try:
                publish_instagram_reel(ig_video, clean_ig_cap, ig_env)
            except Exception as ig_exc:
                print(f"Instagram upload failed (queue state still saved): {ig_exc}")
    finally:
        if COOKIES_FILE.exists():
            COOKIES_FILE.unlink()


if __name__ == "__main__":
    main()
