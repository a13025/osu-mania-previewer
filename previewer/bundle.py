"""铺面包导入：.osz / .zip 压缩包、文件夹、零散文件。"""
from __future__ import annotations

import os
import re
import uuid
import zipfile
from dataclasses import dataclass, field

from .chart import OsuChart, parse_osu

AUDIO_EXT = {"mp3", "ogg", "wav", "m4a", "flac", "aac", "opus"}
IMAGE_EXT = {"jpg", "jpeg", "png", "bmp", "webp", "gif"}
SKIP_EXT = re.compile(r"\.(mp4|avi|flv|mkv|wmv|mov|webm|m4v|mpg|mpeg)$", re.I)
MAX_TOTAL = 1024 * 1024 * 1024  # 解包总量上限，避免异常压缩包占满磁盘


@dataclass(slots=True)
class ChartEntry:
    key: str
    file_name: str
    chart: OsuChart | None
    usable: bool
    label: str
    peak_time: float | None = None


@dataclass
class Bundle:
    id: str
    source_name: str
    kind: str
    root: str
    files: dict[str, str] = field(default_factory=dict)  # 规范化相对路径 -> 磁盘路径
    charts: list[ChartEntry] = field(default_factory=list)

    def has_ext(self, exts: set[str]) -> bool:
        return any(ext_of(k) in exts for k in self.files)


def norm_path(p: str) -> str:
    s = p.replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/").lower()


def base_name(p: str) -> str:
    s = p.replace("\\", "/")
    return s[s.rfind("/") + 1:]


def ext_of(p: str) -> str:
    b = base_name(p)
    i = b.rfind(".")
    return b[i + 1:].lower() if i >= 0 else ""


def _recover_zip_name(info: zipfile.ZipInfo) -> str:
    """未标记 UTF-8 的包内文件名会被 zipfile 按 cp437 解码，这里尝试还原为 UTF-8 / GBK / Shift_JIS。"""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", "gbk", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def _safe_rel(rel: str) -> str:
    """拒绝绝对路径与 .. 穿越，返回用于规范化映射的相对路径。"""
    parts = []
    for seg in rel.replace("\\", "/").split("/"):
        seg = seg.strip()
        if not seg or seg in (".", ".."):
            continue
        parts.append(seg)
    return "/".join(parts)


def _write_file(root: str, index: int, data: bytes, ext: str) -> str:
    name = f"f{index:05d}" + (f".{ext}" if ext else "")
    path = os.path.join(root, name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def load_bundle(picked: list[tuple[str, bytes]], root: str) -> Bundle:
    """picked: [(相对路径, 文件内容)]，root 为解包落盘目录。"""
    if not picked:
        raise ValueError("未选择文件")

    bundle_id = uuid.uuid4().hex
    os.makedirs(root, exist_ok=True)
    files: dict[str, str] = {}
    source_name = ""
    kind = "files"

    archive = next(
        ((p, d) for p, d in picked if re.search(r"\.(osz|zip)$", base_name(p), re.I)),
        None,
    )

    index = 0
    if archive is not None:
        kind = "osz"
        rel, data = archive
        source_name = base_name(rel)
        import io
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise ValueError(f"压缩包解析失败：{e}") from e
        total = 0
        with zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = _recover_zip_name(info)
                if SKIP_EXT.search(name):
                    continue
                key = norm_path(_safe_rel(name))
                if not key or key.startswith("__macosx/"):
                    continue
                try:
                    content = zf.read(info)
                except (RuntimeError, zipfile.BadZipFile):
                    continue
                total += len(content)
                if total > MAX_TOTAL:
                    raise ValueError("压缩包解压后过大，已中止导入")
                files[key] = _write_file(root, index, content, ext_of(key))
                index += 1
    else:
        paths = [p.replace("\\", "/") for p, _ in picked]
        first_seg = paths[0].split("/")[0] if "/" in paths[0] else ""
        same_root = bool(first_seg) and all(p.startswith(first_seg + "/") for p in paths)
        if same_root:
            kind = "folder"
            source_name = first_seg
        for (rel, data), p in zip(picked, paths):
            key = norm_path(_safe_rel(p[len(first_seg) + 1:] if same_root else p))
            if not key:
                continue
            files[key] = _write_file(root, index, data, ext_of(key))
            index += 1
        if not source_name:
            osu = next((p for p, _ in picked if p.lower().endswith(".osu")), None)
            source_name = base_name(osu) if osu else base_name(picked[0][0])

    charts: list[ChartEntry] = []
    for key, path in files.items():
        if ext_of(key) != "osu":
            continue
        file_name = base_name(key)
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
                chart = parse_osu(fh.read())
            usable = chart.mode == 3 and chart.keys == 4
            tag = "非 mania" if chart.mode != 3 else f"{chart.keys}K"
            suffix = f" · {len(chart.notes)} 物件" if usable else " · 不支持"
            label = f"{chart.version or file_name}（{tag}{suffix}）"
            charts.append(ChartEntry(key, file_name, chart, usable, label))
        except Exception:
            charts.append(ChartEntry(key, file_name, None, False, f"{file_name}（解析失败）"))

    charts.sort(key=lambda c: (
        not c.usable,
        len(c.chart.notes) if c.chart else 0,
        c.label,
    ))
    if not charts:
        raise ValueError("没有找到 .osu 铺面文件")

    return Bundle(bundle_id, source_name, kind, root, files, charts)


def find_asset(bundle: Bundle, wanted: str | None, kind: str) -> str | None:
    """读取铺面指定的音频 / 背景图；找不到时按 audio.* 或最大文件兜底。"""
    exts = AUDIO_EXT if kind == "audio" else IMAGE_EXT
    if wanted:
        k = norm_path(wanted)
        hit = bundle.files.get(k)
        if hit:
            return hit
        b = base_name(k)
        for key, path in bundle.files.items():
            if base_name(key) == b:
                return path

    cands = [(k, p) for k, p in bundle.files.items() if ext_of(k) in exts]
    if not cands:
        return None
    if kind == "audio":
        for k, p in cands:
            if base_name(k).rsplit(".", 1)[0] == "audio":
                return p
    cands.sort(key=lambda kv: os.path.getsize(kv[1]), reverse=True)
    return cands[0][1]


def find_audio_for(bundle: Bundle, chart: OsuChart) -> str | None:
    return find_asset(bundle, chart.audio_filename or None, "audio")


def find_bg_for(bundle: Bundle, chart: OsuChart) -> str | None:
    return find_asset(bundle, chart.bg_filename, "image")
