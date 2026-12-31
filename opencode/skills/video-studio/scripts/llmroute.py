# -*- coding: utf-8 -*-
"""llmroute.py — 能力档位路由 / 稳定前缀 / LLM 成本账本 / G16 成本门禁（纯标准库、不联网）。

为什么需要它
------------
这条产线的绝大多数阶段是确定性代码（PIL / ffmpeg / numpy / edge-tts），**代码里没有
任何 LLM SDK 调用**。真正花 token 的是"会话里的 agent 推理回合"：写剧本、写分镜、
质检归因、写交付报告、派干净上下文的评审 subagent。

于是成本优化不能靠"换更便宜的模型"，只能靠三件事：

  1) **能力档位**：阶段只声明"要什么档"（fast / balanced / quality），由配置层解析成
     具体实现。模型名、endpoint、凭证一律不进代码——路由表是**配置**，不是常量。
  2) **稳定前缀**：系统提示 / 契约 / 输出 schema 说明 / 静态示例逐字节一致（assets/llm-prefix.md），
     每阶段只追加"该阶段的输入契约"，上一阶段的大段原文不进下一阶段前缀（只用 manifest
     里的指纹与摘要）。前缀稳，缓存才命中。
  3) **成本账本**：每次 agent 调用落一行 work/llm-cost.jsonl（input / cache_hit /
     output / 是否本可规则处理），G16 据此判定并给修复建议。

本文件同时是 G16 的唯一真源：render.py 的 --stage qa 调 gate()，把结论记进账本，
渲染进 out/QC-REPORT.md。

设计约束（与仓库其余部分一致）
------------------------------
  * **纯标准库**：不 import 任何第三方包；selfcheck 与"裸机器"路径也能跑。
  * **不联网、不带 key**：凭证走 OpenCode 的 provider 配置；路由配置里出现 key/token/secret 或
    字面 http(s) endpoint 一律报错（见 _validate_routing）。
  * **可复现**：同一份配置 + 同一份账本 → 同一个 G16 结论；账本条条绑 contentHash，
    内容一改旧记录即失效（不许用旧的低成本记录掩盖新的高消耗）。
  * **不阻断交付**：G16 是 advisory 门禁（gates.ADVISORY_GATES），fail 只进报告与
    修复建议，不改变成片输出的退出码。

用法
----
    python llmroute.py --print-routing                 # 看清每个阶段实际走哪个档/哪个实现
    python llmroute.py --print-routing --json          # 机读
    python llmroute.py --check                         # 校验路由配置（未知档位/缺实现/凭证字样）
    python llmroute.py --prefix                        # 打印稳定前缀的指纹与 token 估算
    python llmroute.py --record script.draft --work work --content-hash <hash> \
        --file stage:references/pipeline.md --output-file myfilm/film.json --note "初稿"
    python llmroute.py --gate --work work --json       # G16 判定（render.py --stage qa 也调它）
    python llmroute.py --projection --film myfilm/film.json   # 改造前后输入/输出 token 对照
    python llmroute.py --selftest                      # 自己的回归（selfcheck 也调）

退出码：0 正常；2 参数/配置错；--check 时配置非法退 1；--selftest 失败退 1。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time

SCHEMA = 1
# costGate 数值只收十进制数字或十进制字符串（与 JS COST_NUMBER_RE 对齐：拒绝 nan/inf/1e3/true）。
_COST_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(HERE)                       # skills/video-studio
DEFAULT_ROUTING = os.path.join(SKILL_DIR, "assets", "llm-routing.example.json")
PREFIX_FILE = os.path.join(SKILL_DIR, "assets", "llm-prefix.md")
CONTRACTS_FILE = os.path.join(SKILL_DIR, "assets", "llm-stage-contracts.json")
COST_LOG = "llm-cost.jsonl"

# ---------------------------------------------------------------- 能力档位
# 档位是"能力声明"，不是模型名。want 写给读配置的人看，也给 --print-routing。
TIERS = {
    "fast": {
        "title": "快档",
        "want": "高频、多步、输入重、输出轻：分类/断言/短结构化输出/归因",
        "budget": "单次 output 建议 < 2k token；适合多轮小步，不适合一次写长文",
    },
    "balanced": {
        "title": "均衡档",
        "want": "需要中长输出但仍可结构化：剧本润色、分镜提示词、终审可读报告、评审",
        "budget": "单次 output 2k–8k token；缓存前缀复用价值最高的一档",
    },
    "quality": {
        "title": "终审档",
        "want": "主观判断/审美终裁：默认不自动调用，必须人工复核或显式开关",
        "budget": "只在人工确认的终审环节使用；仍是结构化输出，不写自由长文",
    },
}
TIER_ORDER = ("fast", "balanced", "quality")


def _stage(sid, title, tier, why, rule_first=False, required=False, cache="stable+stage",
           outputs="short", contract="", script="", multimodal=False, human=False):
    """阶段规格：只描述"要什么能力"，不描述"用哪个模型"。"""
    return dict(id=sid, title=title, tier=tier, why=why, rule_first=rule_first,
                required=required, cache=cache, outputs=outputs, contract=contract,
                script=script, multimodal=multimodal, human=human)


# 阶段 id 与 SKILL.md「成本与路由」一节逐条对应。顺序 = 一条片子的自然顺序。
STAGES = (
    _stage("intake.classify", "题材问诊 / 制作方式推荐", "fast",
           "分类任务：输入短、输出是枚举+理由；但 intake.py 已把题目/推荐/校验全规则化，"
           "只有 auto 档说不清产线时才需要模型兜底",
           rule_first=True, script="scripts/intake.py --recommend"),
    _stage("script.draft", "剧本初稿（film.json）", "fast",
           "输入只有题材约束与前序摘要，输出是可校验的结构化 JSON；分两轮（骨架→逐段）比一次写长文省 output",
           required=True, outputs="medium", contract="schemas/film.schema.json"),
    _stage("script.polish", "剧本润色（在 draft 上改一轮）", "balanced",
           "需要读得懂语气与节奏，但输出只含改动行；复用 draft 的前缀缓存，不要重发整份历史",
           outputs="short", contract="schemas/film.schema.json"),
    _stage("storyboard.prompts", "分镜 / 提示词生成", "fast",
           "输入是剧本摘要 + 版式语法，输出是结构化分镜；后缀稳定，最吃前缀缓存",
           outputs="medium", contract="references/scene-grammar.md"),
    _stage("scene.code", "自定义 scenes.py（可选）", "balanced",
           "输出是代码，长且易错；必须能被 selfcheck + 金帧回归兜住，默认关闭、显式开启才用",
           outputs="long", contract="references/scene-authoring.md", script="assets/scenes.py"),
    _stage("timeline.replan", "时间轴重算 / 最小重跑", "fast",
           "规则已经能决定该跑什么（--stage explain / stagewatch），模型只在 manifest 信息不足时兜底",
           rule_first=True, outputs="short", script="scripts/render.py --stage explain"),
    _stage("qc.assertion", "质检断言（G0–G15 / R1 生成）", "fast",
           "输入是信号/摘要，输出是 pass/fail + 原因，极短；同一份断言原文不要每轮重发",
           required=True, outputs="short", contract="references/delivery-gates.md"),
    _stage("qc.attribution", "门禁失败归因 / 修复命令", "fast",
           "输出是一条最小重跑命令与原因；绝大部分可由 explain 的机读结果直接给出",
           rule_first=True, outputs="short", script="scripts/render.py --stage explain"),
    _stage("review.final", "独立终检评审（干净上下文 subagent）", "balanced",
           "看 contact sheet + 4 张关键帧 + 门禁矩阵，输出 5 问结论；原生多模态档最划算，"
           "但必须按 REVIEWER-BRIEF 收敛范围（实测逐张看 40 帧会 40 分钟不返回）",
           outputs="short", multimodal=True, contract="references/final-review.md"),
    _stage("delivery.report", "交付可读报告（QC-REPORT 摘要话术）", "balanced",
           "输出是给人读的几段话，但每个数字都必须照抄 QC-REPORT.md，不许改写数值",
           outputs="short", contract="references/quality-gates.md"),
    _stage("aesthetic.final", "画面审美终裁", "quality",
           "主观判断：默认不自动调用；要么人工看，要么显式开关且复核结论",
           human=True, outputs="short", contract="references/aesthetic-rules.md"),
)

STAGE_BY_ID = {s["id"]: s for s in STAGES}
RULE_FIRST = tuple(s["id"] for s in STAGES if s["rule_first"])
REQUIRED_STAGES = tuple(s["id"] for s in STAGES if s["required"])

# G16 阈值默认值（可由 routing.costGate 覆盖，也可由 render 的 CLI 覆盖）。
COST_DEFAULTS = {
    "cacheHitMin": 0.80,            # 加权缓存命中率下限
    "outputBudgetBase": 8000,       # 输出 token 固定预算
    "outputBudgetPerMinute": 2500,  # 每片长分钟的追加预算
    # 本版**没有任何记录**而只有旧内容指纹的记录 → fail（防止拿旧低成本记录掩盖新消耗）；
    # 本版记录齐全时旧记录只是历史存档，记 warning、不判红（账本 append-only）。
    "staleIsFail": True,
}


# ---------------------------------------------------------------- 基础工具
def estimate_tokens(text):
    """token 粗估：ASCII 按 4 字符/token、非 ASCII（中文为主）按 1 字符/token。

    口径与 SKILL.md 常驻预算一致：ASCII/4 + 非 ASCII，向上取整；
    --print-routing / --budget 都用同一套估算，避免两处给出不同数字。
    """
    ascii_n = 0
    wide = 0
    for ch in str(text or ""):
        if ord(ch) < 0x80:
            ascii_n += 1
        else:
            wide += 1
    return int(math.ceil(ascii_n / 4.0 + wide))


def _read_text(path):
    with open(str(path), "r", encoding="utf-8") as fh:
        return fh.read()


def _sha1_text(text):
    return hashlib.sha1(str(text).encode("utf-8")).hexdigest()


def _sha1_file(path):
    try:
        h = hashlib.sha1()
        with open(str(path), "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()
    except OSError:
        return ""


def file_tokens(path):
    """文件 token 估算；读不到返回 0（调用方自己决定要不要报错）。"""
    try:
        return estimate_tokens(_read_text(path))
    except OSError:
        return 0


def resolve_path(path, base=None):
    """相对路径：先按 base（默认工作目录）解析，再按技能目录解析。

    这样 --file stage:references/pipeline.md 与 --file stage:/abs/x.md 都能用，
    而且文档里可以写"相对技能目录"的短路径（agent 抄起来不容易错）。
    """
    p = str(path or "")
    if not p:
        return ""
    if os.path.isabs(p):
        return p
    cands = []
    if base:
        cands.append(os.path.join(str(base), p))
    cands.append(os.path.join(SKILL_DIR, p))
    # 收编版把 schemas/ 与 tools/ 放在技能目录下，SKILL_DIR 候选已经覆盖它们；
    # 再保留工作目录与上一级候选，兼容从仓库根执行时写的相对路径。
    # 文档里写 "stage:schemas/film.schema.json" 必须能解析到，否则会静默按 0 token 记账。
    cands.append(os.path.join(os.path.dirname(os.path.dirname(SKILL_DIR)), p))
    cands.append(os.path.join(os.path.dirname(SKILL_DIR), p))
    cands.append(os.path.join(os.getcwd(), p))
    for c in cands:
        if os.path.exists(c):
            return c
    return cands[0] if cands else p


# ---------------------------------------------------------------- 稳定前缀
def stable_prefix(path=""):
    """稳定前缀：所有阶段逐字节一致的那一段（系统提示 / 契约 / schema 说明 / 静态示例）。"""
    p = path or PREFIX_FILE
    try:
        text = _read_text(p)
    except OSError:
        return dict(path=p, sha="", bytes=0, tokens=0, text="", missing=True)
    return dict(path=p, sha=_sha1_text(text), bytes=len(text.encode("utf-8")),
                tokens=estimate_tokens(text), text=text, missing=False)


def stage_contracts(path=""):
    """紧凑阶段输入契约表：每阶段只发这一小段，不重发整份 reference。

    为什么要有它：缓存命中率的分子只有"稳定前缀 + 阶段契约"。若每阶段输入是
    references/ 里的整篇（几千 token），前缀占比天然塌到个位数，命中率判据就变成
    "结构上不可能达标"的门禁。把契约压到 200–400 token，既能说清输入输出，
    又能让"同阶段重试/多轮"真的命中。
    """
    p = path or CONTRACTS_FILE
    try:
        raw = json.loads(_read_text(p))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict((k, v) for k, v in (raw.get("stages") or {}).items() if isinstance(v, dict))


def stage_contract(stage, path=""):
    """单个阶段的契约（文本 + token + sha）。"""
    item = stage_contracts(path).get(str(stage)) or {}
    text = json.dumps(item, ensure_ascii=False, sort_keys=True) if item else ""
    return dict(text=text, tokens=estimate_tokens(text),
                sha=_sha1_text(text) if text else "", missing=not bool(item))


def resident_tokens(skill_dir=None):
    """常驻上下文 token：SKILL.md 正文 + frontmatter（会话里每轮都在付）。

    口径：ASCII/4 + 非 ASCII，向上取整。--budget 与自检的 resident 统计
    共用这一套估算，避免两处各算各的。
    """
    root = skill_dir or SKILL_DIR
    out = dict(skill_md=0, frontmatter=0, total=0, path="")
    try:
        p = os.path.join(root, "SKILL.md")
        with open(p, encoding="utf-8") as fh:
            text = fh.read()
        out["path"] = os.path.relpath(p, root)
    except OSError:
        return out
    parts = text.split("---")
    fm = parts[1] if len(parts) > 2 else ""
    out["skill_md"] = estimate_tokens(text) - estimate_tokens(fm)
    out["frontmatter"] = estimate_tokens(fm)
    out["total"] = out["skill_md"] + out["frontmatter"]
    return out


def reference_sizes(skill_dir=None):
    """每篇 reference 的 token 体积（按需加载时"这一趟要花多少"）。

    目录里只写一行"何时读"，不写体积；真去读的时候，模型没有成本感。
    这里把实测值列出来，配合 SKILL.md 的"先读小的、别全读"才可操作。
    """
    root = skill_dir or SKILL_DIR
    ref_dir = os.path.join(root, "references")
    out = []
    try:
        names = sorted(os.listdir(ref_dir))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".md"):
            continue
        try:
            with open(os.path.join(ref_dir, name), encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        out.append(dict(name=name, tokens=estimate_tokens(text), chars=len(text)))
    out.sort(key=lambda x: -x["tokens"])
    return out


def budget(skill_dir=None):
    """一张"这次会话最小要花多少上下文"的账单（确定性估算，不联网）。

    三段相加就是"不读任何 reference 时的固定成本"：
      常驻  = SKILL.md 正文 + frontmatter（每轮都付）
      前缀  = assets/llm-prefix.md（模型阶段稳定前缀，逐字节一致才命中缓存）
      契约  = 每阶段那一小段输入契约（读 reference 的话按 reference 实际大小另算）
    """
    root = skill_dir or SKILL_DIR
    res = resident_tokens(root)
    # 注意：stable_prefix 的参数是**文件路径**，不是技能目录。传目录会 OSError
    # 然后静默报 missing=True（第一版就这么写的，--budget 显示"稳定前缀 0 token"）。
    pf = stable_prefix(os.path.join(root, "assets", "llm-prefix.md"))
    per_stage = []
    for stage in STAGE_BY_ID:
        c = stage_contract(stage, os.path.join(root, "assets", "llm-stage-contracts.json"))
        per_stage.append(dict(stage=stage, contractTokens=c["tokens"], missing=c["missing"]))
    min_stage = sum(c["contractTokens"] for c in per_stage)
    return dict(schema=1, resident=res, prefix=dict(tokens=pf.get("tokens") or 0,
                                                   sha=pf.get("sha") or "",
                                                   missing=bool(pf.get("missing"))),
                contracts=dict(stages=per_stage, total=min_stage),
                fixed=res.get("total", 0) + (pf.get("tokens") or 0) + min_stage,
                references=reference_sizes(root),
                note="常驻 = SKILL.md（每轮）；前缀 + 契约 = 每个模型阶段。"
                     "读 reference 时另算，按需读一篇而不是全读。")


def budget_report(budget_data):
    """人读版：把账单压成 ≤10 行，并给"还能怎么省"的可执行建议。"""
    res = budget_data["resident"]
    lines = ["上下文预算（确定性估算；ascii/4 + 非 ascii/1）",
             "  常驻 SKILL.md      %5d token（正文 %d + frontmatter %d）"
             % (res.get("total", 0), res.get("skill_md", 0), res.get("frontmatter", 0)),
             "  稳定前缀          %5d token%s"
             % (budget_data["prefix"]["tokens"],
                "（缺文件！缓存命中会塌）" if budget_data["prefix"]["missing"] else ""),
             "  阶段契约合计      %5d token（%d 个阶段%s）"
             % (budget_data["contracts"]["total"], len(budget_data["contracts"]["stages"]),
                "（缺文件）" if not budget_data["contracts"]["stages"] else ""),
             "  ── 固定成本合计   %5d token" % budget_data["fixed"]]
    heavy = sorted(budget_data["contracts"]["stages"], key=lambda x: -x["contractTokens"])[:3]
    if heavy and heavy[0]["contractTokens"] > 0:
        lines.append("  最重契约：" + "、".join("%s %d" % (h["stage"], h["contractTokens"])
                                          for h in heavy))
    refs = budget_data.get("references") or []
    if refs:
        top = refs[:3]
        lines.append("  最重 reference：" + "、".join("%s %d" % (r["name"].replace(".md", ""), r["tokens"])
                                                  for r in top))
        lines.append("  读法：按需读**一篇**（最重那篇 %d token ≈ 常驻的 %.0f%%），别一次全读"
                     % (top[0]["tokens"], 100.0 * top[0]["tokens"] / max(1, res.get("total", 1))))
    lines.append("  省法：常驻只留铁律与一条命令（细节下沉 references）；"
                 "阶段只发契约不发原文；能用规则算的不要调模型。")
    return "\n".join(lines)


def stage_prefix_id(stage, routing=None, prefix=None):
    """阶段前缀 id = 稳定前缀 sha + 该阶段输入契约 + 该阶段解析出的实现。

    为什么把 impl 也算进去：换实现（模型）往往意味着换 tokenizer / 换缓存域，
    旧前缀的命中记录对新实现不成立。算进来之后"换了模型但账本显示高命中"这种
    假账会被 G16 的 stale 判据抓住。
    """
    st = STAGE_BY_ID.get(str(stage))
    if st is None:
        return ""
    pf = prefix or stable_prefix()
    contract = stage_contract(stage).get("sha", "")
    impl = ""
    if routing:
        try:
            impl = resolve_stage(stage, routing).get("impl", "")
        except (KeyError, ValueError):
            impl = ""
    return _sha1_text("%s\n%s\n%s" % (pf.get("sha", ""), contract, impl))[:16]


# ---------------------------------------------------------------- 路由配置
_SECRET_KEY_RE = ("api_key", "apikey", "api-key", "secret", "password", "bearer", "token")


def _looks_secret(key):
    k = str(key).lower()
    return any(s in k for s in _SECRET_KEY_RE)


def _walk_items(obj):
    """递归遍历键值对（配置校验用；只用于小对象）。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k), v
            for pair in _walk_items(v):
                yield pair
    elif isinstance(obj, list):
        for v in obj:
            for pair in _walk_items(v):
                yield pair


def _validate_routing(raw, skill_dir=None):
    """校验路由配置；非法直接 ValueError（加载期报错，比跑到一半才发现便宜）。

    规则（都对应"不要硬编码凭证/模型/endpoint"这条要求）：
      * schema 必须是 1；tiers 必须覆盖每个档位，且每档至少一个 impl；
      * impl 的 id 必填；**出现 api_key / secret / token 类键一律拒绝**；
      * 任何值以 http:// 或 https:// 开头一律**拒绝**——endpoint 由 OpenCode 的 provider
        配置提供，路由表只写"引用名"（endpointRef / credentialRef）；
      * stages 只能覆盖已知阶段 id，且 tier 必须是已知档。
    """
    if not isinstance(raw, dict):
        raise ValueError("路由配置必须是对象")
    _schema_val = raw.get("schema")
    if isinstance(_schema_val, bool) or not isinstance(_schema_val, (int, float)) or _schema_val != SCHEMA:
        raise ValueError("路由配置 schema 必须是 %d（收到 %r）" % (SCHEMA, _schema_val))
    tiers = raw.get("tiers")
    if not isinstance(tiers, dict):
        raise ValueError("路由配置缺 tiers 对象")
    for tid in TIER_ORDER:
        spec = tiers.get(tid)
        if not isinstance(spec, dict):
            raise ValueError("路由配置缺档位 %r" % tid)
        impls = spec.get("impls")
        if not isinstance(impls, list) or not impls:
            raise ValueError("档位 %r 至少要有一个 impl" % tid)
        for i, im in enumerate(impls):
            if not isinstance(im, dict) or not str(im.get("id") or "").strip():
                raise ValueError("档位 %r 的第 %d 个 impl 缺 id" % (tid, i + 1))
            caps = im.get("capabilities")
            # 能力值可以是布尔（vision）、字符串枚举（structured_output）或 null（未声明）；
            # 只拒绝嵌套对象/数组等无法静态比较的声明。
            if caps is not None and (not isinstance(caps, dict)
                                     or any(not (v is None or isinstance(v, (bool, str)))
                                            for v in caps.values())):
                raise ValueError("档位 %r 的第 %d 个 impl 的 capabilities 必须是布尔/字符串/null 字典" % (tid, i + 1))
    for key, val in _walk_items(raw):
        if _looks_secret(key):
            raise ValueError("路由配置里不该出现凭证类键 %r（凭证走 OpenCode provider 配置，"
                             "这里只写引用名）" % key)
        if isinstance(val, str) and val.strip().lower().startswith(("http://", "https://")):
            raise ValueError("路由配置里不该出现字面 endpoint（%r）；"
                             "endpoint 由 provider 配置提供，这里只写引用名" % val)
    stages = raw.get("stages") or {}
    if not isinstance(stages, dict):
        raise ValueError("路由配置的 stages 必须是对象")
    for sid, spec in stages.items():
        if sid not in STAGE_BY_ID:
            raise ValueError("路由配置里有未知阶段 %r（可选：%s）"
                             % (sid, " / ".join(STAGE_BY_ID)))
        if not isinstance(spec, dict):
            raise ValueError("阶段 %r 的配置必须是对象" % sid)
        tier = spec.get("tier")
        if tier is not None and tier not in TIERS:
            raise ValueError("阶段 %r 的 tier=%r 非法（可选：%s）"
                             % (sid, tier, " / ".join(TIER_ORDER)))
    cg = raw.get("costGate")
    if cg is not None and not isinstance(cg, dict):
        raise ValueError("costGate 必须是对象")
    cg_norm = None
    if isinstance(cg, dict):
        cg_norm = {}
        for key, val in cg.items():
            if key not in COST_DEFAULTS:
                raise ValueError("costGate 里有未知键 %r（可选：%s）"
                                 % (key, " / ".join(sorted(COST_DEFAULTS))))
            if key == "staleIsFail":
                if not isinstance(val, bool):
                    raise ValueError("costGate.staleIsFail 必须是布尔值")
                cg_norm[key] = val
            else:
                # 与 JS costGateNumber 同口径：只收有限十进制数字或十进制字符串；
                # bool / NaN / inf / 科学计数法在 JS 侧被拒，Python 以前 float() 全收。
                if isinstance(val, bool):
                    raise ValueError("costGate.%s 必须是数字（收到 %r）" % (key, val))
                if isinstance(val, (int, float)):
                    f = float(val)
                elif isinstance(val, str) and _COST_NUMBER_RE.match(val):
                    f = float(val)
                else:
                    raise ValueError("costGate.%s 必须是数字（收到 %r）" % (key, val))
                if not math.isfinite(f) or f < 0 or (key == "cacheHitMin" and f > 1):
                    raise ValueError("costGate.%s 越界（%r）" % (key, val))
                # 归一化成数值：合法数字字符串（"0.8"/"2500"）若原样留在路由里，
                # routing_table 的 *100.0 / %d 会 TypeError；消费者（gate 等）也要统一。
                cg_norm[key] = int(val) if isinstance(val, int) else f
    if cg_norm is None:
        return raw
    out = dict(raw)
    out["costGate"] = cg_norm
    return out


def load_routing(path="", raw=None, skill_dir=None):
    """加载并校验路由配置；raw（调用方直接传入的 JSON 对象）优先。

    解析顺序：raw > path > 环境变量 LLM_ROUTING_JSON > 技能内示例配置。
    """
    if raw is not None:
        if isinstance(raw, str):
            raw = json.loads(raw)
        return _validate_routing(raw, skill_dir)
    env = os.environ.get("LLM_ROUTING_JSON", "")
    if not path and env.strip():
        try:
            return _validate_routing(json.loads(env), skill_dir)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("环境变量 LLM_ROUTING_JSON 不是合法路由配置：%s" % exc) from exc
    p = path or DEFAULT_ROUTING
    try:
        raw2 = json.loads(_read_text(p))
    except OSError as exc:
        raise ValueError("读不到路由配置 %s：%s" % (p, exc)) from exc
    except json.JSONDecodeError as exc:
        raise ValueError("路由配置 %s 不是合法 JSON：%s" % (p, exc)) from exc
    return _validate_routing(raw2, skill_dir)


def resolve_stage(stage, routing):
    """阶段 → {tier, impl, provider, model, fallbacks, rule_first, cache, ...}。

    解析顺序：stages[stage].impl 显式指定 > stages[stage].tier 覆盖 > 阶段默认档，
    然后取该档 impls[0] 作首选、其余作兜底。**代码里没有任何模型名**：全部来自配置。
    """
    st = STAGE_BY_ID.get(str(stage))
    if st is None:
        raise ValueError("未知阶段 %r（可选：%s）" % (stage, " / ".join(STAGE_BY_ID)))
    override = (routing.get("stages") or {}).get(st["id"]) or {}
    tier = override.get("tier") or st["tier"]
    if tier not in TIERS:
        raise ValueError("阶段 %r 解析到未知档位 %r" % (stage, tier))
    impls = list(((routing.get("tiers") or {}).get(tier) or {}).get("impls") or [])
    pinned = override.get("impl")
    if pinned:
        chosen = [im for im in impls if im.get("id") == pinned]
        if not chosen:
            raise ValueError("阶段 %r 指定 impl=%r，但档位 %r 里没有这个实现"
                             % (stage, pinned, tier))
        impls = chosen + [im for im in impls if im.get("id") != pinned]
    first = impls[0]
    # 能力卡是“声明”，不是探测：未声明的实现不推定为支持，也不自动判为不支持。
    # 真正可用与否由 OpenCode 当前模型目录/实际会话决定；本模块只帮助发现路由与阶段要求不一致。
    caps = first.get("capabilities")
    caps = dict(caps) if isinstance(caps, dict) else None
    needed = ["vision"] if st.get("multimodal") and not st.get("human") else []
    unknown = []
    missing = []
    if caps is None:
        unknown = list(needed)
    else:
        for cap in needed:
            if cap not in caps or caps.get(cap) is None:
                unknown.append(cap)
            elif not caps.get(cap):
                missing.append(cap)
    return dict(
        stage=st["id"], title=st["title"], tier=tier,
        impl=str(first.get("id") or ""),
        provider=str(first.get("provider") or ""),
        model=str(first.get("model") or first.get("id") or ""),
        fallbacks=[str(im.get("id") or "") for im in impls[1:]],
        capabilities=caps, requiredCapabilities=needed,
        missingCapabilities=missing, unknownCapabilities=unknown,
        rule_first=bool(st["rule_first"]), human=bool(st["human"]),
        multimodal=bool(st["multimodal"]), cache=st["cache"], outputs=st["outputs"],
        required=bool(st["required"]),
        contract=st["contract"], rule_script=st["script"],
        why=st["why"],
    )


def resolve_all(routing):
    return [resolve_stage(s["id"], routing) for s in STAGES]


def cost_thresholds(routing, overrides=None):
    """G16 阈值：默认 < 配置 costGate < 调用方覆盖（render 的 CLI）。"""
    out = dict(COST_DEFAULTS)
    for k, v in ((routing or {}).get("costGate") or {}).items():
        out[k] = v
    for k, v in (overrides or {}).items():
        if v is not None:
            out[k] = v
    return out


# ---------------------------------------------------------------- 成本账本
def cost_path(work):
    return os.path.join(str(work or "work"), COST_LOG)


def read_records(work):
    """读 work/llm-cost.jsonl；坏行跳过但计数，调用方可以据此判断账本是否可信。"""
    p = cost_path(work)
    rows, bad = [], 0
    try:
        with open(p, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    bad += 1
                    continue
                if isinstance(rec, dict):
                    rows.append(rec)
                else:
                    bad += 1
    except OSError:
        return [], 0
    return rows, bad


def _append_record(work, rec):
    os.makedirs(str(work or "work"), exist_ok=True)
    p = cost_path(work)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    return p


def _call_ledger():
    """懒加载同目录 callledger（P0-7 请求回执）；缺失时旧行为照常工作。"""
    try:
        import callledger as _CL                            # noqa: PLC0415
        return _CL
    except Exception:                                       # noqa: BLE001
        return None


def ledger_root(work):
    """LLM 回执账本根目录：<work>/callclaims（与 TTS 共用同一套 claim/receipt 账本）。"""
    CL = _call_ledger()
    return CL.resolve_root(os.path.join(str(work or "work"), "callclaims")) if CL else ""


def llm_request(work, stage, tier="", impl="", provider="", prefix_id="",
                content_hash="", input_tokens=0, output_tokens=0, files=None, note=""):
    """LLM 调用的规范化请求（P0-7 回执用）：与 TTS 同一套 normalize_request/sha256。

    只收"能描述这次模型调用"的字段（阶段/档位/实现/供应商/内容指纹/输入输出量与
    喂入文件的 sha1）；不含时间戳/路径，避免同一请求两次记账键不同。
    """
    CL = _call_ledger()
    if CL is None:
        return None, ""
    params = {"stage": str(stage), "tier": str(tier), "impl": str(impl),
              "provider": str(provider), "prefixId": str(prefix_id),
              "contentHash": str(content_hash), "inputTokens": int(input_tokens or 0),
              "outputTokens": int(output_tokens or 0), "note": str(note or ""),
              "files": [{"role": f.get("role"), "sha1": f.get("sha1")}
                        for f in (files or []) if isinstance(f, dict)]}
    req = CL.normalize_request("llm", params, target=str(stage))
    return req, CL.request_key(req)


def _write_llm_receipt(work, req, key, rec, output_file="", cost_file=""):
    """落 LLM 调用回执（请求哈希/时间/参数/输出 sha256）；返回回执路径，失败返回 ''。

    为什么不写前 claim：llmroute 记的是"调用已经发生之后的成本账"，调用本身由会话层
    发起、不经过本模块；这里能保证的是"回执随账本落盘、输出文件哈希可复核"。
    需要派发前 claim/unknown 阻塞的调用方请直接使用 callledger.claim/mark_unknown。
    """
    CL = _call_ledger()
    if CL is None or req is None:
        return ""
    try:
        root = ledger_root(work)
        outs = []
        if output_file and os.path.isfile(output_file):
            outs.append(output_file)
        extra = {"recordSha256": CL.request_key(rec), "costLog": str(cost_file or "")}
        row = CL.finish(root, key, outputs=outs, extra=extra, request=req)
        return row.get("path") or ""
    except Exception:                                       # noqa: BLE001 —— 回执不推翻成本记账
        return ""


_FILE_ROLES = ("stage", "fresh", "prefix")


def _split_file_arg(item):
    """拆 `ROLE:PATH`；不是已知角色前缀时整串当 stage 路径。

    Windows 盘符 `C:\\dir\\x.md` 若按第一个冒号拆，会被误判成 role='C'、rel='\\dir\\x.md'，
    然后在 cwd 下拼成不存在的文件、按 0 token 记账。只认 stage/fresh/prefix 三个已知角色。
    """
    s = str(item)
    head, sep, tail = s.partition(":")
    if sep and head in _FILE_ROLES and tail:
        return head, tail
    return "stage", s


def record(work, stage, routing=None, content_hash="", files=None, output_tokens=None,
           output_file="", note="", impl="", tier="", no_cache=False, contract=True,
           extra=None, dry_run=False):
    """记一条 agent 调用成本。

    输入 token 不靠"拍脑袋填"：调用方声明**这次实际喂进去的上下文文件**
    （--file 角色:路径），本函数用与 --budget 同口径的估算器算出来——于是"我说我读了
    这三个文件"是可审计的（文件内容改了，重算出来的数就变，且 contentHash 会变）。

    输入 = 稳定前缀（assets/llm-prefix.md，逐字节一致）
           + 紧凑阶段契约（assets/llm-stage-contracts.json，自动计入）
           + 显式 --file 声明的额外上下文。
    阶段契约压到 200–400 token，"同阶段重试/多轮"才真的命中；把整篇 reference
    塞进 stage 角色等于自己把命中率打垮（G16 会把这种阶段点名为"前缀被污染"）。

    角色：
      * stage:阶段额外上下文（可缓存：同阶段重试命中）
      * fresh:本次新产生的上下文（剧本/账单/上轮输出摘要；**不该进下一阶段前缀**）
      * prefix:稳定前缀（默认自动算入，不用显式传）

    缓存命中是**推出来的**，不是自报的：
      * 同一 contentHash 下已有任何记录 → 稳定前缀命中；
      * 同一 contentHash + 同一阶段前缀 id 已有记录 → 阶段前缀也命中；
      * --no-cache 强制 0（"第一个调用必然冷缓存"的保守口径）。
    """
    routing = routing or load_routing()
    st = STAGE_BY_ID.get(str(stage))
    if st is None:
        raise ValueError("未知阶段 %r" % stage)
    resolved = resolve_stage(stage, routing)
    if impl:
        resolved["impl"] = impl
    if tier:
        resolved["tier"] = tier
    prefix = stable_prefix()
    pf_tokens = int(prefix.get("tokens") or 0)
    contract_tokens = int(stage_contract(stage).get("tokens") or 0) if contract else 0
    stage_tokens = 0
    fresh_tokens = 0
    used = []
    base = os.getcwd()
    for item in (files or []):
        role, rel = _split_file_arg(item)
        path = resolve_path(rel, base)
        toks = file_tokens(path)
        # 读不到文件的声明不能静默按 0 token 记账（那会让"我读了 schema"变成假账）。
        unreadable = not os.path.exists(path)
        role = role if role in ("stage", "fresh", "prefix") else "stage"
        if role == "stage":
            stage_tokens += toks
        elif role == "fresh":
            fresh_tokens += toks
        rel_out = os.path.relpath(path, SKILL_DIR).replace("\\", "/") if path.startswith(SKILL_DIR) else path
        used.append(dict(role=role, path=os.path.basename(path), rel=rel_out,
                         tokens=toks, sha1=_sha1_file(path)[:12],
                         missing=bool(unreadable)))
    if output_tokens is None:
        output_tokens = file_tokens(resolve_path(output_file, base)) if output_file else 0
    input_tokens = pf_tokens + contract_tokens + stage_tokens + fresh_tokens
    prior, _bad = read_records(work)
    same_content = [r for r in prior if str(r.get("contentHash") or "") == str(content_hash or "")]
    pid = stage_prefix_id(stage, routing, prefix=prefix)
    warm_prefix = bool(same_content) and not no_cache
    warm_stage = any(str(r.get("prefixId") or "") == pid for r in same_content) and not no_cache
    cache_hit = ((pf_tokens + contract_tokens) if warm_prefix else 0) \
        + (stage_tokens if warm_stage else 0)
    cache_hit = min(cache_hit, input_tokens)
    rec = dict(
        schema=SCHEMA, at=time.time(),
        atText=time.strftime("%Y-%m-%d %H:%M:%S"),
        stage=st["id"], tier=resolved["tier"], impl=resolved["impl"],
        provider=resolved["provider"], prefixId=pid, contentHash=str(content_hash or ""),
        inputTokens=int(input_tokens), cacheHitTokens=int(cache_hit),
        contractTokens=int(contract_tokens), freshTokens=int(fresh_tokens),
        cacheableTokens=int(input_tokens - fresh_tokens),
        outputTokens=int(output_tokens or 0),
        ruleEligible=bool(st["rule_first"]),
        source="agent-declared", note=str(note or ""), files=used,
    )
    if extra:
        rec.update({k: v for k, v in extra.items() if k not in rec})
    # P0-7 请求回执：账本里带上 requestHash，成功后落 receipts/<key>.json（含输出 sha256）。
    # 与 G16 完全兼容：只是新增字段/旁路文件，不改变任何判据；dry-run 不写任何东西。
    req, req_key = (None, "")
    if not dry_run:
        try:
            req, req_key = llm_request(work, st["id"], resolved["tier"], resolved["impl"],
                                       resolved["provider"], pid, content_hash,
                                       input_tokens, output_tokens or 0, used, note)
        except Exception:                               # noqa: BLE001
            req, req_key = None, ""
        if req_key:
            rec["requestHash"] = req_key
            rec["callReceipt"] = os.path.join("callclaims", "receipts", req_key + ".json")
    # --dry-run 必须真的不写盘：以前这里先生成再"只打印"，等于 dry-run 也在改账本，
    # 试跑一次就把 G16 的输入污染了（而 dry-run 的本意正是"先看看会记成什么"）。
    if dry_run:
        rec["dryRun"] = True
        rec["path"] = ""
        return rec
    p = _append_record(work, rec)
    rec["path"] = p
    if req is not None and req_key:
        _rp = _write_llm_receipt(work, req, req_key, rec,
                                 output_file=str(output_file or ""), cost_file=p)
        if not _rp:
            rec.pop("callReceipt", None)
    # 声明的上下文文件读不到时明确告警：静默按 0 记账 = 账本撒谎。
    missing = [f["rel"] for f in used if f.get("missing")]
    if missing:
        rec["warning"] = "声明的上下文文件读不到，已按 0 token 记：" + "、".join(missing[:3])
    return rec


def declare_rule_only(work, content_hash="", note="", dry_run=False):
    """声明"本片全阶段走确定性代码路径，没有模型调用"（G16 判 pass 的唯一合法依据）。"""
    rec = dict(schema=SCHEMA, at=time.time(),
               atText=time.strftime("%Y-%m-%d %H:%M:%S"),
               stage="*", tier="", impl="", prefixId="", contentHash=str(content_hash or ""),
               inputTokens=0, cacheHitTokens=0, outputTokens=0, ruleEligible=True,
               source="agent-declared", mode="rule_only", note=str(note or ""), files=[])
    if dry_run:
        return rec, ""
    return rec, _append_record(work, rec)


# ---------------------------------------------------------------- G16 判定
def gate(work="work", content_hash="", duration_s=None, routing=None, overrides=None):
    """G16 成本门禁。返回 dict，render.py 把它摊成账本条目 + 报告修复建议。

    status 三档与其它门禁同口径：
      * pass  —— 有记录且全部判据满足，或显式声明全规则路径；
      * fail  —— 命中率不足 / 本可规则却调了模型 / output 超预算 / 记录属于旧内容；
      * skipped —— 没有任何记录（"不知道"不等于"通过"）。

    **advisory**：fail 不阻断成片（见 gates.ADVISORY_GATES），但必须出现在
    QC-REPORT.md 里并给可执行修复建议。
    """
    routing = routing or load_routing()
    th = cost_thresholds(routing, overrides)
    records, bad_lines = read_records(work)
    out = dict(gate="G16", title="LLM 成本（能力档位 / 缓存命中 / 输出预算）",
               advisory=True, status="skipped", detail="", fixes=[], metrics={},
               thresholds=th, records=len(records), badLines=bad_lines)
    if duration_s is None:
        tl = _read_json(os.path.join(str(work), "timeline.json"))
        try:
            duration_s = float((tl or {}).get("total") or 0) or None
        except (TypeError, ValueError):
            duration_s = None
    out["durationSec"] = round(float(duration_s or 0), 2)
    if not records:
        out["detail"] = ("没有 %s：本次没有任何 agent 调用记录，G16 无法判定（skipped != 通过）。"
                         "纯确定性管线可先跑 llmroute.py --declare-rule-only 声明零调用；"
                         "有模型参与则每阶段用 --record 落一行。" % COST_LOG)
        out["fixes"].append("若本片全程走确定性代码：llmroute.py --declare-rule-only "
                            "--work %s --content-hash <gates.json 的 contentHash>；"
                            "若有 agent 参与：每阶段 llmroute.py --record <stage> "
                            "--work %s --content-hash <hash> --file stage:<契约> --output-file <产出>。"
                            % (work, work))
        return out
    hashed = bool(str(content_hash or "").strip())
    mine = [r for r in records if not hashed
            or str(r.get("contentHash") or "") == str(content_hash)]
    stale = ([r for r in records if str(r.get("contentHash") or "") != str(content_hash)]
             if hashed else [])
    # rule_only 只认**绑定当前内容指纹**的声明：同一份账本里的旧版 rule_only（或带旧
    # hash 的普通记录）不能替本版判 pass；老工程未绑定 contentHash 时只记 warning。
    rule_only = [r for r in records if str(r.get("mode") or "") == "rule_only"]
    mine_rule_only = [r for r in mine if str(r.get("mode") or "") == "rule_only"]
    out["metrics"]["staleRecords"] = len(stale)
    if (hashed and mine_rule_only
            and not [r for r in mine if str(r.get("mode") or "") != "rule_only"]):
        out["status"] = "pass"
        out["detail"] = ("本片全阶段走确定性代码路径（0 次模型调用），成本 0；"
                          "已按 %s 声明，命中率判据不适用" % COST_LOG)
        out["metrics"].update(dict(inputTokens=0, cacheHitTokens=0, outputTokens=0,
                                   cacheHitRate=None, modelCalls=0))
        return out
    if not mine:
        out["detail"] = ("%s 里只有属于旧内容指纹的记录（%d 条），没有一条属于本版内容 %s："
                         "**不许拿旧记录证明本版便宜**，请按本版重记。"
                         % (COST_LOG, len(stale), (content_hash or "?")[:12]))
        out["fixes"].append("内容已变，旧成本记录失效：对本版重新跑各阶段的 --record"
                            "（contentHash 用 work/gates.json 的 contentHash）")
        out["status"] = "fail" if th["staleIsFail"] else "skipped"
        out["metrics"].update(dict(cacheHitRate=None, modelCalls=0))
        return out
    total_in = sum(int(r.get("inputTokens") or 0) for r in mine)
    total_hit = sum(int(r.get("cacheHitTokens") or 0) for r in mine)
    total_out = sum(int(r.get("outputTokens") or 0) for r in mine)
    total_fresh = sum(int(r.get("freshTokens") or 0) for r in mine)
    calls = [r for r in mine if int(r.get("outputTokens") or 0) > 0 or int(r.get("inputTokens") or 0) > 0]
    rate = (float(total_hit) / float(total_in)) if total_in else 0.0
    cacheable = max(0, total_in - total_fresh)
    cacheable_ratio = (float(cacheable) / float(total_in)) if total_in else 0.0
    warm_calls = sum(1 for r in mine if int(r.get("cacheHitTokens") or 0) > 0)
    minutes = max(1.0, float(duration_s or 0) / 60.0)
    budget = int(round(float(th["outputBudgetBase"])
                       + float(th["outputBudgetPerMinute"]) * math.ceil(minutes)))
    out["metrics"].update(dict(
        inputTokens=total_in, cacheHitTokens=total_hit, outputTokens=total_out,
        cacheHitRate=round(rate, 4), cacheableRatio=round(cacheable_ratio, 4),
        warmCalls=warm_calls, modelCalls=len(calls), outputBudget=budget,
    ))
    fails, warnings = [], []
    # ① 缓存结构：可缓存前缀占比（warning，不是 fail）
    # 用户口径：命中率低要"给出 warning 并列出前缀被污染的阶段名"，不是把片子判死。
    # 这条判据真正要抓的是"把上一阶段原文拼进了下一阶段前缀"——它让前缀不可缓存，
    # 是最典型的浪费；但一次调用的片天然只能命中一半，不能因此判 fail。
    if total_in > 0 and cacheable_ratio < float(th["cacheHitMin"]):
        poll = [r for r in mine
                if int(r.get("inputTokens") or 0) > 0
                and (float(int(r.get("cacheableTokens") or 0)) / float(int(r.get("inputTokens") or 1))
                     < float(th["cacheHitMin"]))]
        names = "、".join(r.get("stage") for r in poll[:5]) or "（无可归因阶段）"
        out["metrics"]["pollutedStages"] = [r.get("stage") for r in poll]
        warnings.append("可缓存前缀占比 %.1f%% 低于 %.0f%%（前缀被污染的阶段：%s）"
                        % (cacheable_ratio * 100.0, float(th["cacheHitMin"]) * 100.0, names))
        out["fixes"].append(
            "把 %s 的输入拆开：稳定前缀（assets/llm-prefix.md）置顶且逐字节一致，"
            "阶段只追加自己的紧凑契约（assets/llm-stage-contracts.json）；"
            "**上一阶段的原文不要拼进下一阶段前缀**，改传 manifest 里的指纹/摘要"
            "（例如 work/timeline.json 的 total 与 scenes 数，而不是整份输出）。"
            "重记：llmroute.py --record <stage> --work %s --content-hash <hash>。"
            % (names, work))
    # ② 实测加权命中率（warning；受调用顺序影响，首个调用必然冷缓存）
    if total_in > 0 and rate < float(th["cacheHitMin"]) and len(calls) >= 2:
        poll = [r for r in mine
                if int(r.get("inputTokens") or 0) > 0
                and (float(int(r.get("cacheHitTokens") or 0)) / float(int(r.get("inputTokens") or 1))
                     < float(th["cacheHitMin"]))]
        names = "、".join(r.get("stage") for r in poll[:5]) or "（无可归因阶段）"
        if not out["metrics"].get("pollutedStages"):
            out["metrics"]["pollutedStages"] = [r.get("stage") for r in poll]
        warnings.append("加权缓存命中率 %.1f%% 低于 %.0f%%（冷命中的阶段：%s）"
                        % (rate * 100.0, float(th["cacheHitMin"]) * 100.0, names))
        out["fixes"].append(
            "同一阶段的多轮调用（骨架→逐段、断言→归因）应当复用前缀：每轮前缀逐字节一致，"
            "只把本轮新产出放进 fresh 角色；跨阶段重复率低就不要拆成多次调用，"
            "合并成一次结构化输出反而更省。")
    # ② 本可规则却调了模型（rule_only 声明本身不是“调模型”：stage='*' 不参与该判定）
    viol = [r for r in mine
            if bool(r.get("ruleEligible")) and str(r.get("mode") or "") != "rule_only"]
    out["metrics"]["ruleEligibleCalls"] = len(viol)
    if viol:
        names = "、".join("%s" % r.get("stage") for r in viol[:5])
        fails.append("本应规则处理的阶段调用了模型：%s" % names)
        for r in viol[:3]:
            st = STAGE_BY_ID.get(str(r.get("stage"))) or {}
            out["fixes"].append(
                "阶段 %s 优先用确定性代码（%s），模型只在信息不足时兜底；"
                "删掉这条记录并补一条 --declare-rule-only 或规则路径记录。"
                % (r.get("stage"), st.get("script") or "对应脚本"))
    # ③ 输出预算
    if total_out > budget:
        top = sorted(mine, key=lambda r: -int(r.get("outputTokens") or 0))[:3]
        fails.append("总 output %d token 超预算 %d（按 %.0f 秒片长）"
                     % (total_out, budget, float(duration_s or 0)))
        out["fixes"].append(
            "压缩输出：%s 是最大来源，改成分步短输出（骨架→逐段）或结构化 JSON"
            "（只回改动行）；把片长预算调宽需显式改 routing.costGate.outputBudgetPerMinute。"
            % "、".join("%s(%d tok)" % (r.get("stage"), int(r.get("outputTokens") or 0))
                       for r in top))
    # ④ 旧内容记录：只在「本版没有记录、只能拿旧记录充数」时 fail。
    # 本版记录齐全时，旧记录只是历史存档（账本 append-only），不该因为它存在就判红——
    # 那样每改一次剧本都要把 history 清空才可能过，等于逼人讨好门禁。
    if stale and th["staleIsFail"]:
        if not mine:
            fails.append("有 %d 条记录属于旧内容指纹，且本版没有任何记录"
                         "（内容已改，旧成本结论不得沿用）" % len(stale))
            out["fixes"].append("对本版重新记录；work/llm-cost.jsonl 里旧版记录不必删除，"
                                "但 contentHash 必须与 work/gates.json 一致（G16 只认本版）。")
        else:
            warnings.append("%d 条旧内容指纹记录已忽略（历史存档，不计入本版）" % len(stale))
    # ⑤ 必需阶段缺失（只告警，不算 fail：纯规则片可以真的不需要）
    have = set(str(r.get("stage")) for r in mine)
    missing = [s for s in REQUIRED_STAGES if s not in have]
    if missing:
        warnings.append("未记录必需阶段：%s" % "、".join(missing))
        out["fixes"].append("若这些阶段由确定性代码完成，用 --declare-rule-only 或补规则路径记录说明；"
                            "若确实跳过，报告里要写明原因（skipped != 通过）。")
    if bad_lines:
        warnings.append("%s 有 %d 行坏记录（已忽略）" % (COST_LOG, bad_lines))
    out["status"] = "fail" if fails else "pass"
    detail = ("in %d / cache %d（%.1f%%）/ out %d（预算 %d）/ 调用 %d 次"
              % (total_in, total_hit, rate * 100.0, total_out, budget, len(calls)))
    if not hashed:
        # 没给 contentHash 时只做结构判据：明说「旧记录判据未执行」，而不是让它假装查过。
        warnings.append("未绑定内容指纹（contentHash 为空）：旧记录判据未执行，"
                        "这份结论不能当作「本版已核账」")
        if rule_only:
            warnings.append("rule_only 声明未绑定当前 content_hash（已有 %d 条声明）："
                            "未绑定内容指纹的 rule_only 不能替本版判 pass，需补 --content-hash"
                            % len(rule_only))
    if fails:
        detail = "；".join(fails) + "；" + detail
    if not hashed and rule_only and not [r for r in mine
                                         if str(r.get("mode") or "") != "rule_only"]:
        # 未绑定 content_hash 的 rule_only 声明不能当本版已核账（以前直接落进 pass）。
        out["status"] = "skipped"
    if warnings:
        detail += "；" + "；".join(warnings)
    out["detail"] = detail
    return out


def _read_json(path):
    try:
        with open(str(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------- 改造前后对照
def projection(film_path="", routing=None):
    """改造前后的 token 对照（同一份产出、两种上下文策略）。

    before（旧做法）：每个 LLM 阶段都重发"完整 SKILL.md + 之前所有阶段的原文"，
    阶段越靠后输入越大，且每次都是新前缀（缓存命中率≈0）。
    after（本次改造）：每阶段 = 稳定前缀（逐字节一致，命中）+ 该阶段输入契约
    （同阶段重试命中）+ 本次新产出摘要（fresh，不进下一阶段前缀）。

    输出是**可复现的估算**：所有文件 token 都由 estimate_tokens 现算，不是拍脑袋。
    """
    routing = routing or load_routing()
    prefix = stable_prefix()
    skill_md = os.path.join(SKILL_DIR, "SKILL.md")
    skill_tokens = file_tokens(skill_md)
    stages = [s for s in STAGES if not s["rule_first"] and not s["human"]]
    before_in = 0
    after_in = 0
    after_hit = 0
    rows = []
    carry = 0  # before：之前阶段的原文累积
    for st in stages:
        c_tokens = int(stage_contract(st["id"]).get("tokens") or 0)
        b_in = skill_tokens + carry
        a_in = int(prefix.get("tokens") or 0) + c_tokens
        carry += {"short": 900, "medium": 2600, "long": 6000}.get(st.get("outputs"), 1200)
        before_in += b_in
        after_in += a_in
        after_hit += int(prefix.get("tokens") or 0) + c_tokens
        rows.append(dict(stage=st["id"], tier=st["tier"],
                         impl=resolve_stage(st["id"], routing)["impl"],
                         beforeInput=b_in, afterInput=a_in, contractTokens=c_tokens))
    out = dict(schema=SCHEMA, prefixTokens=int(prefix.get("tokens") or 0),
               prefixSha=prefix.get("sha", "")[:12], skillTokens=skill_tokens,
               stages=rows,
               before=dict(inputTokens=before_in, cacheHitTokens=0),
               after=dict(inputTokens=after_in, cacheHitTokens=after_hit,
                          cacheHitRate=round(float(after_hit) / float(after_in or 1), 4)),
               note="按 estimate_tokens 口径估算；before 假设每阶段重发技能正文+历史原文")
    if film_path:
        out["filmTokens"] = file_tokens(resolve_path(film_path))
    return out


def projection_markdown(proj):
    """把 projection() 渲染成 COST-AFTER-FLASH.md 里那张表。"""
    L = []
    L.append("| 阶段 | 档位 | 首选实现 | 改造前 input | 改造后 input | 其中可缓存 |")
    L.append("|---|---|---|---|---|---|")
    for r in proj["stages"]:
        L.append("| %s | %s | %s | %d | %d | %d |"
                 % (r["stage"], r["tier"], r["impl"], r["beforeInput"], r["afterInput"],
                    proj["prefixTokens"] + r["contractTokens"]))
    b = proj["before"]["inputTokens"]
    a = proj["after"]["inputTokens"]
    L.append("| **合计（%d 个阶段）** | | | **%d** | **%d** | **%d（%.1f%%）** |"
             % (len(proj["stages"]), b, a, proj["after"]["cacheHitTokens"],
                proj["after"]["cacheHitRate"] * 100.0))
    return "\n".join(L)


# ---------------------------------------------------------------- 输出
def routing_table(routing, as_json=False):
    rows = resolve_all(routing)
    pf = stable_prefix()
    table = {
        "schema": SCHEMA,
        "prefix": {k: pf.get(k) for k in ("sha", "bytes", "tokens", "missing")},
        "tiers": {tid: dict(title=TIERS[tid]["title"], want=TIERS[tid]["want"],
                            impls=[im.get("id") for im in
                                   ((routing.get("tiers") or {}).get(tid) or {}).get("impls") or []])
                  for tid in TIER_ORDER},
        "stages": rows,
        "costGate": cost_thresholds(routing),
    }
    if as_json:
        return json.dumps(table, ensure_ascii=False, indent=2)
    L = []
    L.append("能力档位 → 实现（代码里没有任何模型名，全部来自配置）")
    L.append("-" * 96)
    for tid in TIER_ORDER:
        t = table["tiers"][tid]
        L.append("  %-9s %-6s %s" % (tid, t["title"], " > ".join(t["impls"])))
        L.append("            %s" % TIERS[tid]["want"])
        L.append("            预算口径：%s" % TIERS[tid]["budget"])
    L.append("")
    L.append("阶段路由（--dry-run --print-routing 就是看这张表）")
    L.append("-" * 96)
    L.append("  %-22s %-9s %-26s %-6s %s" % ("阶段", "档位", "首选实现", "规则优先", "缓存"))
    for r in table["stages"]:
        L.append("  %-22s %-9s %-26s %-6s %s"
                 % (r["stage"], r["tier"], r["impl"] or "-",
                    "是" if r["rule_first"] else "否",
                    "%s（契约 %d tok）" % (r["cache"],
                                           int(stage_contract(r["stage"]).get("tokens") or 0))))
        if r.get("requiredCapabilities"):
            if r.get("missingCapabilities"):
                L.append("      [能力声明不匹配] 缺 %s；视觉评审请走支持图像输入的模型，或人工/文本降级"
                         % "、".join(r["missingCapabilities"]))
            elif r.get("unknownCapabilities"):
                L.append("      [能力未声明] %s；未声明不等于支持，须由 OpenCode 模型目录/实际调用确认"
                         % "、".join(r["unknownCapabilities"]))
            else:
                L.append("      [能力声明] 需要 %s，配置声明支持"
                         % "、".join(r["requiredCapabilities"]))
    L.append("")
    L.append("稳定前缀：%d token，sha %s" % (pf.get("tokens") or 0, (pf.get("sha") or "")[:12]))
    L.append("G16 阈值：缓存命中 ≥ %.0f%% · output 预算 %d + %d/分钟 · 旧记录 %s"
             % (table["costGate"]["cacheHitMin"] * 100.0,
                table["costGate"]["outputBudgetBase"],
                table["costGate"]["outputBudgetPerMinute"],
                "本版无记录才 fail" if table["costGate"]["staleIsFail"] else "skipped"))
    return "\n".join(L)


def gate_markdown(res):
    """G16 结果渲染成 markdown 片段（QC-REPORT 用）。"""
    L = []
    L.append("### G16 LLM 成本")
    L.append("")
    L.append("- 结论：**%s**（advisory：不阻断成片，但必须给出修复建议）" % res["status"])
    L.append("- 说明：%s" % res["detail"])
    m = res.get("metrics") or {}
    if m:
        L.append("- 实测：%s" % " · ".join(
            "%s=%s" % (k, v) for k, v in
            (("input", m.get("inputTokens")), ("cache_hit", m.get("cacheHitTokens")),
             ("hit_rate", m.get("cacheHitRate")), ("cacheable", m.get("cacheableRatio")),
             ("warm_calls", m.get("warmCalls")), ("output", m.get("outputTokens")),
             ("budget", m.get("outputBudget"))) if v is not None))
    if res.get("fixes"):
        L.append("")
        L.append("可执行修复建议：")
        for i, f in enumerate(res["fixes"], 1):
            L.append("%d. %s" % (i, f))
    return "\n".join(L)


# ---------------------------------------------------------------- 自检
def selftest():
    """llmroute 自己的回归（selfcheck 也调这个函数）。返回 (ok, 消息列表)。"""
    msgs = []
    ok = [True]

    def check(cond, msg):
        if not cond:
            ok[0] = False
        msgs.append(("ok  " if cond else "FAIL") + " " + msg)

    r = load_routing()
    check(sorted(r.get("tiers", {})) == sorted(TIER_ORDER), "配置覆盖三个档位")
    rows = resolve_all(r)
    check(len(rows) == len(STAGES), "每个阶段都解析出实现（%d 个）" % len(rows))
    check(all(x["impl"] for x in rows), "每个阶段都有首选实现（全部来自配置，无硬编码）")
    check(len(RULE_FIRST) >= 2 and "timeline.replan" in RULE_FIRST, "规则优先阶段已声明")
    for bad in ({**r, "tiers": {"fast": {"impls": [{"id": "x", "api_key": "sk-1"}]},
                                "balanced": r["tiers"]["balanced"],
                                "quality": r["tiers"]["quality"]}},
                {**r, "tiers": {"fast": {"impls": [{"id": "x", "endpoint": "https://api.example.com"}]},
                                "balanced": r["tiers"]["balanced"],
                                "quality": r["tiers"]["quality"]}}):
        try:
            _validate_routing(bad)
            check(False, "非法配置必须被拒绝")
        except ValueError:
            check(True, "凭证/字面 endpoint 被拒绝")
    for bad in ({**r, "stages": {"nope.stage": {"tier": "fast"}}},
                {**r, "stages": {"script.draft": {"tier": "ultra"}}}):
        try:
            _validate_routing(bad)
            check(False, "未知阶段/档位必须被拒绝")
        except ValueError:
            check(True, "未知阶段/档位被拒绝")
    # 与 JS costGateNumber / schema 校验同口径（同一份配置双侧结论一致）
    for bad_cost in (True, False, "nan", "inf", "1e-1", "-1", None, [], "abc"):
        try:
            _validate_routing({**r, "costGate": {"cacheHitMin": bad_cost}})
            check(False, "非法 costGate 值必须被拒绝：%r" % (bad_cost,))
        except ValueError:
            check(True, "非法 costGate 值被拒绝：%r" % (bad_cost,))
    for good_cost in (0.8, "0.8", 0, "0"):
        try:
            _validate_routing({**r, "costGate": {"cacheHitMin": good_cost}})
            check(True, "合法 costGate 值被接受：%r" % (good_cost,))
        except ValueError:
            check(False, "合法 costGate 值被误拒：%r" % (good_cost,))
    nr = _validate_routing({**r, "costGate": {"cacheHitMin": "0.8",
                                               "outputBudgetBase": "2500"}})
    check(isinstance(nr["costGate"]["cacheHitMin"], float)
          and abs(nr["costGate"]["cacheHitMin"] - 0.8) < 1e-9
          and nr["costGate"]["outputBudgetBase"] == 2500.0,
          "costGate 数字字符串校验后归一化为数值（%r）" % (nr["costGate"],))
    try:
        _rt = routing_table(nr)
        check("G16" in _rt and "80%" in _rt,
              "归一化后的 costGate 可渲染 --print-routing")
    except Exception as exc:                       # noqa: BLE001
        check(False, "归一化后的 costGate 渲染失败：%s: %s" % (type(exc).__name__, exc))
    check(_split_file_arg("stage:references/pipeline.md")
          == ("stage", "references/pipeline.md"), "--file stage:PATH 拆分")
    check(_split_file_arg("fresh:references/pipeline.md")
          == ("fresh", "references/pipeline.md"), "--file fresh:PATH 拆分")
    check(_split_file_arg("C:\\Windows\\win.ini")
          == ("stage", "C:\\Windows\\win.ini"), "Windows 盘符绝对路径不被当作角色前缀")
    _abs = os.path.join(SKILL_DIR, "references", "pipeline.md")
    _tdry = tempfile.mkdtemp(prefix="llmroute-path-")
    try:
        _rec = record(_tdry, "script.draft", r, "abspath-hash",
                      files=[_abs], dry_run=True)
        check(_rec["files"] and not _rec["files"][0].get("missing")
              and _rec["files"][0].get("tokens", 0) > 0,
              "Windows 绝对路径 --file 能计入 token（不误报 missing）")
    except Exception as exc:                       # noqa: BLE001
        check(False, "Windows 绝对路径 --file 失败：%s: %s" % (type(exc).__name__, exc))
    for bad_schema in ([1], True, "1", 2, None):
        try:
            _validate_routing({**r, "schema": bad_schema})
            check(False, "非数值 1 的 schema 必须被拒绝：%r" % (bad_schema,))
        except ValueError:
            check(True, "非数值 1 的 schema 被拒绝：%r" % (bad_schema,))
    for bad_caps in ([], {"vision": {"nested": True}}):
        _r = json.loads(json.dumps(r))
        _r["tiers"]["fast"]["impls"][0]["capabilities"] = bad_caps
        try:
            _validate_routing(_r)
            check(False, "非法 capabilities 必须被拒绝：%r" % (bad_caps,))
        except ValueError:
            check(True, "非法 capabilities 被拒绝：%r" % (bad_caps,))
    check(estimate_tokens("abcdefgh") == 2, "ASCII 4 字符/token")
    check(estimate_tokens("中文中文") == 4, "中文 1 字符/token")
    d = tempfile.mkdtemp(prefix="llmroute-selftest-")
    h = "abc123def456"
    res0 = gate(d, h, 60.0, r)
    check(res0["status"] == "skipped", "空账本 → skipped（不是 pass）")
    declare_rule_only(d, h, "纯规则路径")
    res1 = gate(d, h, 60.0, r)
    check(res1["status"] == "pass", "声明全规则路径 → pass")
    # rule_only 必须绑定当前 content_hash：旧版声明 / 无 hash 都不能替本版判 pass
    res_old_ro = gate(d, "NEWHASH", 60.0, r)
    check(res_old_ro["status"] != "pass" and "旧内容指纹" in res_old_ro["detail"],
          "旧 contentHash 的 rule_only 不得判 pass（实际 %s）" % res_old_ro["status"])
    res_nohash = gate(d, "", 60.0, r)
    check(res_nohash["status"] != "pass" and "未绑定内容指纹" in res_nohash["detail"],
          "未绑定 content_hash 的 rule_only 不得判 pass（实际 %s）" % res_nohash["status"])
    declare_rule_only(d, "NEWHASH", "新版纯规则路径")
    check(gate(d, "NEWHASH", 60.0, r)["status"] == "pass",
          "同账本中带当前 contentHash 的 rule_only 仍可 pass")
    os.remove(cost_path(d))
    declare_rule_only(d, h, "纯规则路径")
    os.remove(cost_path(d))
    rec1 = record(d, "script.draft", r, h, output_tokens=1200)
    rec2 = record(d, "script.draft", r, h, output_tokens=900)
    check(rec1["cacheHitTokens"] == 0, "首次调用冷缓存（命中 0）")
    check(rec2["cacheHitTokens"] >= rec2["contractTokens"] > 0,
          "同阶段第二轮回命中稳定前缀 + 契约（%d tok）" % rec2["cacheHitTokens"])
    check(rec2["cacheableTokens"] == rec2["inputTokens"], "契约+前缀全部可缓存（fresh=0）")
    res2 = gate(d, h, 60.0, r)
    check(res2["metrics"]["cacheableRatio"] >= 0.99 and res2["metrics"]["cacheHitRate"] > 0.4,
          "G16 能算出可缓存占比与命中率（%.1f%% / %.1f%%）"
          % (res2["metrics"]["cacheableRatio"] * 100.0, res2["metrics"]["cacheHitRate"] * 100.0))
    check(all(not stage_contract(x["id"]).get("missing") for x in STAGES),
          "每个阶段都有紧凑输入契约（%d 个）" % len(STAGES))
    check(all(600 >= stage_contract(x["id"]).get("tokens") or 0 for x in STAGES),
          "阶段契约都压到 600 token 以内")
    # 本版记录齐全时，旧记录只算历史存档（warning），不判红；
    # 只有「本版一条记录都没有」时，旧记录才不能拿来充数（下一个用例）。
    res3 = gate(d, "ffffffffffff", 60.0, r)
    check(res3["status"] == "fail", "本版无记录、只有旧记录 → fail（不许沿用旧成本）")
    record(d, "script.draft", r, "0987654321", output_tokens=10, note="旧版本残留")
    res3b = gate(d, h, 60.0, r)
    check(res3b["status"] == "pass" and "旧内容指纹" in res3b["detail"],
          "本版齐全时旧记录只记 warning（%r）" % res3b["detail"][:60])
    os.remove(cost_path(d))
    old = record(d, "script.draft", r, h, files=["fresh:references/pipeline.md"],
                 output_tokens=300)
    check(old["cacheableTokens"] < old["inputTokens"], "fresh 角色不计入可缓存（历史原文进前缀）")
    os.remove(cost_path(d))
    record(d, "timeline.replan", r, h, output_tokens=300)
    res4 = gate(d, h, 60.0, r)
    check(res4["status"] == "fail" and "本应规则处理" in res4["detail"],
          "规则优先阶段调模型 → fail")
    # 缓存命中率不足是 warning（不是 fail）：用户口径是"给 warning + 列出污染阶段"
    os.remove(cost_path(d))
    record(d, "script.draft", r, h, files=["fresh:references/pipeline.md"],
           output_tokens=200)
    gg = gate(d, h, 60.0, r)
    check(gg["status"] == "pass" and gg["metrics"].get("pollutedStages"),
          "可缓存占比不足 → pass + warning + 点名污染阶段（%r）"
          % (gg["metrics"].get("pollutedStages"),))
    check("前缀被污染" in gg["detail"], "warning 文案要写明前缀被污染")
    if os.path.exists(cost_path(d)):
        os.remove(cost_path(d))
    record(d, "script.draft", r, h, output_tokens=99999)
    res5 = gate(d, h, 60.0, r)
    check(res5["status"] == "fail" and "超预算" in res5["detail"], "output 超预算 → fail")
    p1 = stage_prefix_id("script.draft", r)
    r2 = json.loads(json.dumps(r))
    r2["tiers"]["fast"]["impls"].insert(0, {"id": "other-impl", "provider": "other"})
    r2.setdefault("stages", {}).setdefault("script.draft", {})["impl"] = "other-impl"
    check(stage_prefix_id("script.draft", r2) != p1, "换实现 → 阶段前缀 id 变（旧命中不成立）")
    pj = projection(routing=r)
    check(pj["before"]["inputTokens"] > pj["after"]["inputTokens"],
          "改造后输入 token 必须低于改造前（%d < %d）"
          % (pj["after"]["inputTokens"], pj["before"]["inputTokens"]))
    # --json 的 stdout 必须只有 JSON（dry-run 提示走 stderr，不污染机读输出）
    import contextlib
    import io as _io
    _cmd_tmp = tempfile.mkdtemp(prefix="llmroute-json-")
    for _argv, _what in (
            (["--work", _cmd_tmp, "--record", "script.draft", "--content-hash", h,
              "--dry-run", "--json"], "--record --dry-run --json"),
            (["--work", _cmd_tmp, "--declare-rule-only", "--content-hash", h,
              "--dry-run", "--json"], "--declare-rule-only --dry-run --json")):
        _buf = _io.StringIO()
        _err = _io.StringIO()
        try:
            with contextlib.redirect_stdout(_buf), contextlib.redirect_stderr(_err):
                _rc = main(_argv)
            _doc = json.loads(_buf.getvalue())
            check(_rc == 0 and isinstance(_doc, dict), "%s 的 stdout 是纯 JSON" % _what)
        except Exception as _exc:                       # noqa: BLE001
            check(False, "%s 的 stdout 是纯 JSON（%s: %s）"
                  % (_what, type(_exc).__name__, str(_exc)[:100]))
    return ok[0], msgs


# ---------------------------------------------------------------- CLI
def _build_parser():
    ap = argparse.ArgumentParser(
        description="能力档位路由 / 稳定前缀 / LLM 成本账本 / G16 成本门禁（纯标准库、不联网）")
    ap.add_argument("--work", default="work", help="工作目录（账本落 <work>/%s）" % COST_LOG)
    ap.add_argument("--routing", default="", help="路由配置路径（缺省用 assets/llm-routing.example.json）")
    ap.add_argument("--routing-json", default="",
                    help="路由配置 JSON 字符串（与 --routing 指向的文件同构）")
    ap.add_argument("--print-routing", action="store_true", help="打印阶段→档位→实现的路由矩阵")
    ap.add_argument("--dry-run", action="store_true", help="与 --print-routing/--record 同用：只打印不写盘")
    ap.add_argument("--check", action="store_true", help="校验路由配置，非法退 1")
    ap.add_argument("--prefix", action="store_true", help="打印稳定前缀的指纹与 token 估算")
    ap.add_argument("--record", default="", metavar="STAGE", help="记一条阶段成本（见文件头用法）")
    ap.add_argument("--content-hash", default="", help="本版内容指纹（work/gates.json 的 contentHash）")
    ap.add_argument("--file", action="append", default=[], metavar="ROLE:PATH",
                    help="本次喂入的上下文文件；角色 stage/fresh/prefix")
    ap.add_argument("--output-tokens", type=int, default=None,
                    help="输出 token（不填则按 --output-file 估算）")
    ap.add_argument("--output-file", default="", help="本阶段产出的文件（按内容估算 output token）")
    ap.add_argument("--note", default="", help="备注（写进账本）")
    ap.add_argument("--impl", default="", help="覆盖实现 id（审计用）")
    ap.add_argument("--tier", default="", help="覆盖档位（审计用）")
    ap.add_argument("--no-cache", action="store_true", help="强制冷缓存（不推导命中）")
    ap.add_argument("--no-contract", action="store_true",
                    help="不自动计入阶段契约（用于对照：看契约被漏掉时命中率会掉多少）")
    ap.add_argument("--declare-rule-only", action="store_true",
                    help="声明本片全阶段走确定性代码路径（没有模型调用）")
    ap.add_argument("--gate", action="store_true", help="跑 G16 判定")
    ap.add_argument("--duration", type=float, default=None,
                    help="片长秒数（缺省读 <work>/timeline.json）")
    ap.add_argument("--cache-min", type=float, default=None, help="覆盖 G16 缓存命中率下限")
    ap.add_argument("--output-budget", type=int, default=None, help="覆盖 G16 输出预算基数")
    ap.add_argument("--contract", default="", metavar="STAGE",
                    help="只打印该阶段的紧凑输入契约（约 70–120 token）；替代整篇 reference")
    ap.add_argument("--contracts", action="store_true",
                    help="列出全部阶段契约的 id 与 token（挑一个再 --contract <id>）")
    ap.add_argument("--budget", action="store_true",
                    help="上下文预算账单：常驻 SKILL.md / 稳定前缀 / 阶段契约各多少 token")
    ap.add_argument("--projection", action="store_true", help="改造前后 token 对照（可复现估算）")
    ap.add_argument("--film", default="", help="--projection 时附上剧本 token 量")
    ap.add_argument("--markdown", action="store_true", help="表格/结果输出 markdown")
    ap.add_argument("--selftest", action="store_true", help="跑 llmroute 自己的回归")
    ap.add_argument("--json", action="store_true", help="机读输出")
    return ap


def main(argv=None):
    ap = _build_parser()
    a = ap.parse_args(argv)
    try:
        from stdio_setup import setup_stdio
        setup_stdio()
    except Exception:                                   # noqa: BLE001
            pass
    try:
        routing = load_routing(a.routing, raw=(a.routing_json or None))
    except ValueError as exc:
        sys.stderr.write("路由配置非法：%s\n" % exc)
        return 1 if a.check else 2
    if a.check:
        rows = resolve_all(routing)
        print("路由配置 OK：%d 个阶段 · 档位 %s · 稳定前缀 %d token"
              % (len(rows), "/".join(TIER_ORDER), stable_prefix().get("tokens") or 0))
        return 0
    if a.selftest:
        ok, msgs = selftest()
        for m in msgs:
            print(m)
        print("selfcheck:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    if a.contracts:
        contracts_path = os.path.join(SKILL_DIR, "assets", "llm-stage-contracts.json")
        rows = []
        for s in stage_contracts(contracts_path):
            c = stage_contract(s, contracts_path)
            rows.append(dict(stage=s, tokens=c["tokens"]))
        if not rows:
            # 缺文件时静默打一张空表 + 退 0，等于说"契约都在"——与"skipped 不等于通过"冲突。
            sys.stderr.write("找不到阶段契约：%s（技能目录被裁过？\n）" % contracts_path)
            return 2
        rows.sort(key=lambda x: -x["tokens"])
        if a.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            print("阶段契约（只发这一段，不发整篇 reference）：")
            for r in rows:
                print("  %-22s %4d token" % (r["stage"], r["tokens"]))
            print("取一条：llmroute.py --contract <stage>")
        return 0
    if a.contract:
        stage = str(a.contract).strip()
        c = stage_contract(stage)
        if c.get("missing") or not c.get("text"):
            sys.stderr.write("没有这个阶段的契约：%r（可选 %s）\n"
                             % (stage, " / ".join(STAGE_BY_ID)))
            return 2
        if a.json:
            print(json.dumps(dict(stage=stage, tokens=c["tokens"],
                                  contract=json.loads(c["text"])), ensure_ascii=False, indent=2))
        else:
            print("# %s（%d token；只发这段，不要附整篇 reference）" % (stage, c["tokens"]))
            print(c["text"])
        return 0
    if a.budget:
        data = budget()
        if a.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(budget_report(data))
        return 0
    if a.prefix:
        pf = stable_prefix()
        info = dict(path=os.path.relpath(pf["path"], SKILL_DIR), sha=pf["sha"],
                    bytes=pf["bytes"], tokens=pf["tokens"], missing=pf.get("missing", False))
        if a.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print("稳定前缀：%s" % info["path"])
            print("  sha=%s  bytes=%d  ~%d token" % (info["sha"], info["bytes"], info["tokens"]))
            if info["missing"]:
                print("  [WARN] 前缀文件缺失：缓存命中率会塌")
        return 0
    if a.print_routing:
        print(routing_table(routing, as_json=a.json))
        return 0
    if a.projection:
        proj = projection(a.film, routing=routing)
        if a.json:
            print(json.dumps(proj, ensure_ascii=False, indent=2))
        else:
            print(projection_markdown(proj))
            print()
            print("改造前合计 %d token → 改造后 %d token（可缓存 %d，%.1f%%）"
                  % (proj["before"]["inputTokens"], proj["after"]["inputTokens"],
                     proj["after"]["cacheHitTokens"], proj["after"]["cacheHitRate"] * 100.0))
        return 0
    if a.declare_rule_only:
        rec, p = declare_rule_only(a.work, a.content_hash, a.note, dry_run=a.dry_run)
        if a.dry_run:
            if a.json:
                print(json.dumps(rec, ensure_ascii=False, indent=2))
            else:
                print("[dry-run] 不会写盘；将要写的是：%s"
                      % json.dumps(rec, ensure_ascii=False))
            return 0
        if a.json:
            print(json.dumps(rec, ensure_ascii=False, indent=2))
        else:
            print("已声明纯规则路径：%s" % p)
        return 0
    if a.record:
        try:
            rec = record(a.work, a.record, routing, content_hash=a.content_hash,
                         files=a.file, output_tokens=a.output_tokens,
                         output_file=a.output_file, note=a.note, impl=a.impl,
                         tier=a.tier, no_cache=a.no_cache,
                         contract=not a.no_contract, dry_run=a.dry_run)
        except ValueError as exc:
            sys.stderr.write("记录失败：%s\n" % exc)
            return 2
        if a.dry_run:
            if not a.json:
                print("[dry-run] 不会写盘（要写到 %s 的那一行见 --json）" % cost_path(a.work))
        if a.json:
            print(json.dumps(rec, ensure_ascii=False, indent=2))
        else:
            print("%s %s → %s：in %d / cache %d / out %d（%s）"
                  % ("[dry-run]" if a.dry_run else "已记录", rec["stage"], rec["impl"],
                     rec["inputTokens"], rec["cacheHitTokens"], rec["outputTokens"],
                     os.path.basename(rec.get("path") or "")))
            if rec.get("warning"):
                sys.stderr.write("[WARN] %s\n" % rec["warning"])
        return 0
    if a.gate:
        res = gate(a.work, a.content_hash, a.duration, routing,
                   overrides={"cacheHitMin": a.cache_min, "outputBudgetBase": a.output_budget})
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif a.markdown:
            print(gate_markdown(res))
        else:
            print("G16 %s：%s" % (res["status"].upper(), res["detail"]))
            for f in res.get("fixes") or []:
                print("  修复建议:", f)
        return 0 if res["status"] != "fail" else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
