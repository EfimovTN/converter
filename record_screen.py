"""Запись экрана без установки сторонних программ.

Используется ffmpeg, который уже есть в этом проекте (imageio-ffmpeg) или в PATH.
Пишет весь экран или заданную область, со звуком с микрофона или без него.

Примеры:
  python record_screen.py                       # весь экран -> screen_2026-12-16_12-30-00.mp4
  python record_screen.py --region 100,100,1280,720
  python record_screen.py --fps 60 --seconds 30
  python record_screen.py --list-audio          # посмотреть устройства записи звука
  python record_screen.py --audio "Микрофон (Realtek)"   # со звуком

Остановить запись: нажать Enter в этом окне (или Ctrl+C).
Выходной файл по умолчанию создаётся рядом со скриптом.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


def find_ffmpeg() -> str:
    """ffmpeg из PATH, иначе из пакета imageio-ffmpeg (он уже стоит для media_service)."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
    except ImportError:
        sys.exit(
            "ffmpeg не найден. Он есть в venv, где стоит imageio-ffmpeg:\n"
            r"  C:\Users\Тимофей\PycharmProject\Converter\.venv\Scripts\python.exe record_screen.py"
        )
    return imageio_ffmpeg.get_ffmpeg_exe()


def list_audio_devices(ffmpeg: str) -> int:
    """Печатает устройства dshow: микрофоны и «стерео микшер»."""
    print("Устройства записи звука (dshow):\n")
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        capture_output=True,
    )
    print(proc.stderr.decode("utf-8", "replace"))
    return 0


def build_command(args: argparse.Namespace, ffmpeg: str, out: Path) -> list[str]:
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]

    # --- видео: рабочий стол через GDI ---
    cmd += ["-f", "gdigrab", "-framerate", str(args.fps), "-draw_mouse", "1" if args.mouse else "0"]
    if args.region:
        x, y, w, h = args.region
        cmd += ["-offset_x", str(x), "-offset_y", str(y), "-video_size", f"{w}x{h}"]
    cmd += ["-i", "desktop"]

    # --- звук: необязательное устройство dshow ---
    if args.audio:
        cmd += ["-f", "dshow", "-i", f"audio={args.audio}"]

    # --- кодирование ---
    # pad: H.264 требует чётных сторон кадра, а разрешение экрана бывает нечётным
    cmd += [
        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
        "-pix_fmt", "yuv420p",
    ]
    if args.audio:
        cmd += ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]

    if args.seconds:
        cmd += ["-t", str(args.seconds)]
    cmd += ["-movflags", "+faststart", str(out)]
    return cmd


def parse_region(value: str) -> tuple[int, int, int, int]:
    parts = value.replace(" ", "").split(",")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("формат: X,Y,ШИРИНА,ВЫСОТА, например 0,0,1920,1080")
    try:
        x, y, w, h = (int(p) for p in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("все четыре значения должны быть целыми") from exc
    if w <= 0 or h <= 0:
        raise argparse.ArgumentTypeError("ширина и высота должны быть больше нуля")
    return x, y, w, h


def main() -> int:
    parser = argparse.ArgumentParser(description="Запись экрана через ffmpeg (без сторонних программ).")
    parser.add_argument("--out", type=Path, help="куда сохранить .mp4")
    parser.add_argument("--fps", type=int, default=30, help="кадров в секунду (по умолчанию 30)")
    parser.add_argument("--seconds", type=int, help="длительность записи; без него — до Enter")
    parser.add_argument("--region", type=parse_region, help="область: X,Y,ШИРИНА,ВЫСОТА")
    parser.add_argument("--audio", help="устройство записи звука (см. --list-audio)")
    parser.add_argument("--list-audio", action="store_true", help="показать устройства звука и выйти")
    parser.add_argument("--crf", type=int, default=23, help="качество H.264, 0..51 (меньше = лучше)")
    parser.add_argument("--preset", default="ultrafast", help="скорость x264: ultrafast..veryslow")
    parser.add_argument("--no-mouse", dest="mouse", action="store_false", help="не рисовать курсор")
    parser.add_argument("--countdown", type=int, default=3, help="секунд до начала записи")
    args = parser.parse_args()

    ffmpeg = find_ffmpeg()
    if args.list_audio:
        return list_audio_devices(ffmpeg)

    out = args.out or Path(__file__).parent / f"screen_{datetime.now():%Y-%m-%d_%H-%M-%S}.mp4"
    out = out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    if args.countdown > 0:
        for left in range(args.countdown, 0, -1):
            print(f"Запись начнётся через {left}...", end="\r", flush=True)
            time.sleep(1)
        print(" " * 40, end="\r")

    cmd = build_command(args, ffmpeg, out)
    print(f"Пишу: {'весь экран' if not args.region else 'область %dx%d' % args.region[2:]}")
    print(f"Файл: {out}")
    if not args.seconds:
        print("Остановить: Enter в этом окне (или Ctrl+C).")

    # stdin=ffmpeg: 'q' корректно завершает запись, и файл остаётся читаемым
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        if args.seconds:
            proc.wait()
        else:
            while proc.poll() is None:
                try:
                    line = input()
                except EOFError:  # консоли нет: остановиться, чтобы процесс не висел
                    proc.communicate(b"q", timeout=15)
                    break
                if line.strip().lower() in {"", "q", "stop", "стоп"}:
                    proc.communicate(b"q", timeout=15)
    except KeyboardInterrupt:
        if proc.poll() is None:
            proc.communicate(b"q", timeout=15)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)

    if proc.returncode != 0 and not (out.is_file() and out.stat().st_size > 0):
        print("ffmpeg завершился с ошибкой. Проверьте параметры (--region, --fps, --audio).")
        return proc.returncode or 1
    if not out.is_file() or out.stat().st_size == 0:
        print("Файл не создан.")
        return 1

    size_mb = out.stat().st_size / (1024 * 1024)
    print(f"Готово: {out} ({size_mb:.1f} МБ)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
