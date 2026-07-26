"""Работа с видео для полуавтоматической проверки таймкодов.

Идея: минуты голов из таблицы — это лишь *якоря*. Реальный момент в видео
смещён (видео стартует не с 0-й минуты матча, есть паузы). Поэтому мы вытаскиваем
кадр рядом с предполагаемой секундой и даём человеку подвинуть таймкод.

Модуль намеренно разделён на два слоя:
- извлечение кадра из **локального файла** (`extract_frame`) — легко тестируется;
- получение локального файла из источника (`LocalVideo` / `YouTubeVideo`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from typing import Protocol


class VideoError(RuntimeError):
    """Ошибка при получении/обработке видео."""


def _run(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def probe_duration(video_path: str) -> float | None:
    """Длительность видео в секундах (или None, если не удалось определить)."""
    if shutil.which("ffprobe") is None:
        return None
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_path,
        ]
    )
    if proc.returncode != 0:
        return None
    try:
        return float(proc.stdout.decode().strip())
    except (ValueError, AttributeError):
        return None


def extract_frame(video_path: str, seconds: float, *, width: int = 640) -> bytes:
    """JPEG-кадр из локального видеофайла на секунде ``seconds``."""
    if not os.path.exists(video_path):
        raise VideoError(f"Видеофайл не найден: {video_path}")
    seconds = max(0.0, float(seconds))
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        # -ss до -i = быстрый seek по ключевым кадрам
        "-ss",
        f"{seconds:.3f}",
        "-i",
        video_path,
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:-2",
        "-q:v",
        "3",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]
    proc = _run(cmd)
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode(errors="replace").strip()
        raise VideoError(f"Не удалось извлечь кадр: {detail or 'пустой вывод ffmpeg'}")
    return proc.stdout


class FrameSource(Protocol):
    """Источник кадров по времени (в таймлайне конкретного видео)."""

    def frame_at(self, seconds: float) -> bytes: ...

    def duration(self) -> float | None: ...

    def close(self) -> None: ...


class LocalVideo:
    """Кадры из локального видеофайла (пользователь прислал файл / тесты)."""

    def __init__(self, path: str) -> None:
        if not os.path.exists(path):
            raise VideoError(f"Видеофайл не найден: {path}")
        self.path = path

    def frame_at(self, seconds: float) -> bytes:
        return extract_frame(self.path, seconds)

    def duration(self) -> float | None:
        return probe_duration(self.path)

    def close(self) -> None:  # локальный файл не мы создавали — не удаляем
        return None


class YouTubeVideo:
    """Кадры из YouTube-видео через частичную загрузку окон (yt-dlp).

    Скачивается не весь ролик, а короткое окно вокруг запрошенной секунды и
    кэшируется. При выходе за окно скачивается новое, сдвинутое.

    ВАЖНО: с серверных IP YouTube требует cookies (иначе «Sign in to confirm
    you're not a bot»). Путь к cookies.txt берётся из ``cookies_path`` или из
    переменной окружения ``YT_COOKIES``.
    """

    WINDOW = 30  # секунд в каждую сторону от центра окна

    def __init__(self, url: str, cookies_path: str | None = None) -> None:
        if shutil.which("yt-dlp") is None:
            raise VideoError("yt-dlp не установлен — превью по YouTube недоступно.")
        self.url = url.strip()
        self.cookies_path = cookies_path or os.getenv("YT_COOKIES") or None
        self._tmpdir = tempfile.mkdtemp(prefix="timecoder_yt_")
        self._clip_path: str | None = None
        self._clip_start: float = 0.0
        self._clip_end: float = 0.0

    def _download_window(self, center: float) -> None:
        start = max(0.0, center - self.WINDOW)
        end = center + self.WINDOW
        out_tmpl = os.path.join(self._tmpdir, f"clip_{int(start)}_{int(end)}.%(ext)s")
        cmd = ["yt-dlp", "-q", "--no-warnings", "-f", "best[height<=480]/best"]
        if self.cookies_path:
            cmd += ["--cookies", self.cookies_path]
        cmd += [
            "--download-sections",
            f"*{start:.0f}-{end:.0f}",
            "--force-keyframes-at-cuts",
            "-o",
            out_tmpl,
            self.url,
        ]
        proc = _run(cmd)
        if proc.returncode != 0:
            detail = proc.stderr.decode(errors="replace").strip()
            raise VideoError(f"Не удалось скачать фрагмент YouTube: {detail[:300]}")
        produced = [
            os.path.join(self._tmpdir, name)
            for name in os.listdir(self._tmpdir)
            if name.startswith(f"clip_{int(start)}_{int(end)}.")
        ]
        if not produced:
            raise VideoError("yt-dlp не создал фрагмент видео.")
        self._clip_path = produced[0]
        self._clip_start = start
        self._clip_end = end

    def frame_at(self, seconds: float) -> bytes:
        seconds = max(0.0, float(seconds))
        if self._clip_path is None or not (self._clip_start <= seconds <= self._clip_end):
            self._download_window(seconds)
        assert self._clip_path is not None
        # локальный таймлайн фрагмента начинается с 0 => вычитаем начало окна
        return extract_frame(self._clip_path, seconds - self._clip_start)

    def duration(self) -> float | None:
        return None

    def close(self) -> None:
        shutil.rmtree(self._tmpdir, ignore_errors=True)
        self._clip_path = None


def youtube_preview_available(cookies_path: str | None = None) -> bool:
    """Можно ли строить превью по YouTube в текущем окружении."""
    if shutil.which("yt-dlp") is None:
        return False
    path = cookies_path or os.getenv("YT_COOKIES")
    return bool(path) and os.path.exists(path)
