import sys
from src.config import PipelineConfig
from src.video_input import fetch_authorized_video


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

        report_file = config.final_dir / "pipeline_run_summary.txt"
        report_file.write_text(
            f"Title: {video_meta.title}\n"
            f"Source: {video_meta.source_url}\n"
            f"Saved File: {video_meta.source_path}\n"
            f"License: {video_meta.license_type}\n"
            f"Duration: {video_meta.duration_seconds}s\n",
            encoding="utf-8",
        )
        print(f"Saved run summary to: {report_file}")
        print("=== Pipeline Completed Successfully ===")
    except Exception as exc:
        print(f"PIPELINE ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
