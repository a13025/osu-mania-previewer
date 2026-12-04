#!/usr/bin/env python3
"""osu!mania 预览工具 —— Python 版。

本地 HTTP 服务 + 网页界面：导入 .osz / .osu / 铺面文件夹，
服务端用 Pillow 渲染帧、用 ffmpeg 导出 MP4。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import __version__, export
from .bundle import Bundle, find_audio_for, find_bg_for, load_bundle
from .chart import chart_stats
from .render import DEFAULT_SCROLL, Renderer, load_image, peak_time

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
OUTPUT_DIR = ROOT.parent / "output"
TMP_ROOT = Path(tempfile.gettempdir()) / "osu_mania_preview"
MAX_BODY = 512 * 1024 * 1024  # 512 MB
MAX_BUNDLES = 4

BUNDLES: "OrderedDict[str, Bundle]" = OrderedDict()
BUNDLES_LOCK = threading.Lock()
RENDERERS: "OrderedDict[tuple, Renderer]" = OrderedDict()
RENDERERS_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

MIME = {
    "mp3": "audio/mpeg", "ogg": "audio/ogg", "wav": "audio/wav", "m4a": "audio/mp4",
    "flac": "audio/flac", "aac": "audio/aac", "opus": "audio/ogg",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "bmp": "image/bmp", "webp": "image/webp", "gif": "image/gif",
    "html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8",
    "css": "text/css; charset=utf-8", "mp4": "video/mp4", "osu": "text/plain; charset=utf-8",
}


# ---------------------------------------------------------------- 工具

def json_response(handler, obj, status: int = 200) -> None:
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)


def bytes_response(handler, data: bytes, ctype: str, status: int = 200, extra=None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    for k, v in (extra or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(data)


def error_response(handler, message: str, status: int = 400) -> None:
    json_response(handler, {"error": message}, status)


def parse_multipart(content_type: str, body: bytes) -> list[tuple[str, str | None, bytes]]:
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
    msg = BytesParser(policy=policy.default).parsebytes(header + body)
    parts: list[tuple[str, str | None, bytes]] = []
    if not msg.is_multipart():
        return parts
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition") or ""
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        parts.append((str(name), filename, payload))
    return parts


def get_bundle(bundle_id: str) -> Bundle:
    with BUNDLES_LOCK:
        b = BUNDLES.get(bundle_id)
        if b is None:
            raise KeyError("铺面已失效，请重新导入")
        BUNDLES.move_to_end(bundle_id)
        return b


def get_entry(bundle: Bundle, key: str):
    for c in bundle.charts:
        if c.key == key:
            return c
    raise KeyError("难度不存在")


def get_renderer(bundle: Bundle, entry, scroll: float, show_sv: bool, bg_on: bool,
                 bg_dim: float, scale: float) -> Renderer:
    bg_path = find_bg_for(bundle, entry.chart) if bg_on else None
    ck = (bundle.id, entry.key, round(scroll, 3), show_sv, bool(bg_path), round(bg_dim, 3), round(scale, 3))
    with RENDERERS_LOCK:
        r = RENDERERS.get(ck)
        if r is not None:
            RENDERERS.move_to_end(ck)
            return r
    bg = load_image(bg_path) if bg_path else None
    r = Renderer(entry.chart, scroll=scroll, show_sv=show_sv, bg=bg, bg_dim=bg_dim, scale=scale)
    with RENDERERS_LOCK:
        RENDERERS[ck] = r
        while len(RENDERERS) > 8:
            RENDERERS.popitem(last=False)
    return r


def ensure_peak(bundle: Bundle, entry) -> float:
    if entry.peak_time is None:
        r = Renderer(entry.chart, scroll=DEFAULT_SCROLL, show_sv=True, scale=0.5)
        entry.peak_time = peak_time(r, entry.chart)
    return entry.peak_time


def parse_qs_one(qs: dict, name: str, default: str = "") -> str:
    v = qs.get(name)
    return v[0] if v else default


def unique_path(name: str) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    p = OUTPUT_DIR / name
    if not p.exists():
        return p
    stem, ext = os.path.splitext(name)
    for i in range(1, 500):
        p = OUTPUT_DIR / f"{stem}_({i}){ext}"
        if not p.exists():
            return p
    return OUTPUT_DIR / f"{stem}_{int(time.time())}{ext}"


def serve_file(handler, path: str, download_name: str | None = None) -> None:
    try:
        size = os.path.getsize(path)
        fh = open(path, "rb")
    except OSError:
        error_response(handler, "文件不存在", 404)
        return

    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    ctype = MIME.get(ext, "application/octet-stream")
    rng = handler.headers.get("Range")
    start, end = 0, size - 1
    partial = False
    if rng and rng.startswith("bytes="):
        spec = rng[6:].split(",")[0].strip()
        a, _, b = spec.partition("-")
        try:
            if a:
                start = int(a)
                if b:
                    end = min(int(b), size - 1)
            elif b:
                start = max(0, size - int(b))
            partial = True
        except ValueError:
            start, end = 0, size - 1
            partial = False
    if start > end or start >= size:
        start, end, partial = 0, size - 1, False
    length = end - start + 1

    handler.send_response(206 if partial else 200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if download_name:
        handler.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(download_name))
    if partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    handler.end_headers()
    try:
        with fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass


# ---------------------------------------------------------------- 路由

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OsuManiaPreview/" + __version__

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    # -------------------------------------------------- 分发
    def do_GET(self):
        try:
            self._route_get()
        except KeyError as e:
            error_response(self, str(e).strip("'\""), 404)
        except Exception as e:  # noqa: BLE001
            error_response(self, f"{type(e).__name__}: {e}", 500)

    def do_POST(self):
        try:
            self._route_post()
        except KeyError as e:
            error_response(self, str(e).strip("'\""), 404)
        except Exception as e:  # noqa: BLE001
            error_response(self, f"{type(e).__name__}: {e}", 500)

    def _route_get(self) -> None:
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)

        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path in ("/app.js", "/style.css"):
            return self._static(path[1:])
        if path == "/api/health":
            return json_response(self, {"ok": True, "version": __version__, "output": str(OUTPUT_DIR)})
        if path == "/api/chart":
            return self._api_chart(qs)
        if path == "/api/frame":
            return self._api_frame(qs)
        if path == "/api/audio":
            return self._api_audio(qs)
        if path == "/api/job":
            return self._api_job(qs)
        if path == "/api/download":
            name = os.path.basename(parse_qs_one(qs, "name"))
            target = (OUTPUT_DIR / name).resolve()
            if target.parent != OUTPUT_DIR.resolve():
                return error_response(self, "非法文件名", 400)
            return serve_file(self, str(target), download_name=name)
        error_response(self, "未找到该页面", 404)

    def _static(self, name: str) -> None:
        path = WEB_DIR / name
        if not path.is_file():
            return error_response(self, "静态文件缺失：" + name, 404)
        ext = name.rsplit(".", 1)[-1].lower()
        data = path.read_bytes()
        bytes_response(self, data, MIME.get(ext, "application/octet-stream"),
                       extra={"Cache-Control": "no-cache"})

    # -------------------------------------------------- import
    def _route_post(self) -> None:
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return error_response(self, "请求体为空或过大", 400)
        body = self.rfile.read(length)

        if u.path == "/api/import":
            return self._api_import(body)
        if u.path == "/api/export/image":
            return self._api_export_image(body)
        if u.path == "/api/export/video":
            return self._api_export_video(body)
        if u.path == "/api/job/cancel":
            return self._api_cancel(body)
        error_response(self, "未找到该接口", 404)

    def _api_import(self, body: bytes) -> None:
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return error_response(self, "需要 multipart/form-data")
        parts = parse_multipart(ctype, body)
        paths: list[str] = []
        files: list[tuple[str, bytes]] = []
        raw_paths = b""
        for name, filename, data in parts:
            if name == "paths":
                raw_paths = data
            elif name == "files" and filename is not None:
                files.append((filename, data))
        if raw_paths:
            try:
                decoded = json.loads(raw_paths.decode("utf-8"))
                if isinstance(decoded, list):
                    paths = [str(p) for p in decoded]
            except (ValueError, UnicodeDecodeError):
                paths = []
        if not files:
            return error_response(self, "未收到文件")
        if len(paths) != len(files):
            paths = [fn for fn, _ in files]

        root = str(TMP_ROOT / uuid.uuid4().hex)
        try:
            bundle = load_bundle(list(zip(paths, [d for _, d in files])), root)
        except ValueError as e:
            shutil.rmtree(root, ignore_errors=True)
            return error_response(self, str(e))

        with BUNDLES_LOCK:
            BUNDLES[bundle.id] = bundle
            while len(BUNDLES) > MAX_BUNDLES:
                _, old = BUNDLES.popitem(last=False)
                shutil.rmtree(old.root, ignore_errors=True)
        with RENDERERS_LOCK:
            for k in [k for k in RENDERERS if k[0] not in BUNDLES]:
                RENDERERS.pop(k, None)

        json_response(self, {
            "id": bundle.id,
            "source": bundle.source_name,
            "kind": bundle.kind,
            "hasAudio": bundle.has_ext({"mp3", "ogg", "wav", "m4a", "flac", "aac", "opus"}),
            "hasImage": bundle.has_ext({"jpg", "jpeg", "png", "bmp", "webp", "gif"}),
            "charts": [
                {"key": c.key, "fileName": c.file_name, "label": c.label, "usable": c.usable}
                for c in bundle.charts
            ],
        })

    # -------------------------------------------------- chart meta
    def _api_chart(self, qs: dict) -> None:
        bundle = get_bundle(parse_qs_one(qs, "id"))
        entry = get_entry(bundle, parse_qs_one(qs, "key"))
        if entry.chart is None:
            return error_response(self, "铺面解析失败", 400)
        c = entry.chart
        st = chart_stats(c)
        json_response(self, {
            "key": entry.key,
            "fileName": entry.file_name,
            "usable": entry.usable,
            "title": c.title or c.title_unicode,
            "artist": c.artist or c.artist_unicode,
            "creator": c.creator,
            "version": c.version,
            "keys": c.keys,
            "mode": c.mode,
            "notes": st["notes"],
            "lns": st["lns"],
            "bpmMain": st["bpmMain"],
            "bpmMin": st["bpmMin"],
            "bpmMax": st["bpmMax"],
            "svPoints": st["svPoints"],
            "firstTime": c.first_time,
            "lastTime": c.last_time,
            "duration": max(c.last_time + 1500.0, 0.0),
            "peakTime": ensure_peak(bundle, entry),
            "hasAudio": find_audio_for(bundle, c) is not None,
            "hasImage": find_bg_for(bundle, c) is not None,
        })

    # -------------------------------------------------- preview frame
    def _api_frame(self, qs: dict) -> None:
        bundle = get_bundle(parse_qs_one(qs, "id"))
        entry = get_entry(bundle, parse_qs_one(qs, "key"))
        if entry.chart is None or not entry.usable:
            return error_response(self, "该难度不是 4K mania，无法渲染", 400)
        try:
            t = float(parse_qs_one(qs, "t", "0"))
            scroll = float(parse_qs_one(qs, "scroll", "29"))
            dim = float(parse_qs_one(qs, "dim", "0.4"))
            scale = float(parse_qs_one(qs, "scale", "0.5"))
        except ValueError:
            return error_response(self, "参数无效", 400)
        scroll = min(40.0, max(1.0, scroll))
        dim = min(0.9, max(0.0, dim))
        scale = min(1.0, max(0.2, scale))
        bg_on = parse_qs_one(qs, "bg", "0") == "1"
        show_sv = parse_qs_one(qs, "sv", "1") == "1"
        try:
            quality = int(parse_qs_one(qs, "q", "82"))
        except ValueError:
            quality = 82
        quality = min(95, max(40, quality))

        renderer = get_renderer(bundle, entry, scroll, show_sv, bg_on, dim, scale)
        img = renderer.draw(t)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=False)
        bytes_response(self, buf.getvalue(), "image/jpeg", extra={"Cache-Control": "no-store"})

    # -------------------------------------------------- audio
    def _api_audio(self, qs: dict) -> None:
        bundle = get_bundle(parse_qs_one(qs, "id"))
        key = parse_qs_one(qs, "key")
        path = None
        if key:
            entry = get_entry(bundle, key)
            if entry.chart:
                path = find_audio_for(bundle, entry.chart)
        if path is None:
            path = next((p for k, p in bundle.files.items()
                         if k.rsplit(".", 1)[-1] in {"mp3", "ogg", "wav", "m4a", "flac", "aac", "opus"}), None)
        if path is None:
            return error_response(self, "未找到音频", 404)
        serve_file(self, path)

    # -------------------------------------------------- export image
    def _api_export_image(self, body: bytes) -> None:
        params = json.loads(body.decode("utf-8") or "{}")
        bundle = get_bundle(str(params.get("id", "")))
        entry = get_entry(bundle, str(params.get("key", "")))
        if entry.chart is None or not entry.usable:
            return error_response(self, "请先导入并选择 4K mania 难度", 400)
        t = float(params.get("t") or 0)
        scroll = min(40.0, max(1.0, float(params.get("scroll") or DEFAULT_SCROLL)))
        dim = min(0.9, max(0.0, float(params.get("dim") or 0.4)))
        bg_on = bool(params.get("bg"))
        show_sv = bool(params.get("sv"))

        renderer = get_renderer(bundle, entry, scroll, show_sv, bg_on, dim, 1.0)
        name = export.build_file_name(entry.chart, bundle.source_name.rsplit(".", 1)[0],
                                      f"{export.fmt_sec(t)}s", "png")
        target = unique_path(name)
        export.export_png(renderer, t, str(target))
        json_response(self, {
            "name": target.name,
            "path": str(target),
            "url": "/api/download?name=" + quote(target.name),
            "size": target.stat().st_size,
        })

    # -------------------------------------------------- export video
    def _api_export_video(self, body: bytes) -> None:
        params = json.loads(body.decode("utf-8") or "{}")
        bundle = get_bundle(str(params.get("id", "")))
        entry = get_entry(bundle, str(params.get("key", "")))
        if entry.chart is None or not entry.usable:
            return error_response(self, "请先导入并选择 4K mania 难度", 400)

        start = max(0.0, float(params.get("start") or 0))
        dur = float(params.get("dur") or 0)
        if dur <= 0:
            return error_response(self, "渲染秒数必须大于 0", 400)
        fps = 60 if int(params.get("fps") or 60) == 60 else 30
        scroll = min(40.0, max(1.0, float(params.get("scroll") or DEFAULT_SCROLL)))
        dim = min(0.9, max(0.0, float(params.get("dim") or 0.4)))
        bg_on = bool(params.get("bg"))
        show_sv = bool(params.get("sv"))
        music = bool(params.get("music"))
        label = str(params.get("label") or f"{export.fmt_sec(start)}s-{export.fmt_sec(start + dur)}s")

        chart = entry.chart
        renderer = get_renderer(bundle, entry, scroll, show_sv, bg_on, dim, 1.0)
        audio_path = find_audio_for(bundle, chart) if music else None
        if music and audio_path is None:
            return error_response(self, "铺面不含音频，请取消勾选「背景音乐」", 400)

        name = export.build_file_name(chart, bundle.source_name.rsplit(".", 1)[0], label, "mp4")
        target = unique_path(name)
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id,
            "state": "running",
            "done": 0,
            "total": max(1, round(dur * fps / 1000)),
            "fps": 0.0,
            "path": None,
            "name": target.name,
            "error": None,
            "cancel": False,
            "started": time.time(),
        }
        with JOBS_LOCK:
            JOBS[job_id] = job

        def run() -> None:
            try:
                def progress(done: int, total: int, rate: float) -> None:
                    job["done"] = done
                    job["total"] = total
                    job["fps"] = rate

                frames = export.render_video(
                    renderer, start, dur, fps, audio_path, str(target),
                    on_progress=progress,
                    is_cancelled=lambda: job["cancel"],
                )
                job["frames"] = frames
                job["state"] = "done"
                job["path"] = str(target)
                job["url"] = "/api/download?name=" + quote(target.name)
                job["size"] = target.stat().st_size
            except export.Cancelled:
                job["state"] = "cancelled"
            except Exception as e:  # noqa: BLE001
                job["state"] = "error"
                job["error"] = str(e)

        threading.Thread(target=run, daemon=True).start()
        json_response(self, {"job": job_id, "name": target.name, "total": job["total"]})

    def _api_job(self, qs: dict) -> None:
        job_id = parse_qs_one(qs, "id")
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if job is None:
            return error_response(self, "任务不存在", 404)
        json_response(self, {
            "state": job["state"],
            "done": job["done"],
            "total": job["total"],
            "fps": job["fps"],
            "error": job["error"],
            "name": job["name"],
            "url": job.get("url"),
            "path": job["path"],
            "size": job.get("size"),
        })

    def _api_cancel(self, body: bytes) -> None:
        params = json.loads(body.decode("utf-8") or "{}")
        with JOBS_LOCK:
            job = JOBS.get(str(params.get("id", "")))
        if job is None:
            return error_response(self, "任务不存在", 404)
        job["cancel"] = True
        json_response(self, {"ok": True})


# ---------------------------------------------------------------- 启动

def main() -> None:
    ap = argparse.ArgumentParser(description="osu!mania 预览工具（Python 版）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = ap.parse_args()

    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    url = f"http://{args.host}:{args.port}/"
    print(f"osu!mania 预览工具 v{__version__} 已启动: {url}")
    print(f"导出目录: {OUTPUT_DIR}")
    print("按 Ctrl+C 退出")
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        shutil.rmtree(TMP_ROOT, ignore_errors=True)


if __name__ == "__main__":
    main()
