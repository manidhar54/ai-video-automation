import sys
from src.config import PipelineConfig
from src.video_input import fetch_authorized_video
from src.transcription import extract_audio, transcribe_audio
from src.highlight_detection import detect_highlights
from src.video_clipper import cut_highlight_clip
from src.subtitle_generator import generate_clip_subtitles
from src.video_editor import render_vertical_short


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

        rendered_outputs: list[str] = []
        for h in highlights:
            print(f"  -> Processing Clip #{h.clip_index}: [{h.start:.2f}s - {h.end:.2f}s] | {h.hook_title}")
            raw_clip = cut_highlight_clip(video_meta.source_path, h, config.clips_dir)
            ass_file = generate_clip_subtitles(segments, h, config.clips_dir)
            final_video = render_vertical_short(raw_clip, ass_file, h, config.final_dir)
            size_mb = final_video.stat().st_size / (1024 * 1024)
            print(f"     Rendered 9:16 Short -> {final_video} ({size_mb:.2f} MB)")
            rendered_outputs.append(f"{final_video.name} ({size_mb:.2f} MB) - {h.hook_title}")

        report_file = config.final_dir / "pipeline_run_summary.txt"
        report_file.write_text(
            f"Title: {video_meta.title}\n"
            f"Source: {video_meta.source_url}\n"
            f"Saved File: {video_meta.source_path}\n"
            f"Transcript Segments: {len(segments)}\n"
            f"Rendered Vertical Shorts:\n" + "\n".join(f"  - {item}" for item in rendered_outputs) + "\n",
            encoding="utf-8",
        )
        print(f"Saved run summary to: {report_file}")
        print("=== Pipeline Completed Successfully ===")
    except Exception as exc:
        print(f"PIPELINE ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
