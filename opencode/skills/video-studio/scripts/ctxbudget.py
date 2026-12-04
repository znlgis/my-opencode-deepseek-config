# -*- coding: utf-8 -*-
"""ctxbudget.py — 评审包分批：按 token 预算切批，超限不截断，切不动就要求缩小范围。

为什么需要它
------------
独立评审（clean-context review）要把「全片摘要 + 逐镜实体材料」交给一个看不到制作
过程的评审者。这里有两个会直接毁掉结论的失败模式：

  1. **截断**：材料超过上下文时把后半段切掉。评审者看不到被切掉的部分，却仍然给出
     「通过」——这比不评审更危险，因为它伪造了「已经看过全片」的证据。
  2. **塞爆**：一次全塞进去，请求被上游静默裁剪或直接失败，结论不可复现。

所以本模块的契约只有一句：**按 token 预算分批，每批都完整携带一份全片摘要和本批
实体清单；任何单条材料自己就放不下时绝不切半，而是返回 scope_required，把「该缩
到哪几条」的决定交回给会做判断的一方。**

token 口径（单一真源）
----------------------
estimate_tokens 的真源在 llmroute.py（ASCII 4 字符/token、非 ASCII 1 字符/token，
与 llmroute.estimate_tokens 同口径）。这里**不重写第二套**：运行时 import
llmroute 并转发；只有 import 失败（脚本被单独拷走等）才回落到同口径实现，并在
stderr 打一条 warn——两套口径若不一致，「这一批是否真的放得下」就会有两个答案。

材料格式
--------
items 是 JSON 数组，**首条 = 全片摘要**，其余每条 = 一个实体（镜头/章节/问题）。
每条可以是字符串，也可以是 {"id": "...", "name": "...", "text": "..."}；id 缺省
按位置生成，重复 id 直接报错（清单里两个同名实体等于没有清单）。

CLI::

    python ctxbudget.py --items review-items.json --budget 30000
    python ctxbudget.py --items '[{"id":"summary","text":"..."},{"id":"s1","text":"..."}]' --budget 8000 --json
    python ctxbudget.py --selftest

退出码：0 已分批（含空输入）；1 需要缩小范围（scope_required）；2 输入/用法错误。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys

# 每批固定头部（批号 / 摘要标题 / 实体清单标题 / 实体材料标题）的 token 预留。
# 先用"摘要 + 预留头部 + 各条成本 <= 预算"装箱，再按真实渲染复核；预留宁可多留，
# 这样即使 estimate_tokens 的取整把某个片段多算了一点，每批也必然放得下。
BATCH_HEADER_TOKENS = 128

DEFAULT_BUDGET_TOKENS = 30000
DEFAULT_SUMMARY_TOKENS = 800

# describe / scope_required 里最多展示多少个 id（完整清单在 JSON 的 batches 里）。
DESCRIBE_IDS = 8
SAMPLE_IDS = 20

_LLMROUTE_ESTIMATOR = None
_LLMROUTE_TRIED = False


def _setup_stdio():
    """非 tty（管道/日志/CI）时把 stdout/stderr 切到 UTF-8。

    Windows 控制台默认 GBK，本模块要打印中文、全角符号与「→」，不切就会乱码甚至
    UnicodeEncodeError。与仓库其它脚本同一实现：真控制台保持系统编码。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _load_single_source():
    """尝试用 llmroute.estimate_tokens 作为唯一真源（只尝试一次）。"""
    global _LLMROUTE_ESTIMATOR, _LLMROUTE_TRIED
    if _LLMROUTE_TRIED:
        return _LLMROUTE_ESTIMATOR
    _LLMROUTE_TRIED = True
    try:
        import llmroute
        _LLMROUTE_ESTIMATOR = llmroute.estimate_tokens
    except Exception as exc:                                # noqa: BLE001
        _LLMROUTE_ESTIMATOR = None
        sys.stderr.write(
            "[ctxbudget] warn: 无法 import llmroute（%s），回落本地同口径实现；"
            "token 口径以 llmroute 为准\n" % exc)
    return _LLMROUTE_ESTIMATOR


def _estimate_tokens_fallback(text):
    """与 llmroute.estimate_tokens 逐字同口径的回落实现（仅在 import 失败时使用）。"""
    ascii_n = 0
    wide = 0
    for ch in str(text or ""):
        if ord(ch) < 0x80:
            ascii_n += 1
        else:
            wide += 1
    return int(math.ceil(ascii_n / 4.0 + wide))


def estimate_tokens(text):
    """token 粗估：ASCII 4 字符/token、非 ASCII（中文为主）1 字符/token。

    单一真源在 llmroute（与 llmroute.estimate_tokens 同口径）：这里转发，不重复实现；import 失败
    才回落并 warn（见 _load_single_source）。
    """
    fn = _load_single_source()
    if fn is not None:
        return int(fn(text))
    return _estimate_tokens_fallback(text)


def _as_item(raw, index):
    """把一条原始材料规整成 {"id","name","text"}；不认识的类型直接报错。"""
    if isinstance(raw, str):
        return {"id": "item-%02d" % (index + 1), "name": "", "text": raw}
    if isinstance(raw, dict):
        text = raw.get("text")
        if text is None:
            text = raw.get("content")
        if text is None:
            text = raw.get("body", "")
        ident = raw.get("id") or raw.get("name") or ("item-%02d" % (index + 1))
        name = raw.get("name") or raw.get("label") or ""
        return {"id": str(ident), "name": str(name), "text": str(text)}
    raise ValueError("items[%d] 类型不支持：%s（每项应是字符串或 {id,name,text}）"
                     % (index, type(raw).__name__))


def _normalise_items(items):
    """规整 items 并校验 id 唯一；不合法输入抛 ValueError（不静默兜底）。"""
    if items is None:
        return []
    if isinstance(items, (str, bytes)) or not isinstance(items, (list, tuple)):
        raise ValueError("items 必须是列表（首条是全片摘要，其余是实体）")
    out = [_as_item(raw, i) for i, raw in enumerate(items)]
    seen = set()
    for it in out:
        if it["id"] in seen:
            raise ValueError("items 里 id 重复：%r（清单必须无歧义）" % it["id"])
        seen.add(it["id"])
    return out


def _list_line(item):
    name = ("｜" + item["name"]) if item["name"] else ""
    return "- %s%s" % (item["id"], name)


def _body_block(item):
    name = ("｜" + item["name"]) if item["name"] else ""
    return "### %s%s\n%s" % (item["id"], name, item["text"])


def _entity_cost(item):
    """一条实体在批次里占的 token（清单行 + 材料块）。"""
    return estimate_tokens(_list_line(item)) + estimate_tokens(_body_block(item))


def _render_batch(summary, entities, index, total):
    """渲染一批材料。摘要每批都带；实体清单是索引，实体材料逐条完整（不截断）。"""
    lines = []
    lines.append("# 评审材料 第 %d/%d 批" % (index, total))
    lines.append("")
    lines.append("## 全片摘要（每批重复携带，不截断）")
    lines.append(summary["text"])
    lines.append("")
    lines.append("## 本批实体清单（%d 条）" % len(entities))
    for item in entities:
        lines.append(_list_line(item))
    lines.append("")
    lines.append("## 本批实体材料（每条完整保留，不截断）")
    for item in entities:
        lines.append(_body_block(item))
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def _empty_plan(budget, allowance, reason):
    return {"action": "empty", "budget_tokens": budget, "summary_tokens": allowance,
            "reason": reason, "batch_count": 0, "batches": []}


def _guidance(reason, budget, allowance, summary_cost, entity_count):
    """scope_required 时的可执行指引：给出具体数字与三条动作，不是一句「请缩小范围」。"""
    if reason == "budget_too_small":
        return (
            "每批预算 %d token 装不下摘要（实测 %d token）+ 批次头部（预留 %d token）。"
            "可执行：① 调大 --budget 到 > %d；② 把摘要压到 --summary-tokens=%d 以内；"
            "③ 用 --items 只传要评审的实体子集（当前可用实体 %d 条）。"
            % (budget, summary_cost, BATCH_HEADER_TOKENS,
               summary_cost + BATCH_HEADER_TOKENS, allowance, entity_count))
    return (
        "有条目单条就超过本批可用容量（预算 %d - 摘要 %d - 头部 %d = %d token）。"
        "可执行：① 调大 --budget 到该条 token + %d 以上；② 在源材料里把该条拆小后重跑；"
        "③ 用 --items 缩小评审范围（当前可用实体 %d 条，示例见 available_entities）。"
        % (budget, summary_cost, BATCH_HEADER_TOKENS,
           budget - summary_cost - BATCH_HEADER_TOKENS,
           summary_cost + BATCH_HEADER_TOKENS, entity_count))


def _scope_required(entities, budget, allowance, summary_cost, reason, reason_text,
                    oversized, warnings):
    """材料装不下：不切半，返回可选实体清单 + 可执行指引。"""
    ids = [it["id"] for it in entities]
    return {
        "action": "scope_required",
        "budget_tokens": budget,
        "summary_tokens": allowance,
        "summary_actual_tokens": summary_cost,
        "reason": reason,
        "reason_text": reason_text,
        "available_entities": {"count": len(ids), "sample_ids": ids[:SAMPLE_IDS]},
        "oversized": oversized,
        "guidance": _guidance(reason, budget, allowance, summary_cost, len(ids)),
        "warnings": warnings,
    }


def _fit_chunks(summary, chunks, budget):
    """按真实渲染复核：某批超预算就一分为二（不截断），直到每批都放得下。

    返回 (chunks, texts, over)。over 是仍然超预算、且已经拆到单条还不能放下的批次
    下标——空表示全部放得下。
    """
    while True:
        total = len(chunks)
        texts = [_render_batch(summary, chunk, i + 1, total) for i, chunk in enumerate(chunks)]
        over = [i for i in range(total) if estimate_tokens(texts[i]) > budget]
        splittable = [i for i in over if len(chunks[i]) > 1]
        if not splittable:
            return chunks, texts, over
        grown = []
        for i in range(total):
            chunk = chunks[i]
            if i in splittable:
                mid = len(chunk) // 2
                grown.append(chunk[:mid])
                grown.append(chunk[mid:])
            else:
                grown.append(chunk)
        chunks = grown


def plan_batches(items, budget_tokens=DEFAULT_BUDGET_TOKENS,
                 summary_tokens=DEFAULT_SUMMARY_TOKENS):
    """把评审材料按 token 预算分批（首条是全片摘要，每批都带）。

    返回 dict：
      action="batched"        每批放得下；batches[*] 含 entity_ids / tokens / text；
      action="scope_required" 单条超预算或摘要+头部就超预算 → **不切半**，
                              available_entities 给出可选实体清单，guidance 给下一步动作；
      action="empty"          没有可分批的实体材料（items 为空或只有摘要）。

    不变量：所有实体恰好出现一次；每批 estimate_tokens(text) <= budget_tokens；
    批次顺序与 items 顺序一致；任何一条材料都不会被截断。
    """
    budget = int(budget_tokens)
    allowance = int(summary_tokens)
    if budget <= 0:
        raise ValueError("budget_tokens 必须是正整数：%r" % (budget_tokens,))
    material = _normalise_items(items)
    if not material:
        return _empty_plan(budget, allowance, "items 为空：没有评审材料")
    summary = material[0]
    entities = material[1:]
    summary_cost = estimate_tokens(summary["text"])
    if not entities:
        plan = _empty_plan(budget, allowance, "只有摘要（首条），没有可分批的实体材料")
        plan["summary"] = {"id": summary["id"], "tokens": summary_cost}
        return plan
    warnings = []
    if allowance > 0 and summary_cost > allowance:
        warnings.append(
            "摘要实测 %d token，超过预留 %d token：每批仍完整携带摘要，实体容量相应减少"
            "（不要为了凑数截断摘要）" % (summary_cost, allowance))
    if budget <= summary_cost + BATCH_HEADER_TOKENS:
        return _scope_required(
            entities, budget, allowance, summary_cost, "budget_too_small",
            "每批预算 %d token 装不下摘要 %d token + 批次头部 %d token"
            % (budget, summary_cost, BATCH_HEADER_TOKENS), [], warnings)
    capacity = budget - summary_cost - BATCH_HEADER_TOKENS
    oversized = []
    for item in entities:
        cost = _entity_cost(item)
        if cost > capacity:
            oversized.append({"id": item["id"], "tokens": cost})
    if oversized:
        return _scope_required(
            entities, budget, allowance, summary_cost, "entity_over_budget",
            "%d 条实体单条就超过本批可用容量 %d token" % (len(oversized), capacity),
            oversized, warnings)
    chunks = []
    current = []
    reserved = summary_cost + BATCH_HEADER_TOKENS
    for item in entities:
        cost = _entity_cost(item)
        if current and reserved + cost > budget:
            chunks.append(current)
            current = [item]
            reserved = summary_cost + BATCH_HEADER_TOKENS + cost
        else:
            current.append(item)
            reserved += cost
    if current:
        chunks.append(current)
    chunks, texts, over = _fit_chunks(summary, chunks, budget)
    if over:
        bad = []
        for idx in over:
            for item in chunks[idx]:
                bad.append({"id": item["id"], "tokens": _entity_cost(item)})
        return _scope_required(
            entities, budget, allowance, summary_cost, "entity_over_budget",
            "渲染复核后仍有单条实体放不进预算（头部预留被撑破）", bad, warnings)
    batches = []
    for i in range(len(chunks)):
        batches.append({
            "index": i + 1,
            "entity_ids": [item["id"] for item in chunks[i]],
            "entity_count": len(chunks[i]),
            "summary_id": summary["id"],
            "tokens": estimate_tokens(texts[i]),
            "text": texts[i],
        })
    return {
        "action": "batched",
        "budget_tokens": budget,
        "summary_tokens": allowance,
        "summary": {"id": summary["id"], "tokens": summary_cost},
        "batch_count": len(batches),
        "entity_count": len(entities),
        "batches": batches,
        "total_tokens": sum(b["tokens"] for b in batches),
        "material_tokens": summary_cost + sum(_entity_cost(item) for item in entities),
        "warnings": warnings,
    }


def describe(plan):
    """把 plan_batches 的返回翻成人读计划（批数 / 每批 token / 缩范围指引）。"""
    plan = plan or {}
    action = plan.get("action")
    if action == "empty":
        text = "没有可分批的评审材料：%s" % (plan.get("reason") or "items 为空")
        summary = plan.get("summary")
        if summary:
            text += "（摘要 %s 约 %d token，不会被丢弃；只是没有实体可评审）" % (
                summary.get("id"), int(summary.get("tokens") or 0))
        return text
    if action == "scope_required":
        available = plan.get("available_entities") or {}
        sample = available.get("sample_ids") or []
        lines = [
            "需要缩小评审范围（scope_required）：%s"
            % (plan.get("reason_text") or plan.get("reason") or "材料放不下"),
            "预算 %d token/批；摘要实测 %d token；批次头部预留 %d token。"
            % (int(plan.get("budget_tokens") or 0),
               int(plan.get("summary_actual_tokens") or 0), BATCH_HEADER_TOKENS),
        ]
        for item in (plan.get("oversized") or [])[:DESCRIBE_IDS]:
            lines.append("  超限条目：%s（%d token）"
                         % (item.get("id"), int(item.get("tokens") or 0)))
        shown = "、".join(str(x) for x in sample[:DESCRIBE_IDS])
        lines.append("可用实体 %d 条%s" % (
            int(available.get("count") or 0), ("，示例 id：" + shown) if shown else ""))
        lines.append("可执行指引：")
        lines.append("  " + str(plan.get("guidance") or ""))
        for warning in plan.get("warnings") or []:
            lines.append("  [warn] " + str(warning))
        return "\n".join(lines)
    if action != "batched":
        return "未知计划（action=%r）：无法描述" % (action,)
    batch_count = int(plan.get("batch_count") or 0)
    summary_tokens = int((plan.get("summary") or {}).get("tokens") or 0)
    lines = ["评审包分批计划：%d 批（每批预算 %d token；全片摘要每批重复携带）"
             % (batch_count, int(plan.get("budget_tokens") or 0))]
    for batch in plan.get("batches") or []:
        ids = [str(x) for x in (batch.get("entity_ids") or [])]
        shown = "、".join(ids[:DESCRIBE_IDS])
        more = "…（共 %d 条）" % len(ids) if len(ids) > DESCRIBE_IDS else ""
        lines.append("  第 %d/%d 批：%d 条实体 · %d token · id: %s%s"
                     % (int(batch.get("index") or 0), batch_count,
                        int(batch.get("entity_count") or 0),
                        int(batch.get("tokens") or 0), shown, more))
    lines.append("合计：%d 条实体；批内 token 合计 %d（含重复摘要 %d × %d token）"
                 % (int(plan.get("entity_count") or 0), int(plan.get("total_tokens") or 0),
                    batch_count, summary_tokens))
    lines.append("每批都带全片摘要 + 本批实体清单；实体材料完整保留，没有截断。")
    for warning in plan.get("warnings") or []:
        lines.append("[warn] " + str(warning))
    return "\n".join(lines)


def _selftest():
    """内置回归：正常分批 / 单条超限 / 空输入 / 每批带摘要 / token 口径 / 极小预算指引。"""
    passed = [0]
    failed = []

    def check(name, fn):
        try:
            fn()
        except AssertionError as exc:
            failed.append(name)
            print("FAIL %s  -> %s" % (name, exc))
        except Exception as exc:                            # noqa: BLE001
            failed.append(name)
            print("FAIL %s  -> 异常 %s: %s" % (name, type(exc).__name__, exc))
        else:
            passed[0] += 1
            print("PASS %s" % name)

    def make_items(entity_count=8, repeat=20,
                   summary="全片摘要：主题、证据链、需要评审者重点核对的三处风险。"):
        items = [{"id": "summary", "name": "全片摘要", "text": summary}]
        for i in range(entity_count):
            items.append({"id": "e%02d" % (i + 1), "name": "镜头 %d" % (i + 1),
                          "text": ("材料内容完整保留，不能截断。" * repeat)})
        return items

    def t_normal_batching():
        items = make_items()
        plan = plan_batches(items, budget_tokens=1000)
        assert plan["action"] == "batched", plan.get("action")
        assert plan["batch_count"] >= 2, plan["batch_count"]
        assert plan["entity_count"] == 8, plan["entity_count"]
        ids = []
        for batch in plan["batches"]:
            ids.extend(batch["entity_ids"])
        assert sorted(ids) == sorted("e%02d" % (i + 1) for i in range(8)), ids
        for batch in plan["batches"]:
            assert estimate_tokens(batch["text"]) == batch["tokens"], batch["index"]
            assert batch["tokens"] <= 1000, (batch["index"], batch["tokens"])
            assert "## 本批实体清单" in batch["text"], batch["index"]
            assert "全片摘要" in batch["text"], batch["index"]
        text = describe(plan)
        assert "评审包分批计划" in text, text
        assert "第 1/" in text, text

    def t_single_over_budget():
        items = [{"id": "summary", "text": "摘要"},
                 {"id": "huge", "text": "长" * 4000},
                 {"id": "ok", "text": "正常材料"}]
        plan = plan_batches(items, budget_tokens=1000)
        assert plan["action"] == "scope_required", plan.get("action")
        assert plan["reason"] == "entity_over_budget", plan.get("reason")
        available = plan["available_entities"]
        assert available["count"] == 2, available
        assert 1 <= len(available["sample_ids"]) <= SAMPLE_IDS, available
        assert "--budget" in plan["guidance"], plan["guidance"]
        assert "huge" in [x["id"] for x in plan["oversized"]], plan["oversized"]
        assert "scope_required" in describe(plan), describe(plan)

    def t_empty_input():
        for items in ([], [{"id": "summary", "text": "只有摘要"}]):
            plan = plan_batches(items)
            assert plan["action"] == "empty", plan
            assert plan["batch_count"] == 0, plan["batch_count"]
            assert "没有可分批" in describe(plan), describe(plan)

    def t_summary_in_every_batch():
        items = make_items(entity_count=6, repeat=30)
        plan = plan_batches(items, budget_tokens=1500)
        assert plan["action"] == "batched", plan.get("action")
        assert plan["batch_count"] >= 2, plan["batch_count"]
        for batch in plan["batches"]:
            assert batch["summary_id"] == "summary", batch["summary_id"]
            assert items[0]["text"] in batch["text"], batch["index"]

    def t_token_estimation_stable():
        assert estimate_tokens("") == 0, estimate_tokens("")
        assert estimate_tokens("abcdefgh") == 2, estimate_tokens("abcdefgh")
        assert estimate_tokens("中文中文") == 4, estimate_tokens("中文中文")
        assert estimate_tokens("abc中文") == 3, estimate_tokens("abc中文")
        first = estimate_tokens("混合 mixed 文本" * 7)
        for _ in range(20):
            assert estimate_tokens("混合 mixed 文本" * 7) == first, "同一输入必须给同一估算"
        assert estimate_tokens("中" * 100) >= 100, "中文 1 字符/token 口径"

    def t_tiny_budget_guidance():
        plan = plan_batches(make_items(entity_count=2), budget_tokens=32)
        assert plan["action"] == "scope_required", plan.get("action")
        assert plan["reason"] == "budget_too_small", plan.get("reason")
        text = describe(plan)
        assert "调大 --budget" in text, text
        assert "可用实体 2 条" in text, text

    def t_no_truncation():
        items = [{"id": "summary", "text": "摘要"},
                 {"id": "a", "text": "甲" * 100 + "尾部标记甲尾"},
                 {"id": "b", "text": "乙" * 100 + "尾部标记乙尾"}]
        plan = plan_batches(items, budget_tokens=500)
        assert plan["action"] == "batched", plan.get("action")
        joined = "".join(batch["text"] for batch in plan["batches"])
        for item in items[1:]:
            assert joined.count(item["text"]) == 1, item["id"]
        assert "尾部标记甲尾" in joined and "尾部标记乙尾" in joined

    def t_json_roundtrip():
        plan = plan_batches(make_items(entity_count=3, repeat=5), budget_tokens=2000)
        again = json.loads(json.dumps(plan, ensure_ascii=False))
        assert again == plan, "计划 JSON 往返后必须一致"

    def t_input_validation():
        try:
            plan_batches([{"id": "x", "text": "a"}, {"id": "x", "text": "b"}])
        except ValueError as exc:
            assert "id 重复" in str(exc), exc
        else:
            raise AssertionError("重复 id 必须报错（清单无歧义）")
        try:
            plan_batches("not-a-list")
        except ValueError:
            pass
        else:
            raise AssertionError("items 不是列表时必须报错")

    for name, fn in [
        ("正常分批：每批不超预算且实体恰好出现一次", t_normal_batching),
        ("单条超限：返回 scope_required 而不是切半", t_single_over_budget),
        ("空输入：0 批且不崩", t_empty_input),
        ("每批都携带全片摘要", t_summary_in_every_batch),
        ("token 估算稳定（同口径）", t_token_estimation_stable),
        ("预算极小时给出可执行指引", t_tiny_budget_guidance),
        ("超限不截断：单条材料完整保留", t_no_truncation),
        ("计划可 JSON 往返", t_json_roundtrip),
        ("非法输入直接报错", t_input_validation),
    ]:
        check(name, fn)
    print("-" * 60)
    print("PASS %d / FAIL %d（共 %d 条）" % (passed[0], len(failed), passed[0] + len(failed)))
    return 0 if not failed else 1


def _build_parser():
    ap = argparse.ArgumentParser(
        description="评审包分批：按 token 预算切批，超限不截断，切不动就要求缩小范围（ctxbudget）")
    ap.add_argument("--items", default="",
                    help="评审材料：JSON 文件路径或内联 JSON（首条是全片摘要）")
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET_TOKENS,
                    help="每批 token 预算（默认 %d）" % DEFAULT_BUDGET_TOKENS)
    ap.add_argument("--summary-tokens", type=int, default=DEFAULT_SUMMARY_TOKENS,
                    help="全片摘要的预留 token（默认 %d）" % DEFAULT_SUMMARY_TOKENS)
    ap.add_argument("--json", action="store_true", help="输出机读计划 JSON")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网）")
    return ap


def _load_items(spec):
    """--items 支持：内联 JSON 数组 / JSON 文件路径 / {"items":[...]} / {"summary":..,"entities":[..]}。"""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("--items 为空：给一个 JSON 文件路径或内联 JSON")
    if raw[0] in "[{":
        data = json.loads(raw)
    else:
        path = os.path.abspath(raw)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("items"), list):
            return data["items"]
        if "summary" in data and isinstance(data.get("entities"), list):
            return [data["summary"]] + list(data["entities"])
    raise ValueError("--items 需要 JSON 数组，或带 items 数组/ summary+entities 的对象")


def main(argv=None):
    _setup_stdio()
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.items:
        ap.print_help()
        return 0
    try:
        items = _load_items(args.items)
        plan = plan_batches(items, budget_tokens=args.budget,
                            summary_tokens=args.summary_tokens)
    except (ValueError, OSError) as exc:
        print("错误：%s" % exc)
        return 2
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=1))
    else:
        print(describe(plan))
    return 1 if plan.get("action") == "scope_required" else 0


if __name__ == "__main__":
    sys.exit(main())
