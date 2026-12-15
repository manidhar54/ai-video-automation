from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import requests
import yt_dlp

STATE_FILE = Path("state/processed_videos.json")
CHANNELS_FILE = Path("channels.txt")
QUEUE_FILE = Path("videos.txt")

PART_SECONDS = 90.0
MAX_TOTAL_SECONDS = 2700.0
MIN_PODCAST_SECONDS = 900.0


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {"processed_ids": [], "in_progress": {}, "history": []}
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    data.setdefault("processed_ids", [])
    data.setdefault("in_progress", {})
    data.setdefault("history", [])
    return data


def load_processed_ids() -> set[str]:
    return set(_load_state().get("processed_ids", []))


def get_video_progress(video_id: str) -> dict:
    state = _load_state()
    return state.get("in_progress", {}).get(video_id, {"last_end_sec": 0.0, "parts_done": 0})


def save_part_progress(
    video_id: str,
    source_url: str,
    title: str,
    new_end_sec: float,
    parts_added: int,
    total_duration: float,
) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = _load_state()
    prev = data["in_progress"].get(video_id, {"last_end_sec": 0.0, "parts_done": 0})
    updated_parts = int(prev.get("parts_done", 0)) + parts_added
    target_cap = min(total_duration, MAX_TOTAL_SECONDS) if total_duration > 0 else MAX_TOTAL_SECONDS
    is_finished = (new_end_sec >= target_cap - 5.0) or (updated_parts >= int(MAX_TOTAL_SECONDS // PART_SECONDS))

    if is_finished:
        data["in_progress"].pop(video_id, None)
        if video_id not in data["processed_ids"]:
            data["processed_ids"].append(video_id)
    else:
        data["in_progress"][video_id] = {
            "source_url": source_url,
            "title": title,
            "last_end_sec": round(new_end_sec, 3),
            "parts_done": updated_parts,
            "total_duration": round(total_duration, 3),
        }

    data["history"].append(
        {
            "video_id": video_id,
            "source_url": source_url,
            "title": title,
            "parts_done": updated_parts,
            "last_end_sec": round(new_end_sec, 3),
            "finished": is_finished,
            "processed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
    )
    STATE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def save_processed_id(video_id: str, source_url: str, title: str) -> None:
    save_part_progress(video_id, source_url, title, MAX_TOTAL_SECONDS, 1, MAX_TOTAL_SECONDS)


def extract_video_id(url_or_id: str) -> str:
    match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url_or_id)
    return match.group(1) if match else url_or_id.strip()


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        cleaned = raw.split("#", 1)[0].strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _yt_opts(flat: bool = False) -> dict:
    clients = ["web"] if flat else ["tv", "web"]
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "js_runtimes": {"node": {}},
        "extractor_args": {
            "youtube": {"player_client": clients},
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
        },
    }
    if flat:
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = 40
    cookie_file = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
    if cookie_file and Path(cookie_file).is_file():
        opts["cookiefile"] = cookie_file
    return opts


def _resolve_uploads_playlist(entry: str) -> str:
    if entry.startswith("UC") and len(entry) == 24:
        return f"https://www.youtube.com/playlist?list=UU{entry[2:]}"
    m_chan = re.search(r"/channel/(UC[A-Za-z0-9_-]{22})", entry)
    if m_chan:
        return f"https://www.youtube.com/playlist?list=UU{m_chan.group(1)[2:]}"
    url = entry if entry.startswith("http") else f"https://www.youtube.com/{entry.lstrip(chr(47))}"
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    m_id = re.search(r"\"externalId\":\"(UC[A-Za-z0-9_-]{22})\"", resp.text) or re.search(r"channel_id=(UC[A-Za-z0-9_-]{22})", resp.text)
    if m_id:
        return f"https://www.youtube.com/playlist?list=UU{m_id.group(1)[2:]}"
    url = url.rstrip("/")
    return url if url.endswith("/videos") else f"{url}/videos"


def _is_full_podcast(video_url: str, flat_duration: float | None = None) -> bool:
    if flat_duration is not None and float(flat_duration) >= MIN_PODCAST_SECONDS:
        return True
    try:
        with yt_dlp.YoutubeDL(_yt_opts(flat=False)) as ydl:
            info = ydl.extract_info(video_url, download=False)
        dur = float(info.get("duration") or 0.0)
        return dur >= MIN_PODCAST_SECONDS
    except Exception as exc:
        print(f"Warning: Duration probe failed for {video_url}: {exc}")
        return False


def find_next_unprocessed_source() -> tuple[str, str]:
    state = _load_state()
    processed = set(state.get("processed_ids", []))
    in_progress = state.get("in_progress", {})

    for vid, info in in_progress.items():
        if vid not in processed:
            return info.get("source_url", f"https://www.youtube.com/watch?v={vid}"), vid

    for link in _read_lines(QUEUE_FILE):
        vid = extract_video_id(link)
        if vid not in processed:
            return link, vid

    for raw_channel in _read_lines(CHANNELS_FILE):
        try:
            playlist_url = _resolve_uploads_playlist(raw_channel)
            print(f"Scanning channel uploads: {playlist_url}")
            with yt_dlp.YoutubeDL(_yt_opts(flat=True)) as ydl:
                playlist_info = ydl.extract_info(playlist_url, download=False)
            entries = playlist_info.get("entries") or []
            for entry in entries:
                if not entry:
                    continue
                vid = (entry.get("id") or "").strip()
                entry_url = entry.get("url") or f"https://www.youtube.com/watch?v={vid}"
                title = entry.get("title") or ""
                if not vid or vid in processed or "/shorts/" in entry_url or "#shorts" in title.lower():
                    continue
                watch_url = f"https://www.youtube.com/watch?v={vid}"
                if _is_full_podcast(watch_url, entry.get("duration")):
                    print(f"Selected full podcast episode: {title} ({watch_url})")
                    return watch_url, vid
        except Exception as exc:
            print(f"Warning: Could not list uploads for {raw_channel}: {exc}")

    raise RuntimeError("No unprocessed full-length podcast episodes found in channels.txt or videos.txt.")


if __name__ == "__main__":
    url, vid = find_next_unprocessed_source()
    print(f"NEXT_VIDEO_URL={url}")
    print(f"NEXT_VIDEO_ID={vid}")
