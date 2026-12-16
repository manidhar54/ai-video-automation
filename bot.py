import json
import os
import re
import subprocess
import requests
import time
from pathlib import Path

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

PART_SECONDS = 90
MAX_TOTAL_SECONDS = 2700  # 45 minutes = 30 sequential 90s parts
MIN_PODCAST_SECONDS = 900  # Skip pre-cut Shorts (< 15 mins)


def verify_required_secrets() -> None:
    required = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"]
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
    with HISTORY_FILE.open("a", encoding="utf-8") as fh:
        fh.write(f"{video_id}\n")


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
    QUEUE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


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
    return "@rawtalkswithvk"


def find_next_video_on_channel(
    channel_url: str, posted: set[str], cookie_args: list[str]
) -> dict | None:
    print(f"Scanning channel for full-length podcasts: {channel_url}")
    cmd = [
        "yt-dlp",
        *cookie_args,
        "--force-ipv4",
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        "25",
        channel_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        print(f"Could not fetch {channel_url}: {res.stderr.strip()}")
        return None

    data = json.loads(res.stdout)
    for entry in data.get("entries", []):
        if not entry:
            continue
        vid = entry.get("id")
        duration = float(entry.get("duration") or 0)
        entry_url = str(entry.get("url") or "")
        title = str(entry.get("title") or "Telugu Podcast")

        if not vid or vid in posted:
            continue
        if "/shorts/" in entry_url or "#shorts" in title.lower():
            continue
        if duration and duration < MIN_PODCAST_SECONDS:
            continue

        return {
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": title,
            "duration": int(duration) if duration else MAX_TOTAL_SECONDS,
            "handle": extract_channel_handle(channel_url, entry),
        }
    return None


def _fmt_hhmmss(total_sec: int) -> str:
    hrs, rem = divmod(max(0, int(total_sec)), 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def download_1080p_segment(
    video_url: str, start_sec: int, duration_sec: int, cookie_args: list[str]
) -> Path:
    dl_start = max(0, start_sec - 2)
    dl_end = start_sec + duration_sec + 3
    section_spec = f"*{_fmt_hhmmss(dl_start)}-{_fmt_hhmmss(dl_end)}"

    fmt_selector = (
        "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/"
        "bv*[height<=1080]+ba/"
        "b[height<=1080][ext=mp4]/b[ext=mp4]/b"
    )

    strategies = [
        {
            "label": f"1080p MP4 Section ({section_spec}, IPv4 + EJS)",
            "args": [
                *cookie_args,
                "--force-ipv4",
                "--remote-components",
                "ejs:github",
                "--download-sections",
                section_spec,
                "--force-keyframes-at-cuts",
                "--retries",
                "8",
                "--fragment-retries",
                "8",
                "--retry-sleep",
                "3",
                "-f",
                fmt_selector,
            ],
        },
        {
            "label": f"1080p Fallback Client ({section_spec}, tv/web)",
            "args": [
                *cookie_args,
                "--force-ipv4",
                "--remote-components",
                "ejs:github",
                "--extractor-args",
                "youtube:player_client=tv,web",
                "--download-sections",
                section_spec,
                "--force-keyframes-at-cuts",
                "--retries",
                "6",
                "--fragment-retries",
                "6",
                "--retry-sleep",
                "3",
                "-f",
                fmt_selector,
            ],
        },
    ]

    last_err = ""
    for attempt in strategies:
        for old in Path(".").glob("raw_segment.*"):
            old.unlink()

        cmd = [
            "yt-dlp",
            *attempt["args"],
            "--merge-output-format",
            "mp4",
            "-o",
            "raw_segment.%(ext)s",
            video_url,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            seg_path = Path("raw_segment.mp4")
            if not seg_path.exists():
                candidates = [
                    p
                    for p in Path(".").glob("raw_segment.*")
                    if p.suffix in {".mp4", ".mkv", ".webm"}
                ]
                if candidates:
                    seg_path = candidates[0]
            if seg_path.exists():
                probe = subprocess.run(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "stream=width,height",
                        "-of",
                        "csv=p=0:s=x",
                        str(seg_path),
                    ],
                    capture_output=True,
                    text=True,
                )
                res_str = probe.stdout.strip() or "unknown"
                print(f"Downloaded segment via {attempt['label']} | Source Res: {res_str}")
                return seg_path

        last_err = res.stderr.strip()
        if "Sign in to confirm" in last_err:
            raise RuntimeError(
                "YouTube session expired ('Sign in to confirm you're not a bot'). "
                "Refresh your YT_COOKIES secret."
            )
        print(f"Download attempt '{attempt['label']}' failed, trying next fallback...")
        time.sleep(3)

    raise RuntimeError(f"yt-dlp segment download failed after all fallbacks:\n{last_err}")


def sanitize_banner_text(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 ?!.,-]", "", text or "").upper()
    return " ".join(cleaned.split())


def split_banner_lines(headline: str, max_chars: int = 23) -> tuple[str, str]:
    clean = sanitize_banner_text(headline)
    if not clean:
        return "RAW TALKS WITH VK", "MUST WATCH MOMENT"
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

    line1 = " ".join(line1_words) or "RAW TALKS WITH VK"
    line2 = " ".join(line2_words) or "WATCH TILL THE END"
    return line1, line2


def build_sequential_90s_clips(
    title: str, duration: int, channel_handle: str = "@rawtalkswithvk"
) -> list[dict]:
    usable_duration = min(max(PART_SECONDS, int(duration)), MAX_TOTAL_SECONDS)
    total_parts = max(1, usable_duration // PART_SECONDS)
    clean_ep = re.sub(r"#\w+", "", title).strip()
    clean_ep = re.sub(r"\s+", " ", clean_ep)

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    ai_meta: list[dict] = []

    if gemini_key:
        try:
            client = genai.Client(api_key=gemini_key)
            prompt = f"""
You are a YouTube Shorts strategist for a Telugu podcast clip channel ({WATERMARK_TEXT}) sourcing from {channel_handle}.
Episode Title: "{clean_ep}"
We are slicing the first {total_parts * PART_SECONDS // 60} minutes into {total_parts} sequential 90-second parts (Part 1 to Part {total_parts}).

Generate distinct, curiosity-driven English metadata for each of the {total_parts} parts so no two titles or hooks look identical.
Return strict JSON with key "parts" containing a list of {total_parts} objects, each with:
- "part_num": integer (1 to {total_parts})
- "hook_headline": 4 to 7 punchy ALL-CAPS English words (ASCII only, no emojis) creating curiosity about this podcast topic
- "yt_title": unique SEO-friendly YouTube Shorts title under 72 chars including "Part X/{total_parts}" and ending with "#Shorts"
- "yt_description": 2 engaging sentences about the discussion + credit to {channel_handle} + #Shorts #TeluguPodcast #RawTalksWithVK
"""
            for model_name in ("gemini-2.5-flash", "gemini-2.0-flash"):
                try:
                    resp = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.7,
                        ),
                    )
                    parsed = json.loads(resp.text)
                    ai_meta = parsed.get("parts", []) if isinstance(parsed, dict) else parsed
                    if ai_meta:
                        print(f"Generated {len(ai_meta)} unique part titles/hooks with {model_name}.")
                        break
                except Exception as exc:
                    print(f"Gemini model {model_name} skipped: {exc}")
        except Exception as exc:
            print(f"Gemini metadata generation skipped ({exc}); using smart templates.")

    ai_by_part = {
        int(item.get("part_num", idx + 1)): item
        for idx, item in enumerate(ai_meta)
        if isinstance(item, dict)
    }

    clips: list[dict] = []
    for part_idx in range(1, total_parts + 1):
        start_sec = (part_idx - 1) * PART_SECONDS
        ai_item = ai_by_part.get(part_idx, {})

        hook = sanitize_banner_text(ai_item.get("hook_headline", ""))
        if not hook:
            hook = sanitize_banner_text(f"RAW TALKS WITH VK PART {part_idx}")

        raw_title = str(ai_item.get("yt_title") or "").strip()
        if not raw_title:
            short_ep = clean_ep[:46].rstrip(" -|:")
            raw_title = f"{short_ep} | Part {part_idx}/{total_parts} #Shorts"
        elif "#shorts" not in raw_title.lower():
            raw_title = f"{raw_title[:84]} #Shorts"

        desc = str(ai_item.get("yt_description") or "").strip()
        if not desc:
            desc = (
                f"{clean_ep} - Part {part_idx}/{total_parts}.\n\n"
                f"Subscribe to {WATERMARK_TEXT} for full podcast moments!\n"
                f"Source: {channel_handle}\n"
                f"#Shorts #TeluguPodcast #RawTalksWithVK #PodcastClips"
            )

        clips.append(
            {
                "part_num": part_idx,
                "total_parts": total_parts,
                "start_seconds": start_sec,
                "duration_seconds": PART_SECONDS,
                "hook_headline": hook,
                "yt_title": raw_title[:95],
                "yt_description": desc,
                "ig_caption": desc,
            }
        )

    return clips


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "")
        .replace("%", "\\%")
    )


def render_vertical_short_1080p(
    segment_path: Path,
    trim_offset: float,
    length: int,
    hook_headline: str,
    output_path: Path = Path("final_youtube.mp4"),
) -> Path:
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    font_arg = f"fontfile={font_path}:" if Path(font_path).exists() else ""

    line1, line2 = split_banner_lines(hook_headline, max_chars=23)
    esc_l1 = _escape_drawtext(line1)
    esc_l2 = _escape_drawtext(line2)
    esc_wm = _escape_drawtext(WATERMARK_TEXT)

    draw_filters = [
        f"drawtext={font_arg}text='{esc_l1}':fontcolor=#FFE600:fontsize=56:"
        "borderw=5:bordercolor=black:shadowcolor=black@0.85:shadowx=3:shadowy=3:"
        "x=(w-text_w)/2:y=235",
        f"drawtext={font_arg}text='{esc_l2}':fontcolor=white:fontsize=56:"
        "borderw=5:bordercolor=black:shadowcolor=black@0.85:shadowx=3:shadowy=3:"
        "x=(w-text_w)/2:y=310",
        f"drawtext={font_arg}text='{esc_wm}':fontcolor=white@0.92:fontsize=34:"
        "borderw=3:bordercolor=black@0.85:x=(w-text_w)/2:y=1315",
        f"drawtext={font_arg}text='  LIKE  ':fontcolor=black:fontsize=34:"
        "box=1:boxcolor=white@0.96:boxborderw=14:"
        "x=(w/2)-245:y=1520:enable='between(t,6,13)+between(t,55,63)'",
        f"drawtext={font_arg}text='  SUBSCRIBE  ':fontcolor=white:fontsize=34:"
        "box=1:boxcolor=#FF0000@0.96:boxborderw=14:"
        "x=(w/2)-25:y=1520:enable='between(t,6,13)+between(t,55,63)'",
    ]

    filter_complex = (
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
        "crop=1080:1920,boxblur=28:6[bg];"
        "[0:v]scale=1080:-2:flags=lanczos,unsharp=5:5:0.65:3:3:0.0[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,"
        + ",".join(draw_filters)
        + ",setsar=1[outv]"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{trim_offset:.2f}",
        "-i",
        str(segment_path),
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
        "-profile:v",
        "high",
        "-level",
        "4.2",
        "-preset",
        "medium",
        "-crf",
        "16",
        "-maxrate",
        "12M",
        "-bufsize",
        "24M",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    subprocess.run(cmd, check=True)
    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Rendered 1080x1920 CRF-16 Short -> {output_path} ({size_mb:.2f} MB)")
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
    print(f"SUCCESS - Published YouTube Short: https://youtube.com/shorts/{yt_id}")
    return yt_id



def upload_to_instagram_reel(video_path: Path, caption: str) -> str | None:
    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    meta_token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    if not ig_user_id or not meta_token:
        print("Instagram skipped (IG_USER_ID or META_ACCESS_TOKEN not configured).")
        return None
    base_url = "https://graph.facebook.com/v27.0"
    try:
        r1 = requests.post(f"{base_url}/{ig_user_id}/media", data={"media_type": "REELS", "upload_type": "resumable", "caption": caption[:2200], "share_to_feed": "true", "access_token": meta_token}, timeout=30).json()
        if "id" not in r1:
            print(f"Instagram container creation failed: {r1}")
            return None
        cid = r1["id"]
        uri = r1.get("uri", f"https://rupload.facebook.com/ig-api-upload/v27.0/{cid}")
        fb = video_path.read_bytes()
        r2 = requests.post(uri, headers={"Authorization": f"OAuth {meta_token}", "offset": "0", "file_size": str(len(fb)), "Content-Type": "application/octet-stream"}, data=fb, timeout=180)
        if r2.status_code >= 400:
            print(f"Instagram binary upload failed ({r2.status_code}): {r2.text}")
            return None
        status = "IN_PROGRESS"
        for _ in range(18):
            time.sleep(10)
            s = requests.get(f"{base_url}/{cid}", params={"fields": "status_code,status", "access_token": meta_token}, timeout=30).json()
            status = s.get("status_code", "")
            if status == "FINISHED":
                break
            if status in {"ERROR", "EXPIRED"}:
                print(f"Instagram processing failed: {s}")
                return None
        if status != "FINISHED":
            print(f"Instagram container timed out: {status}")
            return None
        r3 = requests.post(f"{base_url}/{ig_user_id}/media_publish", data={"creation_id": cid, "access_token": meta_token}, timeout=30).json()
        if "id" not in r3:
            print(f"Instagram publish failed: {r3}")
            return None
        print(f"SUCCESS — Published Instagram Reel (Media ID: {r3['id']})")
        return r3["id"]
    except Exception as exc:
        print(f"Instagram upload error (YouTube unaffected): {exc}")
        return None


def upload_to_facebook_reel(video_path: Path, description: str) -> str | None:
    fb_page_id = os.environ.get("FB_PAGE_ID", "").strip()
    fb_page_token = os.environ.get("FB_PAGE_TOKEN", "").strip()
    if not fb_page_id or not fb_page_token:
        print("Facebook skipped (FB_PAGE_ID or FB_PAGE_TOKEN not configured).")
        return None
    base_url = "https://graph.facebook.com/v27.0"
    try:
        r1 = requests.post(f"{base_url}/{fb_page_id}/video_reels", data={"upload_phase": "start", "access_token": fb_page_token}, timeout=30).json()
        if "video_id" not in r1:
            print(f"Facebook Reel start failed: {r1}")
            return None
        vid = r1["video_id"]
        uri = r1.get("upload_url", f"https://rupload.facebook.com/video-upload/v27.0/{vid}")
        fb = video_path.read_bytes()
        r2 = requests.post(uri, headers={"Authorization": f"OAuth {fb_page_token}", "offset": "0", "file_size": str(len(fb)), "Content-Type": "application/octet-stream"}, data=fb, timeout=180)
        if r2.status_code >= 400:
            print(f"Facebook binary upload failed ({r2.status_code}): {r2.text}")
            return None
        r3 = requests.post(f"{base_url}/{fb_page_id}/video_reels", data={"access_token": fb_page_token, "video_id": vid, "upload_phase": "finish", "video_state": "PUBLISHED", "description": description[:2200]}, timeout=30).json()
        if not r3.get("success"):
            print(f"Facebook Reel finish failed: {r3}")
            return None
        print(f"SUCCESS — Published Facebook Page Reel (Video ID: {vid})")
        return vid
    except Exception as exc:
        print(f"Facebook upload error (YouTube unaffected): {exc}")
        return None


def main() -> None:
    try:
        print("[1/4] Verifying secrets, sources, and rotation state...")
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

        for step in range(num_sources):
            idx = (start_idx + step) % num_sources
            channel_url = sources[idx]
            existing = active_map.get(channel_url)

            if existing and existing.get("remaining_clips"):
                channel_bundle = existing
                chosen_idx = idx
                chosen_channel = channel_url
                print(
                    f"[2/4] Continuing queued podcast: {existing['title']} "
                    f"({len(existing['remaining_clips'])} parts remaining)"
                )
                break

            target = find_next_video_on_channel(channel_url, posted, cookie_args)
            if not target:
                continue

            handle = target.get("handle") or extract_channel_handle(channel_url)
            planned_clips = build_sequential_90s_clips(
                target["title"], target["duration"], handle
            )
            channel_bundle = {
                "video_id": target["id"],
                "url": target["url"],
                "title": target["title"],
                "channel_handle": handle,
                "total_parts": len(planned_clips),
                "remaining_clips": planned_clips,
            }
            chosen_idx = idx
            chosen_channel = channel_url
            print(
                f"[2/4] Selected new full podcast: {target['title']} -> "
                f"queued {len(planned_clips)} sequential 90s parts"
            )
            break

        if not channel_bundle or chosen_channel is None or chosen_idx is None:
            print("No unprocessed full-length podcast episodes available right now.")
            return

        next_clip = channel_bundle["remaining_clips"].pop(0)
        clip_num = next_clip.get("part_num", 1)
        total_clips = channel_bundle.get("total_parts", clip_num)
        start_sec = int(next_clip["start_seconds"])
        length_sec = int(next_clip.get("duration_seconds", PART_SECONDS))

        print(
            f"[3/4] Downloading 1080p slice for Part {clip_num}/{total_clips} "
            f"({start_sec}s to {start_sec + length_sec}s)..."
        )
        segment_path = download_1080p_segment(
            channel_bundle["url"], start_sec, length_sec, cookie_args
        )
        trim_offset = 2.0 if start_sec >= 2 else float(start_sec)

        print(f"[4/4] Rendering & publishing Part {clip_num}/{total_clips} to YouTube Shorts...")
        yt_video = render_vertical_short_1080p(
            segment_path=segment_path,
            trim_offset=trim_offset,
            length=length_sec,
            hook_headline=next_clip.get("hook_headline", ""),
            output_path=Path("final_youtube.mp4"),
        )
        try:
            upload_to_youtube(yt_video, next_clip["yt_title"], next_clip["yt_description"])
        except Exception as yt_exc:
            print(f"YouTube upload skipped/failed (IG & FB will still run): {yt_exc}")
        if "rawtalkswithvk" in str(chosen_channel).lower() or "rawtalkswithvk" in str(channel_bundle.get("channel_handle", "")).lower():
            print("Skipping Instagram & Facebook for Vamshi channel (@rawtalkswithvk).")
        else:
            upload_to_instagram_reel(yt_video, next_clip["yt_description"])
            upload_to_facebook_reel(yt_video, next_clip["yt_description"])

        if channel_bundle["remaining_clips"]:
            active_map[chosen_channel] = channel_bundle
            state["turn_index"] = (chosen_idx + 1) % num_sources
        else:
            active_map.pop(chosen_channel, None)
            save_history(channel_bundle["video_id"])
            state["turn_index"] = (chosen_idx + 1) % num_sources

        save_queue_state(state)
    finally:
        if COOKIES_FILE.exists():
            COOKIES_FILE.unlink()


if __name__ == "__main__":
    main()