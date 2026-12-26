"""Конфигурация сервиса media_service.py.

Меняйте значения прямо здесь. Любое значение можно переопределить переменной
окружения — она имеет приоритет над файлом.
"""

from __future__ import annotations

import os
from pathlib import Path


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    return default if value is None or not value.strip() else value.strip()


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


def _env_opt_int(name: str, default: int | None) -> int | None:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    if not value or value.lower() in {"none", "null", "off", "0"}:
        return None
    try:
        return int(value)
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Сервер
# ---------------------------------------------------------------------------
HOST = _env_str("MEDIA_HOST", "127.0.0.1")
# На хостингах (Render, Railway, Heroku и т. п.) порт обычно задаётся в PORT —
# поддерживаем и его, но MEDIA_PORT имеет приоритет.
PORT = _env_int("MEDIA_PORT", _env_int("PORT", 8000))

# ---------------------------------------------------------------------------
# Файлы
# ---------------------------------------------------------------------------
MAX_UPLOAD_BYTES = _env_int("MEDIA_MAX_BYTES", 200 * 1024 * 1024)
OUTPUT_DIR = Path(_env_str("MEDIA_OUTPUT_DIR", str(Path(__file__).parent / "converted")))

# ---------------------------------------------------------------------------
# WebP — качество по умолчанию для POST /api/photo
# ---------------------------------------------------------------------------
WEBP_QUALITY = _env_int("MEDIA_WEBP_QUALITY", 82)          # 1..100
WEBP_METHOD = _env_int("MEDIA_WEBP_METHOD", 6)              # 0..6, больше = меньше размер, медленнее
WEBP_LOSSLESS = _env_bool("MEDIA_WEBP_LOSSLESS", False)     # сжатие без потерь
WEBP_WIDTH = _env_opt_int("MEDIA_WEBP_WIDTH", None)         # ширина результата, None = как в исходнике
WEBP_HEIGHT = _env_opt_int("MEDIA_WEBP_HEIGHT", None)       # высота результата, None = как в исходнике

# ---------------------------------------------------------------------------
# WebM — качество по умолчанию для POST /api/video
# ---------------------------------------------------------------------------
WEBM_CRF = _env_int("MEDIA_WEBM_CRF", 32)                   # 0..63, меньше = лучше картинка
WEBM_CPU_USED = _env_int("MEDIA_WEBM_CPU_USED", 2)          # 0..8, больше = быстрее и хуже
WEBM_AUDIO_BITRATE = _env_str("MEDIA_WEBM_AUDIO", "96k")
WEBM_WIDTH = _env_opt_int("MEDIA_WEBM_WIDTH", None)         # ширина кадра, None = как в исходнике
WEBM_HEIGHT = _env_opt_int("MEDIA_WEBM_HEIGHT", None)       # высота кадра, None = как в исходнике
WEBM_TIMEOUT = _env_int("MEDIA_WEBM_TIMEOUT", 600)          # секунд на одно видео

# ---------------------------------------------------------------------------
# Определение типа
# ---------------------------------------------------------------------------
FFMPEG_PROBE_TIMEOUT = _env_int("MEDIA_PROBE_TIMEOUT", 20)  # если сигнатуры не хватило

# ---------------------------------------------------------------------------
# Обработка
# ---------------------------------------------------------------------------
# Максимум кадров анимации: GIF/WebP с сотнями кадров надолго занимает CPU.
MAX_ANIM_FRAMES = _env_int("MEDIA_MAX_ANIM_FRAMES", 300)

# Отладочные сообщения в stdout (чтение файла, этапы конвертации).
DEBUG = _env_bool("MEDIA_DEBUG", False)

# ---------------------------------------------------------------------------
# Многопоточность
# ---------------------------------------------------------------------------
# Сколько файлов обрабатывается одновременно (пул потоков для Pillow/ffmpeg).
# Больше — быстрее пакет, но сильнее загрузка CPU и памяти.
MAX_WORKERS = _env_int("MEDIA_MAX_WORKERS", max(2, min(4, os.cpu_count() or 2)))

# ---------------------------------------------------------------------------
# Прочее
# ---------------------------------------------------------------------------
# такие MIME-типы не считаются «заявленным типом» — это «клиент не знает»
GENERIC_MIMES = frozenset(
    {"application/octet-stream", "binary/octet-stream", "application/binary", "application/unknown"}
)
