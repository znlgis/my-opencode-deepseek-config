# -*- coding: utf-8 -*-
"""reviewscore.py — 把"独立评审"的主观结论关进可复算的笼子。

为什么需要它
------------
独立评审最常见的失效不是"评错"，而是**结论不可复核**：回执写"87 分、建议放行"，
却没人能照着原始材料算出 87 是哪来的；或者自填 85、逐维加权其实只有 74，两个数字
同时出现在同一份报告里也没人发现。dsh-metaontic-video 的
src/businesses/film-production/reviews/review.rules.ts 把这类规则做成了代码，
本模块是它在 video-studio 里的纯标准库移植：**判据只有一份，评审只填"分 + 证据"**。

口径（与 review.rules.ts 同源）
-------------------------------
  * 8 个维度固定，权重不可在报告里改：story 2.0 / visual 2.0 / audio 1.5 /
    pace 1.5 / subtitle 1.0 / consistency 1.0 / platform 1.0 / delivery 1.0。
  * score 为 null 的维度**从分母剔除**：缺失既不拉低总分，也不假装评估过——
    它单独进 skipped_dimensions，报告必须自己解释为什么没评（否则就是"没查=通过"）。
  * weighted_score = round(sum(score*weight)/sum(weight), 2)。
  * 阻断问题 = severity ∈ {CRITICAL, MAJOR} 且 status != "VERIFIED"。
    RESOLVED 仍阻断：修了但没验，评审不能替验收签字。
  * passed = delivery_allowed 且 weighted_score >= 80 且阻断问题为 0。
  * 报告自填的 claimed.* 与复算不符 -> mismatch，且 passed 强制 False
    （自证不一致的报告不许放行）。
  * 非 null 维度缺 evidence、RESOLVED 缺 fix_revision、未知严重度 -> error。

另外负责 warning 的收口：precheck/filmcheck 的每条 warning 都必须被答复
（ACCEPTED_WITH_REASON 或 REVISED），"warning 没人回应"不再能滑过去。
收口不只看 warnings 数组：清单自身也是一次判定。precheck/filmcheck 已经判失败
（ok=false 或 errors 非空）时，答复核对直接 FAIL；清单 0 条 warning 时没有可答复
对象，结论记 SKIP（没查 ≠ 通过），绝不宣布 PASS。

三档语义（与仓库其他门禁一致）
------------------------------
PASS 只在"真的算了、无 error、无 mismatch、且判定为通过"时成立；全维度都为 null
不是 pass（REVIEW_NO_SCORED_DIMENSIONS）；清单 0 条 warning 是 SKIP 不是 PASS
（没执行不等于通过）；输入不是合法 JSON 是退出码 2（"读不了"不等于"没通过"）。

用法
----
    python reviewscore.py --review out/review.json
    python reviewscore.py --review out/review.json --json
    python reviewscore.py --warns work/precheck.json --answers work/warn-answers.json
    python reviewscore.py --selftest

退出码：0 通过 / 1 不通过 / 2 输入不合法或没查（SKIP：没执行不等于通过）。
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata

# ---- 固定维度表（与 review.rules.ts 同源；改这里等于改产品口径，CI 回归会吵） ----
DIMENSIONS = (
    ("story", "叙事完整", 2.0),
    ("visual", "画面质量", 2.0),
    ("audio", "声音", 1.5),
    ("pace", "节奏", 1.5),
    ("subtitle", "字幕", 1.0),
    ("consistency", "一致性", 1.0),
    ("platform", "平台适配", 1.0),
    ("delivery", "交付完整", 1.0),
)
DIMENSION_IDS = tuple(d[0] for d in DIMENSIONS)
DIMENSION_NAMES = dict((d[0], d[1]) for d in DIMENSIONS)
DIMENSION_WEIGHTS = dict((d[0], d[2]) for d in DIMENSIONS)
WEIGHT_MAX = round(sum(d[2] for d in DIMENSIONS), 2)

# 阻断级别与放行线（与 review.rules.ts 同源）。
BLOCKING_SEVERITIES = ("CRITICAL", "MAJOR")
SEVERITIES = ("CRITICAL", "MAJOR", "MINOR")
PASS_SCORE = 80.0
# 核心维度阈值：权重达到它的维度必须真给分（见 evaluate 里的 REVIEW_CORE_DIMENSION_UNSCORED）。
# 当前表里 story / visual 各 2.0，其余 0.5~1.0，所以这条正好圈住"叙事 + 画面"。
CORE_WEIGHT = 2.0

ISSUE_STATUSES = ("OPEN", "IN_PROGRESS", "RESOLVED", "VERIFIED", "WONT_FIX")
ANSWER_STATUSES = ("ACCEPTED_WITH_REASON", "REVISED")

# P1-10：规则/评估器版本随结果冻结（报告可追溯到当时按哪套口径复算）。
RULE_VERSION = "review-rules/2026-12"
EVALUATOR_VERSION = "reviewscore@1.2.0"

# 严重度扣分表（FrontierCutBench 严重度扣分 + root_cause 去重思想，净室重写；按本项目 rubric 标定）：
# 与"阻断"正交——阻断决定能不能放行（CRITICAL/MAJOR 未 VERIFIED），扣分表只给"质量分"一个
# 可解释的严重度加权，不替代阻断项判定。5 档刻度 2/5/12/25/45；本项目只有 CRITICAL/MAJOR/MINOR
# 三级，分别映射到 45/25/5，另预留 TRIVIAL(2)/MODERATE(12) 供未来细分，可通过 penalty_table 校准。
PENALTY_SCALE = {"TRIVIAL": 2, "MINOR": 5, "MODERATE": 12, "MAJOR": 25, "CRITICAL": 45}
SEVERITY_PENALTY_TABLE = {"CRITICAL": 45, "MAJOR": 25, "MINOR": 5}

# claimed 字段 -> 对不上时报的 mismatch 码。passed 与 delivery_allowed 都是决策布尔，
# 共用 REVIEW_DECISION_MISMATCH：评审要改的永远是同一条「结论」，分成两个码只会让人困惑。
CLAIM_CODES = {
    "weighted_score": "REVIEW_SCORE_MISMATCH",
    "blocking_issue_count": "REVIEW_BLOCKER_COUNT_MISMATCH",
    "passed": "REVIEW_DECISION_MISMATCH",
    "delivery_allowed": "REVIEW_DECISION_MISMATCH",
}
CLAIM_FIELDS = ("weighted_score", "passed", "blocking_issue_count", "delivery_allowed")


# ---------------------------------------------------------------- 小工具
def _finding(code, message, **extra):
    """一条可机读的判定。code 带对象后缀（如 MISSING_EVIDENCE:story），照着码就能定位。"""
    row = {"code": code, "message": message}
    for key in sorted(extra):
        row[key] = extra[key]
    return row


def calibrate_penalties(overrides=None):
    """返回一份校准后的严重度扣分表（副本）。只认 PENALTY_SCALE 里的键与非负数字，非法项忽略。"""
    table = dict(SEVERITY_PENALTY_TABLE)
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            key = str(k).upper()
            if key in table and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                table[key] = int(v)
    return table


def severity_penalty(severity, table=None):
    """单个严重度的扣分值；未知严重度按 0（由调用方先用 SEVERITIES 校验）。"""
    t = table if isinstance(table, dict) else SEVERITY_PENALTY_TABLE
    try:
        return int(t.get(severity, 0) or 0)
    except (TypeError, ValueError):
        return 0


def dedupe_root_causes(issues, table=None):
    """按 root_cause_id 去重：同一根因的多个现象只扣一次（取组内最高严重度）。

    issues 里没有 root_cause_id 时按 issue id 单独成组（兼容旧回执，不改变计数语义）。
    返回 {groups:[{rootCauseId, issueIds, count, maxSeverity, penalty, primaryIssueId}],
          penalty_total, groups_count, issues_count, duplicates, table}。
    """
    t = calibrate_penalties(table)
    order, groups = [], {}
    for i, raw in enumerate(issues or []):
        if not isinstance(raw, dict):
            continue
        iid = str(raw.get("id") or "").strip() or ("issues[%d]" % i)
        rid = raw.get("root_cause_id") if raw.get("root_cause_id") not in (None, "") else raw.get("rootCauseId")
        rid = str(rid).strip() if rid not in (None, "") else iid
        if rid not in groups:
            groups[rid] = {"rootCauseId": rid, "issueIds": [], "primaryIssueId": iid,
                           "maxSeverity": None, "penalty": 0}
            order.append(rid)
        g = groups[rid]
        g["issueIds"].append(iid)
        sev = raw.get("severity")
        p = severity_penalty(sev, t)
        if p > g["penalty"]:
            g["penalty"] = p
            g["maxSeverity"] = sev if sev in SEVERITIES else None
    rows = []
    for rid in order:
        g = groups[rid]
        g["count"] = len(g["issueIds"])
        rows.append(g)
    return {"groups": rows, "penalty_total": sum(g["penalty"] for g in rows),
            "groups_count": len(rows), "issues_count": sum(g["count"] for g in rows),
            "duplicates": sum(g["count"] - 1 for g in rows), "table": t}


def _present(value):
    """evidence / fix_revision 是否真的给了。None、空串、空容器都算没给。"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict)):
        return len(value) > 0
    return True


def _num(value):
    """把 score 转成 float；bool 不算数字（True 会伪装成 1 分），NaN/Inf 一律不收。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    got = float(value)
    if got != got or got in (float("inf"), float("-inf")):
        return None
    return got


def _claim_equal(field, got, want):
    """claimed 与复算值是否一致。类型也要对：claimed.passed 写 "yes" 不算 true。"""
    if field == "weighted_score":
        if want is None:
            return got is None
        parsed = _num(got)
        return parsed is not None and abs(parsed - float(want)) < 1e-9
    if field == "blocking_issue_count":
        if isinstance(got, bool) or not isinstance(got, (int, float)):
            return False
        return int(got) == got == int(want)
    if want:
        return got is True
    return got is False


def _empty_result():
    """evaluate() 的骨架：字段固定，判定为不通过（不通过是缺省，通过要靠证据挣）。"""
    return {
        "ok": False,
        "passed": False,
        "delivery_allowed": False,
        "weighted_score": None,
        "threshold": PASS_SCORE,
        "weight_max": WEIGHT_MAX,
        "scored_weight": 0.0,
        "scored_dimensions": [],
        "skipped_dimensions": [],
        "dimension_rows": [],
        "issue_count": 0,
        "blocking_count": 0,
        "blocking_issue_count": 0,
        "blocking_issue_ids": [],
        "blocking": [],  # 与 blocking_issue_ids 同一列表（render.py 的调用点读这个键）
        "errors": [],
        "mismatches": [],
        "warnings": [],
        "error_details": [],
        "mismatch_details": [],
        "warning_details": [],
        "claims_checked": [],
        "claims_missing": [],
        # ---- P1-10：规则版本 + 扣分表 + root_cause 去重 + 硬闸门/质量分分层（只增字段）----
        "rule_version": RULE_VERSION,
        "evaluator_version": EVALUATOR_VERSION,
        "hard_gates": {"ok": False, "errors": [], "mismatches": [], "blocking": [],
                       "blocking_issue_count": 0},
        "quality": {"score": None, "threshold": PASS_SCORE, "passed_by_score": False,
                    "severity_penalty": 0, "penalty_table": dict(SEVERITY_PENALTY_TABLE),
                    "root_cause_groups": 0, "duplicates": 0},
        "root_cause_groups": [],
        "severity_penalty": 0,
        "penalty_table": dict(SEVERITY_PENALTY_TABLE),
        "unverified": [],
        "unverified_dimensions": [],
    }


# ---------------------------------------------------------------- 复算
def evaluate(payload, penalty_table=None):
    """复算一份评审回执，返回结论 dict（字段见 _empty_result）。

    payload 形如::

        {
          "dimensions": {"story": {"score": 0-100 或 null, "evidence": "..."}, ...},
          "issues": [{"id", "severity", "status", "dimension", "evidence", "fix_revision"}],
          "claimed": {"weighted_score", "passed", "blocking_issue_count", "delivery_allowed"}
        }

    返回里 ok 只表示"这份回执本身可复算、无 error、自证一致"；passed 才是放行结论。
    因而 ok=True / passed=False 是合法组合（评审结论不通过，但报告写得对）。
    """
    res = _empty_result()
    errors = res["error_details"]
    warnings = res["warning_details"]
    mismatches = res["mismatch_details"]

    if not isinstance(payload, dict):
        errors.append(_finding("INVALID_PAYLOAD",
                               "评审回执必须是 JSON 对象，收到 %s" % type(payload).__name__))
        res["errors"] = [e["code"] for e in errors]
        return res

    # ---- 1) 逐维复算：null/缺失不进分母 ----
    dims = payload.get("dimensions")
    dims_ok = isinstance(dims, dict)
    if not dims_ok:
        errors.append(_finding("INVALID_PAYLOAD",
                               '缺 "dimensions" 对象：形如 {"story": {"score": 90, "evidence": "..."}}'))
        dims = {}
    rows = res["dimension_rows"]
    weighted_sum = 0.0
    weight_sum = 0.0
    for dim_id, dim_name, dim_weight in DIMENSIONS:
        raw = dims.get(dim_id)
        entry = raw if isinstance(raw, dict) else {}
        if raw is not None and not isinstance(raw, dict):
            errors.append(_finding("INVALID_DIMENSION:" + dim_id,
                                   "维度 %s(%s) 必须是对象 {score, evidence}，收到 %r"
                                   % (dim_id, dim_name, raw)))
        score = _num(entry.get("score"))
        if entry.get("score") is not None and score is None:
            errors.append(_finding("INVALID_SCORE:" + dim_id,
                                   "维度 %s(%s) 的 score 必须是 0–100 的数字或 null，收到 %r"
                                   % (dim_id, dim_name, entry.get("score"))))
        elif score is not None and (score < 0.0 or score > 100.0):
            errors.append(_finding("INVALID_SCORE:" + dim_id,
                                   "维度 %s(%s) 的 score=%g 越界（只收 0–100）"
                                   % (dim_id, dim_name, score)))
            score = None
        row = {
            "id": dim_id,
            "name": dim_name,
            "weight": dim_weight,
            "score": score,
            "evidence": entry.get("evidence"),
            "weighted": None,
        }
        if score is None:
            res["skipped_dimensions"].append(dim_id)
            rows.append(row)
            continue
        res["scored_dimensions"].append(dim_id)
        weighted_sum += score * dim_weight
        weight_sum += dim_weight
        row["weighted"] = round(score * dim_weight, 2)
        if not _present(entry.get("evidence")):
            # 分数是评审唯一的主观输入；没有证据的分数就是"我说是 90 分"。
            errors.append(_finding("MISSING_EVIDENCE:" + dim_id,
                                   "维度 %s(%s) 打了 %g 分但 evidence 为空：这一分无法复核"
                                   "（填时间点/镜头号/原文摘录）" % (dim_id, dim_name, score)))
        rows.append(row)

    # 核心维度（权重 >= 2.0：叙事 / 画面）不许"没评也算通过"。
    # 以前 null 维度只进 skipped_dimensions、不进分母，于是 story+visual 全写 null、
    # 其余六维各 90 分就能得到 passed=True / 90 分——8 个维度里最贵的两个整块没评，
    # 报告却写"复算通过"。这正是本仓库反复盯的"没查 = 通过"，只不过发生在人工闸上。
    # 口径：缺**非核心**维度仍不拉低分母（评审可以少评一项）；缺核心维度则整份评审不成立。
    _core_skipped = [d for d, _n, w in DIMENSIONS
                     if w >= CORE_WEIGHT and d in res["skipped_dimensions"]]
    if _core_skipped:
        res["core_skipped"] = _core_skipped
        errors.append(_finding(
            "REVIEW_CORE_DIMENSION_UNSCORED",
            "核心维度没有评分：%s。权重 %.1f 的维度是这份评审的主要依据，"
            "缺了就不能算通过（可以给低分，但不能不评）"
            % ("、".join(_core_skipped), CORE_WEIGHT)))

    if weight_sum > 0.0:
        weighted = round(weighted_sum / weight_sum, 2)
    else:
        weighted = None
        if dims_ok:
            errors.append(_finding("REVIEW_NO_SCORED_DIMENSIONS",
                                   "8 个维度全是 null/缺失：没有可复算的总分。"
                                   '要么给分，要么在报告里写明本次未评（不能当作 80+ 通过）'))
    res["weighted_score"] = weighted
    res["scored_weight"] = round(weight_sum, 2)
    for row in rows:
        row["weight_share"] = (round(row["weight"] / weight_sum, 4)
                               if weight_sum > 0.0 and row["score"] is not None else None)

    # ---- 1b) 未验证维度（unverified[]）：没验证的维度不能打分，也不能算通过 ----
    scored_ids = set(res["scored_dimensions"])
    unv_rows = []
    raw_unv = payload.get("unverified")
    if raw_unv is not None:
        if not isinstance(raw_unv, list):
            errors.append(_finding("INVALID_PAYLOAD", '"unverified" 必须是数组（如 [{"dimension":"audio","reason":"缺音频"}]）'))
        else:
            for i, item in enumerate(raw_unv):
                if isinstance(item, str):
                    dim, reason = item.strip(), ""
                elif isinstance(item, dict):
                    dim = str(item.get("dimension") or item.get("dim") or "").strip()
                    reason = str(item.get("reason") or item.get("missing") or "").strip()
                else:
                    errors.append(_finding("INVALID_UNVERIFIED:%d" % i, "unverified[%d] 必须是维度字符串或 {dimension, reason} 对象" % i))
                    continue
                if not dim:
                    errors.append(_finding("INVALID_UNVERIFIED:%d" % i, "unverified[%d] 缺 dimension：不知道哪一维没验证" % i))
                    continue
                if dim not in DIMENSION_IDS:
                    warnings.append(_finding("UNKNOWN_UNVERIFIED_DIMENSION:" + dim,
                                             "unverified 里的 %r 不是 8 维之一，无法对应到评分维度" % dim))
                if dim in scored_ids:
                    errors.append(_finding("UNVERIFIED_DIMENSION_SCORED:" + dim,
                                           "维度 %s 既登记了 unverified 又打了数字分：未验证的维度不能给分（score 写 null 并保留 unverified）" % dim))
                if not reason:
                    warnings.append(_finding("UNVERIFIED_REASON_MISSING:" + dim,
                                             "unverified 的 %s 没写 reason：必须说明缺什么证据/为什么不能验证" % dim))
                unv_rows.append({"dimension": dim, "reason": reason, "scored": dim in scored_ids})
    res["unverified"] = unv_rows
    res["unverified_dimensions"] = [r["dimension"] for r in unv_rows if r["dimension"] in DIMENSION_IDS]

    # ---- 2) 问题清单：严重度/状态合法，RESOLVED 要有修复凭据 ----
    issues = payload.get("issues")
    if issues is None:
        issues = []
    if not isinstance(issues, list):
        errors.append(_finding("INVALID_PAYLOAD",
                               '"issues" 必须是数组（一条问题都没有就写 []）'))
        issues = []
    blocking_ids = res["blocking_issue_ids"]
    seen_ids = set()
    for index, issue in enumerate(issues):
        if not isinstance(issue, dict):
            errors.append(_finding("INVALID_ISSUE:%d" % index,
                                   "issues[%d] 必须是对象 {id, severity, status, dimension, evidence}，"
                                   "收到 %r" % (index, issue)))
            continue
        raw_id = issue.get("id")
        issue_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not issue_id:
            # 缺 id 的问题无法跨轮追踪/写台账。schema 一直要求 id 必填；执行器旧实现用
            # issues[i] 兜底，导致 schema 拒绝的回执被 reviewscore 判 ok。这里与 schema 对齐：
            # error（不再兜底放行），后续字段检查仍用一个临时名以便报告可读。
            errors.append(_finding("ISSUE_ID_REQUIRED:issues[%d]" % index,
                                   "issues[%d] 缺 id（必须是非空字符串）：台账/跨轮追踪靠 id 定位，不能匿名" % index))
            issue_id = "issues[%d]" % index
        severity = issue.get("severity")
        status = issue.get("status")
        if issue_id in seen_ids:
            warnings.append(_finding("REVIEW_DUPLICATE_ISSUE_ID:" + issue_id,
                                     "问题 id %s 出现多次：计数会重复，也分不清评审在说哪一条"
                                     % issue_id))
        seen_ids.add(issue_id)
        if severity not in SEVERITIES:
            errors.append(_finding("INVALID_SEVERITY",
                                   "问题 %s 的 severity=%r 不在 %s 里（大小写也要对）"
                                   % (issue_id, severity, "/".join(SEVERITIES))))
        if status not in ISSUE_STATUSES:
            # 小写 "verified" 会让 status != VERIFIED 恒真，问题被算成阻断；反过来写
            # "Verified" 又可能被当成已关闭。状态是判定输入，拼错就报错，不做宽容猜测。
            errors.append(_finding("INVALID_ISSUE_STATUS:" + issue_id,
                                   "问题 %s 的 status=%r 不在 %s 里（全大写）"
                                   % (issue_id, status, "/".join(ISSUE_STATUSES))))
        if status == "RESOLVED" and not _present(issue.get("fix_revision")):
            errors.append(_finding("ISSUE_REPAIR_ARTIFACT_REQUIRED:" + issue_id,
                                   "问题 %s 标了 RESOLVED 却没有 fix_revision："
                                   "无法证明它是在哪一版修好的（填修改后的 revision 号/版本号）"
                                   % issue_id))
        if severity in BLOCKING_SEVERITIES and status != "VERIFIED":
            blocking_ids.append(issue_id)
            if not _present(issue.get("evidence")):
                warnings.append(_finding("REVIEW_BLOCKING_ISSUE_EVIDENCE_MISSING:" + issue_id,
                                         "阻断问题 %s(%s/%s) 没有 evidence："
                                         "阻断理由不可复核（不改变判定，但报告应补）"
                                         % (issue_id, severity, status)))
    res["issue_count"] = len(issues)

    # ---- 2b) root_cause 去重 + 严重度扣分（质量分口径，不替代阻断判定）----
    rc = dedupe_root_causes(issues, penalty_table)
    res["root_cause_groups"] = rc["groups"]
    res["severity_penalty"] = rc["penalty_total"]
    res["penalty_table"] = rc["table"]

    # ---- 3) 先算"没有自证"时的复算结论，再拿 claimed 逐项对 ----
    delivery_computed = bool(not errors and not blocking_ids)
    passed_computed = bool(delivery_computed and weighted is not None
                           and weighted >= PASS_SCORE)
    claimed = payload.get("claimed")
    if claimed is None:
        for field in CLAIM_FIELDS:
            res["claims_missing"].append(field)
        warnings.append(_finding("REVIEW_CLAIM_MISSING",
                                 '没有 "claimed" 块：本报告没有自证，cross-check 一项都没做；'
                                 "结论只来自复算（补上 claimed 才能抓出自相矛盾）"))
    elif not isinstance(claimed, dict):
        errors.append(_finding("INVALID_PAYLOAD",
                               '"claimed" 必须是对象（没有就写 null / 省略）'))
        for field in CLAIM_FIELDS:
            res["claims_missing"].append(field)
    else:
        computed = {
            "weighted_score": weighted,
            "blocking_issue_count": len(blocking_ids),
            "passed": passed_computed,
            "delivery_allowed": delivery_computed,
        }
        for field in CLAIM_FIELDS:
            if field not in claimed:
                res["claims_missing"].append(field)
                warnings.append(_finding("REVIEW_CLAIM_MISSING",
                                         "claimed 缺 %s：这一项没做交叉核对（评审回执必须自证）"
                                         % field))
                continue
            got = claimed.get(field)
            want = computed[field]
            res["claims_checked"].append(field)
            if not _claim_equal(field, got, want):
                mismatches.append(_finding(
                    CLAIM_CODES[field],
                    "claimed.%s 自填 %r，复算 %r：以复算为准改报告，别让两个数字同时存在"
                    % (field, got, want),
                    field=field, claimed=got, computed=want))
        # 有 mismatch 时仍按"没有自证"的复算结论做依据：mismatch 本身就是判定输入。

    # ---- 4) 汇总。mismatch 说明报告自证不可信，passed/delivery 一律不放行 ----
    res["ok"] = bool(not errors and not mismatches)
    res["delivery_allowed"] = bool(delivery_computed and not mismatches)
    res["passed"] = bool(passed_computed and not mismatches)
    res["blocking_count"] = len(blocking_ids)
    res["blocking_issue_count"] = len(blocking_ids)  # 与 claimed 字段同名，便于直接回填
    res["blocking"] = blocking_ids  # 与 blocking_issue_ids 同一对象：render.py 读 blocking
    res["errors"] = [e["code"] for e in errors]
    res["mismatches"] = [m["code"] for m in mismatches]
    res["warnings"] = [w["code"] for w in warnings]
    # ---- 5) 硬闸门 vs 质量分分层（只增字段；旧 passed/weighted_score 口径不变）----
    res["hard_gates"] = {
        "ok": res["ok"],
        "errors": list(res["errors"]),
        "mismatches": list(res["mismatches"]),
        "blocking": list(blocking_ids),
        "blocking_issue_count": len(blocking_ids),
        "unverified_dimensions": list(res["unverified_dimensions"]),
        "gates_run": {"scored_dimensions": len(res["scored_dimensions"]),
                      "skipped_dimensions": len(res["skipped_dimensions"])},
    }
    res["quality"] = {
        "score": weighted,
        "threshold": PASS_SCORE,
        "passed_by_score": bool(weighted is not None and weighted >= PASS_SCORE),
        "severity_penalty": rc["penalty_total"],
        "penalty_table": rc["table"],
        "root_cause_groups": rc["groups_count"],
        "duplicates": rc["duplicates"],
    }
    return res


# ---------------------------------------------------------------- warning 答复收口
def _coerce_warn_rows(obj):
    """把 warning 清单统一成 list。兼容 precheck/filmcheck 的 --json 输出（含 warnings 键）。"""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        rows = obj.get("warnings")
        if isinstance(rows, list):
            return rows
        rows = obj.get("rows")
        if isinstance(rows, list):
            # rows 里同时有 error/warn：这里只核对 warning，error 不该靠答复放过。
            return [r for r in rows
                    if not isinstance(r, dict) or str(r.get("level") or "warn") == "warn"]
        rows = obj.get("warns")
        if isinstance(rows, list):
            return rows
    raise ValueError('warning 清单应是数组，或 precheck/filmcheck --json 的输出'
                     '（形如 {"warnings": [...]}）')


def _coerce_answer_rows(obj):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict) and isinstance(obj.get("answers"), list):
        return obj["answers"]
    raise ValueError('答复清单应是数组：[{"code","path","status","evidence"}, ...]')


def _verdict_ok(verdict):
    """三档结论 -> 兼容旧调用方的 "ok" 字段。SKIP 的 ok 是 None，不是 False。

    为什么保留这个映射：False 是"判了、不合格"，None 是"没判"。两档混用会让
    "这条没查"在回执里长得跟"不合格"一样（qa_metrics 的同一口径）。
    """
    return {"pass": True, "fail": False, "skip": None}[verdict]


def _warn_meta(warns):
    """从 warning 清单里读出"清单自身"的状态：ok / errors。

    为什么必须读：清单不是一份中立的 warning 目录，它自己是 precheck/filmcheck 的一次
    判定（--json 带 ok/errors）。只数 warnings 数组会留下洗白路径：上游判了失败、但正巧
    0 条 warning，下游就宣布 PASS（实测就是这条）。
    返回 {"ok": True|False|None, "errors": [字符串...], "checks": 0/1}。
    """
    if not isinstance(warns, dict):
        # 裸数组：只有 warning 行，没有"清单自身状态"可读（老口径，按未知处理）。
        return {"ok": None, "errors": [], "checks": 0}
    raw_ok = warns.get("ok")
    ok = raw_ok if isinstance(raw_ok, bool) else None
    errors = []
    raw_errors = warns.get("errors")
    if isinstance(raw_errors, list):
        for row in raw_errors:
            if isinstance(row, dict):
                errors.append("%s@%s: %s" % (row.get("code") or "error",
                                             row.get("path") or "$",
                                             row.get("message") or ""))
            else:
                # 字符串形态的 error 也要留一条（"有错"这个事实不能因为格式不标准就丢）。
                errors.append(str(row))
    elif raw_errors:
        errors.append(str(raw_errors))
    return {"ok": ok, "errors": errors, "checks": 1}


def check_warn_answers(warns, answers):
    """核对每条 warning 是否都被答复：ok 只在"一条不漏且答复合规"时成立。

    warns 每行必须有 code+path（precheck/filmcheck 的 warning 行天然满足）；
    answers 的 status 只收 ACCEPTED_WITH_REASON / REVISED。ACCEPTED_WITH_REASON 必须写
    evidence（接受的理由），否则"接受"只是一句知道了——和没答复没区别。

    判定必须纳入清单自身的 ok/errors（见 _warn_meta）：上游清单已经判失败时，答复再齐
    也不能 PASS。返回三档 ok：True=通过 / False=不通过 / None=没查（清单 0 条 warning，
    没有可答复对象；SKIP 不是 PASS）。调用方请按 verdict（pass/fail/skip）分支，别用
    `if ok:` 两分法（None 会掉进 else 被当成失败）。
    """
    meta = _warn_meta(warns)
    warn_rows = _coerce_warn_rows(warns)
    answer_rows = _coerce_answer_rows(answers)
    source = []
    # 上游清单自己的结论先入账：它是这一层收口的输入前提，不是背景信息。
    if meta["ok"] is False:
        source.append(_finding(
            "WARN_SOURCE_NOT_OK",
            "warning 清单自己判了失败（ok=false）：上游都没过，逐条答复不能把它洗成"
            "通过；先把清单的 error 改掉再重跑"))
    if meta["errors"]:
        source.append(_finding(
            "WARN_SOURCE_ERRORS",
            "warning 清单带了 %d 条 error（%s）：error 不靠答复收口，必须改到清单 0 error"
            % (len(meta["errors"]), "；".join(meta["errors"][:3]))))
    invalid = []
    unanswered = []
    keys = []
    known = set()
    for index, row in enumerate(warn_rows):
        if not isinstance(row, dict):
            invalid.append(_finding("INVALID_WARNING_ROW:%d" % index,
                                    "warning 行必须是对象（含 code+path），收到 %r" % (row,)))
            continue
        code = str(row.get("code") or "").strip()
        path = str(row.get("path") or "").strip()
        if not code or not path:
            invalid.append(_finding("INVALID_WARNING_ROW:%d" % index,
                                    "warning 行缺 code 或 path（%r）：没有身份就无法核对谁答复了它"
                                    % (row,)))
            continue
        key = (code, path)
        if key not in known:
            known.add(key)
            keys.append(key)

    answered = {}
    for index, row in enumerate(answer_rows):
        if not isinstance(row, dict):
            invalid.append(_finding("INVALID_ANSWER:%d" % index,
                                    "答复行必须是对象 {code, path, status, evidence}，收到 %r"
                                    % (row,)))
            continue
        code = str(row.get("code") or "").strip()
        path = str(row.get("path") or "").strip()
        ref = "%s@%s" % (code, path)
        status = row.get("status")
        if status not in ANSWER_STATUSES:
            invalid.append(_finding("INVALID_ANSWER_STATUS:" + ref,
                                    "答复 status=%r 不在 %s 里：接受要写 ACCEPTED_WITH_REASON"
                                    "（并给理由），改了要写 REVISED"
                                    % (status, "/".join(ANSWER_STATUSES))))
            continue
        key = (code, path)
        if key not in known:
            invalid.append(_finding("ORPHAN_ANSWER:" + ref,
                                    "这条答复对应的 warning 不在清单里（code/path 抄错，"
                                    "或引用了别的轮次）：答复会石沉大海"))
            continue
        answered.setdefault(key, []).append(row)
        if status == "ACCEPTED_WITH_REASON" and not _present(row.get("evidence")):
            invalid.append(_finding("MISSING_ANSWER_EVIDENCE:" + ref,
                                    "ACCEPTED_WITH_REASON 没写 evidence：接受一条 warning 必须给"
                                    "可复核的理由（为什么这条风险可接受），否则别接受"))
        if status == "REVISED" and not _present(row.get("evidence")):
            invalid.append(_finding("MISSING_ANSWER_EVIDENCE:" + ref,
                                    "REVISED 没写 evidence：改在哪一版/哪一项要能指出来"
                                    "（如 film.json line 12 / revision 3）"))

    for code, path in keys:
        if (code, path) not in answered:
            unanswered.append(_finding(
                "UNANSWERED_WARNING:%s@%s" % (code, path),
                "warning %s@%s 没有任何答复：warning 不是建议，没人回应就不能算处理完"
                % (code, path)))

    # 三档合成：fail 优先（任何一条不合格就是不合格）；没有 fail 且没有可查对象时才是
    # skip（0 条 warning = 这次没执行核对，不是通过）。
    if source or unanswered or invalid:
        verdict = "fail"
    elif not keys:
        verdict = "skip"
    else:
        verdict = "pass"
    skip_reason = ""
    if verdict == "skip":
        skip_reason = ("warning 清单里 0 条 warning（清单自身 ok=%s）：没有可答复的对象，"
                       "本次答复核对**没执行**——没查不等于通过，别把它当 PASS"
                       % ("-" if meta["ok"] is None else str(meta["ok"]).lower()))
    return {
        "ok": _verdict_ok(verdict),
        "verdict": verdict,
        "skip_reason": skip_reason,
        "source_ok": meta["ok"],
        "source_errors": meta["errors"],
        "source": [row["code"] for row in source],
        "source_details": source,
        "unanswered": [row["code"] for row in unanswered],
        "invalid": [row["code"] for row in invalid],
        "unanswered_details": unanswered,
        "invalid_details": invalid,
        "checked_warnings": len(keys),
        "checked_answers": len(answer_rows),
        "counts": {"warnings": len(keys), "answers": len(answer_rows),
                   "unanswered": len(unanswered), "invalid": len(invalid),
                   "source": len(source)},
    }


# ---------------------------------------------------------------- 文件装配
def _read_json(path, what):
    """读 JSON；读不了（不存在/权限/坏 JSON）抛 ValueError，由 CLI 换成退出码 2。

    "读不了"与"没通过"必须分开：前者是路径/格式问题（照着改路径），后者是作品问题。
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise ValueError("%s读不了（%s）：%s" % (what, exc, path)) from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("%s不是合法 JSON（第 %d 行第 %d 列：%s）：%s"
                         % (what, exc.lineno, exc.colno, exc.msg, path)) from None


def from_files(review_json, warns_json=None, answers_json=None):
    """便捷装配：读文件 -> evaluate / check_warn_answers -> 合并成一个总判定。

    返回 {ok, verdict, checks_run, review, warn_answers}；ok 三档：True = 每一部分都
    真的通过（review 要 passed，warning 收口要 pass）；False = 有部分不通过；
    None = 有部分"没查"（如 warning 清单 0 条 -> skip），没查不等于通过。
    文件读不了抛 ValueError（退出码 2）。
    """
    if warns_json and not answers_json:
        raise ValueError("给了 --warns 却没给 --answers：warning 必须逐条答复，"
                         "只给清单等于没人回应")
    if answers_json and not warns_json:
        raise ValueError("给了 --answers 却没给 --warns：没有 warning 清单，答复无从核对")
    if not review_json and not warns_json:
        raise ValueError("至少给一个动作：--review <json>，或 --warns <json> --answers <json>")

    bundle = {"ok": True, "verdict": "pass", "checks_run": [],
              "review": None, "warn_answers": None,
              "rule_version": RULE_VERSION, "evaluator_version": EVALUATOR_VERSION}
    verdicts = []
    if review_json:
        payload = _read_json(review_json, "评审回执")
        # 允许文件是别的工具包出来的壳：{"review": {...}}，只在没有 dimensions 时拆壳。
        if isinstance(payload, dict) and "dimensions" not in payload \
                and isinstance(payload.get("review"), dict):
            payload = payload["review"]
        result = evaluate(payload)
        bundle["review"] = result
        bundle["checks_run"].append("review")
        verdicts.append("pass" if result["passed"] else "fail")
    if warns_json:
        warns = _read_json(warns_json, "warning 清单")
        answers = _read_json(answers_json, "warning 答复")
        report = check_warn_answers(warns, answers)
        bundle["warn_answers"] = report
        bundle["checks_run"].append("warn_answers")
        verdicts.append(report["verdict"])
    # 总判定合成：任一部分 fail 就是 fail；否则任一部分 skip 就是 skip（没查 != 通过）。
    if "fail" in verdicts:
        bundle["verdict"] = "fail"
    elif "skip" in verdicts:
        bundle["verdict"] = "skip"
    else:
        bundle["verdict"] = "pass"
    bundle["ok"] = _verdict_ok(bundle["verdict"])
    return bundle


# ---------------------------------------------------------------- 输出
def _disp_width(text):
    """终端显示宽度：中文/全角按 2 列算，否则表格一定错位。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in text)


def _pad(text, width):
    text = str(text)
    return text + " " * max(0, width - _disp_width(text))


def _clip(text, width):
    got = str(text).replace("\n", " ").strip()
    if _disp_width(got) <= width:
        return got
    out = ""
    used = 0
    for ch in got:
        step = 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
        if used + step > width - 1:
            break
        out += ch
        used += step
    return out + "…"


def format_report(result):
    """evaluate() 结果 -> 人读表格（评审照这张表逐条改，不靠猜）。"""
    out = ["[reviewscore] 8 维复算（权重固定，null 维度不计入分母）"]
    out.append("  " + _pad("维度", 10) + " " + _pad("权重", 4) + " " + _pad("得分", 6)
               + " " + _pad("加权贡献", 8) + " 证据")
    for row in result.get("dimension_rows") or []:
        score = "—" if row.get("score") is None else ("%g" % row["score"])
        weighted = "—" if row.get("weighted") is None else ("%.1f" % row["weighted"])
        evidence = _clip(row.get("evidence") or "（无）", 34)
        out.append("  " + _pad(row.get("id") or "", 10) + " "
                   + _pad("%.1f" % (row.get("weight") or 0.0), 4) + " "
                   + _pad(score, 6) + " " + _pad(weighted, 8) + " " + evidence)
    scored = result.get("scored_dimensions") or []
    skipped = result.get("skipped_dimensions") or []
    if result.get("weighted_score") is None:
        out.append("  加权总分：不可得（没有任何维度给出分数）")
    else:
        out.append("  加权总分：%.2f / 100（%d/%d 维计分，权重和 %.1f / %.1f）"
                   % (result["weighted_score"], len(scored), len(DIMENSIONS),
                      result.get("scored_weight") or 0.0, result.get("weight_max") or 0.0))
    if skipped:
        out.append("  未评维度（不计入分母，报告须说明原因）："
                   + "、".join("%s(%s)" % (dim, DIMENSION_NAMES.get(dim, dim))
                              for dim in skipped))
    blocking = result.get("blocking_issue_ids") or []
    if blocking:
        out.append("  阻断问题（%d）：%s —— RESOLVED 未 VERIFIED 仍算阻断"
                   % (len(blocking), "、".join(blocking)))
    else:
        out.append("  阻断问题：0")
    if result.get("mismatches"):
        out.append("  自证不一致（passed 已强制 False）：")
        for row in result["mismatch_details"]:
            out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
    if result.get("errors"):
        out.append("  报告错误（%d）：" % len(result["errors"]))
        for row in result["error_details"]:
            out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
    if result.get("warnings"):
        out.append("  提示（不改变判定，但报告应补充说明）：")
        for row in result["warning_details"]:
            out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
    if result.get("root_cause_groups"):
        out.append("  严重度扣分（root_cause 去重后）：%s（表 %s；%d 组 / %d 条）"
                   % (result.get("severity_penalty"), result.get("penalty_table"),
                      len(result["root_cause_groups"]), result.get("issue_count", 0)))
    if result.get("rule_version"):
        out.append("  规则/评估器：%s · %s" % (result.get("rule_version"), result.get("evaluator_version")))

    reasons = []
    if result.get("mismatches"):
        reasons.append("自证不一致")
    if result.get("errors"):
        reasons.append("%d 条报告错误" % len(result["errors"]))
    if blocking:
        reasons.append("%d 个未验证的阻断问题" % len(blocking))
    score = result.get("weighted_score")
    if score is None:
        reasons.append("没有可复算的总分")
    elif score < PASS_SCORE:
        reasons.append("加权 %.2f < %.1f" % (score, PASS_SCORE))
    elif not result.get("delivery_allowed"):
        reasons.append("完整性/自证层面不允许交付")
    tail = ("（" + "；".join(reasons) + "）") if reasons else ""
    out.append("  结论：%s%s" % ("PASS" if result.get("passed") else "FAIL", tail))
    return "\n".join(out)


def format_warn_answers(report):
    """check_warn_answers() 结果 -> 人读清单（三档：PASS / FAIL / SKIP 没查）。"""
    out = ["[reviewscore] warning 答复核对：%d 条 warning / %d 条答复"
           % (report.get("checked_warnings", 0), report.get("checked_answers", 0))]
    verdict = report.get("verdict")
    if verdict == "pass":
        out.append("  结论：PASS（清单自身合格，每条 warning 都有合规答复）")
    elif verdict == "skip":
        out.append("  结论：SKIP（没查）——%s"
                   % (report.get("skip_reason") or "没有可答复对象"))
    else:
        out.append("  结论：FAIL（清单自身失败 / 未答复 / 答复不合规都算没收口）")
    if report.get("source_details"):
        out.append("  上游清单自身不合格（%d）：" % len(report["source_details"]))
        for row in report["source_details"]:
            out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
    if report.get("unanswered"):
        out.append("  未答复（%d）：" % len(report["unanswered"]))
        for row in report["unanswered_details"]:
            out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
    if report.get("invalid"):
        out.append("  答复不合规（%d）：" % len(report["invalid"]))
        for row in report["invalid_details"]:
            out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
    return "\n".join(out)


def format_bundle(bundle):
    """from_files() 结果 -> 完整人读输出（review 与 warning 两段可同时出现）。"""
    out = []
    if bundle.get("review") is not None:
        out.append(format_report(bundle["review"]))
    if bundle.get("warn_answers") is not None:
        out.append(format_warn_answers(bundle["warn_answers"]))
    ran = "、".join(bundle.get("checks_run") or [])
    verdict = bundle.get("verdict") or ("pass" if bundle.get("ok") is True else "fail")
    label = {"pass": "PASS", "fail": "FAIL",
             "skip": "SKIP（没查，不等于通过）"}.get(verdict, "FAIL")
    out.append("[reviewscore] 总判定：%s（执行了：%s）" % (label, ran))
    return "\n".join(out)


# ---------------------------------------------------------------- 入口
def _setup_stdio():
    """输出被重定向时切 UTF-8；真终端保持用户编码（与 stdio_setup.py 同口径）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None or stream.isatty():
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            # 老 Python / 被替换过的流：不致命，保持原样。
            pass


def _selftest():
    """内置回归：10+ 条"真实会发生的错"，纯标准库、不联网、<3 秒。"""
    total = [0, 0]

    def check(name, ok, detail=""):
        total[0] += 1
        if not ok:
            total[1] += 1
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                             ("  -> " + str(detail)) if detail else ""))

    def build(scores=None, evidence=None, issues=None, claimed="auto"):
        """造一份回执；claimed="auto" 时用复算值填，专门测"复核"以外的规则。"""
        dims = {}
        for dim_id in DIMENSION_IDS:
            value = 90.0 if scores is None else scores.get(dim_id, 90.0)
            ev = "证据-%s" % dim_id
            if evidence and dim_id in evidence:
                ev = evidence[dim_id]
            dims[dim_id] = {"score": value, "evidence": ev}
        payload = {"dimensions": dims, "issues": list(issues or [])}
        if claimed == "auto":
            probe = evaluate({"dimensions": dims, "issues": list(issues or []),
                              "claimed": None})
            payload["claimed"] = dict((field, probe[field]) for field in CLAIM_FIELDS)
        elif claimed is not None:
            payload["claimed"] = claimed
        return payload

    # 1) 全维度 90 -> 通过
    res = evaluate(build())
    check("全维度 90 分 -> passed", res["ok"] and res["passed"]
          and res["weighted_score"] == 90.0 and not res["errors"],
          "weighted=%r passed=%r errors=%r" % (res["weighted_score"], res["passed"],
                                               res["errors"]))

    # 2) 缺一维：不拉低分母，但单独列进 skipped
    res = evaluate(build(scores={"subtitle": None}))
    check("缺 subtitle 不拉低总分", res["weighted_score"] == 90.0
          and res["skipped_dimensions"] == ["subtitle"] and res["passed"],
          "weighted=%r skipped=%r" % (res["weighted_score"], res["skipped_dimensions"]))

    # 3) 自填分数与复算不符 -> mismatch + passed 强制 False
    payload = build()
    payload["claimed"]["weighted_score"] = 99.0
    res = evaluate(payload)
    check("自填 99 实为 90 被抓", "REVIEW_SCORE_MISMATCH" in res["mismatches"]
          and res["passed"] is False and res["ok"] is False,
          "mismatches=%r passed=%r" % (res["mismatches"], res["passed"]))

    # 4) blocking issue 未 VERIFIED -> 不放行
    issues = [{"id": "C1", "severity": "CRITICAL", "status": "OPEN",
               "dimension": "visual", "evidence": "第 3 个镜头字压字"}]
    res = evaluate(build(issues=issues))
    check("CRITICAL 未 VERIFIED 不放行", res["blocking_count"] == 1
          and res["blocking_issue_ids"] == ["C1"] and res["passed"] is False
          and res["ok"] is True,  # 报告本身写得对，只是结论不通过
          "blocking=%r passed=%r ok=%r" % (res["blocking_issue_ids"], res["passed"], res["ok"]))

    # 5) CRITICAL 已 VERIFIED -> 可放行
    issues = [{"id": "C1", "severity": "CRITICAL", "status": "VERIFIED",
               "dimension": "visual", "evidence": "第 2 版已重渲并复验",
               "fix_revision": 2}]
    res = evaluate(build(issues=issues))
    check("CRITICAL 已 VERIFIED 可放行", res["blocking_count"] == 0
          and res["passed"] is True and res["ok"] is True,
          "blocking=%r passed=%r errors=%r" % (res["blocking_count"], res["passed"],
                                               res["errors"]))

    # 6) 有分数但无 evidence -> error
    res = evaluate(build(evidence={"story": ""}))
    check("非 null 维度缺 evidence 报错", "MISSING_EVIDENCE:story" in res["errors"]
          and res["passed"] is False and res["ok"] is False,
          "errors=%r" % (res["errors"],))

    # 7) RESOLVED 无 fix_revision -> ISSUE_REPAIR_ARTIFACT_REQUIRED
    issues = [{"id": "M1", "severity": "MAJOR", "status": "RESOLVED",
               "dimension": "audio", "evidence": "已换音源"}]
    res = evaluate(build(issues=issues))
    check("RESOLVED 无 fix_revision 报错",
          "ISSUE_REPAIR_ARTIFACT_REQUIRED:M1" in res["errors"]
          and res["blocking_count"] == 1 and res["passed"] is False,
          "errors=%r blocking=%r" % (res["errors"], res["blocking_issue_ids"]))

    # 8) 非法严重度 -> INVALID_SEVERITY
    issues = [{"id": "X1", "severity": "HIGH", "status": "OPEN",
               "dimension": "pace", "evidence": "节奏拖"}]
    res = evaluate(build(issues=issues))
    check("非法严重度报错", "INVALID_SEVERITY" in res["errors"]
          and res["passed"] is False,
          "errors=%r" % (res["errors"],))

    # 9) 小写 verified 不能伪装成已关闭
    issues = [{"id": "C2", "severity": "CRITICAL", "status": "verified",
               "dimension": "visual", "evidence": "已验"}]
    res = evaluate(build(issues=issues))
    check("小写 verified 不被当成 VERIFIED",
          "INVALID_ISSUE_STATUS:C2" in res["errors"] and res["blocking_count"] == 1,
          "errors=%r blocking=%r" % (res["errors"], res["blocking_issue_ids"]))

    # 10) 全维度 null -> 没有总分，不能算通过
    res = evaluate(build(scores=dict((dim, None) for dim in DIMENSION_IDS)))
    check("全维度 null 不通过",
          res["weighted_score"] is None
          and "REVIEW_NO_SCORED_DIMENSIONS" in res["errors"]
          and res["passed"] is False,
          "weighted=%r errors=%r" % (res["weighted_score"], res["errors"]))

    # 11) claimed 阻断计数不符 -> REVIEW_BLOCKER_COUNT_MISMATCH
    payload = build(issues=[{"id": "M2", "severity": "MAJOR", "status": "OPEN",
                             "dimension": "subtitle", "evidence": "字幕错字"}])
    payload["claimed"]["blocking_issue_count"] = 0
    res = evaluate(payload)
    check("自填阻断计数不符被抓",
          "REVIEW_BLOCKER_COUNT_MISMATCH" in res["mismatches"]
          and res["passed"] is False,
          "mismatches=%r" % (res["mismatches"],))

    # 12) 自填 passed=true 但复算不放行 -> REVIEW_DECISION_MISMATCH
    payload = build(issues=[{"id": "C3", "severity": "CRITICAL", "status": "OPEN",
                             "dimension": "story", "evidence": "结尾缺失"}])
    payload["claimed"]["passed"] = True
    payload["claimed"]["delivery_allowed"] = True
    res = evaluate(payload)
    check("自填 passed=true 与复算不符被抓",
          "REVIEW_DECISION_MISMATCH" in res["mismatches"] and res["passed"] is False,
          "mismatches=%r" % (res["mismatches"],))

    # 13) warning 未答复 -> UNANSWERED_WARNING
    warns = [{"level": "warn", "code": "dark_wipe", "path": "design.visual.transition",
              "message": "暗底 wipe"}]
    report = check_warn_answers(warns, [])
    check("warning 未答复被抓", report["ok"] is False
          and report["unanswered"] ==
          ["UNANSWERED_WARNING:dark_wipe@design.visual.transition"],
          "unanswered=%r" % (report["unanswered"],))

    # 14) warning 全部答复 -> 通过
    answers = [{"code": "dark_wipe", "path": "design.visual.transition",
                "status": "ACCEPTED_WITH_REASON",
                "evidence": "已改 dip，重跑 precheck 0 warning"}]
    report = check_warn_answers({"warnings": warns}, answers)
    check("warning 全部答复通过", report["ok"] is True
          and report["checked_warnings"] == 1,
          "unanswered=%r invalid=%r" % (report["unanswered"],
                                        report["invalid"]))

    # 15) ACCEPTED_WITH_REASON 没理由 -> 不合规
    answers = [{"code": "dark_wipe", "path": "design.visual.transition",
                "status": "ACCEPTED_WITH_REASON", "evidence": ""}]
    report = check_warn_answers(warns, answers)
    check("接受 warning 却不给理由被抓",
          report["ok"] is False
          and "MISSING_ANSWER_EVIDENCE:dark_wipe@design.visual.transition"
          in report["invalid"],
          "invalid=%r" % (report["invalid"],))

    # 16) 答复状态非法 -> 不合规
    answers = [{"code": "dark_wipe", "path": "design.visual.transition",
                "status": "DONE", "evidence": "x"}]
    report = check_warn_answers(warns, answers)
    check("非法答复状态被抓", report["ok"] is False
          and "INVALID_ANSWER_STATUS:dark_wipe@design.visual.transition"
          in report["invalid"],
          "invalid=%r" % (report["invalid"],))

    # 17) from_files 端到端（临时目录读写，不联网）
    import os
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="reviewscore-selftest-")
    try:
        review_path = os.path.join(tmp, "review.json")
        warns_path = os.path.join(tmp, "precheck.json")
        answers_path = os.path.join(tmp, "answers.json")
        payload = build()
        with open(review_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        # 清单自身必须 ok=true、且没有 error，才谈"逐条答复"；ok=false 的清单在这里
        # 会走 WARN_SOURCE_NOT_OK 直接判失败（V1 回归用另一条用例单独钉）。
        with open(warns_path, "w", encoding="utf-8") as handle:
            json.dump({"ok": True, "errors": [], "warnings": warns}, handle,
                      ensure_ascii=False)
        with open(answers_path, "w", encoding="utf-8") as handle:
            json.dump([{"code": "dark_wipe", "path": "design.visual.transition",
                        "status": "REVISED",
                        "evidence": "design.visual.transition 已改 dip"}],
                      handle, ensure_ascii=False)
        bundle = from_files(review_path, warns_path, answers_path)
        check("from_files 装配 review+warns 通过",
              bundle["ok"] is True
              and bundle["checks_run"] == ["review", "warn_answers"],
              "ok=%r checks=%r" % (bundle["ok"], bundle["checks_run"]))
        bad_path = os.path.join(tmp, "broken.json")
        with open(bad_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        try:
            from_files(bad_path)
        except ValueError as exc:
            check("坏 JSON 报输入不合法（退出码 2 口径）", "不是合法 JSON" in str(exc),
                  "异常信息=%r" % (str(exc),))
        else:
            check("坏 JSON 报输入不合法（退出码 2 口径）", False, "没有抛 ValueError")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 18) 清单自己判失败 + 0 条 warning：不得 PASS（V1 实测的洗白路径）
    report = check_warn_answers({"ok": False, "errors": ["x"], "warnings": []}, [])
    check("清单 ok=false 时 0 warning 也不得 PASS",
          report["verdict"] == "fail" and report["ok"] is False
          and "WARN_SOURCE_NOT_OK" in report["source"],
          "verdict=%r source=%r" % (report["verdict"], report["source"]))

    # 19) 清单 0 条 warning：没有可答复对象 -> SKIP，不是 PASS
    report = check_warn_answers({"ok": True, "errors": [], "warnings": []}, [])
    check("清单 0 条 warning 记 SKIP（没查 != 通过）",
          report["verdict"] == "skip" and report["ok"] is None,
          "verdict=%r ok=%r" % (report["verdict"], report["ok"]))

    print("  ---")
    failed = total[1]
    print("PASS %d / FAIL %d（共 %d 条）" % (total[0] - failed, failed, total[0]))
    return 0 if failed == 0 else 1


def main(argv=None):
    _setup_stdio()
    parser = argparse.ArgumentParser(
        prog="reviewscore.py",
        description="独立评审复算：维度加权总分 / 阻断问题 / 自证一致性 / warning 答复完整性"
                    "（纯标准库）",
        epilog="退出码：0 通过 / 1 不通过 / 2 输入不合法或没查（SKIP）",
    )
    parser.add_argument("--review", metavar="JSON",
                        help="评审回执（dimensions / issues / claimed）")
    parser.add_argument("--warns", metavar="JSON",
                        help="precheck/filmcheck --json 的输出，或 warning 数组")
    parser.add_argument("--answers", metavar="JSON",
                        help="warning 答复数组（每条 {code,path,status,evidence}）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="机读输出")
    parser.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网）")
    args = parser.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.review and not args.warns:
        parser.error("至少给一个动作：--review <json> / --warns <json> --answers <json> / --selftest")
    try:
        bundle = from_files(args.review, args.warns, args.answers)
    except (OSError, ValueError) as exc:
        print("[reviewscore] 输入不合法：%s" % exc, file=sys.stderr)
        return 2
    if args.as_json:
        print(json.dumps(bundle, ensure_ascii=False, indent=1))
    else:
        print(format_bundle(bundle))
    # 三档退出码：0 通过 / 1 不通过 / 2 没查（与 qa_metrics 同口径；2 不是 0，别当通过）。
    if bundle["ok"] is True:
        return 0
    if bundle["ok"] is False:
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
