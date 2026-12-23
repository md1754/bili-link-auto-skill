---
name: bili-link-auto-v3
description: 当用户消息包含B站视频链接（bilibili.com/video、b23.tv短链）或BV号，或提到“看看这个B站视频/分析这个视频/默认看/简单看/认真看/仔细看/完整看完”时自动触发。用内置现成脚本走字幕或免费本地语音转文字（默认简单看），或在用户要求认真看/仔细看/完整看时完整下载原片所有分P分段供逐段完整观看。
---

# B站链接固定处理脚本（v3 直接路径版）

触发后严格执行，禁止用网页工具抓标题猜内容、禁止现场重写下载代码、禁止调用其他旧脚本、禁止使用 find 搜索脚本路径。

## 1. 直接运行（每次原样复制这一整行，只替换最后的 `<用户原文>`）

shell 工具的 `timeout` 参数必须设为 **300**：

```bash
P=/app/.user/skills/bili-link-auto-v3/scripts/bili_run.py; [ -f "$P" ] || P=/mnt/portal-overlay/.user/skills/bili-link-auto-v3/scripts/bili_run.py; [ -f "$P" ] || P=/mnt/agents/.user/skills/bili-link-auto-v3/scripts/bili_run.py; python3 "$P" '<用户原文>'
```

- `<用户原文>` 用单引号包裹；若原文含英文单引号，改用双引号包裹并转义其中的 `$` 和双引号。
- **模式由脚本按原文关键词自动判定，不要自己加 `--full`**：
  - 原文含“认真看 / 仔细看 / 完整看”→ 原片完整模式（`full`）。
  - 裸链接、“默认看 / 简单看”、“看完 / 看完一下”→ 文字模式（`simple`）。
- stdout 只输出一个 JSON，stderr 过程日志不用管。首次无字幕转写会自动下载模型（约几十秒到两分钟），属正常。

## 2. 按返回 JSON 处理

- `ok=false`：把 `error` 原样告诉用户并停止，禁止编造。
- `mode=simple` 且 `ok=true`：按返回 JSON 的 `next` 字段处理（`read_file` 读 `text_path`；`contact_sheet` 非空一并读图；注明字幕或语音转写来源；`low_speech=true` 明说主要靠画面判断）。`note` 里的分 P 范围如实转告。
- `mode=full` 且 `ok=true`：先 `read_file` 读 `manifest_path` 拿 `chunks` 列表，按 `index` 顺序对每个 `path` 用 `read_file`（每批 2～3 个按序读），全部读完才总结；中途报错或上下文超限立即停下，如实报告看到第几段几分几秒。
