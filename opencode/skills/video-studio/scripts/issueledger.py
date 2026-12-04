# -*- coding: utf-8 -*-
"""issueledger.py — 问题级生命周期台账：让"这轮没被提到的 CRITICAL"留下痕迹。

为什么需要它
------------
gates.py 只管**闸级**（G1..G16 这轮是 pass/fail/skipped），不记单个问题；于是最典型
的失效是：上一轮评审发现 CRITICAL「第 3 镜字压字」，这一轮评审简报里没再提它——
可能是修好了，也可能是评审漏看了。报告上"本轮 0 个 CRITICAL"，片子就这么放行了。
问题不会因为没人提就消失，只会因为没人记而消失。

本模块把每个问题当成一条有生命周期的记录（OPEN -> IN_PROGRESS -> RESOLVED ->
VERIFIED，或 WONT_FIX），每轮用 carry_forward 复算：
  * 上轮 severity ∈ {CRITICAL, MAJOR} 且未 VERIFIED/WONT_FIX 的问题，本轮**必须出现**
    （UNRESOLVED_ISSUE_OMITTED:<id>）；
  * 标 RESOLVED 必须 owner_stage 的 revision 变了（ISSUE_REPAIR_ARTIFACT_REQUIRED:<id>）
    ——"修好了"要有可指的产物版本；
  * 标 VERIFIED 必须上轮已是 RESOLVED 且 revision 一致（VERIFY_BEFORE_FIX:<id>）
    ——没修先验是假验收，修完又改也证明不了验的是修后那一版；
  * 严重度不可降级（SEVERITY_DOWNGRADE:<id>）：把 CRITICAL 改成 MINOR 不是修复；
  * 责任角色不可变（OWNER_CHANGED:<id>）：换人不等于换问题。

台账文件（JSON，与 reviewscore.py 的"问题"概念同名同义）
--------------------------------------------------------
    {"version": 1,
     "issues": [{"id", "severity", "status", "owner_stage", "revision",
                 "opened_round", "last_seen_round", "evidence", "closed_by"}]}

status ∈ OPEN / IN_PROGRESS / RESOLVED / VERIFIED / WONT_FIX。

用法
----
    python issueledger.py --ledger work/issues.json --summary
    python issueledger.py --ledger work/issues.json --current work/current-issues.json \
        --round 4 --revisions '{"script": 3}' --write work/issues.json
    python issueledger.py --ledger work/issues.json --current work/current-issues.json \
        --round 4 --revisions '{"script": 3}' --json
    python issueledger.py --selftest

current 文件是数组，元素可以是 id 字符串（老问题"还在跟"），也可以是对象行
（带 status/severity/owner_stage 等更新；**新问题只能用对象行登记**，否则没有严重度
和责任角色可记）。

三档语义：PASS = 这一轮真的核对了且 0 违规；FAIL = 有违规（台账**不写回**，把违规
台账写盘等于把问题洗掉）；输入不合法（坏 JSON/缺字段）是退出码 2，不是"没通过"。
退出码：0 无违规 / 1 有违规 / 2 输入不合法。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

LEDGER_VERSION = 1

SEVERITIES = ("CRITICAL", "MAJOR", "MINOR")
SEVERITY_RANK = {"CRITICAL": 3, "MAJOR": 2, "MINOR": 1}
BLOCKING_SEVERITIES = ("CRITICAL", "MAJOR")
STATUSES = ("OPEN", "IN_PROGRESS", "RESOLVED", "VERIFIED", "WONT_FIX")
OPEN_STATUSES = ("OPEN", "IN_PROGRESS")
CLOSED_STATUSES = ("VERIFIED", "WONT_FIX")

ISSUE_FIELDS = ("id", "severity", "status", "owner_stage", "revision",
                "opened_round", "last_seen_round", "evidence", "closed_by")


# ---------------------------------------------------------------- 小工具
def _violation(code, issue_id, message):
    """一条违规。code 带问题后缀（如 UNRESOLVED_ISSUE_OMITTED:C1），照着码就能定位。"""
    return {"code": "%s:%s" % (code, issue_id) if issue_id else code,
            "kind": code, "issue_id": issue_id, "message": message}


def _new_issue_row():
    """空行骨架。缺字段用中性默认（不猜严重度/状态），非法值由 carry_forward 报违规。"""
    return {"id": "", "severity": "", "status": "", "owner_stage": "", "revision": None,
            "opened_round": None, "last_seen_round": None, "evidence": "", "closed_by": ""}


def _same_revision(left, right):
    """revision 是否一致。JSON 往返可能把 2 变成 "2"，按字符串再比一次（数字 vs 文本仍算同一版）。"""
    if left == right:
        return True
    if left is None or right is None:
        return False
    return str(left).strip() == str(right).strip()


def _coerce_round_no(value):
    """本轮轮次：>=1 的整数（"3" 可以，3.7 不行）。"""
    if value is None or isinstance(value, bool):
        raise ValueError("轮次必须是 >=1 的整数，收到 %r" % (value,))
    if isinstance(value, float) and value != int(value):
        raise ValueError("轮次必须是整数，收到 %r" % (value,))
    try:
        got = int(value)
    except (TypeError, ValueError):
        raise ValueError("轮次必须是 >=1 的整数，收到 %r" % (value,)) from None
    if got < 1:
        raise ValueError("轮次必须 >=1（第 1 轮是第一次评审），收到 %r" % (value,))
    return got


def _coerce_round_field(value, where):
    """台账行里的轮次字段：整数或 null（允许旧台账没写）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("%s 必须是整数轮次或 null，收到 %r" % (where, value))
    if isinstance(value, float) and value != int(value):
        raise ValueError("%s 必须是整数轮次，收到 %r" % (where, value))
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是整数轮次或 null，收到 %r" % (where, value)) from None


def _coerce_ledger(data):
    """把任意 JSON 洗成合法台账骨架；结构不对就抛 ValueError（不返回半个台账）。

    只管**结构**（顶层对象 / version / issues 数组 / id 唯一）。严重度、状态是否合法
    属于"业务判定"，由 carry_forward 逐条报违规——这里先静默放过，是为了让一份坏台账
    能被完整报告出来，而不是读一半就崩。
    """
    if not isinstance(data, dict):
        raise ValueError('台账顶层必须是对象 {"version": 1, "issues": [...]}，收到 %s'
                         % type(data).__name__)
    if data.get("version") != LEDGER_VERSION:
        raise ValueError('台账 version 必须是 %d，收到 %r（旧版台账先迁移，不能当新版直接读）'
                         % (LEDGER_VERSION, data.get("version")))
    issues = data.get("issues")
    if not isinstance(issues, list):
        raise ValueError('台账缺 "issues" 数组（没有问题时写 []，不要省略）')
    rows = []
    seen = set()
    for index, raw in enumerate(issues):
        if not isinstance(raw, dict):
            raise ValueError("issues[%d] 必须是对象，收到 %r" % (index, raw))
        issue_id = str(raw.get("id") or "").strip()
        if not issue_id:
            raise ValueError("issues[%d] 缺 id：台账靠 id 跨轮次追踪，不能匿名" % index)
        if issue_id in seen:
            raise ValueError("台账里 id %s 重复：carry_forward 无法判断哪条才是真的"
                             % issue_id)
        seen.add(issue_id)
        row = _new_issue_row()
        row["id"] = issue_id
        for field in ISSUE_FIELDS:
            if field == "id" or field not in raw:
                continue
            value = raw[field]
            if field in ("opened_round", "last_seen_round"):
                value = _coerce_round_field(value, "id=%s 的 %s" % (issue_id, field))
            row[field] = value
        rows.append(row)
    return {"version": LEDGER_VERSION, "issues": rows}


def _validate_for_write(ledger):
    """写盘前校验：写坏数据比读坏数据更糟（下一轮会把它当真源）。"""
    data = _coerce_ledger(ledger)
    for row in data["issues"]:
        if row["severity"] not in SEVERITIES:
            raise ValueError("id=%s 的 severity=%r 不在 %s 里，拒绝写入"
                             % (row["id"], row["severity"], "/".join(SEVERITIES)))
        if row["status"] not in STATUSES:
            raise ValueError("id=%s 的 status=%r 不在 %s 里，拒绝写入"
                             % (row["id"], row["status"], "/".join(STATUSES)))
        if not str(row["owner_stage"] or "").strip():
            raise ValueError("id=%s 缺 owner_stage：没有责任角色，下一轮无法判断该找谁"
                             % row["id"])
    return data


def _coerce_current(items):
    """本轮问题清单 -> {id: 覆盖字段 dict 或 None} + 出现顺序。

    字符串 id = "老问题还在跟"；对象行 = 带更新（或新问题登记）。
    """
    if not isinstance(items, list):
        raise ValueError('本轮问题清单必须是数组：["I-1", {"id": "I-2", ...}]')
    current = {}
    order = []
    for index, item in enumerate(items):
        if isinstance(item, dict):
            issue_id = str(item.get("id") or "").strip()
            overrides = dict(item)
        elif isinstance(item, str):
            issue_id = item.strip()
            overrides = None
        else:
            raise ValueError("本轮问题清单第 %d 项必须是 id 字符串或对象行，收到 %r"
                             % (index, item))
        if not issue_id:
            raise ValueError("本轮问题清单第 %d 项缺 id" % index)
        if issue_id in current:
            raise ValueError("本轮问题清单里 id %s 出现多次（合并成一条再传）：重复会让"
                             "carry_forward 无法判断哪条是最终状态" % issue_id)
        current[issue_id] = overrides
        order.append(issue_id)
    return current, order


def _coerce_revisions(value):
    """本轮各阶段 revision：{"script": 3, "visual": 2}；null 值当没给。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('--revisions 必须是对象，如 {"script": 3}，收到 %r' % (value,))
    out = {}
    for stage, revision in value.items():
        if revision is None:
            continue
        out[str(stage).strip()] = revision
    return out


def _revision_value(overrides, owner_stage, revisions):
    """RESOLVED/VERIFIED 需要的"当前工件版本"。优先 current 行自填 revision，其次 stage_revisions。"""
    if isinstance(overrides, dict) and overrides.get("revision") is not None:
        return overrides.get("revision"), "current 行的 revision"
    if owner_stage and owner_stage in revisions:
        return revisions[owner_stage], "stage_revisions[%s]" % owner_stage
    return None, ""


# ---------------------------------------------------------------- 读写
def load(path):
    """读台账并做结构校验。坏 JSON / 坏结构一律 ValueError（退出码 2），不静默降级。"""
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise ValueError("台账读不了（%s）：%s" % (exc, path)) from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("台账不是合法 JSON（第 %d 行第 %d 列：%s）：%s"
                         % (exc.lineno, exc.colno, exc.msg, path)) from None
    return _coerce_ledger(data)


def save(path, ledger):
    """原子写台账：同目录 .tmp -> os.replace。

    为什么必须原子：台账是跨轮次唯一真源。写到一半被 Ctrl-C / 磁盘满，下一轮要么读到
    截断 JSON（直接报错，这轮报废），要么读到"少了半条 CRITICAL"的旧内容——后者更糟：
    它看起来合法，问题却从台账里蒸发了。os.replace 在同一文件系统上原子生效。
    """
    data = _validate_for_write(ledger)
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return target


# ---------------------------------------------------------------- 复算
def carry_forward(prev, current_issue_ids, round_no, stage_revisions):
    """上一轮台账 + 本轮问题清单 -> 新台账 + 违规清单。

    返回 {"ok": bool, "ledger": {...}, "violations": [{code, kind, issue_id, message}]}。
    ok=False 时**不要**把 ledger 写回（把违规台账写盘等于把问题洗掉）；调用方可先打印
    violations 逐条修，或只把 ledger 当预览。
    """
    ledger = _coerce_ledger(prev)
    current_round = _coerce_round_no(round_no)
    revisions = _coerce_revisions(stage_revisions)
    current, current_order = _coerce_current(current_issue_ids)

    violations = []
    prev_rows = ledger["issues"]
    prev_by_id = dict((row["id"], row) for row in prev_rows)
    out_rows = []
    handled = set()

    # ---- 1) 逐条复算上一轮的问题 ----
    for prev_row in prev_rows:
        issue_id = prev_row["id"]
        prev_status = prev_row.get("status")
        prev_severity = prev_row.get("severity")
        severity_ok = prev_severity in SEVERITIES
        status_ok = prev_status in STATUSES
        if not severity_ok:
            violations.append(_violation(
                "INVALID_SEVERITY", issue_id,
                "上轮 severity=%r 不在 %s 里：无法判断它是不是阻断问题（先修台账）"
                % (prev_severity, "/".join(SEVERITIES))))
        if not status_ok:
            violations.append(_violation(
                "INVALID_STATUS", issue_id,
                "上轮 status=%r 不在 %s 里：无法判断关没关（先修台账）"
                % (prev_status, "/".join(STATUSES))))

        # 上轮未闭合的阻断问题，本轮必须出现（"这轮没提"不等于"问题没了"）
        blocking = severity_ok and prev_severity in BLOCKING_SEVERITIES
        closed = prev_status in CLOSED_STATUSES
        appears = issue_id in current
        if blocking and not closed and not appears:
            violations.append(_violation(
                "UNRESOLVED_ISSUE_OMITTED", issue_id,
                "%s 问题 %s 上轮状态 %s，本轮问题清单里没有它：要么登记它这轮的处理"
                "（OPEN/RESOLVED/VERIFIED），要么写 WONT_FIX 并给理由——不能靠不提它来关掉"
                % (prev_severity, issue_id, prev_status)))

        new_row = dict(prev_row)
        overrides = current.get(issue_id)
        if appears:
            handled.add(issue_id)
            new_row["last_seen_round"] = current_round
        if isinstance(overrides, dict):
            new_row = _apply_overrides(new_row, overrides, revisions, violations)
        out_rows.append(new_row)

    # ---- 2) 本轮出现的新 id ----
    for issue_id in current_order:
        if issue_id in prev_by_id:
            continue
        overrides = current[issue_id]
        if overrides is None:
            violations.append(_violation(
                "UNKNOWN_ISSUE_ID", issue_id,
                "台账里没有 %s，本轮只给了裸 id：新问题必须用对象行登记"
                '（{"id": "%s", "severity": ..., "owner_stage": ...}），'
                "否则没有严重度与责任角色可记" % (issue_id, issue_id)))
            continue
        new_row = _register_new_issue(issue_id, overrides, current_round,
                                      revisions, violations)
        out_rows.append(new_row)

    result_ledger = {"version": LEDGER_VERSION, "issues": out_rows}
    return {"ok": not violations, "ledger": result_ledger,
            "violations": [row["code"] for row in violations],
            "violation_details": violations}


def _apply_overrides(row, overrides, revisions, violations):
    """把本轮对老问题的更新合并进行（同时做规则检查）。"""
    issue_id = row["id"]
    new_row = dict(row)
    prev_status = row.get("status")
    prev_severity = row.get("severity")
    owner = str(row.get("owner_stage") or "").strip()

    # 严重度：不可降级（升级可以——问题变严重时必须说出来）
    if overrides.get("severity") is not None:
        severity = overrides["severity"]
        if severity not in SEVERITIES:
            violations.append(_violation(
                "INVALID_SEVERITY", issue_id,
                "本轮 severity=%r 不在 %s 里（大小写也要对）"
                % (severity, "/".join(SEVERITIES))))
        elif rank(severity) < rank(prev_severity):
            violations.append(_violation(
                "SEVERITY_DOWNGRADE", issue_id,
                "严重度从 %s 降到 %s：降级不是修复。真觉得定错了，先改台账历史并说明依据"
                % (prev_severity, severity)))
        else:
            new_row["severity"] = severity

    # 责任角色：不可变（换人不等于换问题）
    if overrides.get("owner_stage") is not None:
        new_owner = str(overrides["owner_stage"]).strip()
        if new_owner and owner and new_owner != owner:
            violations.append(_violation(
                "OWNER_CHANGED", issue_id,
                "责任角色从 %r 变成 %r：问题归属不可转移。确实是新问题就新开一条"
                % (owner, new_owner)))
        elif new_owner:
            new_row["owner_stage"] = new_owner

    if overrides.get("evidence") is not None:
        new_row["evidence"] = overrides["evidence"]
    if overrides.get("closed_by") is not None:
        new_row["closed_by"] = overrides["closed_by"]

    # 状态迁移：RESOLVED 要有"修过的版本"，VERIFIED 要有"上轮 RESOLVED + 同一版本"
    status = overrides.get("status")
    if status is not None:
        if status not in STATUSES:
            violations.append(_violation(
                "INVALID_STATUS", issue_id,
                "本轮 status=%r 不在 %s 里（全大写）" % (status, "/".join(STATUSES))))
        elif status == prev_status:
            pass  # 状态没变：只更新 last_seen_round（重复确认不要求再修一次）
        elif status == "RESOLVED":
            revision, source = _revision_value(overrides, owner, revisions)
            if revision is None:
                violations.append(_violation(
                    "ISSUE_REPAIR_ARTIFACT_REQUIRED", issue_id,
                    "标 RESOLVED 但拿不到 %s 的 revision：current 行写 revision，或 "
                    "--revisions 里给 owner_stage 的版本，才能证明它是在哪一版修好的"
                    % (owner or "<owner_stage>")))
            elif _same_revision(revision, row.get("revision")):
                violations.append(_violation(
                    "ISSUE_REPAIR_ARTIFACT_REQUIRED", issue_id,
                    "标 RESOLVED 但 %s 仍是 %r（与台账记录一致）：这一版没有修过它，"
                    "请让 owner_stage 产出新 revision 再标 RESOLVED"
                    % (source or "revision", revision)))
            else:
                new_row["revision"] = revision
                new_row["status"] = "RESOLVED"
        elif status == "VERIFIED":
            if prev_status == "VERIFIED":
                pass  # 幂等
            elif prev_status != "RESOLVED":
                violations.append(_violation(
                    "VERIFY_BEFORE_FIX", issue_id,
                    "上轮状态是 %r，不是 RESOLVED：没修先验是假验收。先标 RESOLVED 并给"
                    "修复版本，下一轮再 VERIFIED" % (prev_status,)))
            else:
                revision, source = _revision_value(overrides, owner, revisions)
                if revision is None:
                    violations.append(_violation(
                        "VERIFY_BEFORE_FIX", issue_id,
                        "没有 revision 证据（current 行写 revision，或 --revisions 给 "
                        "owner_stage 的版本），无法证明验的就是修后那一版"))
                elif not _same_revision(revision, row.get("revision")):
                    violations.append(_violation(
                        "VERIFY_BEFORE_FIX", issue_id,
                        "修复版本是 %r，当前是 %r（%s）：验的不是修后那一版，先重新验"
                        % (row.get("revision"), revision, source or "revision")))
                else:
                    new_row["status"] = "VERIFIED"
        else:
            new_row["status"] = status
    return new_row


def _register_new_issue(issue_id, overrides, current_round, revisions, violations):
    """本轮新出现的问题：必须有 severity 与 owner_stage，才建得出一条可追踪的记录。"""
    new_row = _new_issue_row()
    new_row["id"] = issue_id
    severity = overrides.get("severity")
    owner = str(overrides.get("owner_stage") or "").strip()
    status = overrides.get("status") or "OPEN"
    if severity not in SEVERITIES:
        violations.append(_violation(
            "INVALID_SEVERITY", issue_id,
            "新问题的 severity=%r 不在 %s 里（新问题必须写严重度）"
            % (severity, "/".join(SEVERITIES))))
    if not owner:
        violations.append(_violation(
            "NEW_ISSUE_INCOMPLETE", issue_id,
            "新问题缺 owner_stage：没有责任角色，下一轮不知道该找谁修"))
    if status not in STATUSES:
        violations.append(_violation(
            "INVALID_STATUS", issue_id,
            "新问题的 status=%r 不在 %s 里" % (status, "/".join(STATUSES))))
    new_row["severity"] = severity if severity in SEVERITIES else ""
    new_row["owner_stage"] = owner
    new_row["status"] = status if status in STATUSES else "OPEN"
    new_row["opened_round"] = current_round
    new_row["last_seen_round"] = current_round
    if overrides.get("revision") is not None:
        new_row["revision"] = overrides["revision"]
    if overrides.get("evidence") is not None:
        new_row["evidence"] = overrides["evidence"]
    if overrides.get("closed_by") is not None:
        new_row["closed_by"] = overrides["closed_by"]

    if new_row["status"] == "VERIFIED":
        violations.append(_violation(
            "VERIFY_BEFORE_FIX", issue_id,
            "台账里第一次出现就标 VERIFIED：没有上轮的 RESOLVED 记录，验的是什么无从谈起"))
    elif new_row["status"] == "RESOLVED":
        revision, source = _revision_value(overrides, owner, revisions)
        if revision is None:
            violations.append(_violation(
                "ISSUE_REPAIR_ARTIFACT_REQUIRED", issue_id,
                "新问题本轮就标 RESOLVED 却没给 %s 的 revision：修没修无从证明"
                % (owner or "<owner_stage>")))
        else:
            new_row["revision"] = revision
    return new_row


def rank(severity):
    """严重度等级（未知返回 0，调用方应先用 SEVERITIES 校验）。"""
    return SEVERITY_RANK.get(severity, 0)


def summary(ledger):
    """台账摘要：未闭合阻断问题数 / 已修数 / 已验数 / 最早未闭合问题来自第几轮。"""
    data = _coerce_ledger(ledger)
    open_critical = 0
    open_major = 0
    resolved = 0
    verified = 0
    oldest = None
    for row in data["issues"]:
        status = row.get("status")
        severity = row.get("severity")
        if status == "RESOLVED":
            resolved += 1
        elif status == "VERIFIED":
            verified += 1
        # RESOLVED 未 VERIFIED 仍算"未闭合"（与 reviewscore 的阻断口径一致）；
        # WONT_FIX 是有理由的关闭，不算未闭合。
        if status in OPEN_STATUSES or status == "RESOLVED":
            if severity == "CRITICAL":
                open_critical += 1
            elif severity == "MAJOR":
                open_major += 1
            opened = row.get("opened_round")
            if isinstance(opened, int) and (oldest is None or opened < oldest):
                oldest = opened
    return {"total": len(data["issues"]), "open_critical": open_critical,
            "open_major": open_major, "resolved": resolved, "verified": verified,
            "oldest_open_round": oldest}


# ---------------------------------------------------------------- 输出
def format_summary(data, prefix="[issueledger] "):
    oldest = data.get("oldest_open_round")
    return (prefix + "台账摘要：%d 条问题（open CRITICAL %d / open MAJOR %d / "
            "RESOLVED %d / VERIFIED %d）；最早未闭合问题来自第 %s 轮"
            % (data.get("total", 0), data.get("open_critical", 0),
               data.get("open_major", 0), data.get("resolved", 0),
               data.get("verified", 0), oldest if oldest is not None else "—"))


def format_round(result, round_no):
    data = summary(result["ledger"])
    out = ["[issueledger] 第 %d 轮复算：%s"
           % (round_no, format_summary(data, prefix=""))]
    if result.get("ok"):
        out.append("  结论：PASS（0 违规：未闭合的阻断问题都在清单里，修复/验收都有版本凭据）")
        return "\n".join(out)
    out.append("  结论：FAIL（%d 条违规，逐条修完再写回台账）：" % len(result["violations"]))
    for row in result["violation_details"]:
        out.append("    - [%s] %s" % (row.get("code"), row.get("message")))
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
            pass


def _read_json(path, what):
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


def _parse_revisions_arg(text):
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError('--revisions 不是合法 JSON（第 %d 行第 %d 列：%s）：%r'
                         % (exc.lineno, exc.colno, exc.msg, text)) from None
    return _coerce_revisions(value)


def main(argv=None):
    _setup_stdio()
    parser = argparse.ArgumentParser(
        prog="issueledger.py",
        description="问题级生命周期台账：carry_forward 复算 / 摘要 / 原子读写（纯标准库）",
        epilog="退出码：0 无违规 / 1 有违规 / 2 输入不合法",
    )
    parser.add_argument("--ledger", metavar="JSON", help="台账文件")
    parser.add_argument("--current", metavar="JSON", help="本轮问题清单（id 数组或对象行数组）")
    parser.add_argument("--round", metavar="N", type=int, help="本轮轮次（从 1 开始）")
    parser.add_argument("--revisions", metavar="JSON",
                        help='本轮各阶段 revision，如 {"script": 3}')
    parser.add_argument("--summary", action="store_true", help="只打印台账摘要")
    parser.add_argument("--write", metavar="JSON",
                        help="carry_forward 后把台账原子写回该路径（只有 0 违规才写）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="机读输出")
    parser.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网）")
    args = parser.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.ledger:
        parser.error("--ledger <json> 必填（--selftest 除外）")

    try:
        ledger = load(args.ledger)
    except (OSError, ValueError) as exc:
        print("[issueledger] 输入不合法：%s" % exc, file=sys.stderr)
        return 2

    if args.summary:
        if args.current or args.round is not None or args.revisions or args.write:
            parser.error("--summary 只读，不能和 --current / --round / --revisions / --write 混用")
        data = summary(ledger)
        if args.as_json:
            print(json.dumps(data, ensure_ascii=False, indent=1))
        else:
            print(format_summary(data))
        return 0

    if not args.current or args.round is None:
        parser.error("复算台账需要 --current <ids.json> 与 --round N（只摘要用 --summary）")
    try:
        current = _read_json(args.current, "本轮问题清单")
        revisions = _parse_revisions_arg(args.revisions)
        result = carry_forward(ledger, current, args.round, revisions)
    except (OSError, ValueError) as exc:
        print("[issueledger] 输入不合法：%s" % exc, file=sys.stderr)
        return 2

    written = ""
    if args.write and result["ok"]:
        try:
            written = save(args.write, result["ledger"])
        except (OSError, ValueError) as exc:
            print("[issueledger] 台账写不回去：%s" % exc, file=sys.stderr)
            return 2

    if args.as_json:
        payload = {"ok": result["ok"], "violations": result["violations"],
                   "violation_details": result["violation_details"],
                   "ledger": result["ledger"], "summary": summary(result["ledger"])}
        if written:
            payload["written"] = written
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        print(format_round(result, args.round))
        if args.write:
            if written:
                print("  台账已原子写回：%s" % written)
            else:
                print("  有违规，**没有**写回台账（把违规台账写盘等于把问题洗掉）")
    return 0 if result["ok"] else 1


def _selftest():
    """内置回归：覆盖每条断言 + 原子写 + 损坏 JSON，纯标准库、不联网、<3 秒。"""
    total = [0, 0]

    def check(name, ok, detail=""):
        total[0] += 1
        if not ok:
            total[1] += 1
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                             ("  -> " + str(detail)) if detail else ""))

    def row(issue_id, severity="CRITICAL", status="OPEN", owner="script",
            revision=1, opened=1, seen=1):
        return {"id": issue_id, "severity": severity, "status": status,
                "owner_stage": owner, "revision": revision,
                "opened_round": opened, "last_seen_round": seen,
                "evidence": "证据-%s" % issue_id, "closed_by": ""}

    def ledger(*rows):
        return {"version": 1, "issues": list(rows)}

    def codes(result):
        return list(result["violations"])

    # 1) 上轮 CRITICAL 未闭合，本轮没提到 -> UNRESOLVED_ISSUE_OMITTED
    result = carry_forward(ledger(row("C1")), [], 2, {"script": 1})
    check("上轮 CRITICAL 本轮没提被抓",
          result["ok"] is False and "UNRESOLVED_ISSUE_OMITTED:C1" in codes(result),
          "violations=%r" % (codes(result),))

    # 2) MINOR 没提不强制（只强制阻断级）
    result = carry_forward(ledger(row("m1", severity="MINOR")), [], 2, {"script": 1})
    check("MINOR 没提不报违规", result["ok"] is True and codes(result) == [],
          "violations=%r" % (codes(result),))

    # 3) RESOLVED 但 revision 没变 -> ISSUE_REPAIR_ARTIFACT_REQUIRED
    result = carry_forward(ledger(row("C1")),
                           [{"id": "C1", "status": "RESOLVED"}], 2, {"script": 1})
    check("标 RESOLVED 但 revision 没变被抓",
          "ISSUE_REPAIR_ARTIFACT_REQUIRED:C1" in codes(result)
          and result["ok"] is False,
          "violations=%r" % (codes(result),))

    # 4) RESOLVED 且 revision 变了 -> 通过，台账记录修复版本
    result = carry_forward(ledger(row("C1")),
                           [{"id": "C1", "status": "RESOLVED"}], 2, {"script": 2})
    fixed = result["ledger"]["issues"][0]
    check("revision 变了可标 RESOLVED",
          result["ok"] is True and fixed["status"] == "RESOLVED"
          and fixed["revision"] == 2 and fixed["last_seen_round"] == 2,
          "status=%r revision=%r last_seen=%r" % (fixed["status"], fixed["revision"],
                                                  fixed["last_seen_round"]))

    # 5) 上轮 OPEN 直接 VERIFIED -> VERIFY_BEFORE_FIX
    result = carry_forward(ledger(row("C1")),
                           [{"id": "C1", "status": "VERIFIED"}], 2, {"script": 2})
    check("没 RESOLVED 直接 VERIFIED 被抓",
          "VERIFY_BEFORE_FIX:C1" in codes(result),
          "violations=%r" % (codes(result),))

    # 6) 上轮 RESOLVED，但本轮 revision 又变了 -> 验的不是修后那一版
    result = carry_forward(ledger(row("C1", status="RESOLVED", revision=2)),
                           [{"id": "C1", "status": "VERIFIED"}], 3, {"script": 3})
    check("VERIFIED 时 revision 不一致被抓",
          "VERIFY_BEFORE_FIX:C1" in codes(result),
          "violations=%r" % (codes(result),))

    # 7) 上轮 RESOLVED + revision 一致 -> VERIFIED 通过
    result = carry_forward(ledger(row("C1", status="RESOLVED", revision=2)),
                           [{"id": "C1", "status": "VERIFIED", "closed_by": "reviewer"}],
                           3, {"script": 2})
    verified = result["ledger"]["issues"][0]
    check("RESOLVED + revision 一致可 VERIFIED",
          result["ok"] is True and verified["status"] == "VERIFIED"
          and verified["closed_by"] == "reviewer",
          "ok=%r status=%r violations=%r" % (result["ok"], verified["status"],
                                             codes(result)))

    # 8) 严重度降级 -> SEVERITY_DOWNGRADE
    result = carry_forward(ledger(row("C1")),
                           [{"id": "C1", "severity": "MINOR"}], 2, {"script": 1})
    check("严重度降级被抓", "SEVERITY_DOWNGRADE:C1" in codes(result),
          "violations=%r" % (codes(result),))

    # 9) 责任角色变更 -> OWNER_CHANGED
    result = carry_forward(ledger(row("C1")),
                           [{"id": "C1", "owner_stage": "visual"}], 2, {"script": 1})
    check("责任角色变更被抓", "OWNER_CHANGED:C1" in codes(result),
          "violations=%r" % (codes(result),))

    # 10) 已 VERIFIED / WONT_FIX 的问题不要求本轮出现
    result = carry_forward(ledger(row("C1", status="VERIFIED"), row("M1", status="WONT_FIX")),
                           [], 2, {"script": 1})
    check("已关闭问题不强制出现", result["ok"] is True and codes(result) == [],
          "violations=%r" % (codes(result),))

    # 11) 本轮新问题用对象行登记 -> 入库，opened_round = 本轮
    result = carry_forward(ledger(row("C1")),
                           ["C1", {"id": "N1", "severity": "MAJOR",
                                   "owner_stage": "audio", "evidence": "新发现"}], 2,
                           {"script": 1})
    added = [item for item in result["ledger"]["issues"] if item["id"] == "N1"]
    check("新问题对象行可登记",
          result["ok"] is True and len(added) == 1
          and added[0]["opened_round"] == 2 and added[0]["status"] == "OPEN",
          "ok=%r added=%r violations=%r" % (result["ok"],
                                            added[0] if added else None,
                                            codes(result)))

    # 12) 本轮新问题用裸 id -> UNKNOWN_ISSUE_ID
    result = carry_forward(ledger(), ["N9"], 2, {})
    check("新问题裸 id 被抓", "UNKNOWN_ISSUE_ID:N9" in codes(result),
          "violations=%r" % (codes(result),))

    # 13) 台账摘要：open 计数含 RESOLVED 未验证（与 reviewscore 阻断口径一致）
    data = summary(ledger(row("C1", status="OPEN"),
                          row("C2", status="RESOLVED", revision=2),
                          row("M1", severity="MAJOR", status="IN_PROGRESS"),
                          row("M2", severity="MAJOR", status="WONT_FIX"),
                          row("m1", severity="MINOR", status="VERIFIED", revision=2)))
    check("摘要计数正确",
          data["open_critical"] == 2 and data["open_major"] == 1
          and data["resolved"] == 1 and data["verified"] == 1
          and data["oldest_open_round"] == 1 and data["total"] == 5,
          "summary=%r" % (data,))

    # 14) 原子写 + 回读一致，且不留 .tmp
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="issueledger-selftest-")
    try:
        path = os.path.join(tmp, "issues.json")
        original = ledger(row("C1"), row("M1", severity="MAJOR", status="RESOLVED", revision=2))
        saved = save(path, original)
        loaded = load(path)
        check("原子写 + 回读一致且不留 .tmp",
              saved == os.path.abspath(path) and not os.path.exists(path + ".tmp")
              and loaded == original,
              "saved=%r tmp_exists=%r equal=%r" % (saved, os.path.exists(path + ".tmp"),
                                                   loaded == original))
        # 覆盖写（第二轮）也必须成功
        second = carry_forward(loaded, ["C1"], 2, {"script": 2})["ledger"]
        save(path, second)
        check("第二轮覆盖写成功", load(path)["issues"][0]["last_seen_round"] == 2,
              "last_seen=%r" % (load(path)["issues"][0]["last_seen_round"],))
        bad_path = os.path.join(tmp, "broken.json")
        with open(bad_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        try:
            load(bad_path)
        except ValueError as exc:
            check("损坏 JSON 报错（退出码 2 口径）", "不是合法 JSON" in str(exc),
                  "异常信息=%r" % (str(exc),))
        else:
            check("损坏 JSON 报错（退出码 2 口径）", False, "没有抛 ValueError")
        try:
            save(os.path.join(tmp, "bad.json"), {"version": 1, "issues": [{"id": "X"}]})
        except ValueError as exc:
            check("写入前校验拒绝缺字段台账", "severity" in str(exc),
                  "异常信息=%r" % (str(exc),))
        else:
            check("写入前校验拒绝缺字段台账", False, "没有抛 ValueError")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("  ---")
    failed = total[1]
    print("PASS %d / FAIL %d（共 %d 条）" % (total[0] - failed, failed, total[0]))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
