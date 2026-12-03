"""transcribe.py against real ffmpeg and a stand-in transcriber (no GPU, no model download)."""
import json
import re
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import transcribe  # noqa: E402

FAKE = f"{sys.executable} {Path(__file__).with_name('fake_transcriber.py')}"
pytestmark = pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode,
                                reason="needs ffmpeg")


def tone(path: Path, seconds: float, video=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    src = ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if video:
        src = ["-f", "lavfi", "-i", f"color=size=64x64:duration={seconds}"] + src + ["-shortest"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *src, str(path)], check=True)
    return path


def run(inp, out, *extra, env=None):
    old = dict(os.environ)
    os.environ.update(env or {})
    try:
        code = transcribe.main(["--input", str(inp), "--output", str(out), "--transcriber-cmd", FAKE, *extra])
    finally:
        os.environ.clear(); os.environ.update(old)
    report = json.loads((out / "report.json").read_text()) if (out / "report.json").exists() else None
    return code, report


def statuses(report):
    return {r["recording"]: r["status"] for r in report["recordings"]}


def test_folder_of_mixed_formats(tmp_path):
    src = tmp_path / "in"
    tone(src / "a.m4a", 10); tone(src / "b.mp4", 10, video=True); tone(src / "sub" / "c.mp3", 10)
    (src / "notes.txt").write_text("not media")
    code, rep = run(src, tmp_path / "out")
    assert code == 0
    assert statuses(rep) == {"a.m4a": "ok", "b.mp4": "ok", "c.mp3": "ok"}
    t = json.loads((tmp_path / "out/transcripts/b.json").read_text())
    assert t["source_file"] == "b.mp4" and len(t["text"].split()) == 100 and t["duration_s"] == pytest.approx(10, abs=0.5)
    assert rep["summary"]["by_status"] == {"ok": 3}


def test_corrupt_file_fails_alone(tmp_path):
    src = tmp_path / "in"
    tone(src / "good.m4a", 10); (src / "bad.m4a").write_bytes(b"\x00garbage" * 100)
    code, rep = run(src, tmp_path / "out")
    assert code == 0
    assert statuses(rep) == {"bad.m4a": "failed", "good.m4a": "ok"}
    assert "audio extraction failed" in rep["recordings"][0]["reason"]
    assert not (tmp_path / "out/transcripts/bad.json").exists()


def test_short_is_empty_and_excluded(tmp_path):
    src = tmp_path / "in"; tone(src / "short.wav", 2)
    _, rep = run(src, tmp_path / "out")
    assert statuses(rep) == {"short.wav": "empty"}
    assert (tmp_path / "out/excluded/short.json").exists()
    assert not list((tmp_path / "out/transcripts").iterdir())


def test_repeated_text_is_suspect(tmp_path):
    src = tmp_path / "in"; tone(src / "loop.m4a", 10)
    _, rep = run(src, tmp_path / "out", env={"FAKE_REPEAT": "1"})
    assert statuses(rep) == {"loop.m4a": "suspect"}
    assert rep["recordings"][0]["repeat_ratio"] > 0.9


def test_transcriber_failure_recorded(tmp_path):
    src = tmp_path / "in"; tone(src / "a.m4a", 10)
    code, rep = run(src, tmp_path / "out", env={"FAKE_FAIL": "1"})
    assert code == 0 and statuses(rep) == {"a.m4a": "failed"}
    assert "CUDA out of memory" in rep["recordings"][0]["reason"]


def test_rerun_and_previous_skip_done(tmp_path):
    src = tmp_path / "in"; tone(src / "a.m4a", 10); tone(src / "b.m4a", 10)
    first = tmp_path / "first"
    run(src, first)
    _, rep = run(src, first)
    assert set(statuses(rep).values()) == {"already-done"}
    (first / "transcripts/b.json").unlink()
    _, rep = run(src, tmp_path / "second", "--previous", str(first))
    assert statuses(rep) == {"a.m4a": "already-done", "b.m4a": "ok"}
    assert (tmp_path / "second/transcripts/a.json").exists()


def test_time_budget_stops_new_work(tmp_path):
    src = tmp_path / "in"; tone(src / "a.m4a", 10); tone(src / "b.m4a", 10)
    _, rep = run(src, tmp_path / "out", "--time-budget-min", "0.000001")
    assert statuses(rep)["b.m4a"] == "not-started"


def test_tar_input(tmp_path):
    src = tmp_path / "in"; tone(src / "a.m4a", 10)
    tgz = tmp_path / "rec.tgz"
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(src, arcname="rec")
    _, rep = run(tgz, tmp_path / "out")
    assert statuses(rep) == {"a.m4a": "ok"}


def test_single_file_input(tmp_path):
    rec = tone(tmp_path / "one.m4a", 10)
    _, rep = run(rec, tmp_path / "out")
    assert statuses(rep) == {"one.m4a": "ok"}
    assert (tmp_path / "out/transcripts/one.json").exists()


def test_no_recordings_exits_2(tmp_path):
    (tmp_path / "in").mkdir()
    code, rep = run(tmp_path / "in", tmp_path / "out")
    assert code == 2 and rep is None


def test_no_token_anywhere():
    for f in ("run.sh", "app.json", "transcribe.py"):
        body = (ROOT / f).read_text()
        assert "HF_TOKEN" not in body and "hf-token" not in body
        assert not re.search(r"hf_[A-Za-z0-9]{20,}", body)
