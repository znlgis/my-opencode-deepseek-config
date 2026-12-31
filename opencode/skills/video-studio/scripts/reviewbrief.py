# -*- coding: utf-8 -*-
"""reviewbrief.py — 评审任务单（REVIEWER-BRIEF.md）的唯一真源。

为什么单独一个模块而不是塞进 reviewpacket.py：
  * reviewpacket.py 产的是「给评审者看的清单」（PACKET.md）；
  * 本模块产的是「给派评审的人看的操作单」（范围 / 5 问 / 输出格式 / 时限）。
两者受众不同，混在一起时最容易腐化的就是「时限与范围」——那是唯一能让评审
按时收尾的东西，实测没有它时评审者会逐张看完 40 张帧、40 分钟不返回。

规则来源：v3.1.0 前的真实会话。两个干净上下文评审者，一个 45 分钟零输出被中断，
一个收敛到「联系表 + 4 张关键帧 + 5 个问题」后 15 分钟给出完整结论。
把那次奏效的收敛写死成产物，下一次不用再赌。
"""
from __future__ import annotations

RULE_VERSION = "review-rules/2026-12"

# P0-6：预算与未验证纪律要写进给"派评审的人"的操作单，而不只在 PACKET 里。
# 评审者最容易越界的两件事：反复要求重渲/重评（预算失控）、把没看的项写成通过。
BRIEF_BUDGET_BLOCK = """## 审片预算（默认提示；回执写 budget.enforce=true 或 score --enforce-budget 才阻断）

- 视觉评审轮次 ≤ 3（每评一轮消耗一次）；听觉抽检 ≤ 6 段（挑代表段，不必逐句听完）；
- 定向重渲 ≤ 2 次；导出/出片 ≤ 1 次；超限先写进回执 `budget` 说明原因，不要自行加轮。
- 同一阻断项最多自动返修 2 次；超过上限停止自动循环，把阻断编号与证据交给用户决定。
"""

BRIEF_UNVERIFIED_BLOCK = """## 未验证项纪律（skipped ≠ 通过）

- 缺证据/看不到图的维度：`dimensions` 写 `score: null` + `evidence` 写缺什么，同时登记进 `unverified[]`（`{dimension, reason}`）；
- 未验证维度**不得**打数字分；核心维度 `story`/`visual` 为 null 时评审不成立（reviewscore 直接判 error）；
- 门禁 `skipped` 必须逐条说清为什么没跑；预算超限不是通过理由；
- 证据必须带帧文件名 / 时间码锚点；引用上屏文字加引号，工具会核对原文命中（≥2 次）与时长偏差（±3s）。
"""

BRIEF_BODY = """## 你要看的（就这些，不要逐张扫 40 张）

1. `_sheet.png` —— 每行一段，左 enter / 右 settle，一张图看全片
2. 再从 `frames/` 挑 4 张细看：开场 settle、数字卡 settle、章节卡 settle、收尾 settle
3. `out/QC-REPORT.md` —— 机器门禁矩阵（pass / fail / skipped 三档）
4. 剧本原文（`film.json`）—— 核对旁白说的和画面写的是不是一回事

## 必须回答的 5 问（每条都要给帧文件名或报告行做证据）

- Q1 画面：有没有文字出画、互相压盖、字幕带被正文占用？
- Q2 一致性：同一章节内版式是否真的在换？有没有同质化到分不清段？
- Q3 可读性：最小字号在目标宽度下可读吗？主次清楚吗？
- Q4 门禁：有 fail 吗？skipped 是哪些、能不能接受（**skipped 不等于通过**）？
- Q5 事实：片上每个数字/年份，能否在给定出处里找到？逐条写「有 / 无」。

## 输出格式（必须按这个回）

```text
结论：可交付 / 有阻断项（二选一）
Q1..Q5 各一段，每条附证据
阻断项清单（每条：证据 + 要改什么）
无法验证的项（每条：缺什么证据）
```

缺证据的项写「无法验证」并说明缺什么。不要写「整体感觉不错」。
时限建议：15 分钟。超时先交结论，把没看的项写进「无法验证」。

{budget_block}

{unverified_block}

## 结构化回执（可选但推荐；reviewloop 闭环）

- 派评审的人运行 `python <SKILL_DIR>/scripts/reviewloop.py prepare --work work --json`，会刷新 `EVIDENCE.json/.md` 并发放绑定当前材料的 `REVIEW.json` 模板（不要覆盖已存在且未评分的模板）。
- 评审者按模板填 `dimensions`（八维评分 + 证据）、`issues`、`claimed`；**保留 `loop` 块**，不改材料与回执。证据可引用帧/文件名、时间码或 `EVIDENCE.json` 条目编号；看不到图或没证据就写 null/无法验证，别编。
- 不要让评审者自己把问题写成 VERIFIED：问题生命周期由 `reviewloop.py score --work work --json` 按既有台账与修复版本复算，未过阻断项与格式错误不写台账。
- 纯文本回执仍是兼容入口；结构化回执必须由独立评审者填写，制作方不能自证放行。
"""


def brief_markdown(manifest=None):
    """生成 REVIEWER-BRIEF.md 正文（给派评审的人的操作单）。

    P0-6：manifest.budget / manifest.unverified 有内容时在表格后单列；旧调用（无这些字段）
    输出仍包含预算与未验证纪律小节（静态文案），兼容既有 brief_markdown(manifest) 调用。
    """
    m = manifest or {}
    bud = m.get("budget") if isinstance(m.get("budget"), dict) else None
    unv = m.get("unverified") if isinstance(m.get("unverified"), list) else []
    L = []
    L.append("# 评审任务单 — %s" % (m.get("title") or "（未命名）"))
    L.append("")
    L.append("> 把 `PACKET.md` 与本文件一起发给评审者；只给它这个目录，")
    L.append("> 不要给它制作过程、不要给它辩解。")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append("| 内容指纹 | %s |" % (m.get("contentHash") or "-"))
    L.append("| 段数 | %d |" % int(m.get("shotCount") or 0))
    L.append("| 验收帧 | %d 张（每段 enter / settle 各一张） |" % int(m.get("reviewFrameCount") or 0))
    L.append("| 建议时限 | 15 分钟 |")
    if bud:
        lim = bud.get("limits") or {}
        L.append("| 预算上限 | 视觉 %s 轮 · 听觉 %s 段 · 重渲 %s 次 · 导出 %s 次（%s） |" % (
            lim.get("visualRounds", "-"), lim.get("audioSegments", "-"),
            lim.get("rerenders", "-"), lim.get("exports", "-"), bud.get("policy") or "advisory"))
    L.append("| 规则版本 | %s |" % (m.get("ruleVersion") or RULE_VERSION))
    L.append("")
    if bud:
        L.append("### 本案预算")
        L.append("")
        L.append("- 已用：`%s`；超限：%s" % (bud.get("used") or {}, "、".join(bud.get("over") or []) or "无"))
        L.append("")
    if unv:
        L.append("### 本案已知未验证项（不得当作通过）")
        L.append("")
        for it in unv:
            if isinstance(it, dict):
                L.append("- `%s`：%s" % (it.get("dimension") or "*", it.get("reason") or "未写原因"))
            else:
                L.append("- %s" % it)
        L.append("")
    body = BRIEF_BODY.replace("{budget_block}", BRIEF_BUDGET_BLOCK.rstrip()).replace(
        "{unverified_block}", BRIEF_UNVERIFIED_BLOCK.rstrip())
    L.append(body.rstrip())
    L.append("")
    return "\n".join(L)
