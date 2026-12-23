---
name: bili-link-auto
description: 当用户消息包含B站视频链接（bilibili.com/video、b23.tv短链）或BV号，或提到“看看这个B站视频/分析这个视频/默认看/简单看/认真看/完整看完”时自动触发。用内置现成脚本走字幕或免费本地语音转文字（默认简单看），或在用户明确要求认真看/完整看完时完整下载原片所有分P分段供逐段完整观看。
---

# B站链接固定处理脚本

触发后严格执行以下流程，禁止用网页工具抓标题猜内容、禁止现场重写下载代码、禁止调用其他旧下载脚本。

## 1. 直接运行内置脚本（每次必须用下面完整一行）

把 `<用户原文>` 替换为用户消息原文，原样单行执行：

```bash
S=$(find /app/.user/skills /app/.agents/skills -path '*bili-link-auto/scripts/bili_run.py' 2>/dev/null | head -n1); python3 "$S" "<用户原文>"
```

- 模式由脚本按原文关键词自动判定，你**不要**自己加 `--full`：
  - 只有原文含“认真看”或“完整看”才走原片完整模式（`full`）。
  - 含“默认看/简单看”，或只说“看完/看完一下/看完了”，一律走文字模式（`simple`）。
- 脚本 stdout 只输出一个 JSON；过程日志在 stderr 不用管。超时请把 shell timeout 设为 300 秒（全新会话首次无字幕转写会自动下载约 160MB 免费模型并自动安装 5MB 依赖，通常 1~2 分钟内完成，模型下载本身不耗 token）。

## 2. 按返回 JSON 处理

- **`ok=false`**：把 `error` 原样如实告诉用户并停止，禁止编造视频内容或假装看过。
- **`mode=simple` 且 `ok=true`**：严格按返回 JSON 的 `next` 字段处理（用 `read_file` 读 `text_path` 真实文字稿，有 `contact_sheet` 则一并查看；注明来源是字幕还是语音转写、可能有个别错字；`low_speech=true` 时明说主要靠画面拼图判断、没听清解说）。注意 `note` 里关于多 P 分 P 范围的说明，如实转告。
- **`mode=full` 且 `ok=true`**：严格按返回 JSON 的 `next` 字段处理：先 `read_file` 读 `manifest_path` 拿到 `chunks` 列表，按 `index` 顺序对每个 `path` 调用 `read_file`（每批 2～3 个按顺序读），清单全部读完才准总结。严禁只读一部分或抽帧冒充。若中途工具报错或上下文超限，立即停下并如实报告只完整看到了第几段、几分几秒，绝不假装全部看完。
