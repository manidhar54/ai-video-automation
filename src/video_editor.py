from pathlib import Path
import subprocess

from src.highlight_detection import HighlightClip
from src.video_clipper import _detect_video_encoder


def render_vertical_short(
    raw_clip_path: Path,
    subtitle_path: Path | None,
    highlight: HighlightClip,
    final_dir: Path,
) -> Path:
    final_output = final_dir / f"short_{highlight.clip_index:02d}.mp4"
    v_codec = _detect_video_encoder()

    base_graph = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[bg_blur];"
        "[fg]scale=1350:-2:flags=lanczos,crop=1080:ih:(iw-1080)/2:0,unsharp=5:5:0.8:3:3:0.4[fg_scaled];"
        "[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2"
    )

    if subtitle_path and subtitle_path.exists():
        bs = chr(92)
        escaped_sub = str(subtitle_path).replace(bs, "/").replace(":", bs + ":")
        filter_complex = f"{base_graph}[composed];[composed]subtitles={chr(39)}{escaped_sub}{chr(39)}[outv]"
    else:
        filter_complex = f"{base_graph}[outv]"

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(raw_clip_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[outv]",
        "-map",
        "0:a?",
        *v_codec,
        "-profile:v",
        "high",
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
        "-movflags",
        "+faststart",
        str(final_output),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg vertical rendering failed for clip #{highlight.clip_index}:\n{result.stderr}")
    if not final_output.exists():
        raise FileNotFoundError(f"Expected rendered vertical video at {final_output}, but file was not created.")
    return final_output
