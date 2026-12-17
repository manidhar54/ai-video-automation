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
GRAPH_VERSION = "v27.0"


def verify_required_secrets() -> None:
    required = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN", "GEMINI_API_KEY"]
    missing = [key for key in required if not os.environ.get(key, "").strip()]
    if missing:
        raise RuntimeError(f"Missing GitHub Secrets: {', '.join(missing)}")


def setup_cookies_if_provided() -> list[str]:
    raw_cookies = os.environ.get("YT_COOKIES", "").strip()
    if raw_cookies:
        COOKIES_FILE.write_text(raw_cookies, encoding="utf-8")
        return ["--cookies", str(COOKIES_FILE)]
    return []


def load_history() -> set[str]:
    if not HISTORY_FILE.exists():
        return set()
    return {line.strip() for line in HISTORY_FILE.read_text(encoding="utf-8").splitlines() if line.strip()}


def save_history(video_id: str) -> None:
    if video_id in load_history():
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


def find_next_video_on_channel(channel_url: str, posted: set[str], cookie_args: list[str]) -> dict | None:
    print(f"Scanning channel: {channel_url}")
    cmd = ["yt-dlp", *cookie_args, "--flat-playlist", "--dump-single-json", "--playlist-end", "10", channel_url]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        print(f"Could not fetch {channel_url}: {res.stderr.strip()}")
        return None
    data = json.loads(res.stdout)
    for entry in data.get("entries", []):
        vid = entry.get("id")
        duration = entry.get("duration") or 0
        if not vid or vid in posted or (duration and duration < 60):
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
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)]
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
    cues, current_sec, last_text = [], 0, ""
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("WEBVTT", "Kind:", "Language:")):
            continue
        match = time_pattern.match(stripped)
        if match:
            current_sec = int(match.group(1) or 0) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
            continue
        clean = re.sub(r"<[^>]+>", "", stripped).strip()
        if clean and clean != last_text:
            last_text = clean
            cues.append((current_sec, clean))
    if len(cues) > 900:
        step = len(cues) / 900
        cues = [cues[int(i * step)] for i in range(900)]
    return "\n".join(f"[{sec // 60:02d}:{sec % 60:02d}] {txt}" for sec, txt in cues)


def download_video(video_url: str, cookie_args: list[str], playlist_dur: int) -> tuple[Path, int]:
    strategies = [
        {
            "label": "TV / Web Embedded + Cookies",
            "args": [*cookie_args, "--force-ipv4", "--extractor-args", "youtube:player_client=tv,web_embedded", "--retries", "5", "--fragment-retries", "5", "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b"],
        },
        {
            "label": "Android VR (no cookies)",
            "args": ["--force-ipv4", "--extractor-args", "youtube:player_client=android_vr", "--retries", "5", "--fragment-retries", "5", "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[ext=mp4]/b"],
        },
        {
            "label": "iOS / MWeb + Cookies",
            "args": [*cookie_args, "--force-ipv4", "--extractor-args", "youtube:player_client=ios,mweb", "--retries", "5", "-f", "18/b[ext=mp4]/b"],
        },
        {
            "label": "Default + EJS + Cookies",
            "args": [*cookie_args, "--force-ipv4", "--remote-components", "ejs:github", "--retries", "5", "-f", "18/b[ext=mp4]/b"],
        },
    ]
    last_err = ""
    for attempt in strategies:
        for old in Path(".").glob("raw_source.*"):
            old.unlink()
        print(f"Trying download strategy: {attempt['label']}")
        res = subprocess.run(
            ["yt-dlp", *attempt["args"], "--merge-output-format", "mp4", "-o", "raw_source.%(ext)s", video_url],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            video_path = Path("raw_source.mp4")
            if not video_path.exists():
                files = [p for p in Path(".").glob("raw_source.*") if p.suffix in {".mp4", ".mkv", ".webm"}]
                if files:
                    video_path = files[0]
            if video_path.exists():
                true_dur = get_video_duration_seconds(video_path, playlist_dur)
                print(f"Downloaded via {attempt['label']} ({true_dur}s)")
                return video_path, true_dur
        last_err = res.stderr.strip()
        print(f"Strategy '{attempt['label']}' failed: {last_err.splitlines()[-1] if last_err else 'unknown error'}")
        time.sleep(3)
    raise RuntimeError(f"All yt-dlp strategies failed:\n{last_err}")


def fetch_subs(video_url: str, cookie_args: list[str]) -> str:
    subprocess.run(["yt-dlp", *cookie_args, "--skip-download", "--write-auto-subs", "--write-subs", "--sub-langs", "en,hi", "--sub-format", "vtt", "-o", "raw_source.%(ext)s", video_url], capture_output=True, text=True)
    for vtt_file in sorted(Path(".").glob("raw_source*.vtt")):
        transcript = parse_vtt_across_full_video(vtt_file)
        if transcript:
            return transcript
    return ""


def extract_lightweight_audio(video_path: Path) -> Path | None:
    audio_path = Path("preview_audio.mp3")
    if audio_path.exists():
        audio_path.unlink()
    res = subprocess.run(["ffmpeg", "-y", "-i", str(video_path), "-t", "7200", "-vn", "-ac", "1", "-ar", "8000", "-b:a", "16k", str(audio_path)], capture_output=True, text=True)
    return audio_path if res.returncode == 0 and audio_path.exists() else None


def sanitize_banner_text(text: str) -> str:
    return " ".join(re.sub(r"[^A-Za-z0-9 ?!.,-]", "", text or "").upper().split())


def split_banner_lines(headline: str, max_chars: int = 24) -> tuple[str, str]:
    clean = sanitize_banner_text(headline)
    if not clean:
        return "WATCH TILL THE END", ""
    l1, l2 = [], []
    for w in clean.split():
        if len(" ".join(l1 + [w])) <= max_chars and not l2:
            l1.append(w)
        elif len(" ".join(l2 + [w])) <= max_chars:
            l2.append(w)
        else:
            break
    return " ".join(l1), " ".join(l2)


def strip_part_markers(text: str) -> str:
    cleaned = re.sub(r"\bpart\s*\d+(?:\s*/\s*\d+)?\s*[:\-—|]?\s*", "", text or "", flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip(" -—|:")


def format_standalone_clips(clips: list[dict], base_title: str, channel_handle: str = "") -> list[dict]:
    creator_name = channel_handle.lstrip("@")
    creator_tag = f"#{creator_name}" if creator_name else ""
    for idx, clip in enumerate(clips, start=1):
        clip["part_num"] = idx
        clip["posted_platforms"] = {"youtube": False, "instagram": False, "facebook": False}
        hook = sanitize_banner_text(strip_part_markers(clip.get("hook_headline", "")))
        clip["hook_headline"] = hook or sanitize_banner_text(f"{creator_name} {base_title}"[:42])
        raw_yt = strip_part_markers(re.sub(r"#shorts", "", clip.get("yt_title", ""), flags=re.I))
        if not raw_yt:
            raw_yt = f"{creator_name} {base_title}".strip()[:75]
        clip["yt_title"] = f"{raw_yt[:88]} #Shorts"
        yt_desc = strip_part_markers(clip.get("yt_description", "")) or base_title
        if "@flashcuttv" not in yt_desc.lower():
            yt_desc = f"{yt_desc}\n\nSubscribe to @FlashCutTV for daily clips!"
        if channel_handle and channel_handle.lower() not in yt_desc.lower():
            yt_desc = f"{yt_desc}\nSource: {channel_handle} {creator_tag}".strip()
        clip["yt_description"] = yt_desc
        ig_cap = strip_part_markers(clip.get("ig_caption", "")) or base_title
        if "@flashcuttv09" not in ig_cap.lower():
            ig_cap = f"{ig_cap}\n\nFollow @flashcuttv09 for more!"
        if channel_handle and channel_handle.lower() not in ig_cap.lower():
            ig_cap = f"{ig_cap}\nCredit: {channel_handle} {creator_tag}".strip()
        clip["ig_caption"] = ig_cap
    return clips


def plan_dynamic_clips_with_gemini(title: str, duration: int, transcript: str, video_path: Path, channel_handle: str = "") -> list[dict]:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())
    max_dur = max(60, int(duration))
    duration_mins = round(max_dur / 60, 1)
    creator_name = channel_handle.lstrip("@") or "the creator"
    uploaded_audio = None
    audio_path = extract_lightweight_audio(video_path) if not transcript else None
    if audio_path:
        try:
            uploaded_audio = client.files.upload(file=str(audio_path))
        except Exception as exc:
            print(f"Audio upload skipped: {exc}")

    prompt = f"""Analyze this video (0s to {max_dur}s, {duration_mins} mins) and extract standalone viral clips (25 to 55 seconds each, non-overlapping, start_seconds + duration_seconds <= {max_dur}).
No part numbers in titles or captions.
Source: {channel_handle} | Title: {title}
Transcript:
{transcript if transcript else "(Use full attached audio track.)"}
Return strict JSON {{"clips": [{{"start_seconds": int, "duration_seconds": int, "hook_headline": "3-6 ALL CAPS WORDS", "yt_title": "under 75 chars #Shorts", "yt_description": "hook + credit + hashtags", "ig_caption": "hook + credit + hashtags"}}]}}"""

    contents = [uploaded_audio, prompt] if uploaded_audio else prompt
    try:
        for attempt in range(1, 4):
            try:
                res = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=contents,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.6),
                )
                payload = json.loads(res.text)
                raw_clips = payload.get("clips", []) if isinstance(payload, dict) else payload
                cleaned, last_end = [], 0
                for item in raw_clips:
                    clen = min(55, max(25, int(item.get("duration_seconds", 40))))
                    start = max(last_end, int(item.get("start_seconds", last_end)))
                    if start + clen > max_dur:
                        start = max(0, max_dur - clen)
                    if start < last_end and cleaned:
                        continue
                    last_end = start + clen + 2
                    cleaned.append({"start_seconds": start, "duration_seconds": clen, "hook_headline": item.get("hook_headline", ""), "yt_title": item.get("yt_title", ""), "yt_description": item.get("yt_description", ""), "ig_caption": item.get("ig_caption", "")})
                if cleaned:
                    print(f"Gemini (gemini-3.5-flash-lite) planned {len(cleaned)} clips.")
                    return format_standalone_clips(cleaned, title, channel_handle)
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

    count = max(1, max_dur // 480)
    span = max(60, max_dur - 45)
    fb = [{"start_seconds": 0 if i == 0 else int((i / count) * span), "duration_seconds": min(45, max_dur), "hook_headline": f"{creator_name} VIRAL MOMENT", "yt_title": "", "yt_description": f"{title}\n\n#Shorts #Clips", "ig_caption": f"{title}\n\n#reels #viral #clips"} for i in range(count)]
    return format_standalone_clips(fb, title, channel_handle)


def _format_srt_timestamp(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def generate_clip_srt(input_path: Path, start: int, length: int) -> Path | None:
    clip_wav, srt_path = Path("clip_audio.wav"), Path("clip_subs.srt")
    for f in (clip_wav, srt_path):
        if f.exists():
            f.unlink()
    try:
        from faster_whisper import WhisperModel
        subprocess.run(["ffmpeg", "-y", "-ss", str(start), "-i", str(input_path), "-t", str(length), "-vn", "-ac", "1", "-ar", "16000", str(clip_wav)], capture_output=True, check=True)
        model = WhisperModel("base", device="cpu", compute_type="int8")
        segments, _ = model.transcribe(str(clip_wav), word_timestamps=True, vad_filter=True)
        words = []
        for seg in segments:
            if getattr(seg, "words", None):
                for w in seg.words:
                    cw = re.sub(r"[^A-Za-z0-9'?!.,-]", "", w.word or "").strip()
                    if cw:
                        words.append((float(w.start), float(w.end), cw))
        if not words:
            return None
        entries = [
            f"{idx}\n{_format_srt_timestamp(words[i][0])} --> {_format_srt_timestamp(max(words[i][0] + 0.35, words[min(i+3, len(words)-1)][1]))}\n{' '.join(x[2] for x in words[i:i+4]).upper()}\n"
            for idx, i in enumerate(range(0, len(words), 4), start=1)
        ]
        srt_path.write_text("\n".join(entries), encoding="utf-8")
        return srt_path
    except Exception as exc:
        print(f"Captions skipped: {exc}")
        return None
    finally:
        if clip_wav.exists():
            clip_wav.unlink()


def render_vertical_short_with_watermark(input_path: Path, start: int, length: int, hook_headline: str, cta_text: str, output_path: Path, srt_path: Path | None = None) -> Path:
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    font_arg = f"fontfile={font_path}:" if Path(font_path).exists() else ""
    l1, l2 = split_banner_lines(hook_headline)
    safe_cta = sanitize_banner_text(cta_text) or "LIKE, SHARE AND SUBSCRIBE"
    filters = [f"drawtext={font_arg}text='{l1}':fontcolor=yellow:fontsize=50:borderw=4:bordercolor=black:x=(w-text_w)/2:y=280"]
    if l2:
        filters.append(f"drawtext={font_arg}text='{l2}':fontcolor=white:fontsize=50:borderw=4:bordercolor=black:x=(w-text_w)/2:y=350")
    if srt_path and srt_path.exists():
        filters.append(f"subtitles={srt_path.name}:original_size=1080x1920:force_style='FontName=DejaVu Sans,FontSize=54,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=1,Outline=4,Shadow=1,Alignment=2,MarginV=500'")
    filters.append(f"drawtext={font_arg}text='{safe_cta}':fontcolor=yellow:fontsize=36:box=1:boxcolor=black@0.65:boxborderw=14:borderw=2:bordercolor=black:x=(w-text_w)/2:y=1510")
    filters.append(f"drawtext={font_arg}text='{WATERMARK_TEXT}':fontcolor=white@0.90:fontsize=32:borderw=2:bordercolor=black@0.75:x=(w-text_w)/2:y=1580")
    fc = "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];[0:v]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2," + ",".join(filters) + "[outv]"
    subprocess.run(["ffmpeg", "-y", "-ss", str(start), "-i", str(input_path), "-t", str(length), "-filter_complex", fc, "-map", "[outv]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(output_path)], check=True)
    return output_path


def upload_to_youtube(video_path: Path, title: str, description: str) -> str:
    creds = Credentials(token=None, refresh_token=os.environ["YT_REFRESH_TOKEN"].strip(), token_uri="https://oauth2.googleapis.com/token", client_id=os.environ["YT_CLIENT_ID"].strip(), client_secret=os.environ["YT_CLIENT_SECRET"].strip(), scopes=["https://www.googleapis.com/auth/youtube.upload"])
    youtube = build("youtube", "v3", credentials=creds)
    body = {"snippet": {"title": title[:95], "description": description, "categoryId": "22"}, "status": {"privacyStatus": os.environ.get("YT_PRIVACY", "public").strip() or "public", "selfDeclaredMadeForKids": False}}
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4"))
    response = None
    while response is None:
        _, response = request.next_chunk()
    yt_id = response["id"]
    print(f"SUCCESS — Published YouTube Short: https://youtube.com/shorts/{yt_id}")
    return yt_id


def publish_instagram_reel_direct(video_path: Path, caption: str) -> bool:
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    ig_token = (os.environ.get("IG_ACCESS_TOKEN") or os.environ.get("META_ACCESS_TOKEN") or "").strip()
    if not ig_user_id or not ig_token:
        print("Instagram skipped — missing IG_USER_ID or IG_ACCESS_TOKEN/META_ACCESS_TOKEN.")
        return False

    init_res = requests.post(
        f"https://graph.facebook.com/{GRAPH_VERSION}/{ig_user_id}/media",
        data={"media_type": "REELS", "upload_type": "resumable", "caption": caption, "access_token": ig_token},
        timeout=60,
    )
    if not init_res.ok:
        raise RuntimeError(f"Instagram container init failed ({init_res.status_code}): {init_res.text}")
    init_json = init_res.json()
    creation_id = init_json["id"]
    upload_uri = init_json.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}/{creation_id}"

    with video_path.open("rb") as f:
        up_res = requests.post(
            upload_uri,
            headers={
                "Authorization": f"OAuth {ig_token}",
                "offset": "0",
                "file_size": str(video_path.stat().st_size),
                "Content-Type": "application/octet-stream",
            },
            data=f,
            timeout=180,
        )
    if not up_res.ok:
        raise RuntimeError(f"Instagram binary upload failed ({up_res.status_code}): {up_res.text}")

    status_code = None
    for _ in range(30):
        time.sleep(5)
        st_res = requests.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{creation_id}",
            params={"fields": "status_code", "access_token": ig_token},
            timeout=30,
        )
        status_code = st_res.json().get("status_code")
        if status_code == "FINISHED":
            break
        if status_code == "ERROR":
            raise RuntimeError(f"Instagram processing failed: {st_res.text}")
    if status_code != "FINISHED":
        raise RuntimeError(f"Instagram processing timed out: {status_code}")

    pub_res = requests.post(
        f"https://graph.facebook.com/{GRAPH_VERSION}/{ig_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": ig_token},
        timeout=60,
    )
    if not pub_res.ok:
        raise RuntimeError(f"Instagram publish failed ({pub_res.status_code}): {pub_res.text}")
    print(f"SUCCESS — Published Instagram Reel: {pub_res.json()}")
    return True


def upload_to_facebook_reel(video_path: Path, description: str) -> bool:
    page_id = os.environ.get("FB_PAGE_ID", "").strip()
    page_token = os.environ.get("FB_PAGE_TOKEN", "").strip()
    if not page_id or not page_token:
        print("Facebook skipped — missing FB_PAGE_ID or FB_PAGE_TOKEN.")
        return False

    init_res = requests.post(f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/video_reels", data={"upload_phase": "start", "access_token": page_token}, timeout=60)
    if not init_res.ok:
        raise RuntimeError(f"Facebook reel start failed ({init_res.status_code}): {init_res.text}")
    init_json = init_res.json()
    video_id = init_json["video_id"]
    upload_url = init_json.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    with video_path.open("rb") as f:
        up_res = requests.post(upload_url, headers={"Authorization": f"OAuth {page_token}", "offset": "0", "file_size": str(video_path.stat().st_size), "Content-Type": "application/octet-stream"}, data=f, timeout=180)
    if not up_res.ok:
        raise RuntimeError(f"Facebook binary upload failed ({up_res.status_code}): {up_res.text}")
    fin_res = requests.post(f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/video_reels", data={"upload_phase": "finish", "video_id": video_id, "video_state": "PUBLISHED", "description": description, "access_token": page_token}, timeout=60)
    if not fin_res.ok:
        raise RuntimeError(f"Facebook reel finish failed ({fin_res.status_code}): {fin_res.text}")
    print(f"SUCCESS — Published Facebook Reel (video_id={video_id}): {fin_res.json()}")
    return True


def main() -> None:
    try:
        verify_required_secrets()
        cookie_args = setup_cookies_if_provided()
        posted = load_history()
        sources = get_source_urls()
        state = load_queue_state()
        num_sources = len(sources)
        start_idx = state.get("turn_index", 0) % num_sources
        active_map = state["active_by_channel"]

        chosen_idx = chosen_channel = channel_bundle = raw_video = None
        true_duration = 180

        for step in range(num_sources):
            idx = (start_idx + step) % num_sources
            channel_url = sources[idx]
            existing = active_map.get(channel_url)
            if existing and existing.get("remaining_clips"):
                candidate = existing
            else:
                target = find_next_video_on_channel(channel_url, posted, cookie_args)
                if not target:
                    continue
                candidate = {"video_id": target["id"], "url": target["url"], "title": target["title"], "channel_handle": target.get("handle") or extract_channel_handle(channel_url), "playlist_duration": target["duration"], "remaining_clips": None}
            try:
                raw_video, true_duration = download_video(candidate["url"], cookie_args, candidate.get("playlist_duration", 180))
                chosen_idx, chosen_channel, channel_bundle = idx, channel_url, candidate
                break
            except RuntimeError as exc:
                print(f"Skipping {channel_url} for now: {exc}")
                state["turn_index"] = (idx + 1) % num_sources
                save_queue_state(state)

        if not channel_bundle or raw_video is None:
            print("No downloadable videos available right now.")
            return

        handle = channel_bundle.get("channel_handle") or extract_channel_handle(chosen_channel)
        if not channel_bundle.get("remaining_clips"):
            transcript = fetch_subs(channel_bundle["url"], cookie_args)
            planned = plan_dynamic_clips_with_gemini(channel_bundle["title"], true_duration, transcript, raw_video, handle)
            channel_bundle["total_parts"] = len(planned)
            channel_bundle["remaining_clips"] = planned

        current_clip = channel_bundle["remaining_clips"][0]
        status = current_clip.setdefault("posted_platforms", {"youtube": False, "instagram": False, "facebook": False})

        srt_path = generate_clip_srt(raw_video, current_clip["start_seconds"], current_clip["duration_seconds"])

        if not status.get("youtube"):
            yt_video = render_vertical_short_with_watermark(raw_video, current_clip["start_seconds"], current_clip["duration_seconds"], current_clip.get("hook_headline", ""), "LIKE, SHARE AND SUBSCRIBE", Path("final_youtube.mp4"), srt_path)
            try:
                upload_to_youtube(yt_video, current_clip["yt_title"], current_clip["yt_description"])
                status["youtube"] = True
            except Exception as exc:
                print(f"YouTube upload skipped/failed: {exc}")

        if not status.get("instagram") or not status.get("facebook"):
            meta_video = render_vertical_short_with_watermark(raw_video, current_clip["start_seconds"], current_clip["duration_seconds"], current_clip.get("hook_headline", ""), "LIKE, SHARE AND FOLLOW", Path("final_meta.mp4"), srt_path)

            if not status.get("instagram"):
                try:
                    status["instagram"] = publish_instagram_reel_direct(meta_video, current_clip["ig_caption"])
                except Exception as exc:
                    print(f"Instagram upload failed: {exc}")

            if not status.get("facebook"):
                try:
                    status["facebook"] = upload_to_facebook_reel(meta_video, current_clip["ig_caption"])
                except Exception as exc:
                    print(f"Facebook upload failed: {exc}")

        # Pop the clip only after every platform has succeeded
        if all(status.get(p) for p in ("youtube", "instagram", "facebook")):
            channel_bundle["remaining_clips"].pop(0)
            if channel_bundle["remaining_clips"]:
                active_map[chosen_channel] = channel_bundle
            else:
                active_map.pop(chosen_channel, None)
                save_history(channel_bundle["video_id"])
            state["turn_index"] = (chosen_idx + 1) % num_sources
        else:
            active_map[chosen_channel] = channel_bundle
            state["turn_index"] = chosen_idx
            print(f"Clip kept in queue to retry failed platforms only: {status}")

        save_queue_state(state)
    finally:
        if COOKIES_FILE.exists():
            COOKIES_FILE.unlink()


if __name__ == "__main__":
    main()
