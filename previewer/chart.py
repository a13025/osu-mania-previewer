"""解析 .osu 铺面，并提供 SV（变速）位移映射。

位置计算采用「方案 B」：按累计位移积分（sequential scroll）。
任意时刻 note 的位置 = (D(note_time) - D(now)) * speed；D 单调递增，
因此不会出现 note 追及 / 交叉。
"""
from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass, field


@dataclass(slots=True)
class HitNote:
    col: int
    start: float
    end: float
    ln: bool


@dataclass(slots=True)
class TimingPoint:
    time: float
    beat_length: float
    uninherited: bool


@dataclass(slots=True)
class OsuChart:
    title: str = ""
    title_unicode: str = ""
    artist: str = ""
    artist_unicode: str = ""
    creator: str = ""
    version: str = ""
    mode: int = 0
    keys: int = 4
    audio_filename: str = ""
    bg_filename: str | None = None
    timing_points: list[TimingPoint] = field(default_factory=list)
    notes: list[HitNote] = field(default_factory=list)
    first_time: float = 0.0
    last_time: float = 0.0


# 背景事件：0,0,"bg.jpg",0,0（文件名可能带引号且含逗号）
BG_RE = re.compile(r'^(?:0|Background)\s*,\s*[^,]*,\s*(?:"([^"]*)"|([^,]+))')


def _num(text: str) -> float | None:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def parse_osu(text: str) -> OsuChart:
    c = OsuChart()
    section = ""
    cs = 4.0
    objects: list[str] = []

    text = text.lstrip("\ufeff")
    for raw in re.split(r"\r?\n", text):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue

        if section in ("General", "Metadata", "Difficulty"):
            i = line.find(":")
            if i < 0:
                continue
            k = line[:i].strip()
            v = line[i + 1:].strip()
            if section == "General":
                if k == "AudioFilename":
                    c.audio_filename = v
                elif k == "Mode":
                    c.mode = int(_num(v) or 0)
            elif section == "Metadata":
                if k == "Title":
                    c.title = v
                elif k == "TitleUnicode":
                    c.title_unicode = v
                elif k == "Artist":
                    c.artist = v
                elif k == "ArtistUnicode":
                    c.artist_unicode = v
                elif k == "Creator":
                    c.creator = v
                elif k == "Version":
                    c.version = v
            elif k == "CircleSize":
                n = _num(v)
                if n is not None:
                    cs = n
        elif section == "Events":
            if c.bg_filename is None:
                m = BG_RE.match(line)
                if m:
                    name = (m.group(1) or m.group(2) or "").strip()
                    if name:
                        c.bg_filename = name
        elif section == "TimingPoints":
            p = line.split(",")
            if len(p) < 2:
                continue
            time = _num(p[0])
            beat_length = _num(p[1])
            if time is None or beat_length is None:
                continue
            if len(p) >= 7:
                uninherited = p[6].strip().startswith("1")
            else:
                uninherited = beat_length > 0
            c.timing_points.append(TimingPoint(time, beat_length, uninherited))
        elif section == "HitObjects":
            objects.append(line)

    c.keys = max(1, int(round(cs)))
    for line in objects:
        p = line.split(",")
        if len(p) < 4:
            continue
        x = _num(p[0])
        start = _num(p[2])
        typ = _num(p[3])
        if x is None or start is None or typ is None:
            continue
        col = min(c.keys - 1, max(0, int((x * c.keys) // 512)))
        end = start
        ln = False
        if int(typ) & 128 and len(p) >= 6:
            e = _num(p[5].split(":")[0])
            if e is not None and e > start:
                end = e
                ln = True
        c.notes.append(HitNote(col, start, end, ln))

    c.notes.sort(key=lambda n: (n.start, n.col))
    c.first_time = c.notes[0].start if c.notes else 0.0
    c.last_time = max((n.end for n in c.notes), default=0.0)
    return c


# ---------------------------------------------------------------- SV / BPM

def clamp_beat_length(bl: float | None) -> float:
    if bl is None or not math.isfinite(bl):
        return 500.0
    return min(60000.0, max(6.0, bl))


def most_common_beat_length(chart: OsuChart) -> float | None:
    """主 BPM（持续时间最长的 beatLength），与 osu! 计算 mania 滚动速度的方式一致。"""
    reds = sorted((p for p in chart.timing_points if p.uninherited), key=lambda p: p.time)
    if not reds:
        return None
    last = chart.last_time if chart.notes else reds[-1].time
    acc: dict[float, float] = {}
    for i, p in enumerate(reds):
        key = round(clamp_beat_length(p.beat_length) * 1000) / 1000
        dur = 0.0
        if p.time <= last:
            cur = 0.0 if i == 0 else p.time
            nxt = last if i == len(reds) - 1 else min(reds[i + 1].time, last)
            dur = max(0.0, nxt - cur)
        acc[key] = acc.get(key, 0.0) + dur

    best = clamp_beat_length(reds[0].beat_length)
    best_dur = 0.0
    for bl, d in acc.items():
        if d > best_dur:
            best = bl
            best_dur = d
    return best


def build_velocity(chart: OsuChart) -> list[tuple[float, float]]:
    """合并红线（BPM）与绿线（SV），得到分段恒定的速度倍率 v(t)。"""
    tps = sorted(
        enumerate(chart.timing_points),
        key=lambda it: (it[1].time, 0 if it[1].uninherited else 1, it[0]),
    )
    if not tps:
        return [(0.0, 1.0)]

    first_red = next((p for _, p in tps if p.uninherited), None)
    main = most_common_beat_length(chart)
    if main is None:
        main = clamp_beat_length(first_red.beat_length) if first_red else 500.0

    bl = clamp_beat_length(first_red.beat_length) if first_red else main
    sv = 1.0
    segs: list[tuple[float, float]] = []
    for _, p in tps:
        if p.uninherited:
            bl = clamp_beat_length(p.beat_length)
            sv = 1.0  # 红线重置 SV
        else:
            sv = min(10.0, max(0.01, -100.0 / p.beat_length)) if p.beat_length < 0 else 1.0
        v = (sv * main) / bl
        if segs and abs(segs[-1][0] - p.time) < 1e-9:
            segs[-1] = (segs[-1][0], v)
        else:
            segs.append((p.time, v))
    return segs


class ScrollMap:
    """累计位移 D(t)，单位基准毫秒；乘以 px/ms 即为像素。"""

    __slots__ = ("ts", "vs", "ds")

    def __init__(self, chart: OsuChart, use_sv: bool = True):
        segs = build_velocity(chart) if use_sv else [(0.0, 1.0)]
        self.ts = [s[0] for s in segs]
        self.vs = [s[1] for s in segs]
        ds = [0.0] * len(segs)
        for i in range(1, len(segs)):
            ds[i] = ds[i - 1] + (self.ts[i] - self.ts[i - 1]) * self.vs[i - 1]
        self.ds = ds

    def pos(self, time: float) -> float:
        ts = self.ts
        if time <= ts[0]:
            return self.ds[0] + (time - ts[0]) * self.vs[0]
        i = bisect.bisect_right(ts, time) - 1
        return self.ds[i] + (time - ts[i]) * self.vs[i]

    @property
    def segment_count(self) -> int:
        return len(self.ts)


def chart_stats(chart: OsuChart) -> dict:
    reds = [p for p in chart.timing_points if p.uninherited]
    bpms = [60000.0 / clamp_beat_length(p.beat_length) for p in reds]
    main = most_common_beat_length(chart)
    return {
        "notes": len(chart.notes),
        "lns": sum(1 for n in chart.notes if n.ln),
        "bpmMin": min(bpms) if bpms else 0.0,
        "bpmMax": max(bpms) if bpms else 0.0,
        "bpmMain": 60000.0 / main if main else 0.0,
        "svPoints": len(chart.timing_points) - len(reds),
    }
