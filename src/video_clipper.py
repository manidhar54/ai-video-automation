from pathlib import Path
import shutil
import subprocess

from src.highlight_detection import HighlightClip


def _detect_video_encoder() -> list[str]:
    probe = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    encoders = probe.stdout
    if "libx264" in encoders:
        return ["-c:v", "libx264", "-preset", "medium", "-crf", "16"]
    if "libopenh264" in encoders:
        return ["-c:v", "libopenh264", "-b:v", "10000k"]
    return ["-c:v", "mpeg4", "-q:v", "4"]


def cut_highlight_clip(
    source_video: Path,
    highlight: HighlightClip,
    clips_dir: Path,
) -> Path:
    output_clip = clips_dir / f"clip_{highlight.clip_index:02d}_raw.mp4"
    v_codec = _detect_video_encoder()

    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{highlight.start:.3f}",
        "-to",
        f"{highlight.end:.3f}",
        "-i",
        str(source_video),
        *v_codec,
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(output_clip),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg clip cutting failed for clip #{highlight.clip_index}:\n{result.stderr}")
    if not output_clip.exists():
        raise FileNotFoundError(f"Expected cut clip at {output_clip}, but file was not created.")
    return output_clip
