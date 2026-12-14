"""Synthetic, offline tests of immutable derivatives and the Shabbat boundary."""
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import textwrap
import time

from PIL import Image, ImageCms, ImageStat
import pillow_heif
import pytest

from content_factory import shabbat
from content_factory.library import derivatives as d

ALLOWED = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
SATURDAY = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)
REEL = "reel_9x16_h264"


def clock():
    return ALLOWED


def run(*args):
    return subprocess.run([str(arg) for arg in args], check=True, capture_output=True, timeout=120)


def video(path, *, size="180x320", duration=2, fps=15, audio=False, color=False):
    source = f"color=c=red:s={size}:r={fps}" if color else f"testsrc2=size={size}:rate={fps}"
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-f", "lavfi", "-i", source]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    command += ["-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-threads", "2"]
    if audio:
        command += ["-c:a", "aac"]
    run(*command, path)
    return path


def make(source, profile, out, **kwargs):
    return d.make_derivative(source, profile, out, now=clock, **kwargs)


def clock_after_encoder_starts(monkeypatch, late):
    """ALLOWED until ffmpeg is launched, then `late` (a moment, or an exception to raise)."""
    encoders = []
    real_popen = subprocess.Popen

    def record_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        if "ffmpeg" in args[0]:
            encoders.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", record_popen)

    def now():
        if not encoders:
            return ALLOWED
        if isinstance(late, Exception):
            raise late
        return late

    return now, encoders


def streams(path):
    return json.loads(run("ffprobe", "-v", "error", "-show_streams", "-show_format",
                          "-of", "json", path).stdout)


def frame(path, target, at=0.5):
    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", at, "-i", path,
        "-frames:v", "1", "-threads", "2", target)
    return Image.open(target)


def test_heic_full_is_oriented_immutable_content_addressed_jpeg(tmp_path):
    source = tmp_path / "portrait.heic"
    image = Image.new("RGB", (120, 240), "orange")
    pillow_heif.from_pillow(image).save(source, quality=90)
    before = source.read_bytes()
    result = make(source, "jpeg_full", tmp_path / "out")
    assert (result.width, result.height) == (120, 240)
    assert result.path == tmp_path / "out" / result.sha256[:2] / (result.sha256 + ".jpg")
    assert result.path.is_absolute()
    assert result.sha256 == hashlib.sha256(result.path.read_bytes()).hexdigest()
    assert result.source_sha256 == hashlib.sha256(before).hexdigest()
    assert source.read_bytes() == before
    assert d.verify_derivative(result.path, "jpeg_full").codec == "mjpeg"
    with Image.open(result.path) as output:
        assert output.format == "JPEG"
        assert not output.getexif()
        assert output.info["icc_profile"]
    assert not result.upscaled


def test_exif_orientation_and_gps_are_removed_after_center_crop(tmp_path):
    source = tmp_path / "oriented.jpg"
    image = Image.new("RGB", (2000, 1000), "red")
    image.paste("blue", (1000, 0, 2000, 1000))
    exif = Image.Exif()
    exif[274] = 6
    exif[34853] = {1: "N", 2: (50.0, 0.0, 0.0)}
    image.save(source, exif=exif, quality=98)
    before = source.read_bytes()
    result = make(source, "ig_4x5", tmp_path / "out")
    with Image.open(result.path) as output:
        assert output.size == (1080, 1350)
        assert not output.getexif()
        red, _, blue = output.getpixel((540, 50))
        assert red > 200 and blue < 30
        red, _, blue = output.getpixel((540, 1300))
        assert blue > 200 and red < 30
    # Orientation makes the source 1000x2000; cover needs a 1.08x upscale.
    assert result.upscaled
    assert source.read_bytes() == before


def test_alpha_is_composited_on_white_and_small_image_is_upscaled(tmp_path):
    source = tmp_path / "alpha.png"
    image = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
    image.paste((255, 0, 0, 255), (150, 0, 300, 300))
    image.save(source)
    result = make(source, "ig_4x5", tmp_path / "out")
    assert result.upscaled
    assert d.verify_derivative(result.path, "ig_4x5").width == 1080
    with Image.open(result.path) as output:
        assert min(output.getpixel((100, 600))) >= 250


@pytest.mark.parametrize("mode", ["LA", "P", "CMYK", "L"])
def test_other_image_modes_are_converted_to_rgb(tmp_path, mode):
    source = tmp_path / ("source.jpg" if mode == "CMYK" else "source.png")
    image = Image.new(mode, (50, 80))
    if mode == "P":
        image.info["transparency"] = 0
    image.save(source)
    result = make(source, "jpeg_full", tmp_path / "out")
    assert d.verify_derivative(result.path, "jpeg_full").codec == "mjpeg"
    with Image.open(result.path) as output:
        assert output.mode == "RGB"
        if mode in {"P", "LA"}:
            assert min(output.getpixel((10, 10))) > 250


@pytest.mark.parametrize("broken", [False, True])
def test_icc_conversion_and_broken_profile_fallback(tmp_path, broken):
    source = tmp_path / "icc.png"
    icc = b"broken profile" if broken else ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    Image.new("RGB", (50, 70), (50, 100, 150)).save(source, icc_profile=icc)
    result = make(source, "jpeg_full", tmp_path / "out")
    with Image.open(result.path) as output:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(output.info["icc_profile"]))
        assert "sRGB" in ImageCms.getProfileDescription(profile)
        assert all(abs(a - b) < 5 for a, b in zip(output.getpixel((20, 20)), (50, 100, 150)))


def test_decompression_bomb_is_a_derivative_error(tmp_path, monkeypatch):
    source = tmp_path / "bomb.png"
    Image.new("RGB", (20, 20)).save(source)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 300)
    with pytest.raises(d.DerivativeError, match="convert image"):
        make(source, "jpeg_full", tmp_path / "out")
    assert not list((tmp_path / "out").glob(".tmp-*"))


def test_portrait_reel_has_square_pixels_aac_faststart_and_upscale(tmp_path):
    source = video(tmp_path / "portrait.mp4", audio=True)
    before = d.sha256_file(source)
    result = make(source, REEL, tmp_path / "out")
    probe = d.verify_derivative(result.path, REEL)
    assert (probe.width, probe.height, probe.codec, probe.pix_fmt, probe.sar) == (
        1080, 1920, "h264", "yuv420p", "1:1")
    assert probe.duration_s == pytest.approx(2, abs=0.15)
    assert result.upscaled
    assert d._faststart(result.path)
    data = streams(result.path)
    assert [s["codec_name"] for s in data["streams"] if s["codec_type"] == "audio"] == ["aac"]
    assert data["streams"][0]["avg_frame_rate"] == "15/1"
    assert data["streams"][0]["color_transfer"] == "bt709"
    assert d.sha256_file(source) == before


def test_landscape_reel_blur_fit_verifies(tmp_path):
    source = video(tmp_path / "landscape.mp4", size="320x180")
    result = make(source, REEL, tmp_path / "out")
    probe = d.verify_derivative(result.path, REEL)
    assert (probe.width, probe.height) == (1080, 1920)
    assert result.upscaled


def test_display_rotation_source_is_autorotated_and_output_has_none(tmp_path):
    source = video(tmp_path / "landscape.mp4", size="320x180", duration=1)
    rotated = tmp_path / "rotated.mp4"
    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-display_rotation", "90", "-i", source,
        "-c", "copy", rotated)
    stream = streams(rotated)["streams"][0]
    assert d._display_size(stream) == (180, 320)
    result = make(rotated, REEL, tmp_path / "out")
    assert d.verify_derivative(result.path, REEL).sar == "1:1"
    assert not any(d._rotations(s) for s in streams(result.path)["streams"])


@pytest.mark.parametrize(("extra", "expected"), [
    ({}, (320, 180)),
    ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]}, (180, 320)),
    ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 90}]}, (180, 320)),
    ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -270}]}, (180, 320)),
    ({"tags": {"rotate": "270"}}, (180, 320)),
    ({"tags": {"rotate": "180"}}, (320, 180)),
])
def test_display_size_rotation_unit_cases(extra, expected):
    assert d._display_size({"width": 320, "height": 180, **extra}) == expected


def test_reel_without_audio_is_supported(tmp_path):
    result = make(video(tmp_path / "silent.mp4", duration=1), REEL, tmp_path / "out")
    d.verify_derivative(result.path, REEL)
    assert not [s for s in streams(result.path)["streams"] if s["codec_type"] == "audio"]


def test_long_video_requires_explicit_clip_and_valid_start(tmp_path):
    source = video(tmp_path / "long.mp4", size="160x90", duration=95, fps=1, color=True)
    with pytest.raises(d.DerivativeError, match="90.*start_s/length_s"):
        make(source, REEL, tmp_path / "out")
    result = make(source, REEL, tmp_path / "out", start_s=10, length_s=5)
    assert d.verify_derivative(result.path, REEL).duration_s == pytest.approx(5, abs=0.15)
    with pytest.raises(d.DerivativeError, match="start_s"):
        make(source, REEL, tmp_path / "out", start_s=-1)


def test_idempotence_clip_keys_and_missing_derivative_rebuild(tmp_path):
    source = video(tmp_path / "source.mp4", duration=2, fps=5)
    out = tmp_path / "out"
    first = make(source, REEL, out, length_s=0.8)
    mtime = first.path.stat().st_mtime_ns
    again = make(source, REEL, out, length_s=0.8)
    assert again.reused
    assert (first.path, first.sha256) == (again.path, again.sha256)
    assert again.path.stat().st_mtime_ns == mtime
    other = make(source, REEL, out, start_s=1, length_s=0.8)
    assert other.sha256 != first.sha256
    keys = {p.name for p in (out / "index" / first.source_sha256).glob("*.json")}
    assert keys == {f"{REEL}@0+0.8.json", f"{REEL}@1+0.8.json"}
    record = json.loads(next((out / "index" / first.source_sha256).glob("*.json")).read_text())
    assert not Path(record["path"]).is_absolute()
    first.path.unlink()
    rebuilt = make(source, REEL, out, length_s=0.8)
    assert not rebuilt.reused
    assert rebuilt.path.exists()


def test_corrupt_index_or_cached_bytes_are_rebuilt(tmp_path):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (60, 80), "red").save(source)
    out = tmp_path / "out"
    first = make(source, "jpeg_full", out)
    index = out / "index" / first.source_sha256 / "jpeg_full.json"
    index.write_text("not json")
    assert not make(source, "jpeg_full", out).reused
    first.path.write_bytes(b"broken")
    assert not make(source, "jpeg_full", out).reused
    assert d.verify_derivative(first.path, "jpeg_full").codec == "mjpeg"


def invalid_reel(path, *, size="1080x1920", pix_fmt="yuv420p", sar=1, duration=1, faststart=True):
    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
        f"color=c=blue:s={size}:r=1", "-t", duration, "-vf", f"setsar={sar}",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-pix_fmt", pix_fmt,
        "-profile:v", "high444" if pix_fmt == "yuv444p" else "high",
        "-movflags", "+faststart" if faststart else "0", path)
    return path


@pytest.mark.parametrize(("options", "problem"), [
    ({"faststart": False}, "faststart"),
    ({"pix_fmt": "yuv444p"}, "pix_fmt must be yuv420p"),
    ({"size": "160x90"}, "size must be 1080x1920"),
    ({"sar": 2}, "sample_aspect_ratio must be square"),
    ({"duration": 92}, "duration must be > 0 and <= 90.1"),
])
def test_verifier_rejects_specific_video_constraint(tmp_path, options, problem):
    path = invalid_reel(tmp_path / "invalid.mp4", **options)
    with pytest.raises(d.VerificationError, match=problem):
        d.verify_derivative(path, REEL)


def test_verifier_collects_all_video_problems(tmp_path):
    path = invalid_reel(tmp_path / "invalid.mp4", size="160x90", pix_fmt="yuv444p", sar=2, faststart=False)
    with pytest.raises(d.VerificationError) as caught:
        d.verify_derivative(path, REEL)
    assert len(caught.value.problems) == 4
    assert str(caught.value) == "; ".join(caught.value.problems)


def test_verifier_rejects_exif_jpeg(tmp_path):
    path = tmp_path / "private.jpg"
    exif = Image.Exif()
    exif[270] = "private"
    Image.new("RGB", (20, 30)).save(path, exif=exif)
    with pytest.raises(d.VerificationError, match="must not contain EXIF"):
        d.verify_derivative(path, "jpeg_full")


def test_verifier_rejects_text_missing_and_empty_files(tmp_path):
    text = tmp_path / "text.txt"
    text.write_text("not media")
    with pytest.raises(d.VerificationError, match="ffprobe failed"):
        d.verify_derivative(text, REEL)
    with pytest.raises(d.VerificationError, match="does not exist"):
        d.verify_derivative(tmp_path / "missing", REEL)
    text.write_bytes(b"")
    with pytest.raises(d.VerificationError, match="non-empty"):
        d.verify_derivative(text, REEL)


def box(kind, payload=b"", *, large=False, to_eof=False):
    if large:
        return struct.pack(">I4sQ", 1, kind, 16 + len(payload)) + payload
    return struct.pack(">I4s", 0 if to_eof else 8 + len(payload), kind) + payload


@pytest.mark.parametrize(("content", "expected"), [
    (box(b"moov") + box(b"mdat", b"data"), True),
    (box(b"mdat") + box(b"moov"), False),
    (box(b"free", b"pad", large=True) + box(b"moov", large=True) + box(b"mdat"), True),
    (box(b"moov") + box(b"mdat", b"data", to_eof=True), True),
    (box(b"mdat", to_eof=True) + box(b"moov"), False),
    (struct.pack(">I4s", 4, b"moov"), False),
    (struct.pack(">I4s", 1, b"moov"), False),
    (box(b"moov") + box(b"mdat", b"data") + b"\0\0", False),
    (box(b"moov") + struct.pack(">I4s", 100, b"mdat") + b"short", False),
])
def test_faststart_top_level_box_scanner(tmp_path, content, expected):
    path = tmp_path / "boxes.mp4"
    path.write_bytes(content)
    assert d._faststart(path) is expected


@pytest.mark.parametrize("keep", [0.3, 0.9])
def test_truncated_heic_is_rejected_not_decoded_with_a_green_block(tmp_path, keep):
    # libheif decodes a cut HEIC "successfully"; a real cut iCloud original came out with a flat green area.
    source = tmp_path / "full.heic"
    image = Image.effect_noise((600, 800), 80).convert("RGB")
    pillow_heif.from_pillow(image).save(source, quality=90)
    cut = tmp_path / "cut.heic"
    cut.write_bytes(source.read_bytes()[: int(source.stat().st_size * keep)])
    for profile in ("jpeg_full", "ig_4x5"):
        with pytest.raises(d.DerivativeError, match="incomplete"):
            make(cut, profile, tmp_path / "out")
    assert make(source, "jpeg_full", tmp_path / "out").width == 600
    assert not list((tmp_path / "out").glob(".tmp-*"))


@pytest.mark.parametrize("suffix", [".jpg", ".png"])
def test_truncated_jpeg_and_png_are_rejected(tmp_path, suffix):
    source = tmp_path / ("full" + suffix)
    Image.effect_noise((400, 300), 90).convert("RGB").save(source)
    cut = tmp_path / ("cut" + suffix)
    cut.write_bytes(source.read_bytes()[: source.stat().st_size // 2])
    with pytest.raises(d.DerivativeError, match="convert image"):
        make(cut, "ig_4x5", tmp_path / "out")


def test_truncated_video_is_rejected_by_the_duration_check(tmp_path):
    source = tmp_path / "full.mp4"
    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=180x320:rate=15",
        "-f", "lavfi", "-i", "sine", "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", source)
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(source.read_bytes()[: source.stat().st_size * 55 // 100])
    with pytest.raises(d.DerivativeError, match="truncated or damaged"):
        make(cut, REEL, tmp_path / "out")
    assert not [p for p in (tmp_path / "out").rglob("*") if p.is_file()]
    assert make(source, REEL, tmp_path / "out").duration_s == pytest.approx(6, abs=0.3)


def test_wrong_media_and_unknown_profiles_raise_derivative_error(tmp_path):
    clip = video(tmp_path / "video.mp4", duration=0.5)
    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (20, 30)).save(photo)
    text = tmp_path / "text.txt"
    text.write_text("not media")
    for source, profile in [(clip, "ig_4x5"), (photo, REEL), (text, REEL),
                            (text, "jpeg_full"), (photo, "unknown")]:
        with pytest.raises(d.DerivativeError):
            make(source, profile, tmp_path / "out")


@pytest.mark.parametrize(("start", "length"), [(-1, None), (0, 0), (0, -1), (float("nan"), None),
                                                (0, float("inf"))])
def test_invalid_clip_parameters_fail_before_output_creation(tmp_path, start, length):
    out = tmp_path / "out"
    with pytest.raises(d.DerivativeError, match="start_s"):
        make(tmp_path / "missing", REEL, out, start_s=start, length_s=length)
    assert not out.exists()


@pytest.mark.parametrize("digest", ["ABC" * 22, "a" * 63, "A" * 64, "x" * 64, 42])
def test_invalid_source_digest_is_rejected(tmp_path, digest):
    with pytest.raises(d.DerivativeError, match="source_sha256"):
        make(tmp_path / "missing", "jpeg_full", tmp_path / "out", source_sha256=digest)


@pytest.mark.parametrize("profile", ["jpeg_full", REEL])
def test_shabbat_denies_before_touching_disk_or_probing(tmp_path, monkeypatch, profile):
    out = tmp_path / "out"
    monkeypatch.setattr(d, "_probe", lambda *args: pytest.fail("must not probe"))
    with pytest.raises(d.ShabbatPause) as caught:
        d.make_derivative(tmp_path / "missing", profile, out, now=lambda: SATURDAY)
    assert caught.value.verdict.code == shabbat.Code.IN_WINDOW
    assert not out.exists()


def test_shabbat_applies_to_index_hits(tmp_path):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (20, 30)).save(source)
    make(source, "jpeg_full", tmp_path / "out")
    with pytest.raises(d.ShabbatPause):
        d.make_derivative(source, "jpeg_full", tmp_path / "out", now=lambda: SATURDAY)


def test_naive_clock_fails_closed_without_disk_access(tmp_path):
    with pytest.raises(d.ShabbatPause) as caught:
        d.make_derivative(tmp_path / "missing", "jpeg_full", tmp_path / "out",
                          now=lambda: datetime(2026, 11, 4, 12))
    assert caught.value.verdict.is_error
    assert not (tmp_path / "out").exists()


def test_raising_clock_fails_closed_without_disk_access(tmp_path):
    def broken_clock():
        raise RuntimeError("clock unavailable")
    with pytest.raises(d.ShabbatPause) as caught:
        d.make_derivative(tmp_path / "missing", "jpeg_full", tmp_path / "out", now=broken_clock)
    assert caught.value.verdict.is_error
    assert not (tmp_path / "out").exists()


def test_mid_run_shabbat_stops_ffmpeg_and_removes_all_unfinished_output(tmp_path, monkeypatch):
    source = video(tmp_path / "long.mp4", size="1280x720", duration=40, fps=15)
    monkeypatch.setattr(d, "_POLL_S", 0.05)
    now, encoders = clock_after_encoder_starts(monkeypatch, SATURDAY)
    out = tmp_path / "out"
    with pytest.raises(d.ShabbatPause):
        d.make_derivative(source, REEL, out, now=now)
    assert encoders
    assert all(proc.poll() is not None for proc in encoders)
    assert not list(out.glob(".tmp-*"))
    assert not [p for p in out.rglob("*") if p.is_file()]


@pytest.mark.parametrize("bad_clock", ["naive", "raises", "after_window"])
def test_mid_run_clock_errors_and_skipped_boundary_fail_closed(tmp_path, monkeypatch, bad_clock):
    source = video(tmp_path / "source.mp4", duration=2)
    late = {"naive": ALLOWED.replace(tzinfo=None), "raises": RuntimeError("clock failed"),
            "after_window": datetime(2026, 11, 8, 12, tzinfo=timezone.utc)}[bad_clock]
    monkeypatch.setattr(d, "_POLL_S", 0.01)
    now, encoders = clock_after_encoder_starts(monkeypatch, late)
    out = tmp_path / "out"
    with pytest.raises(d.ShabbatPause) as caught:
        d.make_derivative(source, REEL, out, now=now)
    assert encoders
    assert not caught.value.verdict.allowed
    if bad_clock != "after_window":
        assert caught.value.verdict.is_error
    assert not [p for p in out.rglob("*") if p.is_file()]


@pytest.mark.parametrize("allowed_reads", [1, 2])
def test_shabbat_checkpoints_discard_work_that_crosses_the_window(tmp_path, monkeypatch, allowed_reads):
    # Reads: 1 gate, 2 after hashing, 3 before the derivative is published. Pillow cannot be interrupted, so
    # an image finished inside the window is thrown away instead of being published.
    source = tmp_path / "source.png"
    Image.new("RGB", (60, 80), "red").save(source)
    built = []
    real_image = d._image
    monkeypatch.setattr(d, "_image", lambda *args: built.append(1) or real_image(*args))
    reads = 0

    def clock_flipping_to_saturday():
        nonlocal reads
        reads += 1
        return ALLOWED if reads <= allowed_reads else SATURDAY

    out = tmp_path / "out"
    with pytest.raises(d.ShabbatPause) as caught:
        d.make_derivative(source, "jpeg_full", out, now=clock_flipping_to_saturday)
    assert caught.value.verdict.code == shabbat.Code.IN_WINDOW
    assert bool(built) == (allowed_reads == 2)
    assert not [p for p in out.rglob("*") if p.is_file()]


def test_ffmpeg_is_not_launched_when_the_window_opens_before_it_starts(tmp_path, monkeypatch):
    source = video(tmp_path / "source.mp4", duration=2)
    now, encoders = clock_after_encoder_starts(monkeypatch, SATURDAY)
    reads = 0

    def clock_flipping_before_launch():
        nonlocal reads
        reads += 1
        return ALLOWED if reads <= 2 else SATURDAY  # gate and after hashing, then the pre-launch checkpoint

    out = tmp_path / "out"
    with pytest.raises(d.ShabbatPause):
        d.make_derivative(source, REEL, out, now=clock_flipping_before_launch)
    assert not encoders
    assert not [p for p in out.rglob("*") if p.is_file()]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="finds the child through /proc")
def test_sigterm_to_the_parent_stops_the_encoder_child(tmp_path):
    marker = b"sleep\x0047.31\x00"

    def children():
        found = []
        for entry in Path("/proc").iterdir():
            try:
                if entry.name.isdigit() and marker in (entry / "cmdline").read_bytes():
                    found.append(int(entry.name))
            except OSError:
                pass
        return found

    script = textwrap.dedent("""
        import sys
        from pathlib import Path
        from content_factory.library import derivatives as d
        d._encode(["sleep", "47.31"], Path(sys.argv[1]) / "output.mp4", lambda: None)
    """)
    env = {**os.environ, "PYTHONPATH": str(Path(d.__file__).parents[2])}
    parent = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], env=env)
    try:
        deadline = time.monotonic() + 15
        while not children() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert children(), "the encoder child never started"
        parent.send_signal(signal.SIGTERM)
        assert parent.wait(timeout=15) == 128 + signal.SIGTERM
        deadline = time.monotonic() + 10
        while children() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not children(), "the encoder child outlived its parent"
    finally:
        for pid in children():
            os.kill(pid, signal.SIGKILL)
        if parent.poll() is None:
            parent.kill()
        parent.wait()


def test_encoder_timeout_stops_process_and_cleans_temp_output(tmp_path, monkeypatch):
    source = video(tmp_path / "source.mp4", duration=2)
    monkeypatch.setattr(d, "ENCODE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(d, "_POLL_S", 0.005)
    out = tmp_path / "out"
    with pytest.raises(d.DerivativeError, match="timeout"):
        make(source, REEL, out)
    assert not list(out.rglob(".tmp-*"))
    assert not [p for p in out.rglob("*") if p.is_file()]


def test_cli_success_one_json_line(tmp_path, capsys):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (40, 60)).save(source)
    code = d.main(["--profile", "jpeg_full", "--out", str(tmp_path / "out"),
                   "--preset", "kyiv", str(source)], clock=clock)
    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["source"] == str(source)
    assert Path(record["path"]).is_file()


def test_cli_shabbat_prints_verdict_and_stops(tmp_path, capsys):
    code = d.main(["--profile", "jpeg_full", "--out", str(tmp_path / "out"), "missing", "other"],
                  clock=lambda: SATURDAY)
    assert code == 3
    record = json.loads(capsys.readouterr().out)
    assert record["allowed"] is False
    assert not (tmp_path / "out").exists()


def test_cli_error_continues_with_next_source(tmp_path, capsys):
    broken = tmp_path / "broken.jpg"
    broken.write_text("not media")
    good = tmp_path / "good.jpg"
    Image.new("RGB", (20, 30)).save(good)
    code = d.main(["--profile", "jpeg_full", "--out", str(tmp_path / "out"), str(broken), str(good)],
                  clock=clock)
    assert code == 1
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert "error" in records[0]
    assert "sha256" in records[1]


def test_cli_has_no_time_override_and_obeys_the_real_clock(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (40, 60)).save(source)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as caught:
        d.main(["--profile", "jpeg_full", "--out", str(out), "--at", ALLOWED.isoformat(), str(source)])
    assert caught.value.code == 2

    class SaturdayNow(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 7, 12, tzinfo=timezone.utc)

    monkeypatch.setattr(d, "datetime", SaturdayNow)
    assert d.main(["--profile", "jpeg_full", "--out", str(out), str(source)]) == 3
    assert json.loads(capsys.readouterr().out)["allowed"] is False
    assert not out.exists()


def test_playlist_posing_as_a_reel_source_is_rejected_before_ffmpeg(tmp_path):
    segment = video(tmp_path / "private.ts", duration=2)
    playlist = tmp_path / "source.m3u8"
    playlist.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:2,\n{segment}\n#EXT-X-ENDLIST\n")
    out = tmp_path / "out"
    with pytest.raises(d.DerivativeError, match="unsupported video container: hls"):
        make(playlist, REEL, out)
    assert not [p for p in out.rglob("*") if p.is_file()]
    with pytest.raises(d.DerivativeError, match="unsupported video container"):
        make(segment, REEL, out)


def test_matroska_source_is_accepted(tmp_path):
    result = make(video(tmp_path / "source.mkv", duration=2), REEL, tmp_path / "out")
    assert d.verify_derivative(result.path, REEL).codec == "h264"


def test_source_sha256_must_match_the_original_on_hit_and_on_miss(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (40, 50), "red").save(source)
    out = tmp_path / "out"
    digest = d.sha256_file(source)
    assert make(source, "jpeg_full", out, source_sha256=digest).source_sha256 == digest
    Image.new("RGB", (40, 50), "blue").save(source)
    for profile in ("jpeg_full", "ig_4x5"):  # a cache hit and a cache miss
        with pytest.raises(d.DerivativeError, match="does not match the original"):
            make(source, profile, out, source_sha256=digest)
    assert not list((out / "index" / digest).glob("ig_4x5*"))


def test_jpeg_comment_and_xmp_are_not_carried_over_and_verifier_rejects_them(tmp_path):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (40, 60)).save(source, comment=b"home at 12 Main St", xmp=b"<x:xmpmeta>GPS</x:xmpmeta>")
    with pytest.raises(d.VerificationError, match="XMP, IPTC or a JPEG comment"):
        d.verify_derivative(source, "jpeg_full")
    result = make(source, "jpeg_full", tmp_path / "out")
    data = result.path.read_bytes()
    assert b"Main St" not in data and b"xmpmeta" not in data
    assert d.verify_derivative(result.path, "jpeg_full").codec == "mjpeg"


def test_clip_keys_are_exact():
    assert d._clip_key(REEL, 0, None) == REEL
    assert d._clip_key(REEL, 1, 0.8) == f"{REEL}@1+0.8"
    assert d._clip_key(REEL, 3600.0, None) == f"{REEL}@3600+None"
    assert d._clip_key(REEL, 3600.123, None) != d._clip_key(REEL, 3600.124, None)
    assert d._clip_key(REEL, 0, 59.9999) != d._clip_key(REEL, 0, 60)


# The originals left /secure/automation/wwg-content/icloud-20261104/originals on 10.11.2026 (ORIGINALS-ARCHIVE.json there:
# offloaded to the S3 cold archive); the working copy is the prepared archive, names "<date>_<iCloud id>_<file>".
WWG_ORIGINALS = Path(os.environ.get("CF_WWG_ORIGINALS", "/Users/pavlopopravkin/media/wwg/icloud-20261104"))


@pytest.mark.parametrize(("asset_id", "profile"), [
    ("Aa6nj0mR", "jpeg_full"),
    ("Aa6nj0mR", "ig_4x5"),
    ("Aa8hfNVn", "ig_4x5"),
    ("AbV9Lr_t", REEL),
    ("AZ7Ip8BR", REEL),
])
def test_real_wwg_originals_read_only_copied_before_processing(tmp_path, asset_id, profile):
    try:
        found = sorted(WWG_ORIGINALS.glob(f"*_{asset_id}_*"))
    except OSError:  # another host: the folder exists but is closed to this user
        found = []
    if len(found) != 1 or not found[0].is_file():
        pytest.skip(f"WWG original unavailable: {asset_id} in {WWG_ORIGINALS}")
    original = found[0]
    name = original.name
    source = tmp_path / name
    shutil.copyfile(original, source)
    before = d.sha256_file(source)
    result = make(source, profile, tmp_path / "out")
    probe = d.verify_derivative(result.path, profile)
    assert d.sha256_file(source) == before
    if profile == REEL:
        assert probe.width == 1080 and probe.height == 1920
        assert float(Fraction(streams(result.path)["streams"][0]["avg_frame_rate"])) <= 30
    if asset_id == "AZ7Ip8BR":
        with frame(result.path, tmp_path / "mid.png", result.duration_s / 2) as image:
            luma = ImageStat.Stat(image.convert("L")).mean[0]
        assert 40 < luma < 200
