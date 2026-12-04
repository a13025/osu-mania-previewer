"""基于 Pillow 的 1920×1080 铺面渲染器（皮肤规范与原网页版一致）。"""
from __future__ import annotations

import math
from bisect import bisect_right

from PIL import Image, ImageDraw

from .chart import OsuChart, ScrollMap

# ---------------------------------------------------------------- 皮肤规范（1920×1080 基准）
W = 1920
H = 1080
KEYS = 4
LANE_W = 146                       # 单轨宽
STAGE_W = LANE_W * KEYS            # 584
STAGE_X = (W - STAGE_W) // 2       # 668，水平居中
NOTE_H = 58                        # note 厚度
JUDGE_FROM_BOTTOM = 89             # 判定线距底端
JUDGE_T = 6                        # 判定线厚度
JUDGE_BOTTOM = H - JUDGE_FROM_BOTTOM  # 991
HIT_Y = JUDGE_BOTTOM - JUDGE_T     # 985：note 底边落到此处即被接住
GLOW_H = 28
STAGE_BACK_ALPHA = 0.85            # 勾选背景图时，轨道区域的黑色底

# osu!lazer mania 的落速定义（osu.Game.Rulesets.Mania/UI/DrawableManiaRuleset.cs）：
# ScrollSpeed 1–40，TimeRange = 11485 / S 毫秒，即 note 从轨道顶端落到判定线所需的时间。
MAX_TIME_RANGE = 11485.0
DEFAULT_SCROLL = 29.0


def scroll_to_speed(scroll: float) -> float:
    """把 osu! 官方下落速度（1–40）换算为渲染用的 px/ms。"""
    return HIT_Y * scroll / MAX_TIME_RANGE

LANE_RGB = [
    (255, 255, 255),
    (0x50, 0xDF, 0xFD),
    (0x50, 0xDF, 0xFD),
    (255, 255, 255),
]
BODY_FACTOR = 0.72                 # 长条身体亮度
BODY_RGB = [tuple(int(round(v * BODY_FACTOR)) for v in c) for c in LANE_RGB]


def load_image(path: str) -> Image.Image | None:
    try:
        with Image.open(path) as im:
            return im.convert("RGB")
    except Exception:
        return None


def _cover(img: Image.Image, w: int, h: int) -> Image.Image:
    s = max(w / img.width, h / img.height)
    nw = max(w, int(math.ceil(img.width * s)))
    nh = max(h, int(math.ceil(img.height * s)))
    resized = img.resize((nw, nh), Image.LANCZOS)
    left = (nw - w) // 2
    top = (nh - h) // 2
    return resized.crop((left, top, left + w, top + h))


class Renderer:
    """一帧 = 静态层副本 + 当前时刻的 note 矩形。"""

    def __init__(
        self,
        chart: OsuChart,
        scroll: float = DEFAULT_SCROLL,
        show_sv: bool = True,
        bg: Image.Image | None = None,
        bg_dim: float = 0.0,
        scale: float = 1.0,
    ):
        self.scale = scale
        self.w = max(2, int(round(W * scale)))
        self.h = max(2, int(round(H * scale)))
        self.scroll = scroll
        self.speed = scroll_to_speed(scroll)
        self.map = ScrollMap(chart, show_sv)

        # 几何量（已按 scale 缩放）
        self.hit_y = int(round(HIT_Y * scale))
        self.note_h = max(1, int(round(NOTE_H * scale)))
        self.lane_w = max(1, int(round(LANE_W * scale)))
        self.stage_x = int(round(STAGE_X * scale))
        self.sp = self.speed * scale  # 每毫秒像素

        cols: list[list[tuple[float, float, bool, float, float, float]]] = [[] for _ in range(KEYS)]
        pos = self.map.pos
        for n in chart.notes:
            if n.col < 0 or n.col >= KEYS:
                continue
            cols[n.col].append((
                n.start,
                n.end,
                n.ln,
                pos(n.start),
                pos(n.end),
                n.end if n.ln else n.start,
            ))
        self.cols = cols

        # 前缀最大消失时间，用于二分定位第一个仍存活的 note（容错重叠 note）
        self.pref: list[list[float]] = []
        for arr in cols:
            acc: list[float] = []
            m = -math.inf
            for n in arr:
                m = max(m, n[5])
                acc.append(m)
            self.pref.append(acc)

        self.layer = self._build_static(bg, bg_dim)

    # ------------------------------------------------------------ 静态层
    def _build_static(self, bg: Image.Image | None, dim: float) -> Image.Image:
        img = Image.new("RGB", (self.w, self.h), (0, 0, 0))
        if bg is not None and bg.width > 0 and bg.height > 0:
            img.paste(_cover(bg, self.w, self.h), (0, 0))
            if dim > 0:
                img = Image.blend(img, Image.new("RGB", (self.w, self.h), (0, 0, 0)), min(1.0, dim))
            stage_w = self.lane_w * KEYS
            stage = Image.new("RGBA", (stage_w, self.h), (0, 0, 0, int(round(255 * STAGE_BACK_ALPHA))))
            img.paste(stage, (self.stage_x, 0), stage)

        # 判定线：上方柔光 + 实线
        glow_h = max(1, int(round(GLOW_H * self.scale)))
        strip = Image.new("RGBA", (1, glow_h))
        px = strip.load()
        for y in range(glow_h):
            a = int(round(255 * 0.16 * (y + 1) / glow_h))
            px[0, y] = (255, 255, 255, a)
        strip = strip.resize((self.lane_w * KEYS, glow_h))
        top = max(0, self.hit_y - glow_h)
        img.paste(strip, (self.stage_x, top), strip)

        d = ImageDraw.Draw(img)
        jt = max(1, int(round(JUDGE_T * self.scale)))
        d.rectangle(
            [self.stage_x, self.hit_y, self.stage_x + self.lane_w * KEYS - 1, self.hit_y + jt - 1],
            fill=(255, 255, 255),
        )
        return img

    # ------------------------------------------------------------ 查询
    def _first_alive(self, c: int, t: float) -> int:
        return bisect_right(self.pref[c], t)

    def visible_count(self, t: float) -> int:
        pt = self.map.pos(t)
        rd = (self.hit_y + 2 * self.scale) / self.sp
        count = 0
        for c in range(KEYS):
            arr = self.cols[c]
            for i in range(self._first_alive(c, t), len(arr)):
                n = arr[i]
                if n[3] - pt > rd:
                    break
                if t < n[5]:
                    count += 1
        return count

    # ------------------------------------------------------------ 绘制
    def draw(self, t: float) -> Image.Image:
        img = self.layer.copy()
        d = ImageDraw.Draw(img)
        pt = self.map.pos(t)
        sp = self.sp
        hit_y = self.hit_y
        note_h = self.note_h
        lane_w = self.lane_w
        rd = (hit_y + 2 * self.scale) / sp

        for c in range(KEYS):
            arr = self.cols[c]
            if not arr:
                continue
            x0 = self.stage_x + c * lane_w
            x1 = x0 + lane_w - 1
            head = LANE_RGB[c]
            body = BODY_RGB[c]
            for i in range(self._first_alive(c, t), len(arr)):
                n = arr[i]
                if n[3] - pt > rd:
                    break
                if t >= n[5]:
                    continue  # 已到达判定线 => 立刻消失
                if n[2]:  # LN：按住期间头部固定在判定线，身体随尾部缩短
                    hy = hit_y - (n[3] - pt) * sp if t < n[0] else hit_y
                    top = int(round(hit_y - (n[4] - pt) * sp))
                    bb = int(round(hy - note_h / 2))
                    if top < bb:
                        y0 = max(0, top)
                        y1 = min(hit_y, bb)
                        if y1 > y0:
                            d.rectangle([x0, y0, x1, y1 - 1], fill=body)
                    hb = int(round(hy))
                    y0 = max(0, hb - note_h)
                    y1 = min(hit_y, hb)
                    if y1 > y0:
                        d.rectangle([x0, y0, x1, y1 - 1], fill=head)
                else:
                    hb = int(round(hit_y - (n[3] - pt) * sp))
                    y0 = max(0, hb - note_h)
                    y1 = min(hit_y, hb)
                    if y1 > y0:
                        d.rectangle([x0, y0, x1, y1 - 1], fill=head)
        return img


def peak_time(renderer: Renderer, chart: OsuChart, window_ms: float = 30000.0) -> float:
    """在开头 30 秒内寻找可见物件最密集的位置，用于自动定位。"""
    best = chart.first_time
    best_n = -1
    limit = min(chart.last_time, chart.first_time + window_ms)
    t = chart.first_time
    while t <= limit:
        n = renderer.visible_count(t)
        if n > best_n:
            best_n = n
            best = t
        t += 100
    return round(best)
