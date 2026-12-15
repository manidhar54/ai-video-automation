import os
import sys
from pathlib import Path


def main() -> None:
    video_source = os.getenv("VIDEO_SOURCE", "").strip()
    authorized = os.getenv("IS_AUTHORIZED", "false").lower() == "true"
    publish_enabled = os.getenv("ENABLE_PUBLISH", "false").lower() == "true"
    max_clips = int(os.getenv("MAX_CLIPS", "2"))

    print("=== AI Video Automation Pipeline Started ===")
    print(f"Video Source    : {video_source}")
    print(f"Authorized      : {authorized}")
    print(f"Max Clips       : {max_clips}")
    print(f"Publish Enabled : {publish_enabled}")

    if not video_source:
        print("ERROR: No video source URL or path provided.", file=sys.stderr)
        sys.exit(1)

    if not authorized:
        print(
            "ERROR: Execution halted. You must confirm ownership or license authorization.",
            file=sys.stderr,
        )
        sys.exit(1)

    final_dir = Path("output/final")
    final_dir.mkdir(parents=True, exist_ok=True)
    report_file = final_dir / "pipeline_run_summary.txt"
    report_file.write_text(
        f"Source: {video_source}\nMax Clips: {max_clips}\nPublish Enabled: {publish_enabled}\nStatus: Pipeline skeleton verified.\n",
        encoding="utf-8",
    )
    print(f"Saved run summary artifact to: {report_file}")
    print("=== Pipeline Completed Successfully ===")


if __name__ == "__main__":
    main()
