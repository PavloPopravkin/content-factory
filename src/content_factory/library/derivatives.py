"""Immutable, content-addressed derivatives of read-only library originals (PLAN F3 T3.2).

Profiles: `jpeg_full` (HEIC/PNG/JPG to JPEG), `ig_4x5` (1080x1350 center crop for carousels) and
`reel_9x16_h264` (1080x1920 H.264 yuv420p SAR 1:1 faststart, at most 90 s). A derivative is written to
`<out_dir>/<sha256[:2]>/<sha256>.<ext>` only after `verify_derivative` (ffprobe) passed, and EXIF
(GPS of customers' homes) is never carried over.

Shabbat (PLAN 7.1): the gate runs before any work; a checkpoint runs after every stage (hashing, build,
before anything is published) and in a one-second loop beside ffmpeg, so a derivative is never published
inside the window and a running ffmpeg is stopped at the window start. Every problem in the evaluation denies
(`ShabbatPause`). SIGTERM and SIGHUP stop ffmpeg too. Video input is limited to MOV/MP4/Matroska so a playlist
or concat file cannot make ffmpeg read other local files.

The caller must supply a tenant-scoped out_dir. This module is tenant-agnostic:
no paths or indexes are shared across tenants on its own initiative.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Literal

from PIL import Image, ImageCms, ImageOps
import pillow_heif

from content_factory import shabbat

pillow_heif.register_heif_opener()

REEL_MAX_SECONDS = 90.0
COVER_MAX_ASPECT = 0.8
ENCODE_TIMEOUT_S = 3600
_POLL_S = 1.0
_SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
_SRGB_BYTES = _SRGB.tobytes()
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
# ffprobe format_name: "mov,mp4,m4a,3gp,3g2,mj2" for MOV/MP4 and "matroska,webm" for Matroska/WebM. HLS, concat and
# the other demuxers that follow references to other files are not allowed as an original.
_VIDEO_DEMUXERS = {"mov", "matroska"}


class DerivativeError(Exception):
    """An original could not be converted into a valid derivative."""


class VerificationError(DerivativeError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


class ShabbatPause(Exception):
    def __init__(self, verdict: shabbat.Verdict):
        self.verdict = verdict
        super().__init__(verdict.reason)


@dataclass(frozen=True)
class Profile:
    name: str
    kind: Literal["image", "video"]
    ext: str
    width: int | None
    height: int | None


PROFILES: dict[str, Profile] = {
    "jpeg_full": Profile("jpeg_full", "image", ".jpg", None, None),
    "ig_4x5": Profile("ig_4x5", "image", ".jpg", 1080, 1350),
    "reel_9x16_h264": Profile("reel_9x16_h264", "video", ".mp4", 1080, 1920),
}


@dataclass(frozen=True)
class Probe:
    kind: str
    codec: str
    pix_fmt: str
    width: int
    height: int
    sar: str | None
    duration_s: float | None
    size_bytes: int


@dataclass(frozen=True)
class Derivative:
    profile: str
    source_sha256: str
    sha256: str
    path: Path
    kind: str
    width: int
    height: int
    duration_s: float | None
    size_bytes: int
    upscaled: bool
    reused: bool


def _profile(name: str) -> Profile:
    try:
        return PROFILES[name]
    except KeyError as exc:
        raise DerivativeError(f"unknown profile: {name}") from exc


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise DerivativeError(f"cannot hash {path}: {exc}") from exc
    return digest.hexdigest()


def _probe(path: Path) -> dict:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, timeout=60, check=False,
        )
        if result.returncode:
            raise DerivativeError(f"ffprobe failed: {result.stderr.decode(errors='replace')[-600:]}")
        return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise DerivativeError(f"ffprobe failed: {exc}") from exc


def _number(value, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (ValueError, TypeError):
        return default


def _rate(value) -> float:
    try:
        return float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _rotations(stream: dict) -> list[float]:
    rotations = [
        _number(item["rotation"])
        for item in stream.get("side_data_list", [])
        if item.get("side_data_type") == "Display Matrix" and "rotation" in item
    ]
    if "rotate" in stream.get("tags", {}):
        rotations.append(_number(stream["tags"]["rotate"]))
    return rotations


def _display_size(stream: dict) -> tuple[int, int]:
    """Return the size after ffmpeg's default display-matrix autorotation."""
    width, height = int(stream["width"]), int(stream["height"])
    rotations = _rotations(stream)
    if rotations and math.isclose(rotations[0] % 180, 90, abs_tol=0.01):
        return height, width
    return width, height


def _top_level_boxes(path: Path) -> list[tuple[bytes, int]] | None:
    """(type, offset) of every top-level ISO-BMFF box, or None when the chain is damaged.

    Payloads are never read. The chain is intact only when each declared size fits in the file and
    the last box ends exactly at EOF, so a truncated download (partial `mdat`) reads as damaged.
    """
    try:
        size = path.stat().st_size
        boxes: list[tuple[bytes, int]] = []
        with path.open("rb") as handle:
            offset = 0
            while offset < size:
                if offset + 8 > size:
                    return None
                handle.seek(offset)
                box_size, box_type = struct.unpack(">I4s", handle.read(8))
                header = 8
                if box_size == 1:
                    if offset + 16 > size:
                        return None
                    box_size = struct.unpack(">Q", handle.read(8))[0]
                    header = 16
                elif box_size == 0:
                    box_size = size - offset
                if box_size < header or offset + box_size > size:
                    return None
                boxes.append((box_type, offset))
                offset += box_size
        return boxes
    except (OSError, struct.error):
        return None


def _faststart(path: Path) -> bool:
    """True when the first `moov` box precedes the first `mdat` box."""
    boxes = _top_level_boxes(path)
    if boxes is None:
        return False
    offsets: dict[bytes, int] = {}
    for kind, offset in boxes:
        offsets.setdefault(kind, offset)
    return b"moov" in offsets and b"mdat" in offsets and offsets[b"moov"] < offsets[b"mdat"]


def verify_derivative(path, profile: str) -> Probe:
    """Check every observable profile constraint and report all failures together."""
    spec = _profile(profile)
    path = Path(path)
    try:
        size = path.stat().st_size
        if not path.is_file() or size == 0:
            raise VerificationError(["file must be non-empty"])
    except OSError as exc:
        raise VerificationError([f"file does not exist or cannot be read: {exc}"]) from exc
    try:
        data = _probe(path)
    except DerivativeError as exc:
        raise VerificationError([str(exc)]) from exc
    problems: list[str] = []
    videos = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    audios = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    if len(videos) != 1:
        problems.append("expected exactly one video stream")
    stream = videos[0] if videos else {}
    codec, pix_fmt = stream.get("codec_name", ""), stream.get("pix_fmt", "")
    width, height = int(stream.get("width", 0)), int(stream.get("height", 0))
    sar = stream.get("sample_aspect_ratio")
    duration = None
    expected_codec = "mjpeg" if spec.kind == "image" else "h264"
    if codec != expected_codec:
        problems.append(f"codec must be {expected_codec}, got {codec}")
    formats = {"yuvj420p", "yuvj444p", "yuvj422p", "yuv420p"} if spec.kind == "image" else {"yuv420p"}
    if pix_fmt not in formats:
        problems.append(f"pix_fmt must be {'/'.join(sorted(formats))}, got {pix_fmt}")
    if spec.width is not None and (width, height) != (spec.width, spec.height):
        problems.append(f"size must be {spec.width}x{spec.height}, got {width}x{height}")
    # ffprobe 6.1 reports Pillow JPEG's unset SAR as N/A (sometimes omitted);
    # x264 with setsar=1 reports 1:1. 0:1 and arbitrary ratios are not square.
    square = {None, "N/A", "1:1"} if spec.kind == "image" else {"1:1"}
    if sar not in square:
        problems.append(f"sample_aspect_ratio must be square, got {sar}")
    if spec.kind == "image":
        try:
            with Image.open(path) as image:
                if image.getexif():
                    problems.append("image must not contain EXIF")
                if any(image.info.get(key) for key in ("xmp", "comment", "photoshop")):
                    problems.append("image must not contain XMP, IPTC or a JPEG comment")
        except (OSError, ValueError) as exc:
            problems.append(f"cannot inspect image EXIF: {exc}")
    else:
        if "mp4" not in data.get("format", {}).get("format_name", ""):
            problems.append("container must be mp4")
        if any(rotation != 0 for rotation in _rotations(stream)):
            problems.append("video must not contain rotation")
        fps = _rate(stream.get("avg_frame_rate"))
        if not 0 < fps <= 60:
            problems.append(f"avg_frame_rate must be > 0 and <= 60, got {fps}")
        duration = _number(data.get("format", {}).get("duration"))
        if not 0 < duration <= REEL_MAX_SECONDS + 0.1:
            problems.append(f"duration must be > 0 and <= {REEL_MAX_SECONDS + 0.1} s, got {duration}")
        if len(audios) > 1:
            problems.append("expected at most one audio stream")
        if any(s.get("codec_name") != "aac" for s in audios):
            problems.append("audio codec must be aac")
        if not _faststart(path):
            problems.append("mp4 must have faststart (moov before mdat)")
    if problems:
        raise VerificationError(problems)
    return Probe(spec.kind, codec, pix_fmt, width, height, sar, duration, size)


def _image(source: Path, target: Path, spec: Profile) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as original:
                # iPhone JPEGs with auxiliary pictures may be identified as MPO.
                # The initially opened frame is the primary photograph.
                if original.format not in {"HEIF", "HEIC", "JPEG", "MPO", "PNG"}:
                    raise DerivativeError(f"unsupported image format: {original.format}")
                # libheif decodes a truncated HEIC without an error and fills the missing tiles with a
                # flat green block (found on a cut iCloud original), so completeness is checked up front.
                # JPEG and PNG truncation already raises OSError in Pillow.
                if original.format in {"HEIF", "HEIC"} and _top_level_boxes(source) is None:
                    raise DerivativeError(f"HEIC file is incomplete or damaged (truncated download?): {source}")
                image = ImageOps.exif_transpose(original)
                icc = image.info.get("icc_profile")
                alpha = image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info
                if alpha:
                    image = image.convert("RGBA")
                if icc:
                    try:
                        image = ImageCms.profileToProfile(
                            image, ImageCms.ImageCmsProfile(io.BytesIO(icc)), _SRGB,
                            outputMode="RGBA" if alpha else "RGB",
                        )
                    except Exception:
                        # Broken or unsupported embedded profiles are treated as sRGB.
                        pass
                if alpha:
                    white = Image.new("RGB", image.size, "white")
                    white.paste(image, mask=image.getchannel("A"))
                    image = white
                else:
                    image = image.convert("RGB")
                upscaled = False
                if spec.width is not None:
                    upscaled = max(spec.width / image.width, spec.height / image.height) > 1
                    image = ImageOps.fit(image, (spec.width, spec.height), Image.Resampling.LANCZOS,
                                         centering=(0.5, 0.5))
                image.save(target, "JPEG", quality=92 if spec.name == "jpeg_full" else 90,
                           subsampling=2, optimize=True, icc_profile=_SRGB_BYTES, exif=b"",
                           comment=b"")  # Pillow would copy the source COM marker otherwise
                return upscaled
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise DerivativeError(f"cannot convert image {source}: {exc}") from exc


def _clock_check(now: Callable[[], datetime], locations) -> tuple[datetime | None, shabbat.Verdict]:
    try:
        at = now()
    except Exception as exc:
        return None, shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, f"clock failed: {exc}")
    return at, shabbat.check(at, locations)


def _boundary_check(now: Callable[[], datetime], locations, boundary: datetime) -> None:
    """Raise ShabbatPause unless the clock works and is strictly before the window start (fail closed)."""
    try:
        at = now()
        valid = isinstance(at, datetime) and at.tzinfo is not None and at.utcoffset() is not None
        crossed = valid and at >= boundary
    except Exception as exc:
        raise ShabbatPause(shabbat.Verdict(
            False, shabbat.Code.ERR_INTERNAL, f"clock failed: {exc}")) from exc
    if not valid or crossed:
        verdict = shabbat.check(at, locations)
        if verdict.allowed:
            verdict = shabbat.Verdict(False, shabbat.Code.IN_WINDOW, "stopped at the Shabbat window boundary")
        raise ShabbatPause(verdict)


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@contextmanager
def _exit_on_termination() -> Iterator[None]:
    """Turn SIGTERM/SIGHUP into SystemExit so the `finally` that stops ffmpeg runs.

    Python's default action for both is to die at once, which would leave ffmpeg encoding with nobody
    watching the Shabbat window. A handler the caller already installed is left alone, and so is any
    thread other than the main one (signals can only be handled there).
    """
    installed: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():
        def handler(signum, frame):
            raise SystemExit(128 + signum)
        for name in ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)
            if number is not None and signal.getsignal(number) is signal.SIG_DFL:
                installed[number] = signal.signal(number, handler)
    try:
        yield
    finally:
        for number, previous in installed.items():
            signal.signal(number, previous)


def _encode(command: list[str], target: Path, checkpoint: Callable[[], None]) -> None:
    nice = shutil.which("nice")
    if nice:
        command = [nice, "-n", "10", *command]
    with _exit_on_termination(), (target.parent / "stderr.log").open("w+b") as stderr:
        checkpoint()
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr)
        except OSError as exc:
            raise DerivativeError(f"cannot start ffmpeg: {exc}") from exc
        deadline = time.monotonic() + ENCODE_TIMEOUT_S
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    raise DerivativeError(f"ffmpeg exceeded {ENCODE_TIMEOUT_S} s timeout")
                try:
                    proc.wait(timeout=min(_POLL_S, remaining))
                except subprocess.TimeoutExpired:
                    pass
                checkpoint()
                if proc.returncode is not None:
                    break
            if proc.returncode:
                stderr.seek(0, os.SEEK_END)
                stderr.seek(max(0, stderr.tell() - 600))
                tail = stderr.read().decode(errors="replace")
                raise DerivativeError(f"ffmpeg failed ({proc.returncode}): {tail}")
        finally:
            _stop(proc)


def _video(source: Path, target: Path, start: float, length: float | None,
           checkpoint: Callable[[], None]) -> tuple[bool, float]:
    data = _probe(source)
    container = data.get("format", {}).get("format_name", "")
    if not _VIDEO_DEMUXERS & set(container.split(",")):
        raise DerivativeError(f"unsupported video container: {container or 'unknown'} (MOV, MP4 or Matroska only)")
    videos = [s for s in data.get("streams", []) if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic", 0)]
    duration = _number(data.get("format", {}).get("duration"))
    if not videos or duration <= 0:
        raise DerivativeError("source is not a video with a duration")
    effective = min(length if length is not None else math.inf, duration - start)
    if effective <= 0:
        raise DerivativeError("start_s must be before the end of the source")
    if effective > REEL_MAX_SECONDS:
        raise DerivativeError("source is longer than 90 s; caller must pass start_s/length_s")
    stream = videos[0]
    width, height = _display_size(stream)
    if width <= 0 or height <= 0:
        raise DerivativeError("source has invalid video dimensions")
    fps = max(1, min(30, round(_rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate")) or 30)))
    chain = f"fps={fps},"
    if stream.get("color_transfer") in {"arib-std-b67", "smpte2084"}:
        chain += ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                  "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p,")
    if width / height <= COVER_MAX_ASPECT:
        chain += "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
        factor = max(1080 / width, 1920 / height)
    else:
        chain += ("split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,"
                  "crop=1080:1920,boxblur=20:5[bg];"
                  "[b]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
                  "[bg][fg]overlay=(W-w)/2:(H-h)/2")
        factor = min(1080 / width, 1920 / height)
    chain += ",setsar=1,format=yuv420p"
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-protocol_whitelist", "file"]
    if start:
        command += ["-ss", str(start)]
    command += ["-i", str(source), "-t", str(min(effective, REEL_MAX_SECONDS)),
                "-filter_complex_threads", "2", "-filter_complex", f"[0:v:0]{chain}[v]",
                "-map", "[v]", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "medium",
                "-crf", "20", "-profile:v", "high", "-level:v", "4.2", "-pix_fmt", "yuv420p",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                "-color_range", "tv", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart",
                "-threads", "2", "-f", "mp4", str(target)]
    _encode(command, target, checkpoint)
    return factor > 1, min(effective, REEL_MAX_SECONDS)


def _cached(index: Path, out: Path, spec: Profile, source_hash: str) -> Derivative | None:
    try:
        record = json.loads(index.read_text())
        digest = record["sha256"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            return None
        target = out / digest[:2] / (digest + spec.ext)
        if (record["path"] != str(target.relative_to(out)) or record["profile"] != spec.name
                or record["source_sha256"] != source_hash or not isinstance(record["upscaled"], bool)):
            return None
        probe = verify_derivative(target, spec.name)
        if sha256_file(target) != digest:
            return None
        return Derivative(spec.name, source_hash, digest, target, probe.kind, probe.width, probe.height,
                          probe.duration_s, probe.size_bytes, record["upscaled"], True)
    except (OSError, ValueError, KeyError, TypeError, DerivativeError):
        return None


def _number_key(value: float) -> str:
    """Exact and readable: 1 -> "1", 0.8 -> "0.8", 3600.123 -> "3600.123" (`:g` would round to 6 digits)."""
    value = float(value)
    return str(int(value)) if value.is_integer() else repr(value)


def _clip_key(profile: str, start_s: float, length_s: float | None) -> str:
    if start_s == 0 and length_s is None:
        return profile
    return f"{profile}@{_number_key(start_s)}+{'None' if length_s is None else _number_key(length_s)}"


def make_derivative(source, profile: str, out_dir, *, locations=(), source_sha256=None,
                    start_s=0.0, length_s=None, now: Callable[[], datetime] | None = None) -> Derivative:
    """Gate first, then verify and atomically publish a derivative and its resume index.

    `source_sha256`, when given, is the caller's expectation and is checked against the bytes of the original
    (a stale Asset record must not bind a derivative to the wrong provenance). `now` is for tests only;
    production callers leave it out so the real clock decides.
    """
    clock = now if now is not None else lambda: datetime.now(timezone.utc)
    _, verdict = _clock_check(clock, locations)
    if not verdict.allowed:
        raise ShabbatPause(verdict)
    boundary = verdict.window.start

    def checkpoint() -> None:
        _boundary_check(clock, locations, boundary)

    spec = _profile(profile)
    if (not isinstance(start_s, (int, float)) or not math.isfinite(start_s) or start_s < 0
            or (length_s is not None and (not isinstance(length_s, (int, float))
                or not math.isfinite(length_s) or length_s <= 0))):
        raise DerivativeError("start_s must be >= 0; length_s must be > 0 or None (finite seconds)")
    if source_sha256 is not None and (not isinstance(source_sha256, str) or not _SHA256.fullmatch(source_sha256)):
        raise DerivativeError("source_sha256 must be 64 lowercase hexadecimal characters")
    try:
        source, out = Path(source).resolve(), Path(out_dir).resolve()
        source_hash = sha256_file(source)
        if source_sha256 is not None and source_sha256 != source_hash:
            raise DerivativeError(f"source_sha256 does not match the original: {source_sha256} != {source_hash}")
        checkpoint()
        index = out / "index" / source_hash / (_clip_key(spec.name, start_s, length_s) + ".json")
        cached = _cached(index, out, spec, source_hash)
        if cached is not None:
            return cached
        out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".tmp-", dir=out) as temp:
            target = Path(temp) / ("output" + spec.ext)
            expected = None
            if spec.kind == "image":
                upscaled = _image(source, target, spec)
            else:
                upscaled, expected = _video(source, target, start_s, length_s, checkpoint)
            probe = verify_derivative(target, profile)
            # ffmpeg exits 0 on a truncated input and just encodes what it could read.
            if expected is not None and abs(probe.duration_s - expected) > max(0.5, 0.03 * expected):
                raise DerivativeError(f"output lasts {probe.duration_s:.2f} s but the source promised "
                                      f"{expected:.2f} s: the source is truncated or damaged")
            digest = sha256_file(target)
            checkpoint()  # nothing becomes visible to other stages inside the window
            final = out / digest[:2] / (digest + spec.ext)
            final.parent.mkdir(parents=True, exist_ok=True)
            if not final.exists() or sha256_file(final) != digest:
                os.replace(target, final)
            result = Derivative(profile, source_hash, digest, final, probe.kind, probe.width, probe.height,
                                probe.duration_s, probe.size_bytes, upscaled, False)
            record = asdict(result)
            record["path"] = str(final.relative_to(out))
            staged_index = Path(temp) / "index.json"
            staged_index.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            index.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged_index, index)
            return result
    except OSError as exc:
        raise DerivativeError(f"cannot create derivative: {exc}") from exc


def main(argv: list[str] | None = None, *, clock: Callable[[], datetime] | None = None) -> int:
    """`clock` is a test hook. The command line has no time override: the real clock always decides."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, choices=PROFILES)
    parser.add_argument("--out", required=True)
    parser.add_argument("--preset", action="append", default=[], choices=sorted(shabbat.PRESETS))
    parser.add_argument("--start", type=float, default=0.0)
    parser.add_argument("--length", type=float)
    parser.add_argument("sources", nargs="+")
    args = parser.parse_args(argv)
    failed = False
    for source in args.sources:
        try:
            result = make_derivative(source, args.profile, args.out,
                                     locations=[shabbat.PRESETS[name] for name in args.preset],
                                     start_s=args.start, length_s=args.length, now=clock)
            record = asdict(result)
            record["path"] = str(result.path)
            record["source"] = source
        except ShabbatPause as exc:
            print(json.dumps(exc.verdict.as_dict(), ensure_ascii=False))
            return shabbat.EXIT_CODES.get(exc.verdict.code, shabbat.EXIT_ERROR)
        except DerivativeError as exc:
            failed = True
            record = {"source": source, "error": str(exc)}
        print(json.dumps(record, ensure_ascii=False))
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
