# osu!mania Previewer

本地运行的 osu!mania 4K 铺面预览与导出工具：Python 负责解析、渲染和编码，网页只做交互。

## 运行

依赖 Python 3.10+、Pillow 和 ffmpeg（导出视频用，需在 `PATH` 中或 `pip install imageio-ffmpeg`）。

```bash
pip install pillow
python -m previewer --open
```

Windows 可直接双击 `run.bat`，其余参数见 `python -m previewer --help`。

## 功能

- 导入 `.osu` / `.osz` / 铺面文件夹，切换 4K 难度并实时预览
- 下落速度采用 osu! 官方定义（1–40，默认 29），可调 SV、背景图与暗度、背景音乐，音频同步，支持拖动进度
- 导出 1920×1080 PNG 或 MP4（30/60 fps，可指定区间、可取消），保存到 `output/` 并自动下载

## 归档

早期 React / TypeScript 实现归档在 `TypeScript` 分支。
