"""Inspeção de arquivos de vídeo e áudio via ffprobe para decisão e avaliação de reencode."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = frozenset(
    {
        ".mkv",
        ".mp4",
        ".m4v",
        ".avi",
        ".mov",
        ".webm",
        ".ts",
        ".m2ts",
        ".flv",
        ".wmv",
        ".ogm",
    }
)

LOSSLESS_AUDIO_CODECS = frozenset(
    {
        "flac",
        "alac",
        "truehd",
        "mlp",
        "wavpack",
        "ape",
        "tta",
    }
)


@dataclass(frozen=True)
class VideoStreamInfo:
    index: int
    codec_name: str
    width: int
    height: int
    pix_fmt: str
    bit_depth: int | None
    bit_rate: int | None
    duration_sec: float | None


@dataclass(frozen=True)
class AudioStreamInfo:
    index: int
    stream_order: int
    codec_name: str
    channels: int
    channel_layout: str
    sample_rate: int | None
    bit_rate: int | None
    language: str | None
    title: str | None

    @property
    def bitrate_kbps(self) -> float | None:
        if self.bit_rate is None or self.bit_rate <= 0:
            return None
        return round(self.bit_rate / 1000.0, 1)


@dataclass(frozen=True)
class MediaInfo:
    path: Path
    file_size_bytes: int
    format_name: str
    duration_sec: float | None
    video_streams: list[VideoStreamInfo]
    audio_streams: list[AudioStreamInfo]
    subtitle_count: int
    attachment_count: int

    @property
    def primary_video(self) -> VideoStreamInfo | None:
        return self.video_streams[0] if self.video_streams else None


def is_video_file(path: Path) -> bool:
    """Retorna True se o arquivo tiver extensão de vídeo suportada."""
    return path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS


def is_lossless_audio(codec_name: str) -> bool:
    """Retorna True se o codec de áudio for sem perdas (FLAC, PCM, TrueHD, etc.)."""
    lower = codec_name.lower()
    return lower in LOSSLESS_AUDIO_CODECS or lower.startswith("pcm_")


def estimate_stream_bytes(bit_rate: int | None, duration_sec: float | None) -> int | None:
    """Estima o tamanho em bytes de uma faixa a partir de bitrate (bps) e duração (s)."""
    if not bit_rate or bit_rate <= 0 or not duration_sec or duration_sec <= 0:
        return None
    return int((bit_rate * duration_sec) / 8.0)


def _parse_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(str(value).strip())
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(str(value).strip())
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def _extract_stream_bitrate(stream: dict[str, Any]) -> int | None:
    direct = _parse_int(stream.get("bit_rate"))
    if direct is not None:
        return direct
    tags = stream.get("tags") or {}
    if isinstance(tags, dict):
        for key, value in tags.items():
            key_upper = str(key).upper()
            if key_upper == "BPS" or key_upper.startswith("BPS-"):
                bps = _parse_int(value)
                if bps is not None:
                    return bps
    return None


def _infer_bit_depth(stream: dict[str, Any]) -> int | None:
    raw_bits = _parse_int(stream.get("bits_per_raw_sample"))
    if raw_bits is not None:
        return raw_bits
    pix_fmt = str(stream.get("pix_fmt") or "").lower()
    if "12" in pix_fmt:
        return 12
    if "10" in pix_fmt:
        return 10
    if pix_fmt:
        return 8
    return None


def probe_media(path: Path) -> MediaInfo:
    """Executa ffprobe em um arquivo de mídia e retorna metadados estruturados."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        stderr = proc.stderr.strip() or "sem detalhes"
        raise RuntimeError(f"ffprobe falhou em '{path}': {stderr}")

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Saída JSON inválida do ffprobe em '{path}': {exc}") from exc

    fmt = data.get("format") or {}
    duration_format = _parse_float(fmt.get("duration"))
    format_name = str(fmt.get("format_name") or "")

    video_streams: list[VideoStreamInfo] = []
    audio_streams: list[AudioStreamInfo] = []
    subtitle_count = 0
    attachment_count = 0

    audio_order = 0
    for stream in data.get("streams") or []:
        codec_type = str(stream.get("codec_type") or "")
        disposition = stream.get("disposition") or {}

        # Ignora capas/imagens embutidas marcadas como attached_pic (ex.: cover.jpg no MKV/MP4)
        if codec_type == "video" and disposition.get("attached_pic") == 1:
            attachment_count += 1
            continue

        if codec_type == "video":
            video_streams.append(
                VideoStreamInfo(
                    index=int(stream.get("index", 0)),
                    codec_name=str(stream.get("codec_name") or "desconhecido").lower(),
                    width=int(stream.get("width") or 0),
                    height=int(stream.get("height") or 0),
                    pix_fmt=str(stream.get("pix_fmt") or ""),
                    bit_depth=_infer_bit_depth(stream),
                    bit_rate=_extract_stream_bitrate(stream),
                    duration_sec=_parse_float(stream.get("duration")) or duration_format,
                )
            )
        elif codec_type == "audio":
            tags = stream.get("tags") or {}
            language = tags.get("language") if isinstance(tags, dict) else None
            title = tags.get("title") if isinstance(tags, dict) else None
            audio_streams.append(
                AudioStreamInfo(
                    index=int(stream.get("index", 0)),
                    stream_order=audio_order,
                    codec_name=str(stream.get("codec_name") or "desconhecido").lower(),
                    channels=int(stream.get("channels") or 2),
                    channel_layout=str(stream.get("channel_layout") or ""),
                    sample_rate=_parse_int(stream.get("sample_rate")),
                    bit_rate=_extract_stream_bitrate(stream),
                    language=str(language) if language else None,
                    title=str(title) if title else None,
                )
            )
            audio_order += 1
        elif codec_type == "subtitle":
            subtitle_count += 1
        elif codec_type == "attachment":
            attachment_count += 1

    return MediaInfo(
        path=path,
        file_size_bytes=path.stat().st_size,
        format_name=format_name,
        duration_sec=duration_format,
        video_streams=video_streams,
        audio_streams=audio_streams,
        subtitle_count=subtitle_count,
        attachment_count=attachment_count,
    )
