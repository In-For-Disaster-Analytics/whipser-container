#!/usr/bin/env python3
"""Transcribe every recording in a folder, one JSON transcript per recording.

Writes into the output folder:
  transcripts/<name>.json   one per recording that passed the checks (what a text analysis reads)
  excluded/<name>.json      transcripts held back as empty or likely garbled, for a person to look at
  report.json               one row per recording: status, duration, words, checks; rewritten after each file

A recording whose transcript already exists (in the output, or in --previous) is skipped, so a later
job can finish what an earlier one started. Each transcript is written atomically. A failure on one
recording is recorded and the job goes on with the next; the exit code is 0 unless nothing could run.

Speaker labels are not produced (no diarization), so no access token of any kind is needed.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

MEDIA = {".mp4", ".m4a", ".mp3", ".wav", ".ogg", ".flac", ".webm", ".mkv", ".mov", ".aac", ".opus"}
ARCHIVES = (".tar", ".tar.gz", ".tgz")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--input", required=True, help="folder of recordings, a .tar/.tgz of one, or a single recording")
    ap.add_argument("--output", required=True)
    ap.add_argument("--previous", help="folder holding transcripts/ from an earlier job, to resume")
    ap.add_argument("--model", default="openai/whisper-large-v3")
    ap.add_argument("--language", default="en", help="language code, or 'auto'")
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--time-budget-min", type=float, default=0,
                    help="stop starting new recordings after this many minutes (0 = no budget)")
    ap.add_argument("--min-words", type=int, default=50, help="fewer words than this = empty")
    ap.add_argument("--max-repeat-ratio", type=float, default=0.3,
                    help="share of repeated 5-word sequences above which a transcript is held back")
    ap.add_argument("--ffmpeg-timeout", type=int, default=1800, help="seconds allowed per audio extraction")
    ap.add_argument("--transcriber-cmd", default=os.environ.get("TRANSCRIBER_CMD", "insanely-fast-whisper"),
                    help="transcriber command (tests use a stand-in)")
    return ap.parse_args(argv)


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def find_recordings(root: Path) -> list[Path]:
    if root.is_file():  # a single recording is a folder of one
        return [root] if root.suffix.lower() in MEDIA else []
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in MEDIA
                  and not p.name.startswith("."))


def unpack_if_archive(src: Path, work: Path) -> Path:
    if src.is_file() and src.name.lower().endswith(ARCHIVES):
        dest = work / "unpacked"
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(src) as tf:
            tf.extractall(dest, filter="data")  # refuses absolute paths and links outside dest
        return dest
    return src


def probe_seconds(path: Path) -> float | None:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                              "csv=p=0", str(path)], capture_output=True, text=True, timeout=120)
        return float(out.stdout.strip())
    except (ValueError, subprocess.SubprocessError, OSError):
        return None


def extract_audio(src: Path, wav: Path, timeout: int) -> str | None:
    """16 kHz mono PCM. Returns an error message, or None on success."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(src),
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"audio extraction took longer than {timeout} s"
    if res.returncode != 0 or not wav.exists() or wav.stat().st_size <= 44:
        return "audio extraction failed: " + (res.stderr.strip().splitlines() or ["no audio stream"])[-1][:300]
    return None


def transcribe(args, wav: Path, out_json: Path, seconds: float | None) -> str | None:
    cmd = shlex.split(args.transcriber_cmd) + [
        "--file-name", str(wav), "--transcript-path", str(out_json),
        "--model-name", args.model, "--batch-size", str(args.batch_size), "--timestamp", "chunk"]
    if args.language and args.language != "auto":
        cmd += ["--language", args.language]
    limit = max(900, int((seconds or 3600) * 1.5))
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired:
        return f"transcription took longer than {limit} s"
    if res.returncode != 0 or not out_json.exists():
        lines = res.stderr.strip().splitlines() or res.stdout.strip().splitlines() or ["no output"]
        print("\n".join(lines[-40:]), file=sys.stderr, flush=True)  # full context in the job log
        return f"transcriber exited {res.returncode}: " + " | ".join(lines[-6:])[-1200:]
    return None


def transcript_text(data: dict) -> str:
    text = data.get("text")
    if isinstance(text, str) and text.strip():
        return text
    chunks = data.get("chunks") or []
    return " ".join(str(c.get("text", "")) for c in chunks if isinstance(c, dict))


def repeat_ratio(words: list[str], n: int = 5) -> float:
    grams = [" ".join(words[i:i + n]).lower() for i in range(len(words) - n + 1)]
    return 0.0 if not grams else round(1 - len(set(grams)) / len(grams), 4)


def check(text: str, seconds: float | None, args) -> dict:
    words = text.split()
    row = {"words": len(words), "repeat_ratio": repeat_ratio(words)}
    if seconds:
        row["words_per_minute"] = round(len(words) / (seconds / 60), 1)
    if len(words) < args.min_words:
        row["status"], row["reason"] = "empty", f"fewer than {args.min_words} words"
    elif row["repeat_ratio"] > args.max_repeat_ratio:
        row["status"], row["reason"] = "suspect", f"repeat ratio {row['repeat_ratio']} > {args.max_repeat_ratio}"
    else:
        row["status"] = "ok"
    return row


def main(argv=None) -> int:
    args = parse_args(argv)
    started = time.monotonic()
    out = Path(args.output)
    tdir, xdir = out / "transcripts", out / "excluded"
    tdir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="transcribe-"))
    report = {"model": args.model, "language": args.language, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "settings": {"min_words": args.min_words, "max_repeat_ratio": args.max_repeat_ratio,
                           "time_budget_min": args.time_budget_min}, "recordings": []}
    try:
        src = Path(args.input)
        if not src.exists():
            print(f"input not found: {src}", file=sys.stderr)
            return 2
        recordings = find_recordings(unpack_if_archive(src, work))
        if not recordings:
            print(f"no recordings found in {src}", file=sys.stderr)
            return 2
        if args.previous:
            for prev in Path(args.previous).rglob("transcripts/*.json"):
                if not (tdir / prev.name).exists():
                    shutil.copy2(prev, tdir / prev.name)
        for i, rec in enumerate(recordings, 1):
            name = rec.stem
            row = {"recording": rec.name}
            dest = tdir / f"{name}.json"
            if dest.exists():
                row["status"] = "already-done"
            elif args.time_budget_min and (time.monotonic() - started) / 60 > args.time_budget_min:
                row["status"], row["reason"] = "not-started", "time budget reached"
            else:
                t0 = time.monotonic()
                seconds = probe_seconds(rec)
                row["duration_s"] = round(seconds, 1) if seconds else None
                wav, raw = work / f"{i}.wav", work / f"{i}.json"
                err = extract_audio(rec, wav, args.ffmpeg_timeout) or transcribe(args, wav, raw, seconds)
                if err:
                    row["status"], row["reason"] = "failed", err
                else:
                    try:
                        data = json.loads(raw.read_text())
                    except (OSError, json.JSONDecodeError) as exc:
                        data, row["status"], row["reason"] = None, "failed", f"unreadable transcript: {exc}"
                    if data is not None:
                        row.update(check(transcript_text(data), seconds, args))
                        data.update({"source_file": rec.name, "duration_s": row.get("duration_s"),
                                     "model": args.model})
                        write_json_atomic(dest if row["status"] == "ok" else xdir / f"{name}.json", data)
                for f in (wav, raw):
                    f.unlink(missing_ok=True)
                row["seconds_taken"] = round(time.monotonic() - t0, 1)
            report["recordings"].append(row)
            print(f"[{i}/{len(recordings)}] {rec.name}: {row['status']}", flush=True)
            write_json_atomic(out / "report.json", report)
        counts: dict[str, int] = {}
        for r in report["recordings"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        report["summary"] = {"recordings": len(recordings), "by_status": counts,
                             "minutes_taken": round((time.monotonic() - started) / 60, 1)}
        write_json_atomic(out / "report.json", report)
        print(json.dumps(report["summary"]), flush=True)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
