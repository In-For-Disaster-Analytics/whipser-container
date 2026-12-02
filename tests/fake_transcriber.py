#!/usr/bin/env python3
"""Stand-in for insanely-fast-whisper in tests: writes ten distinct words per second of audio.

FAKE_REPEAT=1 repeats one phrase instead (a garbled transcript); FAKE_FAIL=1 exits with an error.
"""
import argparse, json, os, sys, wave

ap = argparse.ArgumentParser()
ap.add_argument("--file-name"); ap.add_argument("--transcript-path")
ap.add_argument("--model-name"); ap.add_argument("--batch-size"); ap.add_argument("--timestamp")
ap.add_argument("--language")
a = ap.parse_args()
if os.environ.get("FAKE_FAIL"):
    sys.exit("CUDA out of memory")
with wave.open(a.file_name) as w:
    assert w.getframerate() == 16000 and w.getnchannels() == 1
    n = int(w.getnframes() / 16000 * 10)
words = ["again and again and again"] * (n // 5) if os.environ.get("FAKE_REPEAT") else [f"w{i}" for i in range(n)]
text = " ".join(words)
json.dump({"speakers": [], "chunks": [{"timestamp": [0, 1], "text": text}], "text": text}, open(a.transcript_path, "w"))
