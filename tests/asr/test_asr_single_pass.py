"""Verify run_deep_read avoids duplicate WAV SHA-256 hashing and redundant ffprobe calls."""

from __future__ import annotations

from pathlib import Path

from tests.asr.deeplib import DeepFakeProvider, seed_imported_video

from siftark.asr.deep_read import run_deep_read


def test_deep_read_single_sha256_and_single_ffprobe_for_video(
    tmp_path: Path, monkeypatch
) -> None:
    env = seed_imported_video(
        tmp_path,
        media_suffix=".mp4",
        asr_granted=True,
    )
    probe_calls: list[Path] = []
    longform_sha_calls: list[Path] = []

    def _fake_probe(path: Path) -> float:
        probe_calls.append(path)
        return 42.0

    def _fake_extract(src: Path, start: float, end: float, dest: Path) -> None:
        dest.write_bytes(b"RIFF" + b"\x00" * 128)

    def _fail_rehash(path: Path) -> str:
        longform_sha_calls.append(path)
        raise AssertionError("transcribe_long re-hashed WAV despite precomputed audio_sha256")

    monkeypatch.setattr("siftark.asr.deep_read.probe_duration", _fake_probe)
    monkeypatch.setattr("siftark.asr.deep_read.extract_segment", _fake_extract)
    monkeypatch.setattr("siftark.asr.longform.probe_duration", _fake_probe)
    monkeypatch.setattr("siftark.asr.longform.detect_pauses", lambda *_a, **_k: ())
    monkeypatch.setattr("siftark.asr.longform.sha256_file", _fail_rehash)

    seen_duration: list[float] = []
    try:
        outcome = run_deep_read(
            env.conn,
            env.queue,
            env.job_id,
            library_root=env.library_root,
            policy=env.policy,
            provider=DeepFakeProvider(),
            resource_id=env.resource_id,
            duration_check=lambda d: seen_duration.append(d),
        )
        assert outcome.state == "completed"
        assert seen_duration == [42.0]
        assert len(probe_calls) == 1
        assert longform_sha_calls == []
    finally:
        env.conn.close()
