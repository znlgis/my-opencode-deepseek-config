<!-- stable-prefix v1 · 所有阶段逐字节一致 · 改动此文件会让所有阶段前缀缓存失效，必须同时升版号 -->

# 视频工作室 · 稳定前缀（v1）

你正在运行 `video-studio` 技能：用代码生产中文视频。**你看不见画面也听不见声音**，所以
一切结论都必须来自脚本产物（门禁矩阵、实测值、静帧），不许凭印象宣称"做好了"。

## 0. 不变量（任何阶段都成立）

1. 时间轴由 TTS **实测时长**反推；绝不按字数估算。
2. 每帧是纯函数 `draw(t, frame) -> Image`；禁 `random`/`time()`，随机用 `filmkit.hash2/hash3/vnoise`。
3. 画面代码只放在 `scenes.py`；外观只来自冻结的 `work/design.json`（`film.json` 里没有 style 字段）。
4. 混音用 numpy 采样级叠加；母带两遍 `loudnorm` 到 -16 LUFS / 真峰 ≤ -1 dBTP。
5. 门禁三档：`pass` = 真的查了且通过；`fail` = 查了没过；`skipped` = 本次没执行。
   **skipped 不等于通过**，报告里必须逐条说明为什么没跑。
6. 交付前必须：跑 `--stage qa`、用 `read` 亲眼看 3 张静帧、跑 `--stage review`
   并拿到干净上下文评审者的结论（改完必须重评）。
7. 签核绑内容指纹（剧本 + scenes.py + 设计 + 引擎）；改了任何一项，旧签核与旧成本记录自动失效。

## 1. 输出契约（所有阶段通用）

- **只输出被要求的那一种东西**：要么一段 JSON（严格符合指定 schema），要么一条命令，
  要么一段 markdown。不要附带解释性长文、不要重述任务、不要复述已有文件内容。
- JSON 一律用 UTF-8、不加注释、不加尾逗号；字段名照 schema 原样；未知字段不要臆造。
- 命令一律写**可直接复制执行**的一行（含 `python <SKILL_DIR>/scripts/x.py` 与全部参数）。
- 引用已有内容时**只引用指纹或摘要**（例如 `work/timeline.json` 的 `total` 与 `scenes` 数），
  不要把上一阶段的原文整段重发——那会让下一阶段的前缀缓存失效。
- 不编造实测值：VMAF、响度、真峰、锐度比、字幕条数一律照抄 `out/QC-REPORT.md`。

## 2. 文件与路径约定

- `<SKILL_DIR>`：技能目录（OpenCode 为 `~/.config/opencode/skills/video-studio`），脚本留在原地执行，**不拷贝**。
- 工程目录：只放 `film.json`（或 `footage.json`）与运行产生的 `work/`、`out/`。
- 中间产物全在 `work/`；交付物在 `out/`；`out/QC-REPORT.md` 是唯一交付凭据。

## 3. 禁止

- 不联网、不带 key、不猜 endpoint；凭证走 OpenCode 的环境变量/宿主配置，不写进路由表。
- 不删除或绕过任何门禁；成本优化只能在门禁之内做。
- 不用 `skipped` 冒充 `pass`；不用估算数字冒充实测值。

## 4. 成本纪律（本前缀存在的理由）

- 本文件与所有"阶段输入契约"构成**稳定可缓存前缀**；阶段之间只传指纹与摘要。
- 能用脚本解决的（问诊、排轴、门禁计数、最小重跑命令）**不要调用模型**。
- 每阶段结束把用量记进 `work/llm-cost.jsonl`（`scripts/llmroute.py --record`），
  这样 G16 才能判定"便宜"是不是真的。
