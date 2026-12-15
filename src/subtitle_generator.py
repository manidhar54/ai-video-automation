from pathlib import Path
from src.highlight_detection import HighlightClip
from src.transcription import TranscriptSegment


def _format_ass_time(seconds: float) -> str:
    clamped = max(0.0, seconds)
    hours = int(clamped // 3600)
    minutes = int((clamped % 3600) // 60)
    secs = int(clamped % 60)
    centiseconds = int(round((clamped - int(clamped)) * 100))
    if centiseconds == 100:
        secs += 1
        centiseconds = 0
    return f"{hours}:{minutes:02d}:{secs:02d}.{centiseconds:02d}"


def _escape_ass_text(text: str) -> str:
    bs = chr(92)
    return text.replace(bs, bs + bs).replace("{", bs + "{").replace("}", bs + "}")


def generate_clip_subtitles(
    segments: list[TranscriptSegment],
    highlight: HighlightClip,
    clips_dir: Path,
    words_per_cue: int = 4,
) -> Path | None:
    cues: list[tuple[float, float, str]] = []

    for seg in segments:
        if seg.end <= highlight.start or seg.start >= highlight.end:
            continue

        if seg.words:
            clipped_words = [
                w for w in seg.words
                if w.end > highlight.start and w.start < highlight.end
            ]
            for idx in range(0, len(clipped_words), words_per_cue):
                chunk = clipped_words[idx : idx + words_per_cue]
                rel_start = max(0.0, chunk[0].start - highlight.start)
                rel_end = min(highlight.duration, chunk[-1].end - highlight.start)
                if rel_end <= rel_start:
                    rel_end = rel_start + 0.25
                phrase = " ".join(w.word for w in chunk).upper()
                cues.append((rel_start, rel_end, phrase))
        else:
            rel_start = max(0.0, seg.start - highlight.start)
            rel_end = min(highlight.duration, seg.end - highlight.start)
            if rel_end > rel_start:
                cues.append((rel_start, rel_end, seg.text.upper()))

    if not cues:
        return None

    ass_header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: ShortCaption,DejaVu Sans,68,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,1,0,1,5,2,2,60,60,340,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events = [
        f"Dialogue: 0,{_format_ass_time(start)},{_format_ass_time(end)},ShortCaption,,0,0,0,,{_escape_ass_text(text)}"
        for start, end, text in cues
    ]

    ass_path = clips_dir / f"clip_{highlight.clip_index:02d}.ass"
    ass_path.write_text(ass_header + "\n".join(events) + "\n", encoding="utf-8")
    return ass_path
