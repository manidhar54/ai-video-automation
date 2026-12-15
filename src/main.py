import json
import os
import sys
from src.config import PipelineConfig
from src.feed_watcher import extract_video_id, find_next_unprocessed_source, save_processed_id
from src.video_input import fetch_authorized_video
from src.transcription import extract_audio, transcribe_audio
from src.highlight_detection import detect_highlights
from src.video_clipper import cut_highlight_clip
from src.subtitle_generator import generate_clip_subtitles
from src.video_editor import render_vertical_short
from src.caption_generator import generate_social_metadata
from src.publisher import publish_short_video


def main() -> None:
    base_config = PipelineConfig.from_env()
    video_source = base_config.video_source
    auto_selected_id = ""

    if not video_source:
        print("No manual VIDEO_SOURCE provided; checking videos.txt and channels.txt...")
        video_source, auto_selected_id = find_next_unprocessed_source()
        os.environ["VIDEO_SOURCE"] = video_source
        os.environ["IS_AUTHORIZED"] = "true"
        base_config = PipelineConfig.from_env()

    print("=== AI Video Automation Pipeline Started ===")
    print(f"Video Source    : {base_config.video_source}")
    print(f"Authorized      : {base_config.is_authorized}")
    print(f"Max Clips       : {base_config.max_clips}")
    print(f"Publish Enabled : {base_config.enable_publish}")

    try:
        video_meta = fetch_authorized_video(base_config)
        print(f"Source Ready    : {video_meta.source_path} ({video_meta.source_path.stat().st_size / (1024*1024):.2f} MB)")

        audio_path = extract_audio(video_meta.source_path, base_config.raw_dir)
        print(f"Audio Extracted : {audio_path}")

        segments, transcript_path = transcribe_audio(
            audio_path,
            base_config.raw_dir,
            model_size=base_config.whisper_model,
        )

        highlights, highlights_path = detect_highlights(
            segments,
            base_config,
            total_video_duration=video_meta.duration_seconds,
        )

        rendered_outputs: list[dict] = []
        for h in highlights:
            print(f"  -> Processing Clip #{h.clip_index}: [{h.start:.2f}s - {h.end:.2f}s] | {h.hook_title}")
            raw_clip = cut_highlight_clip(video_meta.source_path, h, base_config.clips_dir)
            ass_file = generate_clip_subtitles(segments, h, base_config.clips_dir)
            final_video = render_vertical_short(raw_clip, ass_file, h, base_config.final_dir)
            social_meta, meta_path = generate_social_metadata(h, video_meta.title, base_config)
            publish_status = publish_short_video(final_video, social_meta, base_config)

            size_mb = final_video.stat().st_size / (1024 * 1024)
            print(f"     Rendered 9:16 Short -> {final_video} ({size_mb:.2f} MB)")
            print(f"     Metadata Saved      -> {meta_path}")
            print(f"     Publish Status      -> {publish_status}")

            rendered_outputs.append(
                {
                    "clip_index": h.clip_index,
                    "video_file": final_video.name,
                    "metadata_file": meta_path.name,
                    "size_mb": round(size_mb, 2),
                    "duration_sec": h.duration,
                    "hook_title": h.hook_title,
                    "publish_status": publish_status,
                }
            )

        manifest_file = base_config.final_dir / "pipeline_manifest.json"
        manifest_file.write_text(
            json.dumps(
                {
                    "source_title": video_meta.title,
                    "source_url": video_meta.source_url,
                    "license": video_meta.license_type,
                    "transcript_segments": len(segments),
                    "clips_generated": len(rendered_outputs),
                    "outputs": rendered_outputs,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        tracked_id = auto_selected_id or extract_video_id(base_config.video_source)
        save_processed_id(tracked_id, base_config.video_source, video_meta.title)
        print(f"Recorded processed source ID: {tracked_id}")
        print(f"Saved pipeline manifest to: {manifest_file}")
        print("=== Pipeline Completed Successfully ===")
    except Exception as exc:
        print(f"PIPELINE ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
