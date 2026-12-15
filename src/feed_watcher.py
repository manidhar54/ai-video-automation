from datetime import datetime, timezone
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import requests


STATE_FILE = Path("state/processed_videos.json")
CHANNELS_FILE = Path("channels.txt")
QUEUE_FILE = Path("videos.txt")


def load_processed_ids() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return set(data.get("processed_ids", []))


def save_processed_id(video_id: str, source_url: str, title: str) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    else:
        data = {"processed_ids": [], "history": []}

    if video_id not in data["processed_ids"]:
        data["processed_ids"].append(video_id)
    data["history"].append(
        {
            "video_id": video_id,
            "source_url": source_url,
            "title": title,
            "processed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
    )
    STATE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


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


def find_next_unprocessed_source() -> tuple[str, str]:
    processed = load_processed_ids()

    # Priority 1: Explicit links queued in videos.txt
    for link in _read_lines(QUEUE_FILE):
        vid = extract_video_id(link)
        if vid not in processed:
            return link, vid

    # Priority 2: Latest uploads from authorized channel IDs in channels.txt (via YouTube RSS)
    headers = {"User-Agent": "AIVideoAutomationBot/1.0"}
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}

    for channel_id in _read_lines(CHANNELS_FILE):
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        try:
            resp = requests.get(rss_url, headers=headers, timeout=20)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            for entry in root.findall("atom:entry", ns):
                vid_el = entry.find("yt:videoId", ns)
                link_el = entry.find("atom:link", ns)
                if vid_el is not None and vid_el.text:
                    vid = vid_el.text.strip()
                    if vid not in processed:
                        href = link_el.attrib.get("href") if link_el is not None else f"https://www.youtube.com/watch?v={vid}"
                        return href, vid
        except Exception as exc:
            print(f"Warning: Could not read RSS feed for channel {channel_id}: {exc}")

    raise RuntimeError(
        "No unprocessed videos found in videos.txt or channels.txt. "
        "Add authorized YouTube URLs to videos.txt or channel IDs to channels.txt."
    )


if __name__ == "__main__":
    url, vid = find_next_unprocessed_source()
    print(f"NEXT_VIDEO_URL={url}")
    print(f"NEXT_VIDEO_ID={vid}")
