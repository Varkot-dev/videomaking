"""Real-ffmpeg integration tests for the media path.

Every other media test mocks subprocess, so an ffmpeg flag, an ffprobe parsing
change or a filtergraph break was invisible to CI. These tests build tiny
synthetic clips with lavfi sources (one to three seconds, 160x90) and run the
real muxer, audio slicer, cutter and assembler on them, then check the result
with ffprobe. They are skipped when ffmpeg or ffprobe is not on PATH.
"""

import json
import re
import shutil
import subprocess

import pytest

from manimgen import paths
from manimgen.renderer import assembler, audio_slicer, muxer
from manimgen.types import CueSegment

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
        reason="ffmpeg and ffprobe are required",
    ),
]

_TOL = 0.25  # seconds; container rounding and frame alignment


def _ffmpeg(*args):
    cmd = ["ffmpeg", "-y", "-v", "error", *map(str, args)]
    r = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", timeout=60
    )
    assert r.returncode == 0, r.stderr


def _make_video(path, seconds, color="blue"):
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=30",
        "-t", seconds, "-c:v", "libx264", "-pix_fmt", "yuv420p", path,
    )  # fmt: skip
    return str(path)


def _make_audio(path, seconds, freq=440):
    _ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000",
        "-t", seconds, "-c:a", "aac", path,
    )  # fmt: skip
    return str(path)


def _probe(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams",
         "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _kinds(info):
    return [s["codec_type"] for s in info["streams"]]


def _duration(path):
    return float(_probe(path)["format"]["duration"])


def _stream_duration(path, kind):
    """Length of one stream on its own, not of the container.

    The muxer forces the container length with -t, so the container duration
    alone cannot tell whether the video was really frozen or the audio really
    padded: each stream's own length can.
    """
    for stream in _probe(path)["streams"]:
        if stream["codec_type"] == kind:
            return float(stream["duration"])
    raise AssertionError(f"no {kind} stream in {path}")


def _max_volume_db(path):
    """Loudest sample in the audio track, in dB (about -91 or lower is silence)."""
    r = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", str(path), "-vn", "-af", "volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )  # fmt: skip
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", r.stderr)
    assert m, r.stderr[-400:]
    return float("-inf") if m.group(1) == "-inf" else float(m.group(1))


@pytest.fixture
def small_render(monkeypatch, tmp_path):
    """Tiny, fast render settings and an isolated videos dir (config only)."""
    monkeypatch.setitem(paths._RENDERING, "resolution", "320x180")
    monkeypatch.setitem(paths._RENDERING, "fps", 30)
    monkeypatch.setitem(paths._PATHS, "videos", str(tmp_path / "videos"))
    return tmp_path


def test_mux_freezes_video_when_audio_is_longer(tmp_path):
    video = _make_video(tmp_path / "v.mp4", 1)
    audio = _make_audio(tmp_path / "a.m4a", 2)
    out = muxer.mux_audio_video(video, audio, str(tmp_path / "out" / "m.mp4"))
    assert sorted(_kinds(_probe(out))) == ["audio", "video"]
    assert _duration(out) == pytest.approx(2.0, abs=_TOL)
    # The 1 s video was frozen out to the 2 s of audio, not just cut off there.
    assert _stream_duration(out, "video") == pytest.approx(2.0, abs=_TOL)
    assert _max_volume_db(out) > -20  # the sine survived: not a silent track


def test_mux_pads_audio_when_video_is_longer(tmp_path):
    video = _make_video(tmp_path / "v.mp4", 2)
    audio = _make_audio(tmp_path / "a.m4a", 1)
    out = muxer.mux_audio_video(video, audio, str(tmp_path / "m.mp4"))
    assert sorted(_kinds(_probe(out))) == ["audio", "video"]
    assert _duration(out) == pytest.approx(2.0, abs=_TOL)
    # The 1 s of audio was padded with silence to the 2 s of video.
    assert _stream_duration(out, "audio") == pytest.approx(2.0, abs=_TOL)
    assert _max_volume_db(out) > -20


def test_slice_audio_cuts_real_cue_slices(tmp_path):
    src = _make_audio(tmp_path / "full.m4a", 3)
    segs = [
        CueSegment(cue_index=0, total_cues=3, start_time=0.4, duration=0.6),
        CueSegment(cue_index=1, total_cues=3, start_time=1.0, duration=1.0),
        CueSegment(cue_index=2, total_cues=3, start_time=2.0, duration=1.0),
    ]
    outs = audio_slicer.slice_audio(src, segs, str(tmp_path / "slices"), "section_01")
    assert len(outs) == 3
    for out in outs:
        info = _probe(out)
        assert _kinds(info) == ["audio"]
        assert int(info["streams"][0]["sample_rate"]) == 48000
        assert _max_volume_db(out) > -20
    # Cue 0 is sliced from 0.0 (pre-speech silence kept), so it spans 0 -> 1.0;
    # the last cue runs to EOF.
    for out in outs:
        assert _duration(out) == pytest.approx(1.0, abs=_TOL)


def test_cut_video_at_cues_produces_video_only_clips(small_render):
    tmp_path = small_render
    src = _make_video(tmp_path / "scene.mp4", 3)
    outs = muxer.cut_video_at_cues(
        src, [0.0, 1.0], [1.0, 2.0], str(tmp_path / "cuts"), "section_01"
    )
    assert len(outs) == 2
    assert outs[0].endswith("section_01_cue00_video.mp4")
    assert outs[1].endswith("section_01_cue01_video.mp4")
    for out, want in zip(outs, (1.0, 2.0)):
        assert _kinds(_probe(out)) == ["video"]
        assert _duration(out) == pytest.approx(want, abs=_TOL)


def test_assemble_video_joins_sections_with_audio(small_render):
    tmp_path = small_render
    clips = []
    for name, color in (
        ("section_01_cue00.mp4", "red"),
        ("section_01_cue01.mp4", "green"),
        ("section_02_cue00.mp4", "blue"),
    ):
        v = _make_video(tmp_path / f"v_{name}", 1, color)
        a = _make_audio(tmp_path / f"a_{name}.m4a", 1)
        clips.append(muxer.mux_audio_video(v, a, str(tmp_path / "mux" / name)))
    out = assembler.assemble_video(clips, "Real: Title?")
    assert out.endswith("real-_title-.mp4")
    assert sorted(_kinds(_probe(out))) == ["audio", "video"]
    # 3 x 1s, minus the 0.3s crossfade at the single section boundary.
    assert _duration(out) == pytest.approx(3 - assembler._XFADE_DURATION, abs=0.4)
    assert _max_volume_db(out) > -20
    # Intermediates are cleaned up; only the final file remains in videos/.
    assert [p.name for p in (tmp_path / "videos").iterdir()] == ["real-_title-.mp4"]


def test_assemble_video_injects_silent_audio_for_video_only_clip(small_render):
    tmp_path = small_render
    with_audio = muxer.mux_audio_video(
        _make_video(tmp_path / "v.mp4", 1),
        _make_audio(tmp_path / "a.m4a", 1),
        str(tmp_path / "mux" / "section_01_cue00.mp4"),
    )
    video_only = _make_video(tmp_path / "section_01_cue01.mp4", 1, "green")
    assert assembler._has_audio_stream(with_audio) is True
    assert assembler._has_audio_stream(video_only) is False
    out = assembler.assemble_video([with_audio, video_only], "mixed")
    assert sorted(_kinds(_probe(out))) == ["audio", "video"]
    assert _duration(out) == pytest.approx(2.0, abs=_TOL)


def test_real_mux_replaces_existing_clip_and_leaves_no_temp(tmp_path):
    video = _make_video(tmp_path / "v.mp4", 1)
    audio = _make_audio(tmp_path / "a.m4a", 1)
    out_dir = tmp_path / "muxed"
    out_dir.mkdir()
    (out_dir / "m.mp4").write_bytes(b"stale")
    muxer.mux_audio_video(video, audio, str(out_dir / "m.mp4"))
    assert [p.name for p in out_dir.iterdir()] == ["m.mp4"]
    assert sorted(_kinds(_probe(out_dir / "m.mp4"))) == ["audio", "video"]


# ---------------------------------------------------------------------------
# Narration stays locked to the picture (measured on real narrated renders:
# each cue slice started with 21 ms of encoder padding, and the stream-copy
# concat let each clip's AAC overhang pile up, so by the sixth cue of a Short
# the voice was heard 0.17 s after its picture).
# ---------------------------------------------------------------------------

_SR = 48000


def _clicks_wav(path, seconds, at):
    """A silent mono wav with a 5 ms full-scale click at each time in ``at``."""
    import wave

    import numpy as np

    pcm = np.zeros(int(seconds * _SR), dtype="<i2")
    for t in at:
        a = int(round(t * _SR))
        pcm[a : a + int(0.005 * _SR)] = 20000
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_SR)
        w.writeframes(pcm.tobytes())
    return str(path)


def _decoded(path):
    import numpy as np

    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
         "-ar", str(_SR), "-f", "s16le", "-"],
        capture_output=True, timeout=60,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    return np.frombuffer(r.stdout, dtype="<i2")


def _click_times(path):
    """Start time (s) of every click in the decoded audio of ``path``."""
    import numpy as np

    loud = np.flatnonzero(np.abs(_decoded(path)) > 8000)
    if loud.size == 0:
        return []
    starts = [loud[0]] + [b for a, b in zip(loud, loud[1:]) if b - a > _SR // 20]
    return [s / _SR for s in starts]


def test_slice_audio_keeps_each_cue_onset_at_the_start_of_its_slice(tmp_path):
    onsets = [0.25, 1.3, 2.45]
    src = _clicks_wav(tmp_path / "full.wav", 3.5, onsets)
    segs = [
        CueSegment(cue_index=i, total_cues=3, start_time=t, duration=0.5)
        for i, t in enumerate(onsets)
    ]
    outs = audio_slicer.slice_audio(src, segs, str(tmp_path / "s"), "section_01")
    # Cue 0 is cut from 0.0, so its click stays at 0.25; the others start on it.
    want = [0.25, 0.0, 0.0]
    for out, expected in zip(outs, want):
        assert _click_times(out)[0] == pytest.approx(expected, abs=0.002)


def test_assembled_narration_does_not_drift_across_cues(small_render):
    tmp_path = small_render
    # Six cues of lengths that are not whole AAC frames, one click at each
    # cue's start: the click must be heard when that cue's picture starts.
    lengths = [1.1, 0.9, 1.0333, 0.8667, 1.2, 0.9667]
    starts = [sum(lengths[:i]) for i in range(len(lengths))]
    full = _clicks_wav(tmp_path / "narration.wav", sum(lengths), starts)
    segs = [
        CueSegment(cue_index=i, total_cues=len(lengths), start_time=s, duration=d)
        for i, (s, d) in enumerate(zip(starts, lengths))
    ]
    slices = audio_slicer.slice_audio(full, segs, str(tmp_path / "s"), "section_01")
    render = _make_video(tmp_path / "scene.mp4", sum(lengths))
    cuts = muxer.cut_video_at_cues(
        render, starts, lengths, str(tmp_path / "mux"), "section_01"
    )
    clips = [
        muxer.mux_audio_video(v, a, str(tmp_path / "mux" / f"section_01_cue{i:02d}.mp4"))
        for i, (v, a) in enumerate(zip(cuts, slices))
    ]
    out = assembler.assemble_video(clips, "drift")
    heard = _click_times(out)
    assert len(heard) == len(starts)
    for got, want in zip(heard, starts):
        assert got == pytest.approx(want, abs=1.5 / 30)  # within 1.5 frames
    assert _stream_duration(out, "audio") == pytest.approx(
        _stream_duration(out, "video"), abs=0.03
    )


def test_crossfaded_sections_keep_narration_on_the_picture(small_render):
    tmp_path = small_render
    # Two sections of three cues each; after the 0.3 s crossfade the second
    # section's clicks must still land on its cue starts.
    lengths = [0.9667, 1.0333, 1.1]
    clips = []
    for sec in (1, 2):
        starts = [sum(lengths[:i]) for i in range(3)]
        full = _clicks_wav(tmp_path / f"n{sec}.wav", sum(lengths), starts)
        segs = [
            CueSegment(cue_index=i, total_cues=3, start_time=s, duration=d)
            for i, (s, d) in enumerate(zip(starts, lengths))
        ]
        sid = f"section_{sec:02d}"
        slices = audio_slicer.slice_audio(full, segs, str(tmp_path / "s"), sid)
        render = _make_video(tmp_path / f"scene{sec}.mp4", sum(lengths))
        cuts = muxer.cut_video_at_cues(
            render, starts, lengths, str(tmp_path / "mux"), sid
        )
        clips += [
            muxer.mux_audio_video(v, a, str(tmp_path / "mux" / f"{sid}_cue{i:02d}.mp4"))
            for i, (v, a) in enumerate(zip(cuts, slices))
        ]
    out = assembler.assemble_video(clips, "two sections")
    section = sum(lengths)
    second = section - assembler._XFADE_DURATION
    want = [0.0, 0.9667, 2.0] + [second + s for s in (0.0, 0.9667, 2.0)]
    heard = _click_times(out)
    assert len(heard) == len(want)
    for got, expected in zip(heard, want):
        assert got == pytest.approx(expected, abs=1.5 / 30)
