import sys
from src.config import PipelineConfig
from src.video_input import fetch_authorized_video
from src.transcription import extract_audio, transcribe_audio
from src.highlight_detection import detect_highlights


def main() -> None:
    config = PipelineConfig.from_env()

    print("=== AI Video Automation Pipeline Started ===")
    print(f"Video Source    : {config.video_source}")
    print(f"Authorized      : {config.is_authorized}")
    print(f"Max Clips       : {config.max_clips}")
    print(f"Publish Enabled : {config.enable_publish}")

    try:
        video_meta = fetch_authorized_video(config)
        print(f"Source Ready    : {video_meta.source_path} ({video_meta.source_path.stat().st_size / (1024*1024):.2f} MB)")

        audio_path = extract_audio(video_meta.source_path, config.raw_dir)
        print(f"Audio Extracted : {audio_path}")

        segments, transcript_path = transcribe_audio(
            audio_path,
            config.raw_dir,
            model_size=config.whisper_model,
        )

        highlights, highlights_path = detect_highlights(
            segments,
            config,
            total_video_duration=video_meta.duration_seconds,
        )
        for h in highlights:
            print(f"  -> Clip #{h.clip_index}: [{h.start:.2f}s - {h.end:.2f}s] ({h.duration:.1f}s) | {h.hook_title}")

        report_file = config.final_dir / "pipeline_run_summary.txt"
        report_file.write_text(
            f"Title: {video_meta.title}\n"
            f"Source: {video_meta.source_url}\n"
            f"Saved File: {video_meta.source_path}\n"
            f"Audio File: {audio_path}\n"
            f"Transcript File: {transcript_path}\n"
            f"Transcript Segments: {len(segments)}\n"
            f"Highlights File: {highlights_path}\n"
            f"Selected Clips: {len(highlights)}\n",
            encoding="utf-8",
        )
        print(f"Saved run summary to: {report_file}")
        print("=== Pipeline Completed Successfully ===")
    except Exception as exc:
        print(f"PIPELINE ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
