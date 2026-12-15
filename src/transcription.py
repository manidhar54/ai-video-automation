from dataclasses import asdict, dataclass
import json
from pathlib import Path
import subprocess
from faster_whisper import WhisperModel


@dataclass
class WordTiming:
    word: str
    start: float
    end: float


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str
    words: list[WordTiming]


def extract_audio(video_path: Path, output_dir: Path) -> Path:
    audio_path = output_dir / f"{video_path.stem}.wav"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        str(audio_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg audio extraction failed:\n{result.stderr}")
    if not audio_path.exists():
        raise FileNotFoundError(f"Expected extracted audio at {audio_path}, but file was not created.")
    return audio_path


def transcribe_audio(
    audio_path: Path,
    output_dir: Path,
    model_size: str = "base",
) -> tuple[list[TranscriptSegment], Path]:
    print(f"Loading Whisper model ({model_size}, int8 CPU)...")
    model = WhisperModel(model_size, device="cpu", compute_type="int8")

    print(f"Transcribing audio: {audio_path}...")
    raw_segments, info = model.transcribe(
        str(audio_path),
        beam_size=5,
        vad_filter=True,
        word_timestamps=True,
    )
    print(f"Detected language: {info.language} (probability: {info.language_probability:.2f})")

    segments: list[TranscriptSegment] = []
    for seg in raw_segments:
        cleaned_text = seg.text.strip()
        if not cleaned_text:
            continue
        words = [
            WordTiming(
                word=w.word.strip(),
                start=round(float(w.start), 3),
                end=round(float(w.end), 3),
            )
            for w in (seg.words or [])
            if w.word.strip()
        ]
        segments.append(
            TranscriptSegment(
                start=round(float(seg.start), 3),
                end=round(float(seg.end), 3),
                text=cleaned_text,
                words=words,
            )
        )

    transcript_path = output_dir / f"{audio_path.stem}_transcript.json"
    payload = {
        "language": info.language,
        "language_probability": round(float(info.language_probability), 4),
        "segment_count": len(segments),
        "segments": [asdict(s) for s in segments],
    }
    transcript_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved structured transcript ({len(segments)} segments) to: {transcript_path}")
    return segments, transcript_path
