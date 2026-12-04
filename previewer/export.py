"""导出：PNG 单帧 与 MP4 视频（Pillow 渲染 + ffmpeg 编码）。"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from .render import Renderer

VIDEO_BITRATE = "8M"
AUDIO_BITRATE = "192k"
AUDIO_RATE = 48000


class Cancelled(Exception):
    pass


class ExportError(Exception):
    pass


# ---------------------------------------------------------------- 文件名

ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
SPECIAL = re.compile(r"[#%&{}$!'\x60@+=^~;,\[\]()]")
RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.I)


def sanitize_name(s: str) -> str:
    r = ILLEGAL.sub("_", s)
    r = SPECIAL.sub("_", r)
    r = re.sub(r"\s+", "_", r)
    r = re.sub(r"_+", "_", r)
    r = re.sub(r"^[._\s]+|[._\s]+$", "", r)
    if not r:
        r = "chart"
    if RESERVED.match(r.split(".")[0]):
        r += "_"
    return r[:120]


def fmt_sec(ms: float) -> str:
    s = f"{ms / 1000:.3f}".rstrip("0").rstrip(".")
    return s or "0"


def build_file_name(chart, fallback_title: str, tail: str, ext: str) -> str:
    title = sanitize_name(chart.title or chart.title_unicode or fallback_title)
    version = sanitize_name(chart.version or "diff")
    return f"{title}_{version}_{tail}.{ext}"


# ---------------------------------------------------------------- ffmpeg

def ffmpeg_path() -> str:
    env = os.environ.get("FFMPEG")
    if env and os.path.isfile(env):
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise ExportError("未找到 ffmpeg，请安装并加入 PATH（或 pip install imageio-ffmpeg）") from None


def _drain(pipe, sink: list[str]) -> None:
    try:
        for chunk in iter(lambda: pipe.readline(4096), b""):
            sink.append(chunk.decode("utf-8", "replace"))
            if len(sink) > 60:
                del sink[:-60]
    except Exception:
        pass


# ---------------------------------------------------------------- 图片

def export_png(renderer: Renderer, time_ms: float, path: str) -> None:
    img = renderer.draw(time_ms)
    tmp = path + ".part"
    img.save(tmp, format="PNG")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 视频

def render_video(
    renderer: Renderer,
    start_ms: float,
    duration_ms: float,
    fps: int,
    audio_path: str | None,
    out_path: str,
    on_progress=None,
    is_cancelled=None,
) -> int:
    """渲染并编码为 MP4，返回帧数。"""
    on_progress = on_progress or (lambda done, total, fps: None)
    is_cancelled = is_cancelled or (lambda: False)
    fps = max(1, int(fps))
    total = max(1, round(duration_ms * fps / 1000.0))
    dur_s = total / fps

    cmd = [
        ffmpeg_path(), "-y", "-nostdin", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{renderer.w}x{renderer.h}", "-r", str(fps), "-i", "pipe:0",
    ]
    if audio_path:
        cmd += ["-ss", f"{start_ms / 1000:.3f}", "-t", f"{dur_s:.3f}", "-i", audio_path]
        cmd += [
            "-filter_complex", f"[1:a]apad,atrim=0:{dur_s:.3f}[a]",
            "-map", "0:v", "-map", "[a]",
        ]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-b:v", VIDEO_BITRATE,
        # 去掉 B 帧：实测速度 +15% 左右，文件体积几乎不变（CRF 模式下）
        "-x264-params", "bframes=0",
    ]
    # 留出核心给渲染线程，避免编码线程与渲染互相抢占
    cpus = os.cpu_count() or 0
    if cpus >= 10:
        cmd += ["-threads", str(cpus - 4)]
    if audio_path:
        cmd += ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE)]
    cmd += ["-t", f"{dur_s:.3f}", "-movflags", "+faststart", "-f", "mp4", out_path + ".part"]

    stderr: list[str] = []
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    threading.Thread(target=_drain, args=(proc.stderr, stderr), daemon=True).start()

    # 渲染与编码流水线：两个渲染线程并行出帧，主线程持续写入 ffmpeg 管道，
    # 避免「渲染完再阻塞写管道」导致的串行等待。
    stop = threading.Event()
    frames: "queue.Queue[bytes | None]" = queue.Queue(maxsize=6)
    errors: list[BaseException] = []
    cancelled = False

    def frame_bytes(i: int) -> bytes:
        return renderer.draw(start_ms + i * 1000.0 / fps).tobytes()

    def produce() -> None:
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = deque()
                for i in range(total):
                    if stop.is_set() or is_cancelled():
                        raise Cancelled()
                    pending.append(pool.submit(frame_bytes, i))
                    while len(pending) >= 4:
                        frames.put(pending.popleft().result())
                        if stop.is_set():
                            raise Cancelled()
                while pending:
                    frames.put(pending.popleft().result())
                    if stop.is_set():
                        raise Cancelled()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            frames.put(None)

    worker = threading.Thread(target=produce, daemon=True)
    worker.start()

    done = 0
    broken = False
    t0 = time.perf_counter()
    last_report = 0.0
    try:
        while True:
            data = frames.get()
            if data is None:
                break
            if is_cancelled():
                cancelled = True
                stop.set()
            if broken or stop.is_set():
                continue
            try:
                proc.stdin.write(data)
            except (BrokenPipeError, OSError):
                broken = True
                stop.set()
                continue
            done += 1
            now = time.perf_counter()
            if now - last_report > 0.15 or done == total:
                last_report = now
                on_progress(done, total, done / max(1e-6, now - t0))
        worker.join()
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.wait()
    except BaseException:
        stop.set()
        proc.kill()
        proc.wait()
        _cleanup(out_path)
        raise

    if cancelled:
        proc.kill()
        proc.wait()
        _cleanup(out_path)
        raise Cancelled()
    if broken:
        proc.kill()
        proc.wait()
        msg = "".join(stderr).strip().splitlines()
        _cleanup(out_path)
        raise ExportError("视频编码失败：" + (msg[-1] if msg else f"ffmpeg 退出码 {proc.returncode}"))
    if any(isinstance(e, Cancelled) for e in errors):
        proc.kill()
        proc.wait()
        _cleanup(out_path)
        raise Cancelled()
    if errors:
        proc.kill()
        proc.wait()
        _cleanup(out_path)
        raise errors[0]
    if proc.returncode != 0:
        msg = "".join(stderr).strip().splitlines()
        _cleanup(out_path)
        raise ExportError("视频编码失败：" + (msg[-1] if msg else f"ffmpeg 退出码 {proc.returncode}"))
    if not os.path.exists(out_path + ".part"):
        _cleanup(out_path)
        raise ExportError("视频编码失败：输出为空")
    os.replace(out_path + ".part", out_path)
    return total


def _cleanup(path: str) -> None:
    for p in (path + ".part", path):
        try:
            os.remove(p)
        except OSError:
            pass
