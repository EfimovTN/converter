"""Приём файлов через FastAPI, определение типа и конвертация в WebP / WebM.

Настройки — в media_config.py (можно переопределять переменными окружения).

Маршруты:
  GET  /                 веб-интерфейс: выбрать или перетащить файл
  POST /api/photo        фото -> WebP, параметры качества в форме
  POST /api/video        видео -> WebM, параметры кодирования в форме
  POST /api/media        один файл с автоопределением типа
  POST /api/media/batch  несколько файлов сразу (обрабатываются параллельно)
  GET  /api/files/{name} результат
  GET  /api/health       состояние и настройки

Запуск:
  python media_service.py
  python media_service.py --selftest
  uvicorn media_service:app --reload
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum
from functools import partial
from pathlib import Path, PurePath
from typing import Annotated, Any, Callable

import media_config as cfg
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# Защита от «бомб» декомпрессии: 50 Мпикс хватает обычным фото
# (4K ≈ 8 Мпикс, 8K ≈ 33 Мпикс). Всё, что больше, отвергается сразу,
# а не висит в LANCZOS-ресайзе минутами.
Image.MAX_IMAGE_PIXELS = 50_000_000

# Предел кадров анимации и отладочный вывод задаются в media_config.py.
_MAX_ANIM_FRAMES: int = cfg.MAX_ANIM_FRAMES

# Пул потоков для тяжёлых операций (Pillow, ffmpeg, probe). Размер — cfg.MAX_WORKERS.
_MAX_WORKERS: int = max(1, cfg.MAX_WORKERS)
_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="media-worker")


async def _run_heavy(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Выполняет синхронную функцию в пуле потоков, не блокируя event loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_EXECUTOR, partial(func, *args, **kwargs))


def _debug(*parts: object) -> None:
    """Печатает отладку только при MEDIA_DEBUG=1."""
    if cfg.DEBUG:
        print("[dbg]", *parts, flush=True)

# ===========================================================================
# Модели Pydantic
# ===========================================================================

class MediaKind(str, Enum):
    """Класс содержимого файла (str + Enum: работает и на Python 3.10)."""

    IMAGE = "image"
    VIDEO = "video"
    OTHER = "other"

    def __str__(self) -> str:
        return self.value


class Status(str, Enum):
    OK = "ok"
    REJECTED = "rejected"  # это не фото и не видео
    ERROR = "error"        # похоже на медиа, но обработать не удалось

    def __str__(self) -> str:
        return self.value


_MIME_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")
_IMAGE_RE = re.compile(r"^image/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_VIDEO_RE = re.compile(r"^video/[a-z0-9][a-z0-9!#$&^_.+-]*$")


def kind_of_mime(mime: str | None) -> MediaKind:
    """Класс по MIME-типу (только заявленному, без проверки содержимого)."""
    if not mime:
        return MediaKind.OTHER
    if _IMAGE_RE.match(mime):
        return MediaKind.IMAGE
    if _VIDEO_RE.match(mime):
        return MediaKind.VIDEO
    return MediaKind.OTHER


class UploadMeta(BaseModel):
    """Метаданные загрузки, прошедшие строгую валидацию."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    filename: str = Field(min_length=1, max_length=255)
    declared_mime: str = Field(min_length=3, max_length=128)
    size: int = Field(ge=0)

    @field_validator("filename")
    @classmethod
    def _basename(cls, value: str) -> str:
        # старые клиенты присылают полный путь — берём только имя
        name = PurePath(value.replace("\\", "/")).name.strip()
        if not name or name in {".", ".."}:
            raise ValueError("пустое или недопустимое имя файла")
        return name

    @field_validator("declared_mime")
    @classmethod
    def _normalize_mime(cls, value: str) -> str:
        # "Image/JPEG; charset=binary" -> "image/jpeg"
        mime = value.split(";", 1)[0].strip().lower()
        if not _MIME_RE.match(mime):
            raise ValueError(f"некорректный MIME-тип: {value!r}")
        return mime

    @property
    def declared_kind(self) -> MediaKind:
        return kind_of_mime(self.declared_mime)


class ImageOptions(BaseModel):
    """Параметры качества WebP — приходят полями формы в POST /api/photo."""

    model_config = ConfigDict(extra="forbid")

    quality: int = Field(cfg.WEBP_QUALITY, ge=1, le=100, description="Качество WebP, 1..100")
    lossless: bool = Field(cfg.WEBP_LOSSLESS, description="Сжатие без потерь (quality игнорируется)")
    method: int = Field(cfg.WEBP_METHOD, ge=0, le=6, description="Усилие сжатия Pillow, 0..6")
    width: int | None = Field(cfg.WEBP_WIDTH, ge=16, le=16384, description="Ширина результата, px")
    height: int | None = Field(cfg.WEBP_HEIGHT, ge=16, le=16384, description="Высота результата, px")


class VideoOptions(BaseModel):
    """Параметры кодирования WebM — приходят полями формы в POST /api/video."""

    model_config = ConfigDict(extra="forbid")

    crf: int = Field(cfg.WEBM_CRF, ge=0, le=63, description="Качество VP9, 0..63 (меньше = лучше)")
    cpu_used: int = Field(cfg.WEBM_CPU_USED, ge=0, le=8, description="Скорость кодирования, 0..8")
    audio_bitrate: str = Field(
        cfg.WEBM_AUDIO_BITRATE, pattern=r"^\d{2,4}k$", description="Битрейт Opus, например 96k"
    )
    width: int | None = Field(cfg.WEBM_WIDTH, ge=16, le=16384, description="Ширина кадра, px")
    height: int | None = Field(cfg.WEBM_HEIGHT, ge=16, le=16384, description="Высота кадра, px")


class MediaResult(BaseModel):
    """Результат обработки одного файла."""

    status: Status
    message: str
    filename: str
    declared_mime: str | None = None
    detected_mime: str | None = None
    declared_matches: bool | None = None  # None — клиент не указал конкретный MIME
    kind: MediaKind = MediaKind.OTHER
    target_format: str | None = None
    converted: bool = False
    size_in: int = 0
    size_out: int = 0
    width: int | None = None
    height: int | None = None
    frames: int | None = None
    url: str | None = None
    options: dict[str, object] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class BatchResponse(BaseModel):
    total: int
    converted: int
    rejected: int
    failed: int
    items: list[MediaResult]


# ===========================================================================
# Определение фактического типа
# ===========================================================================

@dataclass(frozen=True, slots=True)
class Detection:
    kind: MediaKind
    mime: str | None = None
    fmt: str | None = None
    width: int | None = None
    height: int | None = None
    frames: int | None = None
    source: str = "unknown"  # signature | pillow | signature+pillow | ffmpeg


# Бренды ISO BMFF (ftyp на смещении 4), которые являются изображениями.
_FTYP_IMAGE: dict[bytes, str] = {
    b"avif": "image/avif", b"avis": "image/avif",
    b"heic": "image/heic", b"heix": "image/heic", b"heim": "image/heic",
    b"heis": "image/heic", b"mif1": "image/heif", b"msf1": "image/heif",
}

# Бренды ISO BMFF, которые являются видео.
_FTYP_VIDEO: dict[bytes, str] = {
    b"isom": "video/mp4", b"iso2": "video/mp4", b"iso4": "video/mp4",
    b"iso5": "video/mp4", b"iso6": "video/mp4", b"mp41": "video/mp4",
    b"mp42": "video/mp4", b"avc1": "video/mp4", b"dash": "video/mp4",
    b"mmp4": "video/mp4", b"MSNV": "video/mp4", b"F4V ": "video/mp4",
    b"M4V ": "video/x-m4v", b"M4VH": "video/x-m4v", b"M4VP": "video/x-m4v",
    b"qt  ": "video/quicktime",
    b"3gp4": "video/3gpp", b"3gp5": "video/3gpp", b"3gp6": "video/3gpp",
    b"3g2a": "video/3gpp2", b"3g2b": "video/3gpp2",
}

# Кодеки-«картинки»: если ffmpeg видит только их, это не видео.
_STILL_CODECS = frozenset({
    "mjpeg", "png", "bmp", "gif", "webp", "tiff", "targa", "jpegls", "qoi",
    "ppm", "pgm", "pbm", "dpx", "exr", "hdr", "sgi", "pcx", "xbm", "xpm", "dds", "psd",
})

# Демуксер ffmpeg -> MIME контейнера.
_DEMUXER_MIME: dict[str, str] = {
    "mov": "video/mp4",
    "matroska": "video/x-matroska",
    "avi": "video/x-msvideo",
    "mpegts": "video/mp2t",
    "mpeg": "video/mpeg",
    "mpegvideo": "video/mpeg",
    "flv": "video/x-flv",
    "asf": "video/x-ms-asf",
    "ogg": "video/ogg",
    "h264": "video/h264",
    "hevc": "video/h265",
}


def _sniff(head: bytes) -> Detection | None:
    """Быстрое определение по первым байтам (head — первые 512 байт файла)."""

    def det(kind: MediaKind, mime: str, fmt: str) -> Detection:
        return Detection(kind=kind, mime=mime, fmt=fmt, source="signature")

    if head.startswith(b"\xff\xd8\xff"):
        return det(MediaKind.IMAGE, "image/jpeg", "JPEG")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return det(MediaKind.IMAGE, "image/png", "PNG")
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return det(MediaKind.IMAGE, "image/gif", "GIF")
    if head.startswith(b"BM") and len(head) >= 14:
        return det(MediaKind.IMAGE, "image/bmp", "BMP")
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return det(MediaKind.IMAGE, "image/tiff", "TIFF")
    if head[:4] == b"\x00\x00\x01\x00":
        return det(MediaKind.IMAGE, "image/x-icon", "ICO")
    if head[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n":
        return det(MediaKind.IMAGE, "image/jp2", "JPEG2000")

    # RIFF-контейнеры: WEBP (картинка) и AVI (видео)
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return det(MediaKind.IMAGE, "image/webp", "WEBP")
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return det(MediaKind.VIDEO, "video/x-msvideo", "avi")

    # ISO BMFF: mp4 / mov / m4v / 3gp / avif / heic
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _FTYP_IMAGE:
            return det(MediaKind.IMAGE, _FTYP_IMAGE[brand], brand.decode("ascii").strip())
        if brand in _FTYP_VIDEO:
            return det(MediaKind.VIDEO, _FTYP_VIDEO[brand], brand.decode("ascii").strip())

    # Старый QuickTime без ftyp: файл сразу начинается с moov/mdat/wide/free
    if len(head) >= 8 and head[4:8] in (b"moov", b"mdat", b"wide", b"free", b"skip"):
        return det(MediaKind.VIDEO, "video/quicktime", "mov")

    # MPEG-TS и M2TS: пакеты по 188 / 192 байта, каждый начинается с 0x47
    if len(head) >= 377 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
        return det(MediaKind.VIDEO, "video/mp2t", "mpegts")
    if len(head) >= 389 and head[4] == 0x47 and head[196] == 0x47 and head[388] == 0x47:
        return det(MediaKind.VIDEO, "video/mp2t", "m2ts")

    # Matroska: WebM и MKV различаются по DocType в первом EBML-блоке
    if head[:4] == b"\x1aE\xdf\xa3":
        if b"webm" in head:
            return det(MediaKind.VIDEO, "video/webm", "webm")
        return det(MediaKind.VIDEO, "video/x-matroska", "mkv")

    if head[:4] == b"OggS":
        if b"theora" in head:
            return det(MediaKind.VIDEO, "video/ogg", "ogv")
        return None  # ogg-аудио — не видео
    if head[:3] == b"FLV":
        return det(MediaKind.VIDEO, "video/x-flv", "flv")
    if head[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return det(MediaKind.VIDEO, "video/mpeg", "mpeg")
    if head[:4] == b"\x30\x26\xb2\x75":
        return det(MediaKind.VIDEO, "video/x-ms-wmv", "wmv")

    return None


def _probe_pillow(data: bytes) -> Detection | None:
    """Пробуем реально открыть файл как изображение."""
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()  # проверяет целостность, но «ломает» объект
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            width, height = im.size
            frames = int(getattr(im, "n_frames", 1) or 1)
            mime = Image.MIME.get(fmt)
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None

    if not mime:
        return None
    return Detection(
        kind=MediaKind.IMAGE, mime=mime, fmt=fmt or None,
        width=width, height=height, frames=frames, source="pillow",
    )


def _probe_ffmpeg(data: bytes) -> Detection | None:
    """Последняя линия обороны: спрашиваем ffmpeg, есть ли в файле видеопоток.

    Нужно для контейнеров, которых нет в таблице сигнатур (MTS, старые MOV,
    редкие MP4 и т. п.), иначе валидное видео объявляется «не видео».
    """
    exe = find_ffmpeg()
    if not exe:
        return None

    with tempfile.TemporaryDirectory(prefix="media-probe-") as tmp:
        path = Path(tmp) / "input.bin"
        path.write_bytes(data)
        try:
            proc = subprocess.run(
                [exe, "-hide_banner", "-nostdin", "-i", str(path)],
                capture_output=True,
                timeout=cfg.FFMPEG_PROBE_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    stderr = proc.stderr.decode("utf-8", "replace")
    if "Video:" not in stderr:
        return None

    codec_match = re.search(r"Stream #\d+:\d+.*?: Video: ([A-Za-z0-9_]+)", stderr)
    codec = (codec_match.group(1) if codec_match else "").lower()
    if codec in _STILL_CODECS:
        return None

    demuxer_match = re.search(r"Input #0, ([^,]+(?:,[^,]+)*), from ", stderr)
    demuxer = demuxer_match.group(1) if demuxer_match else ""
    mime = _DEMUXER_MIME.get(demuxer) or _DEMUXER_MIME.get(demuxer.split(",")[0])

    size_match = re.search(r"Video: [^\n]*?(\d{2,5})x(\d{2,5})", stderr)
    width, height = (int(size_match.group(1)), int(size_match.group(2))) if size_match else (None, None)

    return Detection(
        kind=MediaKind.VIDEO, mime=mime, fmt=codec or None,
        width=width, height=height, source="ffmpeg",
    )


def detect(data: bytes) -> Detection:
    """Определяет класс содержимого: image / video / other."""
    if not data:
        return Detection(kind=MediaKind.OTHER)

    signature = _sniff(data[:512])
    if signature and signature.kind is MediaKind.VIDEO:
        return signature

    pillow = _probe_pillow(data)
    if pillow:
        if signature and signature.kind is MediaKind.IMAGE:
            return replace(pillow, fmt=signature.fmt or pillow.fmt, source="signature+pillow")
        return pillow

    # Сигнатура похожа на картинку, но Pillow её не открывает: пусть конвертер
    # вернёт понятную ошибку вместо «это видео».
    if signature and signature.kind is MediaKind.IMAGE:
        return signature

    probed = _probe_ffmpeg(data)
    if probed:
        return probed

    return Detection(kind=MediaKind.OTHER)


# ===========================================================================
# Конвертация
# ===========================================================================

class ConversionError(RuntimeError):
    """Понятная пользователю ошибка конвертации."""


# расширение исходника подсказывает ffmpeg, как разбирать контейнер
SUFFIX_BY_MIME: dict[str, str] = {
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/x-m4v": ".m4v",
    "video/3gpp": ".3gp", "video/3gpp2": ".3g2", "video/webm": ".webm",
    "video/x-matroska": ".mkv", "video/x-msvideo": ".avi", "video/mpeg": ".mpg",
    "video/mp2t": ".ts", "video/x-flv": ".flv", "video/x-ms-wmv": ".wmv",
    "video/x-ms-asf": ".wmv", "video/ogg": ".ogv", "video/h264": ".h264",
    "video/h265": ".h265",
}


def find_ffmpeg() -> str | None:
    """Ищет ffmpeg в PATH, затем в пакете imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # необязательная зависимость
    except ImportError:
        return None
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # бинарник не скачался
        return None


def _normalize_mode(im: Image.Image) -> Image.Image:
    """Приводит кадр к режиму, который умеет WebP (RGB/RGBA)."""
    if im.mode in ("RGB", "RGBA"):
        return im
    if im.mode == "P":
        return im.convert("RGBA" if "transparency" in im.info else "RGB")
    if im.mode in ("LA", "PA", "La", "RGBa"):
        return im.convert("RGBA")
    return im.convert("RGB")  # CMYK, L, I, F, 1 ...


def _target_size(
    src_width: int, src_height: int, width: int | None, height: int | None
) -> tuple[int, int] | None:
    """Размер результата: вписываем в рамку width×height с сохранением пропорций."""
    if not width and not height:
        return None
    if width and height:
        scale = min(width / src_width, height / src_height)
    elif width:
        scale = width / src_width
    else:
        assert height is not None
        scale = height / src_height
    return max(1, round(src_width * scale)), max(1, round(src_height * scale))


def _resize_to(im: Image.Image, target: tuple[int, int] | None) -> Image.Image:
    if not target or im.size == target:
        return im
    return im.resize(target, Image.Resampling.LANCZOS)


def image_to_webp(data: bytes, options: ImageOptions) -> tuple[bytes, dict[str, object]]:
    """Изображение (включая анимированный GIF) -> WebP. Возвращает байты и метаданные."""
    try:
        with Image.open(io.BytesIO(data)) as src:
            if src.width * src.height > Image.MAX_IMAGE_PIXELS:
                raise ConversionError(
                    f"Изображение слишком большое для обработки "
                    f"(лимит {Image.MAX_IMAGE_PIXELS // 1_000_000} Мпикс)."
                )
            src.load()
            frames = int(getattr(src, "n_frames", 1) or 1)

            if frames > 1:
                prepared: list[Image.Image] = []
                durations: list[int] = []
                target = _target_size(src.width, src.height, options.width, options.height)
                truncated = False
                for frame in ImageSequence.Iterator(src):
                    if len(prepared) >= _MAX_ANIM_FRAMES:
                        truncated = True
                        break
                    frame = _normalize_mode(ImageOps.exif_transpose(frame) or frame)
                    prepared.append(_resize_to(frame, target))
                    durations.append(max(int(frame.info.get("duration", 100) or 100), 20))
                first, rest = prepared[0], prepared[1:]
                out = io.BytesIO()
                first.save(
                    out,
                    format="WEBP",
                    save_all=True,
                    append_images=rest,
                    duration=durations,
                    loop=int(src.info.get("loop", 0) or 0),
                    quality=options.quality,
                    method=options.method,
                    lossless=options.lossless,
                )
                info: dict[str, object] = {
                    "width": first.width,
                    "height": first.height,
                    "frames": len(prepared),
                }
                if truncated:
                    info["truncated"] = True
            else:
                im = _normalize_mode(ImageOps.exif_transpose(src) or src)
                im = _resize_to(im, _target_size(im.width, im.height, options.width, options.height))
                out = io.BytesIO()
                im.save(
                    out,
                    format="WEBP",
                    quality=options.quality,
                    method=options.method,
                    lossless=options.lossless,
                )
                info = {"width": im.width, "height": im.height, "frames": 1}
    except Image.DecompressionBombError as exc:
        raise ConversionError(
            f"Изображение слишком большое для обработки "
            f"(лимит {Image.MAX_IMAGE_PIXELS // 1_000_000} Мпикс)."
        ) from exc
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ConversionError(f"Не удалось прочитать изображение: {exc}") from exc

    payload = out.getvalue()
    if not payload:
        raise ConversionError("Pillow вернул пустой результат")
    return payload, info


def _video_filter(options: VideoOptions) -> str:
    """Вписать кадр в width×height с сохранением пропорций + чётные стороны.

    VP8/VP9 требуют чётных размеров, поэтому после масштабирования стоит
    trunc(iw/2)*2:trunc(ih/2)*2. force_original_aspect_ratio=decrease
    увеличивает маленький исходник, если он меньше заданной рамки.
    """
    if options.width and options.height:
        base = f"scale={options.width}:{options.height}:force_original_aspect_ratio=decrease:flags=lanczos"
    elif options.width:
        base = f"scale={options.width}:-2:flags=lanczos"
    elif options.height:
        base = f"scale=-2:{options.height}:flags=lanczos"
    else:
        return "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
    return f"{base},scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"


def _ffmpeg_dimensions(path: Path) -> tuple[int | None, int | None]:
    """Размер кадра готового файла (читаем заголовок, без декодирования)."""
    exe = find_ffmpeg()
    if not exe:
        return None, None
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-nostdin", "-i", str(path)],
            capture_output=True,
            timeout=cfg.FFMPEG_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    match = re.search(r"Video: [^\n]*?(\d{2,5})x(\d{2,5})", proc.stderr.decode("utf-8", "replace"))
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _tile_columns_for(width: int | None) -> str:
    """Сколько вертикальных тайлов имеет смысл для VP9.

    Тайл в VP9 должен быть >= 256 px по ширине, иначе кодировщик его проигнорирует.
    Значение — это 2^N тайлов. Без известной ширины оставляем 0 (полагаемся на row-mt).
    """
    if not width:
        return "0"
    if width >= 1024:
        return "2"   # 4 тайла >= 256 px
    if width >= 512:
        return "1"   # 2 тайла >= 256 px
    return "0"


def _run_ffmpeg(exe: str, src: Path, dst: Path, options: VideoOptions) -> None:
    """Пробует VP9, при отсутствии кодека — VP8. Оба дают WebM.

    Оптимизации под многоядерный CPU:
      - -deadline realtime     — в 2-4 раза быстрее при том же CRF
      - -row-mt 1              — параллелит строки макроблоков в VP9
      - -tile-columns N        — делит кадр на 2^N тайлов (нужен >=256 px на тайл)
      - -threads N             — верхний лимит потоков кодировщика
      - -filter_threads N      — масштабирование тоже в несколько потоков
    """
    # Потоки делим между параллельными задачами (MAX_WORKERS), чтобы несколько
    # одновременных ffmpeg не боролись за все ядра сразу.
    cpus = os.cpu_count() or 4
    threads = str(max(1, min(cpus // _MAX_WORKERS, 8)))
    tile_cols = _tile_columns_for(options.width)

    attempts: list[list[str]] = [
        [
            "-c:v", "libvpx-vp9",
            "-crf", str(options.crf), "-b:v", "0",
            "-deadline", "realtime",
            "-cpu-used", str(options.cpu_used),
            "-row-mt", "1",
            "-tile-columns", tile_cols,
            "-threads", threads,
        ],
        [
            "-c:v", "libvpx",
            "-crf", str(options.crf), "-b:v", "0",
            "-deadline", "realtime",
            "-cpu-used", str(options.cpu_used),
            "-threads", threads,
        ],
    ]
    errors: list[str] = []

    for encoder in attempts:
        cmd = [
            exe, "-y", "-hide_banner", "-loglevel", "error",
            "-filter_threads", threads,
            "-i", str(src),
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-vf", _video_filter(options),
            *encoder,
            "-pix_fmt", "yuv420p",
            "-c:a", "libopus", "-b:a", options.audio_bitrate,
            "-f", "webm", str(dst),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=cfg.WEBM_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise ConversionError(
                "ffmpeg не успел сконвертировать видео за отведённое время "
                f"({cfg.WEBM_TIMEOUT} с). Увеличьте WEBM_TIMEOUT в media_config.py "
                "или уменьшите разрешение/длительность."
            ) from exc
        except OSError as exc:
            raise ConversionError(f"Не удалось запустить ffmpeg: {exc}") from exc

        if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
            return
        errors.append(proc.stderr.decode("utf-8", "replace").strip())

    detail = (errors[-1] or "неизвестная ошибка")[:500]
    raise ConversionError(f"ffmpeg не смог сконвертировать видео: {detail}")


def video_to_webm(
    data: bytes, *, mime: str | None, options: VideoOptions
) -> tuple[bytes, dict[str, object]]:
    """Видео -> WebM (VP9/VP8 + Opus). Требует ffmpeg. Возвращает байты и размеры кадра."""
    exe = find_ffmpeg()
    if not exe:
        raise ConversionError(
            "ffmpeg не найден: Pillow не умеет конвертировать видео. "
            "Установите ffmpeg в PATH или пакет imageio-ffmpeg (pip install imageio-ffmpeg)."
        )

    suffix = SUFFIX_BY_MIME.get(mime or "", ".bin")
    with tempfile.TemporaryDirectory(prefix="media-service-") as tmp:
        src = Path(tmp) / f"input{suffix}"
        dst = Path(tmp) / "output.webm"
        src.write_bytes(data)
        _run_ffmpeg(exe, src, dst, options)
        width, height = _ffmpeg_dimensions(dst)
        return dst.read_bytes(), {"width": width, "height": height}


# ===========================================================================
# Конвейер обработки одного файла
# ===========================================================================

def _too_large_result(filename: str, size: int) -> MediaResult:
    limit_mb = cfg.MAX_UPLOAD_BYTES // (1024 * 1024)
    return MediaResult(
        status=Status.ERROR,
        message=f"Файл больше допустимых {limit_mb} МБ.",
        filename=filename,
        size_in=size,
    )


def _declared_note(meta: UploadMeta, detection: Detection) -> tuple[bool | None, str | None]:
    """Сравнивает заявленный тип с содержимым. Возвращает (совпало, предупреждение)."""
    if meta.declared_mime in cfg.GENERIC_MIMES:
        return None, (
            "Клиент не указал точный MIME-тип "
            f"({meta.declared_mime}) — тип определён по содержимому."
        )
    if meta.declared_kind is detection.kind:
        return True, None
    if detection.kind is MediaKind.OTHER:
        return False, None  # отдельное сообщение об отказе ниже
    return False, (
        f"Заявлен тип {meta.declared_mime}, а содержимое — "
        f"{detection.mime or detection.fmt or detection.kind}. Обрабатывали по содержимому."
    )


async def process_upload(
    upload: UploadFile,
    *,
    expect: MediaKind | None = None,
    image_options: ImageOptions | None = None,
    video_options: VideoOptions | None = None,
) -> MediaResult:
    """Чтение -> валидация -> определение типа -> конвертация -> сохранение.

    Тяжёлые синхронные операции (Pillow, ffmpeg, probe) уходят в threadpool,
    чтобы не блокировать event loop и не «вешать» сервер на время обработки.
    """
    raw = await upload.read(cfg.MAX_UPLOAD_BYTES + 1)
    _debug(f"read {len(raw)} bytes, filename={upload.filename!r}")

    filename = (upload.filename or "file").strip() or "file"
    declared = (upload.content_type or "").strip().lower()

    warnings: list[str] = []
    if not declared:
        declared = "application/octet-stream"

    try:
        meta = UploadMeta(filename=filename, declared_mime=declared, size=len(raw))
    except ValidationError:
        meta = UploadMeta(filename="upload.bin", declared_mime="application/octet-stream", size=len(raw))
        warnings.append("Имя файла или MIME-тип не прошли валидацию — использованы значения по умолчанию.")

    if len(raw) > cfg.MAX_UPLOAD_BYTES:
        _debug(f"too large: {len(raw)} > {cfg.MAX_UPLOAD_BYTES}")
        return _too_large_result(meta.filename, len(raw))
    if not raw:
        _debug("empty file")
        return MediaResult(
            status=Status.ERROR,
            message="Пустой файл.",
            filename=meta.filename,
            declared_mime=meta.declared_mime,
            warnings=warnings,
        )

    _debug("-> detect start")
    detection = await _run_heavy(detect, raw)
    _debug(f"detect -> {detection.kind} {detection.mime} src={detection.source}")

    matches, note = _declared_note(meta, detection)
    if note:
        warnings.append(note)

    common = {
        "filename": meta.filename,
        "declared_mime": meta.declared_mime,
        "detected_mime": detection.mime,
        "declared_matches": matches,
        "kind": detection.kind,
        "size_in": len(raw),
        "warnings": warnings,
    }

    # 1. Это вообще не медиа.
    if detection.kind is MediaKind.OTHER:
        _debug("not media -> rejected")
        if meta.declared_kind is not MediaKind.OTHER:
            message = (
                "Содержимое файла не является ни изображением, ни видео, "
                f"хотя заявлен тип {meta.declared_mime}. Конвертировать нечего."
            )
        else:
            message = "Файл не является ни изображением, ни видео — конвертировать нечего."
        return MediaResult(status=Status.REJECTED, message=message, **common)

    # 2. Пришло не на тот специализированный маршрут.
    if expect is MediaKind.IMAGE and detection.kind is MediaKind.VIDEO:
        _debug("video on photo route -> rejected")
        return MediaResult(
            status=Status.REJECTED,
            message="Это видео, а не изображение. Отправьте файл на POST /api/video.",
            **common,
        )
    if expect is MediaKind.VIDEO and detection.kind is MediaKind.IMAGE:
        _debug("image on video route -> rejected")
        return MediaResult(
            status=Status.REJECTED,
            message="Это изображение, а не видео. Отправьте файл на POST /api/photo.",
            **common,
        )

    # 3. Конвертация.
    image_options = image_options or ImageOptions()
    video_options = video_options or VideoOptions()

    try:
        if detection.kind is MediaKind.IMAGE:
            _debug("-> image_to_webp start")
            payload, info = await _run_heavy(image_to_webp, raw, image_options)
            _debug(f"<- image_to_webp done: {len(payload)} bytes")
            ext, target, converted = ".webp", "webp", True
            message = (
                f"Изображение {detection.fmt} преобразовано в WebP."
                if detection.fmt
                else "Изображение преобразовано в WebP."
            )
            applied = image_options.model_dump()
        elif detection.mime == "video/webm":
            _debug("already webm, no re-encode")
            payload, info = raw, {}
            ext, target, converted = ".webm", "webm", False
            message = "Видео уже в формате WebM — перекодирование не требуется."
            applied = {}
            warnings.append("Файл уже WebM: параметры кодирования не применялись.")
        else:
            _debug("-> video_to_webm start")
            payload, info = await _run_heavy(
                video_to_webm, raw, mime=detection.mime, options=video_options
            )
            _debug(f"<- video_to_webm done: {len(payload)} bytes")
            ext, target, converted = ".webm", "webm", True
            message = "Видео преобразовано в WebM (VP9/VP8 + Opus)."
            applied = video_options.model_dump()
    except ConversionError as exc:
        _debug(f"ConversionError: {exc}")
        return MediaResult(status=Status.ERROR, message=str(exc), **common)

    if info.get("truncated"):
        warnings.append(
            f"Анимация обрезана до {info.get('frames')} кадров "
            f"(лимит MAX_ANIM_FRAMES={_MAX_ANIM_FRAMES})."
        )

    name = f"{uuid.uuid4().hex}{ext}"
    _debug(f"writing {len(payload)} bytes -> {name}")
    (cfg.OUTPUT_DIR / name).write_bytes(payload)
    _debug(f"saved {name}")

    return MediaResult(
        status=Status.OK,
        message=message.strip(),
        target_format=target,
        converted=converted,
        size_out=len(payload),
        width=info.get("width") or detection.width,
        height=info.get("height") or detection.height,
        frames=info.get("frames"),
        url=f"/api/files/{name}",
        options=applied,
        **common,
    )

# ===========================================================================
# FastAPI
# ===========================================================================

app = FastAPI(
    title="Media Service",
    version="2.0.0",
    docs_url="/docs",
    redoc_url=None,
    openapi_url="/openapi.json",
    description=(
        "Определение типа файла по MIME и по содержимому. "
        "Фото -> WebP с настройкой качества, видео -> WebM. "
        "Веб-интерфейс — на главной странице /."
    ),
)

WEB_DIR = Path(__file__).parent / "web"
ALLOWED_OUTPUT = re.compile(r"^[0-9a-f]{32}\.(webp|webm)$")
MEDIA_TYPES = {".webp": "image/webp", ".webm": "video/webm"}


@app.get("/", response_class=FileResponse, include_in_schema=False)
def index():
    """Веб-интерфейс: выбрать или перетащить файл и скачать результат."""
    page = WEB_DIR / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="Страница не найдена.")
    return FileResponse(page, media_type="text/html; charset=utf-8")


@app.get("/api/health")
def health() -> dict[str, object]:
    ffmpeg = find_ffmpeg()
    return {
        "status": "ok",
        "version": app.version,
        "ffmpeg": ffmpeg,
        "video_supported": ffmpeg is not None,
        "max_upload_mb": cfg.MAX_UPLOAD_BYTES // (1024 * 1024),
        "output_dir": str(cfg.OUTPUT_DIR),
        "max_workers": _MAX_WORKERS,
        "ui": (WEB_DIR / "index.html").is_file(),
        "defaults": {
            "webp": {
                "quality": cfg.WEBP_QUALITY,
                "method": cfg.WEBP_METHOD,
                "lossless": cfg.WEBP_LOSSLESS,
                "width": cfg.WEBP_WIDTH,
                "height": cfg.WEBP_HEIGHT,
            },
            "webm": {
                "crf": cfg.WEBM_CRF,
                "cpu_used": cfg.WEBM_CPU_USED,
                "audio_bitrate": cfg.WEBM_AUDIO_BITRATE,
                "width": cfg.WEBM_WIDTH,
                "height": cfg.WEBM_HEIGHT,
            },
        },
    }


def _respond(result: MediaResult):
    """200 для успеха, 415 для «не то», 400 для ошибок обработки."""
    if result.status is Status.OK:
        return result
    status_code = 415 if result.status is Status.REJECTED else 400
    return JSONResponse(status_code=status_code, content=result.model_dump(mode="json"))


@app.post(
    "/api/photo",
    response_model=MediaResult,
    responses={415: {"model": MediaResult}, 400: {"model": MediaResult}},
    summary="Фото -> WebP, качество задаётся полями формы",
)
async def convert_photo(
    file: UploadFile = File(..., description="Изображение"),
    quality: Annotated[int, Form(ge=1, le=100, description="Качество WebP, 1..100")] = cfg.WEBP_QUALITY,
    lossless: Annotated[bool, Form(description="Сжатие без потерь")] = cfg.WEBP_LOSSLESS,
    method: Annotated[int, Form(ge=0, le=6, description="Усилие сжатия Pillow, 0..6")] = cfg.WEBP_METHOD,
    width: Annotated[int | None, Form(ge=16, le=16384, description="Ширина результата, px")] = cfg.WEBP_WIDTH,
    height: Annotated[int | None, Form(ge=16, le=16384, description="Высота результата, px")] = cfg.WEBP_HEIGHT,
):
    """Параметры — обычные поля multipart-формы:

        curl -F "file=@photo.jpg" -F "quality=90" -F "width=1280" -F "height=720" .../api/photo
    """
    options = ImageOptions(
        quality=quality, lossless=lossless, method=method, width=width, height=height
    )
    return _respond(await process_upload(file, expect=MediaKind.IMAGE, image_options=options))


@app.post(
    "/api/video",
    response_model=MediaResult,
    responses={415: {"model": MediaResult}, 400: {"model": MediaResult}},
    summary="Видео -> WebM, качество задаётся полями формы",
)
async def convert_video(
    file: UploadFile = File(..., description="Видео"),
    crf: Annotated[int, Form(ge=0, le=63, description="Качество VP9, 0..63 (меньше = лучше)")] = cfg.WEBM_CRF,
    cpu_used: Annotated[int, Form(ge=0, le=8, description="Скорость кодирования, 0..8")] = cfg.WEBM_CPU_USED,
    audio_bitrate: Annotated[
        str, Form(pattern=r"^\d{2,4}k$", description="Битрейт Opus, например 96k")
    ] = cfg.WEBM_AUDIO_BITRATE,
    width: Annotated[int | None, Form(ge=16, le=16384, description="Ширина кадра, px")] = cfg.WEBM_WIDTH,
    height: Annotated[int | None, Form(ge=16, le=16384, description="Высота кадра, px")] = cfg.WEBM_HEIGHT,
):
    """Параметры кодирования — обычные поля multipart-формы:

        curl -F "file=@clip.mp4" -F "crf=28" -F "width=1280" -F "height=720" .../api/video
    """
    options = VideoOptions(
        crf=crf, cpu_used=cpu_used, audio_bitrate=audio_bitrate, width=width, height=height
    )
    return _respond(await process_upload(file, expect=MediaKind.VIDEO, video_options=options))


@app.post(
    "/api/media",
    response_model=MediaResult,
    responses={415: {"model": MediaResult}, 400: {"model": MediaResult}},
    summary="Один файл с автоопределением: фото -> WebP, видео -> WebM",
)
async def convert_one(
    file: UploadFile = File(..., description="Фото или видео"),
    quality: Annotated[int | None, Form(ge=1, le=100, description="Качество WebP (только для фото), 1..100")] = None,
    lossless: Annotated[bool | None, Form(description="WebP без потерь (только для фото)")] = None,
    method: Annotated[int | None, Form(ge=0, le=6, description="Усилие сжатия WebP, 0..6")] = None,
    crf: Annotated[int | None, Form(ge=0, le=63, description="Качество VP9/VP8 (только для видео), 0..63")] = None,
    cpu_used: Annotated[int | None, Form(ge=0, le=8, description="Скорость кодирования, 0..8")] = None,
    audio_bitrate: Annotated[
        str | None, Form(pattern=r"^\d{2,4}k$", description="Битрейт Opus, например 96k")
    ] = None,
    width: Annotated[int | None, Form(ge=16, le=16384, description="Ширина результата, px")] = None,
    height: Annotated[int | None, Form(ge=16, le=16384, description="Высота результата, px")] = None,
):
    """Любые из параметров качества/размера необязательны; неподходящие для типа
    файла (например, crf для фото) просто игнорируются."""
    image_overrides = {
        key: value
        for key, value in {
            "quality": quality, "lossless": lossless, "method": method,
            "width": width, "height": height,
        }.items()
        if value is not None
    }
    video_overrides = {
        key: value
        for key, value in {
            "crf": crf, "cpu_used": cpu_used, "audio_bitrate": audio_bitrate,
            "width": width, "height": height,
        }.items()
        if value is not None
    }
    return _respond(
        await process_upload(
            file,
            image_options=ImageOptions(**image_overrides),
            video_options=VideoOptions(**video_overrides),
        )
    )


@app.post(
    "/api/media/batch",
    response_model=BatchResponse,
    summary="Несколько файлов за один запрос: обрабатываются параллельно",
)
async def convert_many(files: list[UploadFile] = File(..., description="Список фото и видео")):
    if not files:
        raise HTTPException(status_code=400, detail="Не передано ни одного файла.")

    # Параллельная обработка: файлы читаются и конвертируются одновременно,
    # не больше MAX_WORKERS за раз (чтобы не перегрузить CPU и память).
    sem = asyncio.Semaphore(_MAX_WORKERS)

    async def run_one(item: UploadFile) -> MediaResult:
        async with sem:
            return await process_upload(item)

    items = list(await asyncio.gather(*(run_one(item) for item in files)))
    return BatchResponse(
        total=len(items),
        converted=sum(1 for item in items if item.status is Status.OK),
        rejected=sum(1 for item in items if item.status is Status.REJECTED),
        failed=sum(1 for item in items if item.status is Status.ERROR),
        items=items,
    )


@app.get("/api/files/{name}", response_class=FileResponse, summary="Скачать результат")
def get_file(name: str):
    if not ALLOWED_OUTPUT.match(name):
        raise HTTPException(status_code=404, detail="Файл не найден.")
    path = cfg.OUTPUT_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден.")
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix], filename=name)


cfg.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


# ===========================================================================
# Самопроверка: python media_service.py --selftest
# ===========================================================================

def _selftest() -> int:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        print("Для самопроверки нужен httpx: pip install httpx")
        return 2

    client = TestClient(app)
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"[ok]   {name}")
        else:
            failures.append(name)
            print(f"[FAIL] {name} {detail}")

    def make_png(size: tuple[int, int] = (64, 48)) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", size, (90, 120, 255)).save(buf, format="PNG")
        return buf.getvalue()

    def make_noise(size: tuple[int, int] = (256, 256)) -> bytes:
        buf = io.BytesIO()
        Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buf, format="PNG")
        return buf.getvalue()

    def make_gif() -> bytes:
        frames = [Image.new("RGB", (32, 32), color) for color in ((255, 0, 0), (0, 255, 0))]
        buf = io.BytesIO()
        frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=120, loop=0)
        return buf.getvalue()

    def make_mp4() -> bytes | None:
        exe = find_ffmpeg()
        if not exe:
            return None
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.mp4"
            cmd = [
                exe, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", "testsrc=size=160x120:rate=10:duration=1", "-pix_fmt", "yuv420p", str(path),
            ]
            if subprocess.run(cmd, capture_output=True).returncode != 0:
                return None
            return path.read_bytes()

    health = client.get("/api/health").json()
    print(f"       ffmpeg: {health['ffmpeg'] or 'не найден (видео недоступно)'}")

    # --- веб-интерфейс и многопоточность ------------------------------------
    check("health: версия 2.0.0", health.get("version") == "2.0.0", str(health.get("version")))
    check("health: max_workers", int(health.get("max_workers") or 0) >= 1, str(health.get("max_workers")))

    res = client.get("/")
    page = res.text
    check("GET / -> 200", res.status_code == 200, str(res.status_code))
    check("страница: WebP и WebM", "WebP" in page and "WebM" in page, "")
    check("страница: выбор и перетаскивание", 'id="dropzone"' in page and 'id="fileInput"' in page, "")
    check("страница: кнопка сброса настроек", 'id="resetOpts"' in page and "Вернуть как в исходнике" in page, "")
    check("GET /docs -> 200", client.get("/docs").status_code == 200)

    # --- фото ---------------------------------------------------------------
    res = client.post("/api/photo", files={"file": ("photo.png", make_png(), "image/png")})
    body = res.json()
    check("/api/photo PNG -> 200", res.status_code == 200, res.text)
    check("/api/photo -> webp", body.get("target_format") == "webp", res.text)
    check("/api/photo -> размеры", (body.get("width"), body.get("height")) == (64, 48), res.text)
    check("/api/photo -> quality по умолчанию", body.get("options", {}).get("quality") == cfg.WEBP_QUALITY, res.text)

    if body.get("url"):
        got = client.get(body["url"])
        check("результат отдаётся", got.status_code == 200)
        check("сигнатура WebP", got.content[8:12] == b"WEBP", got.content[:16].hex())

    noise = make_noise()
    low = client.post("/api/photo", files={"file": ("n.png", noise, "image/png")}, data={"quality": "30"})
    high = client.post("/api/photo", files={"file": ("n.png", noise, "image/png")}, data={"quality": "95"})
    check("quality=30 -> 200", low.status_code == 200, low.text)
    check("quality=95 -> 200", high.status_code == 200, high.text)
    check(
        "качество влияет на размер",
        low.json()["size_out"] < high.json()["size_out"] * 0.7,
        f"{low.json().get('size_out')} vs {high.json().get('size_out')}",
    )
    check("quality отражён в ответе", high.json().get("options", {}).get("quality") == 95, high.text)

    sized = client.post(
        "/api/photo",
        files={"file": ("n.png", noise, "image/png")},
        data={"width": "100", "height": "50"},
    )
    check(
        "width/height вписывают в 100x50",
        (sized.json().get("width"), sized.json().get("height")) == (50, 50),
        sized.text,
    )
    only_w = client.post("/api/photo", files={"file": ("n.png", noise, "image/png")}, data={"width": "100"})
    check(
        "только width=100",
        (only_w.json().get("width"), only_w.json().get("height")) == (100, 100),
        only_w.text,
    )
    only_h = client.post("/api/photo", files={"file": ("n.png", noise, "image/png")}, data={"height": "64"})
    check(
        "только height=64",
        (only_h.json().get("width"), only_h.json().get("height")) == (64, 64),
        only_h.text,
    )

    res = client.post("/api/photo", files={"file": ("anim.gif", make_gif(), "image/gif")})
    check("GIF -> 200", res.status_code == 200, res.text)
    check("GIF -> кадры сохранены", (res.json().get("frames") or 0) > 1, res.text)

    res = client.post(
        "/api/media",
        files={"file": ("auto.png", make_png(), "image/png")},
        data={"width": "32", "quality": "40"},
    )
    body = res.json() if res.status_code == 200 else {}
    check("/api/media: авто + параметры -> 200", res.status_code == 200, res.text)
    check(
        "/api/media: ширина и качество применены",
        (body.get("width"), body.get("height")) == (32, 24)
        and body.get("options", {}).get("quality") == 40,
        res.text,
    )

    # --- отказы -------------------------------------------------------------
    res = client.post("/api/photo", files={"file": ("notes.txt", b"hello", "text/plain")})
    check("TXT на /api/photo -> 415", res.status_code == 415, res.text)
    check("TXT -> понятное сообщение", "не является" in res.json().get("message", ""), res.text)

    res = client.post("/api/photo", files={"file": ("fake.jpg", b"#!/bin/sh\n", "image/jpeg")})
    check("подмена MIME -> 415", res.status_code == 415, res.text)

    # --- видео --------------------------------------------------------------
    clip = make_mp4()
    if clip:
        res = client.post("/api/video", files={"file": ("clip.mp4", clip, "video/mp4")}, data={"crf": "40"})
        body = res.json()
        check("/api/video mp4 -> 200", res.status_code == 200, res.text)
        check("mp4 -> webm", body.get("target_format") == "webm", res.text)
        check("mp4 без предупреждений о MIME", body.get("warnings") == [], f"{body.get('warnings')} {res.text}")
        check("MIME совпал", body.get("declared_matches") is True, res.text)
        check("crf отражён", body.get("options", {}).get("crf") == 40, res.text)

        got = client.get(body["url"])
        check("webm отдаётся", got.content[:4] == b"\x1aE\xdf\xa3" and got.status_code == 200)

        res = client.post(
            "/api/video",
            files={"file": ("clip.mp4", clip, "video/mp4")},
            data={"width": "80", "height": "60"},
        )
        body = res.json()
        check(
            "видео масштабируется в 80x60",
            (body.get("width"), body.get("height")) == (80, 60),
            res.text,
        )
        check("width/height в options", body.get("options", {}).get("width") == 80, res.text)

        # mp4 с «чужим» брендом: сигнатуры не хватает, должен выручить ffmpeg
        weird = bytearray(clip)
        weird[8:12] = b"zzzz"
        res = client.post("/api/video", files={"file": ("weird.mp4", bytes(weird), "video/mp4")})
        check("неизвестный бренд -> ffmpeg находит видео", res.status_code == 200, res.text)

        # видео, отправленное на фото-маршрут
        res = client.post("/api/photo", files={"file": ("clip.mp4", clip, "video/mp4")})
        check("видео на /api/photo -> 415", res.status_code == 415, res.text)
        check("совет про /api/video", "/api/video" in res.json().get("message", ""), res.text)

        res = client.post("/api/video", files={"file": ("a.png", make_png(), "image/png")})
        check("фото на /api/video -> 415", res.status_code == 415, res.text)
        check("совет про /api/photo", "/api/photo" in res.json().get("message", ""), res.text)
    else:
        print("[skip] видео: ffmpeg недоступен")

    # --- пакет (файлы обрабатываются параллельно) ---------------------------
    res = client.post(
        "/api/media/batch",
        files=[
            ("files", ("a.png", make_png((64, 48)), "image/png")),
            ("files", ("b.png", make_png((48, 64)), "image/png")),
            ("files", ("c.png", make_png((32, 32)), "image/png")),
            ("files", ("d.txt", b"just text", "text/plain")),
        ],
    )
    body = res.json()
    check("batch -> 200", res.status_code == 200, res.text)
    check(
        "batch -> счётчики",
        (body.get("total"), body.get("converted"), body.get("rejected")) == (4, 3, 1),
        res.text,
    )
    urls = [item.get("url") for item in body.get("items", []) if item.get("url")]
    check(
        "batch -> 3 независимых результата",
        len(urls) == 3 and len(set(urls)) == 3 and all(client.get(u).status_code == 200 for u in urls),
        str(urls),
    )

    print()
    if failures:
        print(f"Провалено проверок: {len(failures)} -> {', '.join(failures)}")
        return 1
    print("Все проверки пройдены.")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())

    import uvicorn

    uvicorn.run(app, host=cfg.HOST, port=cfg.PORT)