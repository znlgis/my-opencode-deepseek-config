# -*- coding: utf-8 -*-
"""reviewpacket.py — 独立终检评审包（clean-context review packet）的拼装层。

为什么需要它：做片的人对自己的产出有确认偏差。已有的自查（selfcheck / 门禁 / 签核）
全都是同一个上下文里自己查自己，最容易漏的恰恰是「我以为我做了」的那部分。
独立终检的做法是把 成片 + 逐镜关键帧 + 机器门禁摘要 + 一份可逐条打勾的清单 打包出去，
交给一个不参与制作、看不到辩解、只读这个目录的评审者（通常是干净上下文的 subagent）。

本模块只拼数据，不抽帧、不写文件、不依赖 PIL/ffmpeg：
这样「哪几条必查」可以被 selfcheck 直接断言，避免清单越改越短却没人发现。
抽帧与落盘属于 I/O，交给 render.py 的 st_review。
"""
from __future__ import annotations

FENCE = chr(96) * 3

# P0-6：评审协议版本（与 reviewbrief / reviewloop / evidencepack 同口径；只增字段不升版本）。
RULE_VERSION = "review-rules/2026-12"
PROTOCOL_VERSION = "1.0"

# 审片预算上限（借鉴 OpenChatCut 的 cut-review 纪律，净室重写）：
#   visualRounds  视觉评审轮次上限（默认 3）——每评一轮就消耗一次，防止无限返工；
#   audioSegments 听觉抽检段落上限（默认 6）——不要求逐句听完，抽 6 段代表段；
#   rerenders     允许的定向重渲次数上限（默认 2）——超过就应停下来与用户确认；
#   exports       导出/出片次数上限（默认 1）——交付版只导一次，改版走新一轮。
# 预算默认只作提示/警告（advisory），显式 --enforce-budget 或回执 budget.enforce=true 才阻断。
DEFAULT_BUDGET = {"visualRounds": 3, "audioSegments": 6, "rerenders": 2, "exports": 1}
BUDGET_KEYS = tuple(DEFAULT_BUDGET)
BUDGET_LABELS = {"visualRounds": "视觉评审轮次", "audioSegments": "听觉抽检段数",
                 "rerenders": "定向重渲次数", "exports": "导出/出片次数"}

# 三问分开判（popost 的"三问分开判"思想）：
#   runs        工程/成片能不能跑起来、时长与帧数对不对；
#   quality     画面/声音/字幕好不好看、能不能读；
#   after_edits 改完之后是否仍然正确（验收性复读，不能拿改前结论交差）。
THREE_QUESTIONS = (
    ("runs", "工程能跑通吗", "成片可播放、时长/帧数/skip 与 timeline 一致，没有缺失产物"),
    ("quality", "这一版视觉质量过关吗", "逐镜帧与联系表上版式/可读性/音画同步是否达标"),
    ("after_edits", "改完后还正确吗", "按本轮返修改动复核受影响帧/段，不能沿用改前结论"),
)


def budget_block(limits=None, used=None, enforce=False):
    """生成预算块（纯函数）：limits 缺省用 DEFAULT_BUDGET；非法/负数值回退默认并标 valid=false。

    返回 {limits, used, remaining, over, enforce, ok, valid, policy}。
    ok 只表示"未超预算或未强制"；不参与 reviewscore 的分数/阻断口径。
    """
    lim = dict(DEFAULT_BUDGET)
    valid = True
    if isinstance(limits, dict):
        for k in BUDGET_KEYS:
            if k not in limits or limits[k] is None:
                continue
            v = limits[k]
            if isinstance(v, bool):
                valid = False
                continue
            try:
                iv = int(v)
            except (TypeError, ValueError):
                valid = False
                continue
            if iv < 0 or iv != float(v):
                valid = False
                continue
            lim[k] = iv
    us = {k: 0 for k in BUDGET_KEYS}
    if isinstance(used, dict):
        for k in BUDGET_KEYS:
            try:
                iv = int(used.get(k) or 0)
            except (TypeError, ValueError):
                iv = 0
            us[k] = max(0, iv)
    remaining = {k: max(0, lim[k] - us[k]) for k in BUDGET_KEYS}
    over = [k for k in BUDGET_KEYS if us[k] > lim[k]]
    return {"limits": lim, "used": us, "remaining": remaining, "over": over,
            "exhausted": [k for k in BUDGET_KEYS if us[k] >= lim[k]],
            "enforce": bool(enforce), "ok": bool(not over or not enforce),
            "valid": valid, "policy": "enforce" if enforce else "advisory",
            "labels": dict(BUDGET_LABELS)}


def normalize_evidence(evidence):
    """证据摘要归一化 -> {generation, fingerprint, snapshotSha256, frames:[{path,sha256,generation}], sources_total}。

    接受 evidencepack 快照/query 结果（含 visual/scenes）或已经整理好的 dict；空/None 返回 None。
    """
    if not isinstance(evidence, dict) or not evidence:
        return None
    vis = evidence.get("visual") if isinstance(evidence.get("visual"), dict) else {}
    gen = evidence.get("generation") or vis.get("generation")
    frames = {}
    for sc in evidence.get("scenes") or []:
        if not isinstance(sc, dict):
            continue
        cands = list(sc.get("marks") or []) + list(sc.get("frames") or [])
        if isinstance(sc.get("beat"), dict):
            cands.append(sc["beat"])
        for m in cands:
            if not isinstance(m, dict) or not m.get("path"):
                continue
            frames[str(m["path"])] = {"sha256": m.get("sha256"), "generation": m.get("generation") or gen}
    if not frames and isinstance(vis.get("seams"), dict):
        for cut in vis["seams"].get("cuts") or []:
            for f in (cut.get("frames") or []):
                if isinstance(f, dict) and f.get("path"):
                    frames[str(f["path"])] = {"sha256": f.get("sha256"), "generation": f.get("generation") or gen}
    return {"generation": gen, "fingerprint": evidence.get("fingerprint"),
            "snapshotSha256": evidence.get("snapshotSha256"),
            "contentHash": evidence.get("contentHash"),
            "protocolVersion": evidence.get("protocolVersion"),
            "frames": [dict({"path": k}, **v) for k, v in sorted(frames.items())],
            "framesTotal": len(frames),
            "issues": len(evidence.get("issues") or []),
            "sourcesTotal": len(evidence.get("sources") or [])}


def unverified_items(manifest_or_list):
    """读取 unverified[]（兼容 manifest / 裸列表 / EVIDENCE.json 形态）；始终返回 list[dict]。"""
    src = manifest_or_list
    if isinstance(src, dict):
        src = src.get("unverified")
    out = []
    for item in src or []:
        if isinstance(item, dict):
            dim = str(item.get("dimension") or item.get("dim") or "").strip()
            reason = str(item.get("reason") or item.get("missing") or "").strip()
            out.append({"dimension": dim or "*", "reason": reason or "未写原因（必须说明缺什么证据）"})
        elif isinstance(item, str) and item.strip():
            out.append({"dimension": item.strip(), "reason": "未写原因（必须说明缺什么证据）"})
    return out

# 分组沿用判例式审美准则的编号体系（R/Q/S/C/P），检查项按「能不能拿到证据」重排：
# 拿不到证据的检查项写进包里等于制造假通过，所以每条都标了证据位置。
REVIEW_GROUPS = (
    ("P", "产品与叙事", (
        "P1 每个必须讲清楚的信息，是否真的有一个镜头讲清楚（不是闪一下就过）",
        "P2 全片有没有说两遍的信息（同义 tagline / 重复点位）",
        "P3 有没有夸大或未确认的宣称（数字、年份、第一、唯一）",
    )),
    ("B", "分镜与时长", (
        "B1 剧本每句是否都有对应画面，且没有一段画面既无旁白也无信息",
        "B2 关键信息落定后是否留得住（字标/数字类至少 1 秒，批量动作收尾至少 0.5 秒）",
        "B3 有没有太赶的段：句读落在段外、字幕来不及读",
    )),
    ("V", "视觉", (
        "V1 字体/配色/材质是否符合已冻结的 design.json（不是又回到默认皮肤）",
        "V2 大字与字幕有没有撞在一起、有没有溢出安全区",
        "V3 整片色相数量与明暗族是否守住（不超过 4 个色相，不跨明暗族）",
        "V4 有没有单帧白闪 / 长空窗 / 静止超过 6 秒",
    )),
    ("S", "声音", (
        "S1 配乐有没有盖住旁白（尤其是有音效的段落）",
        "S2 音效是否钉在真实动作上（不要画面已经结束还在响）",
        "S3 有没有太安静的段：该有声音的地方只有底噪",
        "S4 全片响度与真峰是否达标（读 QC-REPORT 的实测值，不看任何口头描述）",
    )),
    ("D", "数据与素材安全", (
        "D1 上屏的每个数字/年份，能否在 FACTS.md 找到出处",
        "D2 素材与截图是否含客户名、个人信息、密钥、内部地址",
        "D3 素材许可是否可商用（来源与许可记在素材清单里）",
    )),
    ("A", "音画同步", (
        "A1 cues 登记的提示点，与画面上的动作是否落在同一拍",
        "A2 若 film.json 写了 mux.audio_offset_ms，这个偏移方向与量是否实测过（不是猜的）",
    )),
    ("Q", "交付与可复现", (
        "Q1 QC-REPORT 的 skipped 项，是否逐条说清了为什么没跑",
        "Q2 签核（--stage accept）是否与当前内容指纹一致（改过剧本就失效）",
        "Q3 复现命令是否写清：重跑哪个 stage 能重现这一版",
        "Q4 三问是否分开答：工程能跑通（runs）/ 视觉质量（quality）/ 改完后仍正确（after_edits），不能互相顶替",
        "Q5 预算是否超限（视觉轮次/听觉段数/重渲/导出），未验证项是否登记进 unverified 而不是硬打高分",
    )),
)

# 每条的证据在哪：评审者找不到证据就标「无法验证」，不许猜。
EVIDENCE_HINTS = {
    "P": "剧本 lines[] 与 work/storyboard.json",
    "B": "work/timeline.json（每段 start/end/dur/hold）",
    "V": "本包 frames/ 下的逐镜 enter/settle 帧 + work/qa/deep.json",
    "S": "work/audio.wav 与 QC-REPORT 的响度/真峰实测值",
    "D": "项目根 FACTS.md 与素材清单的 licensing 字段",
    "A": "work/cues.json 与 work/qa/ 下的同步结论",
    "Q": "QC-REPORT.md、work/gates.json、work/signoff.json",
}


def group_ids():
    """分组编号列表（selfcheck 断言「清单没被删空」用）。"""
    return [g[0] for g in REVIEW_GROUPS]


def item_count():
    """检查项总数。"""
    return sum(len(g[2]) for g in REVIEW_GROUPS)


def checklist_markdown(extra_notes=None):
    """检查清单 -> markdown（给评审 agent 读，也给人看）。"""
    L = []
    L.append("## 审查清单（逐条给结论，缺证据写「无法验证」）")
    L.append("")
    L.append("> 规则：每条必须写 ✓ / ✗ / 无法验证；✗ 与「无法验证」都要给帧号或文件名做证据。")
    L.append("> 不许写整体感觉不错；不许把没查的写成通过。")
    L.append("")
    for gid, gname, items in REVIEW_GROUPS:
        L.append("### %s — %s" % (gid, gname))
        L.append("")
        L.append("证据位置：%s" % EVIDENCE_HINTS.get(gid, "-"))
        L.append("")
        for it in items:
            L.append("- [ ] %s" % it)
        L.append("")
    if extra_notes:
        L.append("### 本案额外注意")
        L.append("")
        for n in extra_notes:
            L.append("- %s" % n)
        L.append("")
    L.append("### 三问分开判（必须分别给出结论，不许合并成一句）")
    L.append("")
    for key, title, how in THREE_QUESTIONS:
        L.append("- `%s` %s：%s" % (key, title, how))
    L.append("")
    return "\n".join(L)


def packet_manifest(title, content_hash, duration_s, fps, frames, frame_source, marks,
                    gates_summary=None, artifacts=None, generated_at="",
                    budget_limit=None, unverified=None, evidence=None,
                    reference_compare=None, protocol_version=PROTOCOL_VERSION,
                    rule_version=RULE_VERSION, frame_hashes=None):
    """评审包清单（packet.json）。只拼数据，落盘由调用方做。

    P0-6 新增可选字段（旧调用方不传时行为不变；只增字段）：
      budget_limit       覆盖默认预算上限 {visualRounds, audioSegments, rerenders, exports}
      unverified         未验证项 [{dimension, reason}] 或维度字符串列表
      evidence           evidencepack 快照/query 结果 -> 附 frames 内容哈希+代次
      reference_compare  参考 vs 输出对照表条目 [{label, reference, output, note}]（render/lead 传入）
      frame_hashes       {相对路径: {sha256, generation}}（evidence 缺省时手工传入）
    """
    marks = list(marks or [])
    ev = normalize_evidence(evidence)
    if frame_hashes and isinstance(frame_hashes, dict):
        rows = [{"path": str(k), "sha256": (v or {}).get("sha256") if isinstance(v, dict) else v,
                 "generation": (v or {}).get("generation") if isinstance(v, dict) else None}
                for k, v in sorted(frame_hashes.items())]
        if ev is None:
            ev = {"generation": next((r["generation"] for r in rows if r.get("generation")), None),
                  "fingerprint": None, "snapshotSha256": None, "contentHash": None,
                  "protocolVersion": protocol_version, "frames": rows,
                  "framesTotal": len(rows), "issues": 0, "sourcesTotal": 0}
        else:
            have = set(r["path"] for r in ev.get("frames") or [])
            ev["frames"] = list(ev.get("frames") or []) + [r for r in rows if r["path"] not in have]
            ev["framesTotal"] = len(ev["frames"])
    return {
        "schema": 1,
        "protocolVersion": protocol_version,
        "ruleVersion": rule_version,
        "title": title or "",
        "generatedAt": generated_at,
        "contentHash": content_hash or "",
        "duration": round(float(duration_s or 0.0), 3),
        "fps": int(fps or 30),
        "frames": int(frames or 0),
        "frameSource": frame_source,
        "shotCount": len(marks),
        "reviewFrameCount": len(marks) * 2,
        "marks": marks,
        "gates": gates_summary or {},
        "artifacts": artifacts or [],
        "budget": budget_block(budget_limit),
        "unverified": unverified_items(unverified),
        "threeQuestions": [{"id": k, "title": t, "question": q} for k, t, q in THREE_QUESTIONS],
        "evidence": ev,
        "evidenceGeneration": ev.get("generation") if ev else None,
        "referenceCompare": [dict(x) for x in (reference_compare or []) if isinstance(x, dict)],
    }


def packet_markdown(manifest, report_path="", sheet_path="", frames_dir=""):
    """评审包入口（PACKET.md）：干净上下文评审者只需要读这一个文件。"""
    m = manifest or {}
    L = []
    L.append("# 独立终检包 — %s" % (m.get("title") or "（未命名）"))
    L.append("")
    L.append("> 本包为干净上下文的独立评审准备：评审者不看制作过程、不看辩解，")
    L.append("> 只看这个目录里的东西 + 下面这份清单。缺证据的项写「无法验证」，不许猜。")
    L.append("")
    L.append("## 一、这一版是什么")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append("| 内容指纹 | %s |" % (m.get("contentHash") or "-"))
    L.append("| 时长 | %.2fs / %d 帧 @ %d fps |"
             % (float(m.get("duration") or 0), int(m.get("frames") or 0), int(m.get("fps") or 0)))
    L.append("| 段数 | %d 段 |" % int(m.get("shotCount") or 0))
    L.append("| 逐镜验收帧 | %d 张（每段 enter / settle 各一张） |" % int(m.get("reviewFrameCount") or 0))
    src = m.get("frameSource") or ""
    L.append("| 帧来源 | %s |"
             % ("成片 mp4 抽帧（与交付同一份）" if src == "mp4" else "重渲（非母版：成片缺失时的降级）"))
    if m.get("generatedAt"):
        L.append("| 生成时间 | %s |" % m["generatedAt"])
    if m.get("protocolVersion") or m.get("ruleVersion"):
        L.append("| 规则/协议版本 | `%s` · `%s` |" % (m.get("ruleVersion") or "-", m.get("protocolVersion") or "-"))
    ev = m.get("evidence") if isinstance(m.get("evidence"), dict) else None
    if ev:
        L.append("| 证据代次 / 帧哈希 | %s · %s 张帧已登记 sha256 |" % (
            ("`%s`" % ev.get("generation")) if ev.get("generation") else "未记录",
            ev.get("framesTotal") or len(ev.get("frames") or [])))
    L.append("")
    if report_path:
        L.append("- QC 报告（机器交付凭据）：%s" % report_path)
    if sheet_path:
        L.append("- 逐镜联系表（每行 = 一段，左 enter / 右 settle）：%s" % sheet_path)
    if frames_dir:
        L.append("- 逐帧目录：%s" % frames_dir)
    L.append("")
    # ---- 审片预算（P0-6）：默认提示，不阻断；超限必须写进回执而不是假装没发生 ----
    bud = m.get("budget") if isinstance(m.get("budget"), dict) else None
    if bud:
        L.append("## 审片预算（默认只提示；显式 enforce 才阻断）")
        L.append("")
        L.append("| 预算项 | 上限 | 已用 | 剩余 |")
        L.append("|---|---|---|---|")
        for k in BUDGET_KEYS:
            L.append("| %s（%s） | %s | %s | %s |" % (
                BUDGET_LABELS.get(k, k), k, (bud.get("limits") or {}).get(k),
                (bud.get("used") or {}).get(k), (bud.get("remaining") or {}).get(k)))
        if bud.get("over"):
            L.append("")
            L.append("- **已超限**：%s（策略：%s）" % ("、".join(bud["over"]), bud.get("policy") or "advisory"))
        L.append("")
    # ---- 未验证项（P0-6）：缺证据的维度必须如实登记，不算通过 ----
    unv = unverified_items(m)
    L.append("## 未验证项（unverified）")
    L.append("")
    if unv:
        for it in unv:
            L.append("- `%s`：%s" % (it["dimension"], it["reason"]))
        L.append("")
        L.append("> 未验证维度不得打数字分，也不得计入通过；回执 `dimensions` 对应项写 null 并在 `unverified` 里说明缺什么。")
        L.append("")
    else:
        L.append("- 无（若评审发现某维无法验证，请写进回执 `unverified[]` 并在该维写 null）")
        L.append("")
    # ---- 三问分开判 ----
    L.append("## 三问分开判")
    L.append("")
    for k, title, q in THREE_QUESTIONS:
        L.append("- `%s` %s：%s" % (k, title, q))
    L.append("")
    # ---- 参考 vs 输出对照表（可选）----
    rc = m.get("referenceCompare") or []
    if rc:
        L.append("## 参考 vs 输出对照")
        L.append("")
        L.append("| 项 | 参考 | 输出 | 说明 |")
        L.append("|---|---|---|---|")
        for row in rc[:12]:
            L.append("| %s | %s | %s | %s |" % (
                str(row.get("label") or "-").replace("|", "/"),
                str(row.get("reference") or "（无）").replace("|", "/"),
                str(row.get("output") or "（无）").replace("|", "/"),
                str(row.get("note") or "").replace("|", "/")[:120]))
        L.append("")
    g = m.get("gates") or {}
    if g:
        L.append("## 二、机器门禁现状（本包生成那一刻的快照，仅 G0–G17；不含 R1/人工签核/stale/proposal）")
        L.append("")
        # 快照会漂：签核或重跑 qa 之后这一节就过期了。评审者读到旧数字，就会把已经修好的
        # 事报成阻断项（实测发生过：PACKET 在签核前生成，评审者据此报「signoff 未签」）。
        # 所以①标死快照时刻，②把 QC-REPORT.md 指成唯一权威，别让旧数字冒充现状。
        L.append("> 下面是**生成本包时**的门禁快照，不是现状；签核或重跑 qa 之后会变。")
        L.append("> 以 `%s` 为准。" % (report_path or "out/QC-REPORT.md"))
        L.append("")
        L.append("- 快照时刻：%s" % (m.get("generatedAt") or "-"))
        L.append("- 合计（仅机器门禁 G0–G17，不含 R1 评审回声/人工签核/stale/proposal）：pass %s · fail %s · skipped %s"
                 % (g.get("pass", "?"), g.get("fail", "?"), g.get("skipped", "?")))
        fails = g.get("failItems") or []
        skips = g.get("skipItems") or []
        if fails:
            L.append("- fail：" + "；".join(fails[:8]))
        if skips:
            L.append("- skipped（= 没执行，不等于通过）：" + "；".join(skips[:12]))
        L.append("")
    L.append(checklist_markdown())
    L.append("## 三、输出格式（评审者必须按这个格式回）")
    L.append("")
    L.append(FENCE + "text")
    L.append("结论：通过 / 不通过（必须二选一）")
    L.append("阻断项（必须修的）：")
    L.append("  - [组号-条号] 问题一句话 · 证据（帧号/文件名）")
    L.append("建议项（可改可不改的）：")
    L.append("  - [组号-条号] ...")
    L.append("无法验证的项：")
    L.append("  - [组号-条号] 缺什么证据")
    L.append(FENCE)
    L.append("")
    L.append("## 结构化回执（推荐）")
    L.append("")
    L.append("- 带绑定 `loop` 的 `REVIEW.json` 模板由 `reviewloop.py prepare --work work --json` 发放；评审者填八维 `dimensions`（分数与证据）、`issues`、`claimed`，不要改 `loop` 或材料。")
    L.append("- 每条打分证据要带帧号/时间码/文件名锚点（如 `04.20s`、`00:00:04.200`、`00_s2_settle_04.20s.png`）；引用上屏文字用引号标出，评审工具会核原文命中次数与时长偏差（±3s）。")
    L.append("- 回执可写 `unverified[]`、`locator`（sceneId/frame/at/objectId/bbox/sourceRef/expectedChange）与 `threeQuestions`；维度无法验证时 `score` 写 null，不得给分。")
    L.append("- `EVIDENCE.json` / `EVIDENCE.md` 是证据索引（按场景、时间码、帧文件关联），没有视觉证据时不要给 visual 打分或声称已审图。")
    L.append("- 填完运行 `reviewloop.py score --work work --json` 复算并归档；它只给裁决，不替你改回执。纯文本回执仍可读，但只有绑定回执能通过闭环放行。")
    L.append("")
    return "\n".join(L)
