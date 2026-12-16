"""Command line entry point.

    jp2h doctor                     show hardware + available model backends
    jp2h serve                      run the worker HTTP service (and pull loop)
    jp2h dub -i in.mp4 -o outdir    run the full pipeline locally, no backend
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from pathlib import Path

from .config import get_settings
from .hardware import capabilities, hardware_report


def _doctor() -> int:
    report = {"hardware": hardware_report(), "capabilities": capabilities()}
    print(json.dumps(report, indent=2))
    return 0


def _dub(args: argparse.Namespace) -> int:
    from .pipeline import DubbingPipeline, JobOptions  # noqa: PLC0415

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    settings = get_settings()
    input_path = Path(args.input).expanduser().resolve()
    if not input_path.exists():
        print(f"input not found: {input_path}", file=sys.stderr)
        return 2
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    options = JobOptions(
        bgm_path=str(Path(args.bgm).expanduser().resolve()) if args.bgm else "",
        casual_pronouns=not args.formal,
        colloquial=True,
        llm_rewrite=not args.no_llm,
        max_speakers=args.max_speakers,
        whisper_model=args.whisper_model or "",
        clone_reference=str(Path(args.clone_reference).expanduser().resolve()) if args.clone_reference else "",
        clone_consent=bool(args.clone_reference and args.clone_consent),
    )
    job_id = args.job_id or f"cli-{uuid.uuid4().hex[:8]}"
    pipeline = DubbingPipeline(settings)

    def progress(fraction: float, message: str, payload: dict | None = None) -> None:
        print(f"\r[{fraction * 100:5.1f}%] {message[:90]:<90}", end="", flush=True)

    result = pipeline.run(job_id, input_path, options, progress=progress)
    print()
    copies = {}
    for key, path in result.outputs.items():
        source = Path(path)
        if not source.exists():
            continue
        target = out_dir / source.name
        target.write_bytes(source.read_bytes())
        copies[key] = str(target)
    summary = {
        "job_id": result.job_id,
        "duration": result.duration,
        "speakers": result.speakers,
        "outputs": copies,
        "metrics": result.metrics,
        "segments": result.segments,
    }
    (out_dir / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps({k: summary[k] for k in ("job_id", "duration", "speakers", "outputs")}, ensure_ascii=False, indent=2))
    return 0


def _serve(args: argparse.Namespace) -> int:
    from .server import main as serve  # noqa: PLC0415

    serve()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jp2h", description="Japanese -> Hindi AI dubbing engine")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="report hardware and model backends")
    sub.add_parser("serve", help="run the worker HTTP service")

    dub = sub.add_parser("dub", help="run the pipeline locally")
    dub.add_argument("-i", "--input", required=True)
    dub.add_argument("-o", "--out", required=True)
    dub.add_argument("--bgm", default="")
    dub.add_argument("--max-speakers", type=int, default=4)
    dub.add_argument("--whisper-model", default="")
    dub.add_argument("--no-llm", action="store_true")
    dub.add_argument("--formal", action="store_true", help="keep formal आप register instead of colloquial")
    dub.add_argument("--clone-reference", default="")
    dub.add_argument("--clone-consent", action="store_true")
    dub.add_argument("--job-id", default="")

    args = parser.parse_args(argv)
    if args.command == "doctor":
        return _doctor()
    if args.command == "serve":
        return _serve(args)
    if args.command == "dub":
        return _dub(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
