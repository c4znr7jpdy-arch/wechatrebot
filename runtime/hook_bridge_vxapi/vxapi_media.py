"""Media pre-processing (§6) and inbound XML CDN parsers for VXRobot 4.2.2.13."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
from html import unescape
import io
import json
import logging
import math
from pathlib import Path
import re
import shutil
import uuid
import xml.etree.ElementTree as ET

from PIL import Image, ImageOps, UnidentifiedImageError

from .media import MediaError


logger = logging.getLogger(__name__)

IMAGE_THUMB_MAX_EDGE = 180
LINK_CARD_THUMB_MAX_BYTES = 24 * 1024
IMAGE_MID_MAX_EDGE = 1280
IMAGE_ORIG_MAX_WIDTH = 5000
IMAGE_ORIG_MAX_HEIGHT = 3750
VOICE_MAX_DURATION_MS = 60_000
VIDEO_MAX_WIDTH = 1280
VIDEO_MAX_HEIGHT = 720
VIDEO_MAX_FPS = 30.0
_TOOL_TIMEOUT_SECONDS = 120.0
_TOOL_CLEANUP_TIMEOUT_SECONDS = 5.0
_SUPPORTED_VIDEO_CODECS = frozenset({"h264", "hevc", "h265"})
_SUPPORTED_AUDIO_CODECS = frozenset({"aac", "mp3", ""})
# Bundled commercial FFmpeg is LGPL-only (no GPL libx264). Prefer Windows
# MediaFoundation H.264 for speed, then LGPL OpenH264 for universal CPU
# portability, and retain libx264 for developer/GPL FFmpeg environments.
_H264_ENCODER_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "h264_mf",
        ("-c:v", "h264_mf", "-pix_fmt", "yuv420p", "-b:v", "1700k", "-maxrate", "2800k"),
    ),
    (
        "libopenh264",
        ("-c:v", "libopenh264", "-pix_fmt", "yuv420p", "-b:v", "1700k", "-maxrate", "2800k"),
    ),
    (
        "libx264",
        (
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            "1700k",
            "-maxrate",
            "2800k",
            "-bufsize",
            "3400k",
        ),
    ),
)
_H264_ENCODER_FLAGS: dict[str, tuple[str, ...]] = dict(_H264_ENCODER_SPECS)
_ENCODER_CACHE: dict[str, tuple[str, ...]] = {}


class VxApiMediaError(MediaError):
    """Raised when outbound media cannot be prepared to meet 4.2.2.13 standards."""


@dataclass(frozen=True, slots=True)
class PreparedVxImage:
    thumb_path: Path
    mid_path: Path
    original_path: Path | None
    cleanup_paths: tuple[Path, ...]

    def cleanup(self) -> None:
        for path in self.cleanup_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


@dataclass(frozen=True, slots=True)
class PreparedVxCardThumb:
    thumb_path: Path
    mid_path: Path
    thumb_md5: str
    thumb_size: int
    thumb_width: int
    thumb_height: int
    cleanup_paths: tuple[Path, ...]

    def cleanup(self) -> None:
        for path in self.cleanup_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


@dataclass(frozen=True, slots=True)
class PreparedVxVoice:
    silk_path: Path
    duration_ms: int
    cleanup_paths: tuple[Path, ...]

    def cleanup(self) -> None:
        for path in self.cleanup_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


@dataclass(frozen=True, slots=True)
class PreparedVxVideo:
    video_path: Path
    cover_path: Path | None
    play_length: int
    video_length: int
    cover_length: int
    cleanup_paths: tuple[Path, ...]

    def stage_local_send(self, media_root: Path) -> Path:
        """Give the asynchronous local sender a path independent of both caches."""
        if self.video_path in self.cleanup_paths:
            # This MP4 is already private. Don't rename an open file on Windows.
            return self.video_path
        # The parser owns the input and may remove it on return.
        staged = _temp_path(media_root, ".mp4")
        try:
            shutil.copyfile(self.video_path, staged)
            if not self.video_length or staged.stat().st_size != self.video_length:
                raise VxApiMediaError("incomplete local video")
            return staged
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

    def cleanup(self, *, keep: Path | None = None) -> None:
        for path in self.cleanup_paths:
            if path == keep:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


@dataclass(frozen=True, slots=True)
class InboundCdnDescriptor:
    file_id: str
    aes_key: str
    file_type: int
    file_size: int = 0
    file_key: str = ""


@dataclass(frozen=True, slots=True)
class EmojiDescriptor:
    md5: str
    size: int
    cdn_url: str = ""
    encrypt_url: str = ""
    aes_key: str = ""


def _temp_path(media_root: Path, suffix: str) -> Path:
    root = media_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    cleaned = suffix if suffix.startswith(".") else f".{suffix}"
    return root / f"bridge-vx-{uuid.uuid4().hex}{cleaned.lower()}"


def _to_rgb(image: Image.Image) -> Image.Image:
    frame = ImageOps.exif_transpose(image)
    if frame.mode in {"RGBA", "LA"} or (
        frame.mode == "P" and "transparency" in frame.info
    ):
        rgba = frame.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return frame.convert("RGB") if frame.mode != "RGB" else frame.copy()


def _save_resized_jpeg(
    rgb: Image.Image,
    destination: Path,
    *,
    max_width: int,
    max_height: int,
    quality: int,
) -> None:
    copy = rgb.copy()
    if copy.width > max_width or copy.height > max_height:
        copy.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
    copy.save(destination, format="JPEG", quality=quality, optimize=True)


def prepare_image_sync(source: Path, media_root: Path) -> PreparedVxImage:
    """Prepare JPEG thumb (<=180), mid (<=1280), and optional original (<=5000x3750)."""
    resolved = source.expanduser().resolve()
    if not resolved.is_file():
        raise VxApiMediaError(f"image file does not exist: {resolved}")
    created: list[Path] = []
    try:
        with Image.open(resolved) as img:
            rgb = _to_rgb(img)
        thumb_path = _temp_path(media_root, ".jpg")
        created.append(thumb_path)
        _save_resized_jpeg(
            rgb,
            thumb_path,
            max_width=IMAGE_THUMB_MAX_EDGE,
            max_height=IMAGE_THUMB_MAX_EDGE,
            quality=80,
        )
        mid_path = _temp_path(media_root, ".jpg")
        created.append(mid_path)
        _save_resized_jpeg(
            rgb,
            mid_path,
            max_width=IMAGE_MID_MAX_EDGE,
            max_height=IMAGE_MID_MAX_EDGE,
            quality=75,
        )
        original_path: Path | None = None
        if max(rgb.width, rgb.height) > IMAGE_MID_MAX_EDGE:
            original_path = _temp_path(media_root, ".jpg")
            created.append(original_path)
            _save_resized_jpeg(
                rgb,
                original_path,
                max_width=IMAGE_ORIG_MAX_WIDTH,
                max_height=IMAGE_ORIG_MAX_HEIGHT,
                quality=90,
            )
        return PreparedVxImage(
            thumb_path=thumb_path,
            mid_path=mid_path,
            original_path=original_path,
            cleanup_paths=tuple(created),
        )
    except BaseException as exc:
        for path in created:
            path.unlink(missing_ok=True)
        if isinstance(exc, (OSError, ValueError, UnidentifiedImageError)):
            raise VxApiMediaError(f"failed to prepare JPEG image: {exc}") from exc
        raise


async def prepare_image(source: Path, media_root: Path) -> PreparedVxImage:
    return await asyncio.to_thread(prepare_image_sync, source, media_root)


def prepare_link_card_thumb_sync(
    image_bytes: bytes,
    media_root: Path,
    *,
    max_thumb_bytes: int = LINK_CARD_THUMB_MAX_BYTES,
) -> PreparedVxCardThumb:
    """Prepare a compact JPEG cover thumbnail (<=24 KiB) for WeChat type=5 link cards."""
    if not image_bytes:
        raise VxApiMediaError("empty link card cover image")
    created: list[Path] = []
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = _to_rgb(img)
        thumb_path = _temp_path(media_root, ".jpg")
        created.append(thumb_path)
        thumb_width = 0
        thumb_height = 0
        thumb_data = b""
        for edge, quality in (
            (IMAGE_THUMB_MAX_EDGE, 78),
            (IMAGE_THUMB_MAX_EDGE, 62),
            (IMAGE_THUMB_MAX_EDGE, 46),
            (140, 52),
            (120, 42),
            (96, 36),
        ):
            copy = rgb.copy()
            if copy.width > edge or copy.height > edge:
                copy.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            copy.save(thumb_path, format="JPEG", quality=quality, optimize=True)
            thumb_data = thumb_path.read_bytes()
            thumb_width, thumb_height = copy.size
            if len(thumb_data) <= max_thumb_bytes:
                break
        if not thumb_data:
            raise VxApiMediaError("failed to encode link card thumbnail JPEG")
        mid_path = _temp_path(media_root, ".jpg")
        created.append(mid_path)
        _save_resized_jpeg(
            rgb,
            mid_path,
            max_width=360,
            max_height=360,
            quality=72,
        )
        return PreparedVxCardThumb(
            thumb_path=thumb_path,
            mid_path=mid_path,
            thumb_md5=hashlib.md5(thumb_data).hexdigest(),  # noqa: S324 - WeChat protocol field
            thumb_size=len(thumb_data),
            thumb_width=thumb_width,
            thumb_height=thumb_height,
            cleanup_paths=tuple(created),
        )
    except BaseException as exc:
        for path in created:
            path.unlink(missing_ok=True)
        if isinstance(exc, (OSError, ValueError, UnidentifiedImageError)):
            raise VxApiMediaError(
                f"failed to prepare link card thumbnail JPEG: {exc}"
            ) from exc
        raise


async def prepare_link_card_thumb(
    image_bytes: bytes,
    media_root: Path,
    *,
    max_thumb_bytes: int = LINK_CARD_THUMB_MAX_BYTES,
) -> PreparedVxCardThumb:
    return await asyncio.to_thread(
        prepare_link_card_thumb_sync,
        image_bytes,
        media_root,
        max_thumb_bytes=max_thumb_bytes,
    )


def _silk_duration_ms(data: bytes) -> int:
    """Count 20ms SILK frames inside a WeChat SILK v3 stream."""
    offset = 0
    if data.startswith(b"\x02#!SILK_V3"):
        offset = 10
    elif data.startswith(b"#!SILK_V3"):
        offset = 9
    else:
        return 0
    frames = 0
    total = len(data)
    while offset + 2 <= total:
        frame_len = int.from_bytes(data[offset : offset + 2], "little", signed=True)
        offset += 2
        if frame_len <= 0:
            break
        if offset + frame_len > total:
            break
        offset += frame_len
        frames += 1
    return frames * 20


def _is_silk_bytes(header: bytes) -> bool:
    return header.startswith((b"\x02#!SILK_V3", b"#!SILK_V3"))


async def _run_tool(executable: str, *arguments: str) -> str:
    resolved = shutil.which(executable)
    if not resolved:
        raise VxApiMediaError(f"{executable} is not available on PATH")
    try:
        process = await asyncio.create_subprocess_exec(
            resolved,
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise VxApiMediaError(f"failed to run {executable}: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_TOOL_TIMEOUT_SECONDS
        )
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(
                process.communicate(), timeout=_TOOL_CLEANUP_TIMEOUT_SECONDS
            )
        except TimeoutError:
            logger.warning("%s output did not close after termination", executable)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise VxApiMediaError(
            f"{executable} timed out after {_TOOL_TIMEOUT_SECONDS:g}s"
        ) from exc
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()[-500:]
        raise VxApiMediaError(
            f"{executable} failed (code={process.returncode}): {detail}"
        )
    return stdout.decode("utf-8", errors="replace")


async def _resolve_h264_encoders(
    tool_runner: Callable[..., Any],
    explicit: Sequence[str] | None = None,
) -> tuple[str, ...]:
    if explicit is not None:
        cleaned = tuple(name for name in explicit if name in _H264_ENCODER_FLAGS)
        if cleaned:
            return cleaned
    default_order = tuple(name for name, _ in _H264_ENCODER_SPECS)
    if tool_runner is not _run_tool:
        return default_order
    resolved = shutil.which("ffmpeg") or "ffmpeg"
    cached = _ENCODER_CACHE.get(resolved)
    if cached is not None:
        return cached
    try:
        output = await tool_runner("ffmpeg", "-hide_banner", "-encoders")
    except VxApiMediaError:
        return default_order
    available: set[str] = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            available.add(parts[1].strip())
    selected = tuple(name for name in default_order if name in available)
    result = selected or default_order
    _ENCODER_CACHE[resolved] = result
    return result


def _encode_pcm_to_silk(pcm_path: Path, silk_path: Path) -> None:
    try:
        import pilk  # type: ignore[import-not-found]
    except ImportError as exc:
        raise VxApiMediaError(
            "pilk is required to encode voice into WeChat SILK v3"
        ) from exc
    pilk.encode(str(pcm_path), str(silk_path), pcm_rate=24000, tencent=True)


async def prepare_voice(
    source: Path,
    media_root: Path,
    *,
    tool_runner: Callable[..., Any] = _run_tool,
    silk_encoder: Callable[[Path, Path], None] = _encode_pcm_to_silk,
) -> PreparedVxVoice:
    """Ensure voice media is valid 24kHz mono WeChat SILK v3 (<=60s)."""
    resolved = source.expanduser().resolve()
    if not resolved.is_file():
        raise VxApiMediaError(f"voice file does not exist: {resolved}")

    def _read_header() -> bytes:
        with resolved.open("rb") as fh:
            return fh.read(16)

    header = await asyncio.to_thread(_read_header)
    if _is_silk_bytes(header):
        raw_bytes = await asyncio.to_thread(resolved.read_bytes)
        duration_ms = max(1000, _silk_duration_ms(raw_bytes))
        if duration_ms > VOICE_MAX_DURATION_MS:
            raise VxApiMediaError(
                f"voice duration {duration_ms}ms exceeds 60s limit"
            )
        if raw_bytes.startswith(b"\x02#!SILK_V3"):
            return PreparedVxVoice(
                silk_path=resolved, duration_ms=duration_ms, cleanup_paths=()
            )
        normalized = _temp_path(media_root, ".silk")
        await asyncio.to_thread(normalized.write_bytes, b"\x02" + raw_bytes)
        return PreparedVxVoice(
            silk_path=normalized,
            duration_ms=duration_ms,
            cleanup_paths=(normalized,),
        )

    probe_text = await tool_runner(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(resolved),
    )
    try:
        duration_sec = float(json.loads(probe_text)["format"]["duration"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise VxApiMediaError("voice duration cannot be read") from exc
    if not math.isfinite(duration_sec) or duration_sec <= 0:
        raise VxApiMediaError("voice duration must be positive")
    duration_ms = max(1000, int(round(duration_sec * 1000)))
    if duration_ms > VOICE_MAX_DURATION_MS:
        raise VxApiMediaError(
            f"voice duration {duration_sec:.1f}s exceeds 60s limit"
        )

    pcm_path = _temp_path(media_root, ".pcm")
    silk_path = _temp_path(media_root, ".silk")
    try:
        await tool_runner(
            "ffmpeg",
            "-y",
            "-i",
            str(resolved),
            "-vn",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-f",
            "s16le",
            str(pcm_path),
        )
        await asyncio.to_thread(silk_encoder, pcm_path, silk_path)
        if not silk_path.is_file() or silk_path.stat().st_size <= 0:
            raise VxApiMediaError("SILK encoder produced an empty file")
        raw_silk = await asyncio.to_thread(silk_path.read_bytes)
        if not _is_silk_bytes(raw_silk[:16]):
            raise VxApiMediaError("SILK output missing #!SILK_V3 header")
        if not raw_silk.startswith(b"\x02#!SILK_V3"):
            raw_silk = b"\x02" + raw_silk
            await asyncio.to_thread(silk_path.write_bytes, raw_silk)
        silk_ms = _silk_duration_ms(raw_silk)
        return PreparedVxVoice(
            silk_path=silk_path,
            duration_ms=silk_ms or duration_ms,
            cleanup_paths=(silk_path,),
        )
    except BaseException:
        silk_path.unlink(missing_ok=True)
        raise
    finally:
        pcm_path.unlink(missing_ok=True)


def _parse_fps(raw_rate: Any) -> float:
    text = str(raw_rate or "").strip()
    if not text or text == "0/0":
        return 0.0
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            d = float(den)
            return float(num) / d if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _looks_like_fmp4(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(64 * 1024)
    except OSError:
        return False
    return b"moof" in head


async def prepare_video(
    source: Path,
    media_root: Path,
    *,
    tool_runner: Callable[..., Any] = _run_tool,
    h264_encoders: Sequence[str] | None = None,
) -> PreparedVxVideo:
    """Validate/transcode video to 4.2.2.13 §6.4 standards and extract JPEG cover."""
    resolved = source.expanduser().resolve()
    if not resolved.is_file():
        raise VxApiMediaError(f"video file does not exist: {resolved}")

    probe_text = await tool_runner(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration,format_name:format_tags=major_brand:stream=codec_type,codec_name,codec_tag_string,"
        "width,height,avg_frame_rate,r_frame_rate",
        "-of",
        "json",
        str(resolved),
    )
    try:
        probe = json.loads(probe_text)
        duration = float(probe["format"]["duration"])
        format_name = str(probe["format"].get("format_name", "")).casefold()
        streams = probe.get("streams") or []
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise VxApiMediaError("video metadata cannot be read") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise VxApiMediaError("video duration must be positive")

    video_stream = next(
        (s for s in streams if isinstance(s, Mapping) and s.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise VxApiMediaError("video file has no video stream")
    audio_stream = next(
        (s for s in streams if isinstance(s, Mapping) and s.get("codec_type") == "audio"),
        None,
    )

    v_codec = str(video_stream.get("codec_name", "")).casefold()
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    fps = max(
        _parse_fps(video_stream.get("avg_frame_rate")),
        _parse_fps(video_stream.get("r_frame_rate")),
    )
    tag = str(video_stream.get("codec_tag_string", "")).casefold()
    a_codec = str(audio_stream.get("codec_name", "")).casefold() if audio_stream else ""

    compatible_streams = (
        v_codec in _SUPPORTED_VIDEO_CODECS
        and 0 < width <= VIDEO_MAX_WIDTH
        and 0 < height <= VIDEO_MAX_HEIGHT
        and 0 < fps <= VIDEO_MAX_FPS
        and tag in ({"avc1"} if v_codec == "h264" else {"hvc1", "hev1"})
        and a_codec in _SUPPORTED_AUDIO_CODECS
    )

    cleanup: list[Path] = []
    final_video = resolved
    cover_path = _temp_path(media_root, ".jpg")
    cleanup.append(cover_path)
    try:
        # 10531 needs a local MP4, even when the source was a MOV. Rewrap
        # compatible streams (including fragmented MP4) without quality loss.
        brand = str(probe["format"].get("tags", {}).get("major_brand", "")).strip()
        if compatible_streams and (
            resolved.suffix.lower() != ".mp4"
            or "mp4" not in format_name.split(",")
            or brand == "qt"
            or await asyncio.to_thread(_looks_like_fmp4, resolved)
        ):
            remuxed = _temp_path(media_root, ".mp4")
            cleanup.append(remuxed)
            try:
                await tool_runner(
                    "ffmpeg", "-y", "-i", str(resolved), "-map", "0:V:0",
                    "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(remuxed),
                )
                if not remuxed.is_file() or not remuxed.stat().st_size:
                    raise VxApiMediaError("empty remuxed MP4")
                final_video = remuxed
            except VxApiMediaError:
                compatible_streams = False
        if not compatible_streams:
            transcoded = _temp_path(media_root, ".mp4")
            cleanup.append(transcoded)
            scale_filter = (
                f"scale='min({VIDEO_MAX_WIDTH},iw)':'min({VIDEO_MAX_HEIGHT},ih)'"
                ":force_original_aspect_ratio=decrease,"
                "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
            )
            encoders = await _resolve_h264_encoders(tool_runner, h264_encoders)
            last_error: VxApiMediaError | None = None
            for encoder in encoders:
                transcoded.unlink(missing_ok=True)
                args = [
                    "-y",
                    "-i",
                    str(resolved),
                    "-map", "0:V:0",
                    "-map", "0:a:0?",
                    "-vf",
                    scale_filter,
                    "-r",
                    "30",
                    *_H264_ENCODER_FLAGS[encoder],
                    "-movflags",
                    "+faststart",
                ]
                if audio_stream is not None:
                    args.extend(["-c:a", "aac", "-b:a", "128k"])
                else:
                    args.append("-an")
                args.append(str(transcoded))
                try:
                    await tool_runner("ffmpeg", *args)
                    if not transcoded.is_file() or transcoded.stat().st_size <= 0:
                        raise VxApiMediaError(
                            f"video transcode with {encoder} produced an empty file"
                        )
                    last_error = None
                    break
                except VxApiMediaError as exc:
                    last_error = exc
                    logger.warning(
                        "vxapi video transcode with %s failed (%s); trying next H.264 encoder",
                        encoder,
                        exc,
                    )
            if last_error is not None:
                raise last_error
            final_video = transcoded

        # Only the CDN route requires a separately extracted JPEG. The local
        # video command accepts a validated 720p MP4 without a separate cover.
        try:
            await tool_runner(
                "ffmpeg", "-y", "-i", str(final_video), "-map", "0:V:0",
                "-frames:v", "1", "-q:v", "3", str(cover_path),
            )
            if not cover_path.is_file() or cover_path.stat().st_size <= 0:
                raise VxApiMediaError("empty video cover")
        except (MediaError, OSError):
            cover_path = None
        return PreparedVxVideo(
            video_path=final_video,
            cover_path=cover_path,
            play_length=max(1, math.ceil(duration)),
            video_length=final_video.stat().st_size,
            cover_length=cover_path.stat().st_size if cover_path else 0,
            cleanup_paths=tuple(cleanup),
        )
    except BaseException:
        for path in cleanup:
            path.unlink(missing_ok=True)
        raise


_XML_SENDER_PREFIX_RE = re.compile(
    r"^[^:\s<>]{1,128}:\s*\r?\n(?=\s*(?:<|&lt;))",
    re.DOTALL,
)
_CDATA_SPLIT_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)
_BARE_AMPERSAND_RE = re.compile(
    r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)",
    re.IGNORECASE,
)


def _escape_bare_ampersands(xml: str) -> str:
    parts = _CDATA_SPLIT_RE.split(xml)
    for index in range(0, len(parts), 2):
        parts[index] = _BARE_AMPERSAND_RE.sub("&amp;", parts[index])
    return "".join(parts)


def _parse_xml(raw: str) -> ET.Element | None:
    candidate = str(raw or "").strip()
    if not candidate or len(candidate) > 2 * 1024 * 1024:
        return None
    candidate = _XML_SENDER_PREFIX_RE.sub("", candidate, count=1).strip()
    if "<!doctype" in candidate.casefold() or "<!entity" in candidate.casefold():
        return None
    for _ in range(5):
        try:
            return ET.fromstring(candidate)
        except ET.ParseError:
            sanitized = _escape_bare_ampersands(candidate)
            if sanitized != candidate:
                try:
                    return ET.fromstring(sanitized)
                except ET.ParseError:
                    pass
            next_val = unescape(candidate)
            if next_val == candidate:
                return None
            candidate = _XML_SENDER_PREFIX_RE.sub("", next_val, count=1).strip()
    return None


def _norm_key(name: str) -> str:
    return re.sub(r"[_-]", "", name.rsplit("}", 1)[-1]).lower()


def _tag_attrs(root: ET.Element, tag_name: str) -> dict[str, str]:
    wanted = _norm_key(tag_name)
    for node in root.iter():
        if _norm_key(node.tag) == wanted:
            attrs = {_norm_key(k): str(v).strip() for k, v in node.attrib.items() if v}
            for child in node:
                text = (child.text or "").strip()
                if text:
                    attrs.setdefault(_norm_key(child.tag), text)
            return attrs
    return {}


def _positive_int(values: Mapping[str, str], *keys: str) -> int:
    for key in keys:
        raw = values.get(_norm_key(key), "")
        if not raw:
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        if val > 0:
            return val
    return 0


def _first_str(values: Mapping[str, str], *keys: str) -> str:
    for key in keys:
        val = values.get(_norm_key(key), "").strip()
        if val:
            return val
    return ""


def extract_voice_cdn(raw_msg: str) -> InboundCdnDescriptor | None:
    root = _parse_xml(raw_msg)
    if root is None:
        return None
    attrs = _tag_attrs(root, "voicemsg")
    if not attrs:
        return None
    file_id = _first_str(attrs, "voiceurl", "cdnvoiceurl", "fileid")
    aes_key = _first_str(attrs, "aeskey", "cdnaeskey")
    if not file_id or not aes_key:
        return None
    return InboundCdnDescriptor(
        file_id=file_id,
        aes_key=aes_key,
        file_type=15,
        file_size=_positive_int(attrs, "length", "totallen"),
    )


def extract_video_cdn(raw_msg: str) -> InboundCdnDescriptor | None:
    root = _parse_xml(raw_msg)
    if root is None:
        return None
    attrs = _tag_attrs(root, "videomsg")
    if not attrs:
        return None
    # Pair standard video URL with standard aeskey/length first, then raw video
    # URL with its matching raw key/length so keys and handles never mismatch.
    standard_url = _first_str(attrs, "cdnvideourl")
    standard_key = _first_str(attrs, "aeskey")
    if standard_url and standard_key:
        return InboundCdnDescriptor(
            file_id=standard_url,
            aes_key=standard_key,
            file_type=4,
            file_size=_positive_int(attrs, "length", "rawlength"),
        )
    raw_url = _first_str(attrs, "cdnrawvideourl")
    raw_key = _first_str(attrs, "cdnrawvideoaeskey", "aeskey")
    if raw_url and raw_key:
        return InboundCdnDescriptor(
            file_id=raw_url,
            aes_key=raw_key,
            file_type=4,
            file_size=_positive_int(attrs, "rawlength", "length"),
        )
    file_id = _first_str(attrs, "fileid")
    fallback_key = _first_str(attrs, "aeskey", "cdnrawvideoaeskey")
    if not file_id or not fallback_key:
        return None
    return InboundCdnDescriptor(
        file_id=file_id,
        aes_key=fallback_key,
        file_type=4,
        file_size=_positive_int(attrs, "length", "rawlength"),
    )


def extract_file_cdn(raw_msg: str) -> InboundCdnDescriptor | None:
    root = _parse_xml(raw_msg)
    if root is None:
        return None
    attrs = _tag_attrs(root, "appattach")
    if not attrs:
        return None
    file_id = _first_str(attrs, "cdnattachurl", "attachid")
    aes_key = _first_str(attrs, "aeskey", "cdnaeskey")
    if not file_id or not aes_key:
        return None
    return InboundCdnDescriptor(
        file_id=file_id,
        aes_key=aes_key,
        file_type=5,
        file_size=_positive_int(attrs, "totallen", "length"),
        file_key=_first_str(attrs, "filekey"),
    )


def extract_emoji_metadata(raw_msg: str) -> EmojiDescriptor | None:
    root = _parse_xml(raw_msg)
    if root is None:
        return None
    attrs = _tag_attrs(root, "emoji")
    if not attrs:
        return None
    md5 = _first_str(attrs, "md5")
    size = _positive_int(attrs, "len", "size")
    if not md5 and not _first_str(attrs, "cdnurl", "encrypturl"):
        return None
    return EmojiDescriptor(
        md5=md5.lower(),
        size=size,
        cdn_url=_first_str(attrs, "cdnurl"),
        encrypt_url=_first_str(attrs, "encrypturl"),
        aes_key=_first_str(attrs, "aeskey"),
    )
