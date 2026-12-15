from pathlib import Path
import re
import subprocess
import textwrap

from src.highlight_detection import HighlightClip
from src.video_clipper import _detect_video_encoder


def _escape_drawtext(text: str) -> str:
    clean = re.sub(r"[^ -~]", "", text).strip()
    clean = clean.replace("\", "\\").replace(":", "\:").replace("'", "").replace("%", "\%")
    return clean


def _split_two_line_hook(hook_title: str) -> tuple[str, str]:
    clean = re.sub(r"[^ -~]", "", hook_title).upper().strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        clean = "RAW TALKS WITH VK"
    words = clean.split()
    if len(words) <= 3:
        return clean, "MUST WATCH PODCAST"
    wrapped = textwrap.wrap(clean, width=23)
    line1 = wrapped[0][:26]
    line2 = wrapped[1][:26] if len(wrapped) > 1 else "UNTOLD TRUTH"
    return line1, line2


def render_vertical_short(
    raw_clip_path: Path,
    subtitle_path: Path | None,
    highlight: HighlightClip,
    final_dir: Path,
) -> Path:
    final_output = final_dir / f"short_{highlight.clip_index:02d}.mp4"
    v_codec = _detect_video_encoder()

    line1, line2 = _split_two_line_hook(highlight.hook_title)
    esc_l1 = _escape_drawtext(line1)
    esc_l2 = _escape_drawtext(line2)
    esc_handle = _escape_drawtext("@FlashCutTV")
    esc_popup1 = _escape_drawtext("LIKE  |  SUBSCRIBE @FlashCutTV")
    esc_popup2 = _escape_drawtext("SUBSCRIBE FOR NEXT PART")

    font_opt = "fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
    if not Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf").exists():
        font_opt = ""

    # 1080x1920 vertical canvas:
    # - Top hook (y=245 yellow, y=315 white)
    # - Center 16:9 zoomed & sharpened video (y=656)
    # - Permanent @FlashCutTV watermark below frame (y=1315)
    # - Timed Like & Subscribe popups (6s-13s and 55s-63s) at y=1410
    filter_complex = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=22:6,eq=brightness=-0.08[bg_blur];"
        "[fg]scale=1350:-2:flags=lanczos,crop=1080:ih:(iw-1080)/2:0,unsharp=5:5:0.8:3:3:0.4[fg_scaled];"
        "[bg_blur][fg_scaled]overlay=(W-w)/2:(H-h)/2[composed];"
        f"[composed]drawtext={font_opt}text='{esc_l1}':fontcolor=#FFE600:fontsize=56:borderw=4:bordercolor=black:shadowx=3:shadowy=3:x=(w-text_w)/2:y=245,"
        f"drawtext={font_opt}text='{esc_l2}':fontcolor=white:fontsize=56:borderw=4:bordercolor=black:shadowx=3:shadowy=3:x=(w-text_w)/2:y=315,"
        f"drawtext={font_opt}text='{esc_handle}':fontcolor=white@0.92:fontsize=36:borderw=3:bordercolor=black:x=(w-text_w)/2:y=1315,"
        f"drawtext={font_opt}text='{esc_popup1}':fontcolor=white:fontsize=30:box=1:boxcolor=#E60000@0.95:boxborderw=18:x=(w-text_w)/2:y=1410:enable='between(t,6,13)',"
        f"drawtext={font_opt}text='{esc_popup2}':fontcolor=white:fontsize=30:box=1:boxcolor=#E60000@0.95:boxborderw=18:x=(w-text_w)/2:y=1410:enable='between(t,55,63)'[outv]"
    )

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
        raise RuntimeError(f"FFmpeg vertical rendering failed for clip #{highlight.clip_index}:
{result.stderr}")
    if not final_output.exists():
        raise FileNotFoundError(f"Expected rendered vertical video at {final_output}, but file was not created.")
    return final_output
