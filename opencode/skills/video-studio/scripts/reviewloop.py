# -*- coding: utf-8 -*-
"""reviewloop.py — 审片回执闭环：绑定模板 / 复算回执 / 问题台账跨轮 / 历史归档。

为什么需要它
------------
reviewscore.py 把"自填分数"关进了复算笼子，但它只看回执内容：一份上一版片子的 87 分
回执、或者制作方自己把问题标成 VERIFIED 的回执，照样能被算成 passed。reviewloop 在
**不改 reviewscore 任何规则**的前提下补上闭环：
  * 回执必须绑定到发放时的评审包/内容指纹（packet.json + 实际存在的帧/联系表）；
    包换了一张帧、成片登记变了或回执不是本工具发放的 -> 过期/不可信，一律不放行。
  * 有视觉证据才能给 visual 打分；没有逐镜帧也没有联系表 -> VISUAL_EVIDENCE_UNAVAILABLE。
  * reviewscore 的 issues 经 issueledger.carry_forward 落到 work/issues.json：
    上轮未闭合的阻断项由 prepare 种子带入下一轮；本轮漏提 -> UNRESOLVED_ISSUE_OMITTED；
    RESOLVED 要 owner_stage 的新 revision，VERIFIED 必须上轮已 RESOLVED 且同一 revision。
    **有违规或回执不可信时绝不写回台账**（不把违规台账写盘洗掉问题）。
  * 每份发放的回执只评一次；评分结果按轮归档；同字节重放幂等，不改内容再提交被拒。
    制作方不能靠改回执文字自证放行；最终 passed 必须同时满足 reviewscore.passed、
    绑定/证据无阻断、台账合规且无未验证阻断项。
  * 不调用任何模型 API、不读密钥；评审者可以是人或另一个 agent（由调用方安排）。

命令（默认项目根 = 当前工作目录，work 默认相对 cwd 的 work）
----------------------------------------------------------
    python reviewloop.py prepare --work work --json
        刷新 work/review/EVIDENCE.json/.md，发放绑定当前材料的 REVIEW.json 模板
        （已评分/已过期/旧式回执归档到 history/superseded/ 后再发新一轮）。
    python reviewloop.py score --work work [--revisions '{"visual":"r2"}'] --json
        复算 REVIEW.json -> 写 work/review/SCORE.json，归档 history/round-XXXX/，
        合规才原子写回 work/issues.json（或 --ledger 指定路径）。
    python reviewloop.py status --work work --json     只读：当前状态 + 下一步（供只读入口）
    python reviewloop.py history --work work --json    只读：历次评分记录

退出码：0 通过 / 1 不通过或回执不可信 / 2 输入不合法/写盘失败（没查 != 通过）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import evidencepack as EP                                  # noqa: E402
import issueledger as IL                                 # noqa: E402
import reviewscore as RS                                 # noqa: E402

SCHEMA = 1
KIND = "video-studio.reviewloop"
SCORE_KIND = "video-studio.reviewloop.score"
FRAME_EXTS = EP._FRAME_EXTS
HISTORY_MAX = 200
ISSUED_MAX = 200

# 评审 issues 的 dimension -> 默认 owner_stage（回执行可显式写 owner_stage 覆盖；新问题才自动取默认）。
# 这是"默认角色标签"，与 --revisions 的键对应；上游台账已有的 owner_stage 不会被改写（改会被 issueledger 判违规）。
DIMENSION_OWNER = {
    "story": "script",
    "visual": "visual",
    "audio": "audio",
    "pace": "editing",
    "subtitle": "subtitle",
    "consistency": "design",
    "platform": "platform",
    "delivery": "delivery",
}


# ---------------------------------------------------------------- 小工具
def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _read_text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _atomic_write_text(path, text):
    return EP._atomic_write_text(path, text)


def _write_json(path, obj):
    return _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def _rel(path, root):
    return EP._rel(path, root)


def _default_state():
    return {"schema": SCHEMA, "kind": "video-studio.reviewloop", "updatedAt": _now(),
            "lastRound": 0, "issued": [], "history": []}


def _paths(work="work", film=None, review_dir=None, out=None, ledger_path=None):
    paths = EP._resolve(work=work, film=film, review_dir=review_dir, out=out)
    abs_ledger = os.path.abspath(str(ledger_path)) if ledger_path else os.path.join(paths["work"], "issues.json")
    paths["ledger"] = abs_ledger
    return paths


def _review_files(review_abs):
    return {
        "receipt": os.path.join(review_abs, "REVIEW.json"),
        "score": os.path.join(review_abs, "SCORE.json"),
        "loop": os.path.join(review_abs, "LOOP.json"),
        "evidence": os.path.join(review_abs, "EVIDENCE.json"),
        "evidence_md": os.path.join(review_abs, "EVIDENCE.md"),
        "history": os.path.join(review_abs, "history"),
    }


# ---------------------------------------------------------------- 材料绑定
def collect_bundle(work="work", film=None, review_dir=None, out=None, ledger_path=None):
    """对当前评审包材料打包 -> binding dict。没有可用的 packet.json 抛 ValueError。"""
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    review_abs = paths["review"]
    root = paths["root"]
    packet_path = os.path.join(review_abs, "packet.json")
    if not os.path.isfile(packet_path):
        raise ValueError("没有 %s：先运行 render.py --stage review 生成评审包" % packet_path)
    try:
        packet = json.loads(_read_text(packet_path))
    except (OSError, ValueError) as exc:
        raise ValueError("packet.json 读不了或不是合法 JSON：%s" % exc) from None
    if not isinstance(packet, dict):
        raise ValueError("packet.json 顶层不是对象")
    content_hash = str(packet.get("contentHash") or "")
    materials = []
    files = []
    for name in ("packet.json", "PACKET.md", "REVIEWER-BRIEF.md", "_source.json", "_sheet.png"):
        p = os.path.join(review_abs, name)
        if os.path.isfile(p):
            files.append((name, p))
    frames_dir = os.path.join(review_abs, "frames")
    frames = []
    if os.path.isdir(frames_dir):
        try:
            frames = sorted(n for n in os.listdir(frames_dir)
                            if n.lower().endswith(FRAME_EXTS) and os.path.isfile(os.path.join(frames_dir, n)))
        except OSError:
            frames = []
    for name in frames:
        files.append(("frame:" + name, os.path.join(frames_dir, name)))
    for role, p in files:
        try:
            data = _read_bytes(p)
        except OSError as exc:
            raise ValueError("打包材料读不了：%s（%s）" % (p, exc)) from None
        materials.append({"role": role, "path": _rel(p, root), "bytes": len(data),
                          "sha256": _sha256_bytes(data)})
    canonical = json.dumps({"schema": 1, "contentHash": content_hash,
                            "materials": [[m["role"], m["path"], m["bytes"], m["sha256"]] for m in materials]},
                           ensure_ascii=False, separators=(",", ":"))
    bundle_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    expected = 0
    for key in ("reviewFrameCount",):
        try:
            expected = int(packet.get(key) or 0)
        except (TypeError, ValueError):
            expected = 0
    if expected <= 0:
        try:
            expected = int(packet.get("shotCount") or 0) * 2
        except (TypeError, ValueError):
            expected = 0
    sheet_exists = os.path.isfile(os.path.join(review_abs, "_sheet.png"))
    present_roles = set(m["role"] for m in materials)
    missing = []
    if "PACKET.md" not in present_roles:
        missing.append("PACKET.md")
    if "REVIEWER-BRIEF.md" not in present_roles:
        missing.append("REVIEWER-BRIEF.md")
    if "_source.json" not in present_roles:
        missing.append("_source.json")
    return {
        "schema": 1,
        "bundleSha256": bundle_sha,
        "contentHash": content_hash,
        "packetSha256": next((m["sha256"] for m in materials if m["role"] == "packet.json"), ""),
        "materials": materials,
        "expectedFrames": expected,
        "foundFrames": len(frames),
        "sheet": bool(sheet_exists),
        "visualAvailable": bool(frames or sheet_exists),
        "packetComplete": bool(expected > 0 and len(frames) >= expected and sheet_exists and not missing),
        "missingMaterials": missing,
        "gatesStateSha256": _gates_state_sha256(paths["work"]),
        "qcReportSha256": _qc_report_sha256(paths),
        "frameSource": str(packet.get("frameSource") or ""),
        "title": str(packet.get("title") or ""),
        "shotCount": packet.get("shotCount"),
        "generatedAt": str(packet.get("generatedAt") or ""),
        "root": root,
        "review": review_abs,
        "work": paths["work"],
        "ledger": paths["ledger"],
    }


def _gates_state_sha256(work_abs):
    """门禁**结论状态**的规范化摘要（不含时间戳等易变字段）。

    只哈希 contentHash（内容指纹）挡不住“同一版内容重跑 QA 后门禁从 pass 变 fail”：
    contentHash 是剧本/场景/引擎的函数，不随门禁结论变。这里把 items 的
    id/status/detail 与 bypassed 规范化后哈希；读不到返回空串（=当时不存在）。
    """
    p = os.path.join(work_abs, "gates.json")
    if not os.path.isfile(p):
        return ""
    data, status, _err = EP._read_json_file(p)
    if status != "ok":
        try:
            return _sha256_bytes(_read_bytes(p))
        except OSError:
            return ""
    if not isinstance(data, dict):
        return _sha256_bytes(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    items = data.get("items") if isinstance(data.get("items"), list) else []
    norm_items = []
    for it in items:
        if isinstance(it, dict):
            # signoff 是独立人工动作；R1 由 render --stage review 按本回执 score 结果派生
            # （score 通过后还要重跑 review 才刷成 pass），proposal/stale 随阶段重跑变化。
            # 把它们算进回执绑定会让正常流程 prepare->评审->签核->刷新R1 自己把回执判过期。
            # 机器质检门禁（G0/G4..G17 等）仍逐条绑定，结论或细节变化照样判 GATES_STATE_CHANGED。
            gid = str(it.get("id") or "")
            if gid in ("signoff", "R1", "stale", "proposal"):
                continue
            norm_items.append({"id": gid, "status": str(it.get("status") or ""),
                               "detail": str(it.get("detail") or "")})
        else:
            norm_items.append(it)
    bypassed = data.get("bypassed")
    canonical = json.dumps({"items": norm_items,
                            "bypassed": bypassed if isinstance(bypassed, list) else []},
                           ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _derived_qc_conclusions(gates_doc):
    """按 gates.render_report 的结论分支推出当前账本允许出现的结论类别集合；读不到返回 None。"""
    if not isinstance(gates_doc, dict):
        return None
    items = gates_doc.get("items") if isinstance(gates_doc.get("items"), list) else []
    if not items:
        return {"未判定"}
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    bad_entries = bad_status = 0
    for x in items:
        if not isinstance(x, dict):
            bad_entries += 1
            continue
        st = x.get("status")
        if st not in counts:
            bad_status += 1
            counts["fail"] += 1
        else:
            counts[st] += 1
    adv_ids = {"G16"}
    try:
        import gates as _GT  # noqa: PLC0415
        adv_ids = set(getattr(_GT, "ADVISORY_GATES", adv_ids))
    except Exception:                                   # noqa: BLE001
        pass
    adv_fail = sum(1 for x in items if isinstance(x, dict) and x.get("status") == "fail"
                   and x.get("id") in adv_ids)
    if counts["fail"] - bad_status - adv_fail > 0:
        return {"未通过"}
    if bad_entries or bad_status:
        return {"未判定"}
    if adv_fail or counts["skipped"]:
        return {"有条件通过"}
    return {"通过"}


def _normalize_qc_report(text, gates_doc=None):
    """QC 报告里与评审结论有关的稳定内容：去掉流程噪声后再做摘要。

    为什么不是整文件 sha256：重生成时「生成时间 / 运行编号 / 耗时台账 / 人工签核计数 /
    R1 派生行」都会变；签一次 review 或重跑 --stage review 刷新 R1，整文件就变了，刚通过
    的回执会被自己判成 QC_REPORT_CHANGED。这里保留门禁矩阵与结论正文（手工追加或改写
    正文仍改变摘要），剔除由签核/计时/R1 派生的行与整节人工签核、耗时台账。
    """
    import re
    allowed = _derived_qc_conclusions(gates_doc)
    out = []
    skip_section = False
    bt = chr(96)
    drop_line = re.compile(
        r"^(?:\| (?:项|闸|stage) \| (?:值|要求|结果|墙钟) \||\|---\|(?:---\|)+|" +
        r"\| (?:生成时间|运行编号|门禁合计|人工签核) \||" +
        r"\| " + bt + r"(?:stale|proposal|R1|signoff)" + bt + r" \||" +
        r"- 快照时刻：|" +
        r"> 本文件由 " + bt + r"render\.py --stage qa" + bt + ")")
    concl_re = re.compile(
        r"^- (?:\*\*)?((?:有条件通过|通过|未通过|未判定))(?:\*\*)?：")
    for raw in str(text or "").splitlines():
        s = raw.strip()
        if s.startswith("## "):
            skip_section = bool(re.match(r"^## (?:二、人工签核|三、耗时台账)", s))
        if skip_section:
            continue
        if drop_line.match(s):
            continue
        s = re.sub(r"(用时|耗时)\s*[0-9.]+\s*s", r"\1 <t>s", s)
        if not s:
            # 空行只是排版：折叠掉（插入/删除表头块带来的空行不改变语义摘要）。
            continue
        mc = concl_re.match(s)
        if mc:
            # 结论行只在与当前门禁账本可推导的类别一致时才归一为占位（类别保留）：合法签核/R1 翻转
            # 仍不改变摘要；但把“未通过”原地改成“通过”而门禁账本没变时，原文保留 → 摘要变化。
            kind = mc.group(1)
            if allowed is None or kind in allowed:
                s = "<auto-conclusion:%s>" % kind
        out.append(s)
    return "\n".join(out).strip()


def _qc_report_sha256(paths):
    """QC-REPORT.md 的稳定内容摘要；不存在返回空串（=当时不存在）。"""
    p = EP._qc_report_path(paths)
    if not p or not os.path.isfile(p):
        return ""
    try:
        text = _read_bytes(p).decode("utf-8", "replace")
    except OSError:
        return ""
    gates_path = os.path.join(str(paths.get("work") or ""), "gates.json")
    gates_doc, gst, _gerr = EP._read_json_file(gates_path)
    norm = _normalize_qc_report(text, gates_doc if gst == "ok" else None)
    return _sha256_bytes((norm if norm else text).encode("utf-8"))


def _public_binding(bundle):
    """写进回执/输出的绑定摘要（不含 root 等运行期路径）。"""
    keys = ("schema", "bundleSha256", "contentHash", "packetSha256", "materials",
            "expectedFrames", "foundFrames", "sheet", "visualAvailable", "packetComplete",
            "missingMaterials", "frameSource", "gatesStateSha256", "qcReportSha256")
    return dict((k, bundle.get(k)) for k in keys)


def _qa_binding_codes(issued, meta_binding, bundle):
    """gates 状态摘要 / QC-REPORT 摘要是否仍与发放时一致。返回闭环 codes 列表。

    只对发放记录里存在的字段做比对（旧版发放记录没有这两个字段时不判 stale，
    兼容旧模板）；回执 loop.binding 里的对应值若存在且与发放记录不一致 → 判绑定被改。
    """
    codes = []
    for key, code in (("gatesStateSha256", "GATES_STATE_CHANGED"),
                      ("qcReportSha256", "QC_REPORT_CHANGED")):
        if not isinstance(issued, dict) or key not in issued:
            continue
        want = issued.get(key)
        mb = meta_binding.get(key) if isinstance(meta_binding, dict) else None
        if bundle.get(key) != want:
            codes.append(code)
        if mb is not None and mb != want:
            codes.append("RECEIPT_BINDING_MISMATCH")
    return codes

def _gates_hash(work_abs):
    p = os.path.join(work_abs, "gates.json")
    if not os.path.isfile(p):
        return ""
    data, status, _err = EP._read_json_file(p)
    if status == "ok" and isinstance(data, dict) and isinstance(data.get("contentHash"), str):
        return data["contentHash"]
    return ""


# ---------------------------------------------------------------- 台账适配
def _empty_ledger():
    return {"version": IL.LEDGER_VERSION, "issues": []}


def _load_ledger_file(path):
    if not os.path.isfile(path):
        return _empty_ledger(), False
    return IL.load(path), True


def review_issues_to_current(issues, prev_ledger=None):
    """reviewscore 的 issues 数组 -> issueledger.carry_forward 的 current 列表（对象行）。

    - id 必须是唯一非空字符串（重复/缺失 -> ValueError，整轮台账按输入不合法处理，不写回）。
    - severity/status/evidence/closed_by/fix_revision 原样映射（fix_revision -> revision）。
    - owner_stage：回执行显式给了就用；**新问题**没给时按 dimension 取 DIMENSION_OWNER 默认值；
      老问题没给就不传（沿用上轮 owner；显式传不同值会被 issueledger 判 OWNER_CHANGED）。
    - VERIFIED 不自动补 revision：要么 issue.fix_revision 对上，要么靠 --revisions 的阶段版本；
      都没有就由 issueledger 报 VERIFY_BEFORE_FIX。
    """
    if not isinstance(issues, list):
        raise ValueError("回执 issues 必须是数组")
    prev = prev_ledger if isinstance(prev_ledger, dict) else {}
    prev_ids = set(str(r.get("id")) for r in (prev.get("issues") or []) if isinstance(r, dict))
    out = []
    seen = set()
    for i, issue in enumerate(issues):
        if not isinstance(issue, dict):
            raise ValueError("回执 issues[%d] 不是对象" % i)
        iid = str(issue.get("id") or "").strip()
        if not iid:
            raise ValueError("回执 issues[%d] 缺 id（匿名问题无法跨轮追踪）" % i)
        if iid in seen:
            raise ValueError("回执 issues 里 id %s 重复（先合并成一条）" % iid)
        seen.add(iid)
        row = {"id": iid}
        for key in ("severity", "status", "evidence", "closed_by"):
            if key in issue and issue[key] is not None:
                row[key] = issue[key]
        owner = str(issue.get("owner_stage") or "").strip()
        if owner:
            row["owner_stage"] = owner
        elif iid not in prev_ids:
            dim = issue.get("dimension")
            if isinstance(dim, str) and dim in DIMENSION_OWNER:
                row["owner_stage"] = DIMENSION_OWNER[dim]
        if issue.get("fix_revision") is not None:
            row["revision"] = issue["fix_revision"]
        out.append(row)
    return out


def apply_review_to_ledger(prev_ledger, issues, round_no, stage_revisions):
    """reviewscore issues -> issueledger.carry_forward 结果（**不写盘**）。

    返回 issueledger.carry_forward 的原样 dict：{ok, ledger, violations, violation_details}。
    违规时调用方绝不能 save（本函数也不写）；issues 结构不合法抛 ValueError。
    """
    prev = prev_ledger if isinstance(prev_ledger, dict) else _empty_ledger()
    current = review_issues_to_current(issues, prev)
    return IL.carry_forward(prev, current, round_no, stage_revisions or {})


def carry_forward_ids(ledger):
    """下一轮模板应带入的未闭合项 id（上轮未闭合/未验证的阻断项 + 非阻断的未闭合项）。"""
    out = []
    for row in (ledger or {}).get("issues") or []:
        if not isinstance(row, dict):
            continue
        sev, status = row.get("severity"), row.get("status")
        blocking_open = sev in IL.BLOCKING_SEVERITIES and status != "VERIFIED"
        minor_open = status in IL.OPEN_STATUSES or status == "RESOLVED"
        if blocking_open or minor_open:
            out.append(str(row.get("id")))
    return out


def _seed_issues(ledger, history_rows, prior_receipts):
    """从上轮台账生成下一轮 REVIEW.json 的 issues 种子（保留证据与修复版本，不代替评审确认）。"""
    dims = {}
    for _rid, doc in (prior_receipts or {}).items():
        if isinstance(doc, dict) and isinstance(doc.get("issues"), list):
            for issue in doc["issues"]:
                if isinstance(issue, dict) and issue.get("id") and issue.get("dimension"):
                    dims.setdefault(str(issue["id"]), issue["dimension"])
    for rec in history_rows or []:
        for iid, dim in ((rec.get("issueDimensions") or {}).items()):
            if isinstance(dim, str) and dim:
                dims.setdefault(str(iid), dim)
    out = []
    for row in (ledger or {}).get("issues") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("id")) not in carry_forward_ids(ledger):
            continue
        item = {"id": str(row.get("id")), "severity": row.get("severity"), "status": row.get("status"),
                "dimension": dims.get(str(row.get("id")), ""), "evidence": row.get("evidence") or ""}
        if str(row.get("owner_stage") or "").strip():
            item["owner_stage"] = str(row.get("owner_stage")).strip()
        if row.get("revision") is not None and row.get("status") == "RESOLVED":
            item["fix_revision"] = row.get("revision")
        if row.get("closed_by"):
            item["closed_by"] = row.get("closed_by")
        item["carried"] = True
        out.append(item)
    return out


# ---------------------------------------------------------------- 状态文件
def _load_state(loop_path):
    """严格读取 LOOP.json：不存在 -> 默认状态；坏 JSON/结构 -> ValueError（失败关闭）。"""
    if not os.path.isfile(loop_path):
        return _default_state(), False
    try:
        data = json.loads(_read_text(loop_path))
    except (OSError, ValueError) as exc:
        raise ValueError("LOOP.json 读不了或不是合法 JSON：%s" % exc) from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or data.get("kind") != KIND:
        raise ValueError("LOOP.json 不是 reviewloop 状态（schema/kind 不匹配）")
    if not isinstance(data.get("issued"), list) or not isinstance(data.get("history"), list):
        raise ValueError("LOOP.json 缺 issued/history 数组")
    last = data.get("lastRound", 0)
    if isinstance(last, bool) or not isinstance(last, int) or last < 0:
        raise ValueError("LOOP.json 的 lastRound 不合法：%r" % (last,))
    return data, True


def _try_load_state(loop_path):
    try:
        return _load_state(loop_path)[0]
    except ValueError:
        return None


def _save_state(loop_path, state):
    state = dict(state)
    state["schema"] = SCHEMA
    state["kind"] = KIND
    state["updatedAt"] = _now()
    state["history"] = list(state.get("history") or [])[-HISTORY_MAX:]
    state["issued"] = list(state.get("issued") or [])[-ISSUED_MAX:]
    _write_json(loop_path, state)
    return state


def _find_issued(state, receipt_id):
    for rec in state.get("issued") or []:
        if isinstance(rec, dict) and rec.get("receiptId") == receipt_id:
            return rec
    return None


def _find_history(state, **conds):
    for rec in reversed(state.get("history") or []):
        if not isinstance(rec, dict):
            continue
        if all(rec.get(k) == v for k, v in conds.items()):
            return rec
    return None


def _supersede(review_abs, stamp):
    """把当前 REVIEW.json / SCORE.json 归档到 history/superseded/<stamp>/（保留原件）。"""
    hist = os.path.join(review_abs, "history", "superseded")
    os.makedirs(hist, exist_ok=True)
    name = stamp
    n = 1
    while os.path.exists(os.path.join(hist, name)):
        n += 1
        name = "%s-%d" % (stamp, n)
    dest = os.path.join(hist, name)
    os.makedirs(dest, exist_ok=True)
    moved = []
    for src_name in ("REVIEW.json", "SCORE.json"):
        src = os.path.join(review_abs, src_name)
        if os.path.isfile(src):
            _atomic_write_text(os.path.join(dest, src_name), _read_text(src))
            os.remove(src)
            moved.append(src_name)
    return dest, moved


def _stamp():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


# ---------------------------------------------------------------- prepare
def prepare(work="work", film=None, review_dir=None, out=None, ledger_path=None):
    """刷新证据包并（必要时）发放绑定当前材料的新回执模板 -> dict（含 created/kept/round/binding...）。"""
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    root = paths["root"]
    review_abs = paths["review"]
    files = _review_files(review_abs)
    bundle = collect_bundle(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    state, _had = _load_state(files["loop"])
    prev_ledger, _present = _load_ledger_file(paths["ledger"])

    # 1) 先刷新只读证据包（只写 EVIDENCE.json/.md；失败不阻断模板发放，但如实报出）
    ev_summary = {}
    try:
        ev = EP.build(work=work, film=film, review_dir=review_dir, out=out)
        ev_summary = {"state": ev.get("state"), "ok": ev.get("ok"), "fingerprint": ev.get("fingerprint"),
                      "error": ev.get("error")}
    except Exception as exc:                             # noqa: BLE001
        ev_summary = {"state": "error", "ok": False, "fingerprint": None,
                      "error": "%s: %s" % (type(exc).__name__, str(exc)[:160])}
    os.makedirs(review_abs, exist_ok=True)

    # 2) 已有回执：未评分且绑定仍一致 -> 保留评审者正在写的内容；否则归档后发新一轮
    superseded = None
    moved = []
    if os.path.isfile(files["receipt"]):
        existing = None
        try:
            existing = json.loads(_read_text(files["receipt"]))
        except (OSError, ValueError):
            existing = None
        meta = existing.get("loop") if isinstance(existing, dict) and isinstance(existing.get("loop"), dict) else None
        rid = meta.get("receiptId") if meta else None
        rec = _find_history(state, receiptId=rid) if rid else None
        same_bundle = (isinstance(meta, dict)
                       and isinstance(meta.get("binding"), dict)
                       and meta["binding"].get("bundleSha256") == bundle["bundleSha256"]
                       and meta.get("bundleSha256", meta["binding"].get("bundleSha256")) == bundle["bundleSha256"]
                       and meta["binding"].get("gatesStateSha256") == bundle["gatesStateSha256"]
                       and meta["binding"].get("qcReportSha256") == bundle["qcReportSha256"])
        unscored = rec is None
        issued = _find_issued(state, rid) if rid else None
        fresh = bool(meta and rid and issued and same_bundle and issued.get("bundleSha256") == bundle["bundleSha256"]
                     and meta.get("round") == state.get("lastRound", 0) + 1 and unscored
                     and issued.get("round") == meta.get("round"))
        if fresh:
            kept_binding = dict(meta["binding"])
            return {
                "ok": True, "created": False, "kept": True, "round": meta.get("round"),
                "receiptId": rid, "receiptIdChanged": False,
                "receipt": _rel(files["receipt"], root),
                "binding": _public_binding(bundle),
                "receiptBinding": kept_binding,
                "visual": {"available": bundle["visualAvailable"], "expectedFrames": bundle["expectedFrames"],
                           "foundFrames": bundle["foundFrames"], "sheet": bundle["sheet"],
                           "missingMaterials": bundle["missingMaterials"]},
                "evidence": ev_summary,
                "carriedForward": carry_forward_ids(prev_ledger),
                "superseded": None,
                "message": "当前回执模板仍绑定当前评审包且未评分（第 %s 轮）：保留，不覆盖评审者已写内容" % meta.get("round"),
                "next": {"step": "review", "reason": "派独立评审填写 %s 后运行 reviewloop.py score" % _rel(files["receipt"], root)},
            }
        dest, moved = _supersede(review_abs, _stamp())
        superseded = _rel(dest, root)
        # 状态里旧的未评分发放记录保留（审计），但不影响新一轮编号

    # 3) 发放新模板
    round_no = int(state.get("lastRound", 0)) + 1
    rid = uuid.uuid4().hex[:16]
    issued_at = _now()
    binding = _public_binding(bundle)
    dims = dict((d, {"score": None, "evidence": ""}) for d in RS.DIMENSION_IDS)
    seeded = _seed_issues(prev_ledger, state.get("history"), {})
    instructions = [
        "把 dimensions 每个已评分维度的 score（0-100）与 evidence（帧文件名/报告行/时间码）填上；没有证据的维度保持 score=null 并在 evidence 写缺什么。",
        "issues 每条要有 id / severity / status / dimension / evidence；标 RESOLVED 必须带 fix_revision（或由 --revisions 给 owner_stage 的版本），VERIFIED 只能验上轮已 RESOLVED 的同一版本。",
        "issues 里带 carried=true 的是上轮未闭合项，由台账自动带入：本轮必须逐条回应（更新状态或保留并说明），不得删除。",
        "claimed 四项（weighted_score / blocking_issue_count / passed / delivery_allowed）要按 reviewscore 口径填；本题由 reviewscore.evaluate 复算，不一致直接不放行。",
        "不要改动 loop 块（receiptId / round / binding）；它把回执绑定到本次材料。评分后要再改内容，必须重新运行 reviewloop.py prepare 发新一轮。",
        "只引用实际存在的证据文件；skipped / 无法验证不等于通过。不直调模型 API，本工具不做任何评审或放行决定。",
    ]
    template = {
        "schema": 1,
        "loop": {"schema": 1, "receiptId": rid, "round": round_no, "issuedAt": issued_at,
                 "bundleSha256": binding["bundleSha256"], "contentHash": binding["contentHash"],
                 "binding": binding,
                 "evidence": {"fingerprint": ev_summary.get("fingerprint"), "state": ev_summary.get("state")}},
        "_instructions": instructions,
        "dimensions": dims,
        "issues": seeded,
        "claimed": None,
    }
    _write_json(files["receipt"], template)
    state["issued"].append({"receiptId": rid, "round": round_no, "issuedAt": issued_at,
                            "bundleSha256": binding["bundleSha256"], "contentHash": binding["contentHash"],
                            "gatesStateSha256": binding["gatesStateSha256"],
                            "qcReportSha256": binding["qcReportSha256"]})
    _save_state(files["loop"], state)
    return {
        "ok": True, "created": True, "kept": False, "round": round_no,
        "receiptId": rid, "receiptIdChanged": bool(superseded),
        "receipt": _rel(files["receipt"], root),
        "binding": binding,
        "visual": {"available": bundle["visualAvailable"], "expectedFrames": bundle["expectedFrames"],
                   "foundFrames": bundle["foundFrames"], "sheet": bundle["sheet"],
                   "missingMaterials": bundle["missingMaterials"]},
        "evidence": ev_summary,
        "carriedForward": [i.get("id") for i in seeded],
        "superseded": superseded,
        "supersededFiles": moved,
        "message": "已发放第 %d 轮审片回执模板（绑定 %s；如需重评/过期重来请重新 prepare）"
                   % (round_no, binding["bundleSha256"][:12]),
        "next": {"step": "review", "reason": "派独立评审填写 %s 后运行 reviewloop.py score" % _rel(files["receipt"], root)},
    }


# ---------------------------------------------------------------- score
def _visual_codes(body, bundle):
    codes = []
    if int(bundle.get("expectedFrames") or 0) <= 0:
        codes.append("PACKET_FRAME_COUNT_INVALID")
    elif int(bundle.get("foundFrames") or 0) < int(bundle.get("expectedFrames") or 0):
        codes.append("REVIEW_FRAMES_INCOMPLETE")
    if not bundle.get("visualAvailable"):
        codes.append("VISUAL_EVIDENCE_UNAVAILABLE")
        dims = body.get("dimensions") if isinstance(body.get("dimensions"), dict) else {}
        vis = dims.get("visual") if isinstance(dims.get("visual"), dict) else {}
        sc = vis.get("score")
        if isinstance(sc, (int, float)) and not isinstance(sc, bool):
            codes.append("VISUAL_CLAIM_WITHOUT_EVIDENCE")
    return codes


def _invalid_result(codes, message, receipt_sha="", round_no=None, receipt_id=None, stale=False):
    return {"schema": 1, "kind": SCORE_KIND, "generatedAt": _now(), "round": round_no,
            "receiptId": receipt_id, "receiptSha256": receipt_sha, "stale": bool(stale),
            "ok": False, "passed": False, "delivery_allowed": False, "weighted_score": None,
            "blocking": [], "codes": list(codes), "warnings": [],
            "score": None, "ledger": {"written": False, "violations": [], "violationDetails": [],
                                      "summary": None, "openBlocking": [], "carriedForward": [],
                                      "reason": "receipt_rejected"},
            "message": message, "replay": False}


def score(work="work", film=None, review_dir=None, out=None, revisions=None, ledger_path=None):
    """复算一份已发放的回执 -> 评分结果 dict（写盘；输入/台账损坏抛 ValueError，写盘失败抛 OSError）。"""
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    root = paths["root"]
    review_abs = paths["review"]
    files = _review_files(review_abs)
    bundle = collect_bundle(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    state, _had_state = _load_state(files["loop"])
    prev_ledger, had_ledger = _load_ledger_file(paths["ledger"])
    if not isinstance(revisions, dict) and revisions is not None:
        raise ValueError("--revisions 必须是 JSON 对象，如 {\"visual\": \"r2\"}")
    branches = {}
    try:
        branches = IL._coerce_revisions(revisions or {})
    except ValueError as exc:
        raise ValueError("revisions 不合法：%s" % exc) from None

    if not os.path.isfile(files["receipt"]):
        raise ValueError("没有 %s：先运行 reviewloop.py prepare 生成回执模板" % files["receipt"])
    raw_bytes = _read_bytes(files["receipt"])
    receipt_sha = _sha256_bytes(raw_bytes)
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("REVIEW.json 不是合法 UTF-8 JSON：%s" % exc) from None
    if not isinstance(raw, dict):
        raise ValueError("REVIEW.json 顶层必须是对象")
    if "dimensions" in raw:
        body = raw
        meta = raw.get("loop") if isinstance(raw.get("loop"), dict) else {}
    elif isinstance(raw.get("review"), dict):
        body = raw["review"]
        meta = raw.get("loop") if isinstance(raw.get("loop"), dict) else {}
    else:
        return _invalid_result(["RECEIPT_INVALID_PAYLOAD"], "REVIEW.json 缺 dimensions 对象，无法复算：没有写盘",
                               receipt_sha=receipt_sha)
    rid = meta.get("receiptId") if isinstance(meta, dict) else None
    raw_round = meta.get("round") if isinstance(meta, dict) else None

    # 尚未填写的已发放模板（全部维度 score=null、无 issues、claimed=null）：score 只做
    # 复算与归档，绝不能把一份空模板当成"评分不通过"去归档——那会白白消耗这一轮，
    # 评审者随后填好的内容反而被判 RECEIPT_ALREADY_SCORED。直接拒绝，不写盘。
    _dims = raw.get("dimensions") if isinstance(raw.get("dimensions"), dict) else {}
    _scored = any(isinstance(v, dict) and v.get("score") is not None for v in _dims.values())
    # prepare 会给第 2 轮起的模板带入上轮未闭合项（每条带 carried=true）。它们只是种子，
    # 不代表评审者已作答：真正的作答要么给了任一维度分数，要么填了 claimed，要么新增/改写了
    # 非种子问题（carried 不为 True）。只认“没有任何非种子作答的模板”为空模板，
    # 否则有 OPEN 阻断项的工程从第 2 轮起，未填写的模板就会被当评分不通过归档掉。
    _issues = raw.get("issues") if isinstance(raw.get("issues"), list) else []
    _seeded_only = all(isinstance(it, dict) and it.get("carried") is True for it in _issues)
    if (not _scored and raw.get("claimed") is None
            and _seeded_only):
        return _invalid_result(["RECEIPT_TEMPLATE_UNSCORED"],
                               "这份 REVIEW.json 仍是尚未填写的回执模板（没有维度评分）：由独立评审填写后再 score；本次不归档、不消耗轮次",
                               receipt_sha=receipt_sha, round_no=raw_round, receipt_id=rid, stale=False)

    # ---- 发放记录 / 已评分记录 / 轮次 ----
    if not isinstance(meta, dict) or meta.get("schema") != 1 or not rid:
        return _invalid_result(["RECEIPT_BINDING_MISSING"],
                               "回执没有本工具发放的 loop 绑定块（可能来自旧流程或被改动）：无法验明材料版本，不放行、不写台账",
                               receipt_sha=receipt_sha, round_no=raw_round, receipt_id=rid, stale=True)
    issued = _find_issued(state, rid)
    if issued is None:
        return _invalid_result(["RECEIPT_NOT_ISSUED"],
                               "回执的 receiptId 不是本工具发放的（伪造或来自别的项目/已被清理）：不放行、不写台账",
                               receipt_sha=receipt_sha, round_no=raw_round, receipt_id=rid, stale=True)
    prior = _find_history(state, receiptId=rid)
    if prior is not None:
        if prior.get("receiptSha256") == receipt_sha:
            # 归档目录可能因 round-NNNN 已存在而带 -xxxx 后缀（评分时写入 history.archive）；
            # 重放必须优先按记录里的 archive 找，硬拼 round-%04d 会读到旧轮或报归档丢失。
            # 旧记录没有 archive 字段时才回退 round-%04d。
            archived_rel = prior.get("archive")
            if isinstance(archived_rel, str) and archived_rel.strip():
                archived_base = archived_rel if os.path.isabs(archived_rel) else os.path.join(root, archived_rel)
            else:
                archived_base = os.path.join(review_abs, "history", "round-%04d" % int(prior.get("round") or 0))
            archived = os.path.join(archived_base, "SCORE.json")
            old, st, _err = EP._read_json_file(archived)
            if st == "ok" and isinstance(old, dict):
                old = dict(old)
                old["replay"] = True
                return old
            # 归档丢失：按记录拒绝重评，但返回旧结论摘要（不写盘）
            return _invalid_result(["SCORE_ARCHIVE_MISSING"],
                                   "该回执已评分过（第 %s 轮），但归档 SCORE.json 丢失：不能重评，请重新 prepare 新一轮"
                                   % prior.get("round"), receipt_sha=receipt_sha,
                                   round_no=prior.get("round"), receipt_id=rid, stale=True)
        return _invalid_result(["RECEIPT_ALREADY_SCORED"],
                               "该回执已评分过（第 %s 轮），内容与评分时不同（评分后被修改）：不得复评；如要新一轮请重新 prepare"
                               % prior.get("round"), receipt_sha=receipt_sha,
                               round_no=prior.get("round"), receipt_id=rid, stale=True)
    expected_round = int(state.get("lastRound", 0)) + 1
    if raw_round != issued.get("round") or raw_round != expected_round:
        return _invalid_result(["RECEIPT_ROUND_STALE"],
                               "回执轮次 %r 不是当前应评轮次 %s（发放时 %r）：该模板已过期，请重新 prepare"
                               % (raw_round, expected_round, issued.get("round")),
                               receipt_sha=receipt_sha, round_no=expected_round, receipt_id=rid, stale=True)
    round_no = expected_round

    # ---- 绑定 / 内容指纹 / 视觉证据 ----
    codes = []
    stale = False
    meta_binding = meta.get("binding") if isinstance(meta.get("binding"), dict) else {}
    if issued.get("bundleSha256") != bundle["bundleSha256"]:
        codes.append("RECEIPT_STALE")
        stale = True
    if meta.get("bundleSha256") != issued.get("bundleSha256") or meta_binding.get("bundleSha256") != issued.get("bundleSha256"):
        codes.append("RECEIPT_BINDING_MISMATCH")
        stale = True
    if meta_binding.get("contentHash") != bundle["contentHash"] or meta.get("contentHash") != bundle["contentHash"]:
        codes.append("RECEIPT_CONTENT_HASH_MISMATCH")
        stale = True
    if not bundle.get("contentHash"):
        codes.append("CONTENT_HASH_MISSING")
    ghash = _gates_hash(paths["work"])
    if ghash and bundle.get("contentHash") and ghash != bundle["contentHash"]:
        codes.append("CONTENT_HASH_MISMATCH")
        stale = True
    qa_codes = _qa_binding_codes(issued, meta_binding, bundle)
    if qa_codes:
        codes.extend(qa_codes)
        stale = True
    codes.extend(_visual_codes(body, bundle))
    warnings = []
    if not bundle.get("sheet"):
        warnings.append("REVIEW_SHEET_MISSING")
    for name in bundle.get("missingMaterials") or []:
        warnings.append("PACKET_MATERIAL_MISSING:" + name)

    # ---- reviewscore 复算（规则不改）----
    raw_score = RS.evaluate(body)

    # ---- 台账适配（只算，不写盘；违规不写回）----
    ledger_info = {"written": False, "violations": [], "violationDetails": [],
                   "summary": None, "openBlocking": [], "carriedForward": [],
                   "reason": ""}
    transition = None
    issues = body.get("issues")
    if issues is None:
        issues = []
    if not isinstance(issues, list):
        ledger_info["violations"] = ["LEDGER_INPUT_INVALID"]
        ledger_info["violationDetails"] = [{"code": "LEDGER_INPUT_INVALID", "issue_id": None,
                                            "message": "回执 issues 不是数组，无法转为台账行"}]
        ledger_info["reason"] = "invalid_issues"
    else:
        try:
            transition = apply_review_to_ledger(prev_ledger, issues, round_no, branches)
        except ValueError as exc:
            ledger_info["violations"] = ["LEDGER_INPUT_INVALID"]
            ledger_info["violationDetails"] = [{"code": "LEDGER_INPUT_INVALID", "issue_id": None,
                                                "message": str(exc)}]
            ledger_info["reason"] = "invalid_issues"
        if transition is not None:
            ledger_info["violations"] = list(transition.get("violations") or [])
            ledger_info["violationDetails"] = list(transition.get("violation_details") or [])
            new_ledger = transition.get("ledger") or _empty_ledger()
            try:
                ledger_info["summary"] = IL.summary(new_ledger)
            except Exception:                            # noqa: BLE001
                ledger_info["summary"] = None
            ledger_info["openBlocking"] = [str(r.get("id")) for r in new_ledger.get("issues") or []
                                           if r.get("severity") in IL.BLOCKING_SEVERITIES and r.get("status") != "VERIFIED"]
            ledger_info["carriedForward"] = carry_forward_ids(new_ledger)

    # ---- 汇总判定 ----
    if not raw_score.get("ok"):
        ledger_info["reason"] = ledger_info["reason"] or "receipt_untrusted"
    elif codes:
        ledger_info["reason"] = ledger_info["reason"] or "receipt_untrusted"
    elif ledger_info["violations"] or ledger_info["reason"]:
        ledger_info["reason"] = ledger_info["reason"] or "ledger_violations"
    elif ledger_info["openBlocking"]:
        ledger_info["reason"] = "open_blockers"
    trusted = bool(raw_score.get("ok") and not codes)

    if transition is not None and transition.get("ok") and trusted and not ledger_info["violations"]:
        candidate = transition["ledger"]
        try:
            IL._validate_for_write(candidate)
            written_path = IL.save(paths["ledger"], candidate)
            ledger_info["written"] = True
            ledger_info["path"] = _rel(written_path, root)
        except ValueError as exc:
            ledger_info["violations"] = ["LEDGER_WRITE_REJECTED"]
            ledger_info["violationDetails"] = [{"code": "LEDGER_WRITE_REJECTED", "issue_id": None, "message": str(exc)}]
            ledger_info["reason"] = "write_rejected"
    if ledger_info["written"]:
        ledger_info["reason"] = ""                     # 已写回：reason 只解释“为什么没写”
    elif not ledger_info["reason"]:
        ledger_info["reason"] = "receipt_untrusted"

    final_codes = list(codes) + list(ledger_info["violations"])
    if ledger_info["openBlocking"]:
        final_codes.append("LEDGER_OPEN_BLOCKERS")
    ledger_compliant = bool(transition is not None and transition.get("ok") and not ledger_info["violations"])
    passed = bool(raw_score.get("passed") and trusted and ledger_compliant and not ledger_info["openBlocking"])
    delivery = bool(raw_score.get("delivery_allowed") and trusted and ledger_compliant and not ledger_info["openBlocking"])
    final_ok = bool(raw_score.get("ok") and trusted and ledger_compliant)
    result = {
        "schema": 1, "kind": SCORE_KIND, "generatedAt": _now(),
        "round": round_no, "receiptId": rid, "receiptSha256": receipt_sha,
        "bundleSha256": bundle["bundleSha256"], "contentHash": bundle["contentHash"],
        "ok": final_ok, "passed": passed, "delivery_allowed": delivery,
        "weighted_score": raw_score.get("weighted_score"), "threshold": raw_score.get("threshold"),
        "blocking": raw_score.get("blocking"), "stale": bool(stale),
        "codes": final_codes, "warnings": warnings,
        "score": raw_score,
        "binding": _public_binding(bundle),
        "visual": {"available": bundle["visualAvailable"], "expectedFrames": bundle["expectedFrames"],
                   "foundFrames": bundle["foundFrames"], "sheet": bundle["sheet"],
                   "missingMaterials": bundle["missingMaterials"]},
        "ledger": ledger_info,
        "replay": False,
    }
    result["message"] = _score_message(result)
    # ---- 归档本轮（即使不通过也归档，回执不可复评）----
    round_dir = os.path.join(review_abs, "history", "round-%04d" % round_no)
    if os.path.exists(round_dir):
        round_dir = round_dir + "-" + uuid.uuid4().hex[:4]
    os.makedirs(round_dir, exist_ok=True)
    _atomic_write_text(os.path.join(round_dir, "REVIEW.json"), raw_bytes.decode("utf-8"))
    _write_json(os.path.join(round_dir, "SCORE.json"), result)
    if had_ledger:
        _atomic_write_text(os.path.join(round_dir, "LEDGER.prev.json"), _read_text(paths["ledger"]))
    if ledger_info["written"]:
        _atomic_write_text(os.path.join(round_dir, "LEDGER.json"), _read_text(paths["ledger"]))
    meta_path = os.path.join(round_dir, "META.json")
    _write_json(os.path.join(review_abs, "SCORE.json"), result)
    issue_dims = {}
    for issue in issues:
        if isinstance(issue, dict) and issue.get("id") and isinstance(issue.get("dimension"), str):
            issue_dims[str(issue["id"])] = issue["dimension"]
    history_rec = {"round": round_no, "at": result["generatedAt"], "receiptId": rid,
                   "receiptSha256": receipt_sha, "bundleSha256": bundle["bundleSha256"],
                   "passed": passed, "ok": final_ok, "weightedScore": raw_score.get("weighted_score"),
                   "ledgerWritten": ledger_info["written"], "codes": final_codes,
                   "archive": _rel(round_dir, root), "issueDimensions": issue_dims}
    _write_json(meta_path, history_rec)
    state["lastRound"] = round_no
    state["activeReceiptId"] = None
    state["history"].append(history_rec)
    _save_state(files["loop"], state)
    return result


def _score_message(result):
    raw = result.get("score") or {}
    weighted = result.get("weighted_score")
    parts = []
    if result.get("codes"):
        parts.append("闭环检查：" + " / ".join(result["codes"]))
    if raw.get("errors"):
        parts.append("报告错误：%d 条" % len(raw["errors"]))
    if raw.get("mismatches"):
        parts.append("自证不一致：%d 条" % len(raw["mismatches"]))
    ledger = result.get("ledger") or {}
    if ledger.get("violations"):
        parts.append("台账违规：%s（未写回）" % " / ".join(ledger["violations"][:5]))
    if result.get("passed"):
        tail = "放行（reviewscore 复算通过，绑定/证据/台账均合规）"
    else:
        reasons = []
        if result.get("codes"):
            reasons.append("闭环检查未过")
        if raw.get("errors"):
            reasons.append("报告有错误")
        if raw.get("mismatches"):
            reasons.append("自填与复算不一致")
        if ledger.get("violations"):
            reasons.append("台账违规")
        if ledger.get("openBlocking"):
            reasons.append("仍有未验证阻断项")
        if weighted is not None and weighted < float(raw.get("threshold") or 80.0):
            reasons.append("加权分低于阈值")
        if not raw.get("passed") and not reasons:
            reasons.append("reviewscore 判定不通过")
        tail = "不放行（" + "；".join(reasons) + "）"
    return "第 %s 轮审片：%s；加权 %s；%s" % (result.get("round"), tail,
                                          ("%.2f" % weighted) if weighted is not None else "不可得",
                                          "；".join(parts) if parts else "无闭环/报告/台账问题")


# ---------------------------------------------------------------- status / history（只读）
def _ledger_info_readonly(ledger_path):
    info = {"present": False, "total": 0, "openCritical": 0, "openMajor": 0,
            "openBlocking": 0, "carriedForward": [], "error": None}
    if not os.path.isfile(ledger_path):
        return info
    info["present"] = True
    try:
        led = IL.load(ledger_path)
        sm = IL.summary(led)
        info.update({"total": sm.get("total", 0), "openCritical": sm.get("open_critical", 0),
                     "openMajor": sm.get("open_major", 0)})
    except ValueError as exc:
        info["error"] = str(exc)
        return info
    # IL.summary 把 WONT_FIX 视为有理由关闭；reviewscore 口径里阻断级 WONT_FIX 仍算阻断（status != VERIFIED）
    rows = [r for r in led.get("issues") or [] if isinstance(r, dict)]
    info["openBlocking"] = len([r for r in rows if r.get("severity") in IL.BLOCKING_SEVERITIES and r.get("status") != "VERIFIED"])
    info["carriedForward"] = carry_forward_ids(led)
    return info


def _base_status(paths):
    review_abs = paths["review"]
    files = _review_files(review_abs)
    root = paths["root"]
    proj = {"work": _rel(paths["work"], root), "reviewDir": _rel(review_abs, root),
            "receipt": _rel(files["receipt"], root) if os.path.isfile(files["receipt"]) else None,
            "score": _rel(files["score"], root) if os.path.isfile(files["score"]) else None,
            "ledger": _rel(paths["ledger"], root) if os.path.isfile(paths["ledger"]) else None}
    return {
        "schema": 1, "kind": KIND, "ok": True, "state": "no-packet", "stale": False,
        "project": proj, "round": None,
        "binding": {"bundleSha256": None, "contentHash": None, "matches": None},
        "review": {"present": False, "template": False, "passed": False,
                   "weightedScore": None, "problems": 0},
        "ledger": _ledger_info_readonly(paths["ledger"]),
        "codes": [], "warnings": [],
        "next": {"step": "render-review", "reason": "", "command": ""},
        "message": "",
    }


def status(work="work", film=None, review_dir=None, out=None, ledger_path=None):
    """只读当前闭环状态（永不抛异常给只读入口；文件缺失也是合法状态）。"""
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    root = paths["root"]
    review_abs = paths["review"]
    files = _review_files(review_abs)
    res = _base_status(paths)
    rel_script = "<SKILL_DIR>/scripts"
    work_arg = _rel(paths["work"], root) if paths["work"] != root else "work"
    try:
        bundle = collect_bundle(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    except ValueError as exc:
        res["state"] = "no-packet"
        res["codes"] = ["PACKET_MISSING_OR_INVALID"]
        res["message"] = "还没有可用的评审包：%s" % exc
        res["next"] = {"step": "render-review",
                       "reason": "先生成评审包与验收帧（render.py --stage review），再 prepare 回执模板",
                       "command": "python %s/render.py --stage review --script film.json --work %s --out out/film.mp4" % (rel_script, work_arg)}
        return res
    res["binding"] = {"bundleSha256": bundle["bundleSha256"], "contentHash": bundle["contentHash"], "matches": False}
    state = _try_load_state(files["loop"])
    if state is None:
        res["codes"].append("LOOP_STATE_INVALID")
        res["message"] = "LOOP.json 损坏：无法核对回执发放记录（失败关闭）"
        res["state"] = "stale"
        res["stale"] = True
        res["next"] = {"step": "prepare", "reason": "LOOP.json 损坏，需要重新准备回执（必要时先人工备份/移除损坏状态）",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    state = state or _default_state()
    if not os.path.isfile(files["receipt"]):
        res["state"] = "no-receipt"
        res["message"] = "已有评审包，但还没发放绑定回执模板"
        res["next"] = {"step": "prepare", "reason": "刷新证据包并发放绑定当前材料的回执模板",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    res["review"]["present"] = True
    try:
        raw_bytes = _read_bytes(files["receipt"])
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        res["state"] = "stale"
        res["stale"] = True
        res["codes"].append("RECEIPT_INVALID_JSON")
        res["message"] = "REVIEW.json 读不了或不是合法 JSON：%s" % exc
        res["next"] = {"step": "prepare", "reason": "回执损坏，归档后重新 prepare",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    if not isinstance(raw, dict):
        res["state"] = "stale"
        res["stale"] = True
        res["codes"].append("RECEIPT_INVALID_PAYLOAD")
        res["message"] = "REVIEW.json 顶层不是对象"
        res["next"] = {"step": "prepare", "reason": "回执损坏，归档后重新 prepare",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    receipt_sha = _sha256_bytes(raw_bytes)
    meta = raw.get("loop") if isinstance(raw.get("loop"), dict) else None
    if not meta:
        res["state"] = "stale"
        res["stale"] = True
        res["codes"].append("RECEIPT_BINDING_MISSING")
        res["message"] = "REVIEW.json 没有 loop 绑定块（旧式/手写回执）：不能用 reviewloop 放行"
        res["next"] = {"step": "prepare", "reason": "归档旧式回执并发放绑定当前材料的模板（需要独立评审重填）",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    rid = meta.get("receiptId")
    raw_round = meta.get("round")
    res["round"] = raw_round if isinstance(raw_round, int) else None
    issued = _find_issued(state, rid)
    codes = []
    stale = False
    if issued is None:
        codes.append("RECEIPT_NOT_ISSUED")
        stale = True
    else:
        if issued.get("bundleSha256") != bundle["bundleSha256"]:
            codes.append("RECEIPT_STALE")
            stale = True
        meta_binding = meta.get("binding") if isinstance(meta.get("binding"), dict) else {}
        if meta.get("bundleSha256") != issued.get("bundleSha256") or meta_binding.get("bundleSha256") != issued.get("bundleSha256"):
            codes.append("RECEIPT_BINDING_MISMATCH")
            stale = True
        if meta_binding.get("contentHash") != bundle["contentHash"] or meta.get("contentHash") != bundle["contentHash"]:
            codes.append("RECEIPT_CONTENT_HASH_MISMATCH")
            stale = True
        qa_codes = _qa_binding_codes(issued, meta_binding, bundle)
        if qa_codes:
            codes.extend(qa_codes)
            stale = True
        res["binding"]["matches"] = not stale
    if not bundle.get("contentHash"):
        codes.append("CONTENT_HASH_MISSING")
        stale = True
    ghash = _gates_hash(paths["work"])
    if ghash and bundle.get("contentHash") and ghash != bundle["contentHash"]:
        codes.append("CONTENT_HASH_MISMATCH")
        stale = True
    if not bundle.get("sheet"):
        res["warnings"].append("REVIEW_SHEET_MISSING")
    for name in bundle.get("missingMaterials") or []:
        res["warnings"].append("PACKET_MATERIAL_MISSING:" + name)
    rec = _find_history(state, receiptId=rid)
    # 注意：已评分的回执 raw_round 必然 <= lastRound；只对“尚未评分的新模板”检查轮次
    if rec is None and not stale and raw_round != state.get("lastRound", 0) + 1:
        codes.append("RECEIPT_ROUND_STALE")
        stale = True
    res["codes"] = codes
    res["stale"] = bool(stale)
    if stale:
        res["state"] = "stale"
        res["review"]["template"] = False
        res["message"] = "当前回执模板已过期或不可信（%s）：不能用于放行" % " / ".join(codes)
        res["next"] = {"step": "prepare", "reason": "材料已变/回执过期：归档旧回执并发放绑定当前材料的新一轮模板",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res

    # ---- 是否已评分（以本工具 history 为准，并与 SCORE.json 对齐）----
    if rec is None:
        res["state"] = "template"
        res["review"]["template"] = True
        res["message"] = "第 %s 轮回执模板已发放、尚未评分（评审者填写后运行 reviewloop.py score）" % raw_round
        res["next"] = {"step": "review", "reason": "派独立评审填写 %s（逐维给分+证据、claimed 四项自证），然后运行 score" % res["project"]["receipt"],
                       "command": "python %s/reviewloop.py score --work %s --json" % (rel_script, work_arg)}
        return res
    if rec.get("receiptSha256") != receipt_sha:
        res["state"] = "stale"
        res["stale"] = True
        res["codes"] = list(codes) + ["RECEIPT_ALREADY_SCORED"]
        res["message"] = "REVIEW.json 在评分后被修改（与第 %s 轮归档不符）：不能复评，需要重新 prepare" % rec.get("round")
        res["next"] = {"step": "prepare", "reason": "回执评分后不得改动；如需新一轮请 prepare",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    score_doc, sst, _serr = EP._read_json_file(files["score"])
    if (sst != "ok" or not isinstance(score_doc, dict) or score_doc.get("receiptSha256") != receipt_sha
            or score_doc.get("round") != rec.get("round")):
        res["state"] = "stale"
        res["stale"] = True
        res["codes"] = list(codes) + ["SCORE_MISMATCH"]
        res["message"] = "SCORE.json 缺失或与第 %s 轮归档记录不一致：无法确认当前回执结论，需要重新 prepare/score" % rec.get("round")
        res["next"] = {"step": "prepare", "reason": "当前 SCORE.json 不可信；不要签核",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    # status 只读但不该只信可编辑的顶层 SCORE.json：当前文件必须与 history.archive 指向的归档
    # 原件一致，且顶层判定字段与复算结果自洽。否则把顶层 passed 改成 true 就能让 status
    # 报 scored-pass（而 score() 重放仍读归档旧结论）。不一致即 stale/SCORE_MISMATCH。
    if not _score_doc_matches_archive(score_doc, rec, root, review_abs):
        res["state"] = "stale"
        res["stale"] = True
        res["codes"] = list(codes) + ["SCORE_MISMATCH"]
        res["message"] = "SCORE.json 内容与第 %s 轮归档或复算结论不一致：当前结论不可信，需要重新 prepare/score" % rec.get("round")
        res["next"] = {"step": "prepare", "reason": "当前 SCORE.json 不可信；不要签核",
                       "command": "python %s/reviewloop.py prepare --work %s --json" % (rel_script, work_arg)}
        return res
    passed = bool(score_doc.get("passed"))
    res["review"]["passed"] = passed
    res["review"]["weightedScore"] = score_doc.get("weighted_score")
    res["review"]["problems"] = (len(score_doc.get("codes") or [])
                                 + len((score_doc.get("score") or {}).get("errors") or [])
                                 + len((score_doc.get("score") or {}).get("mismatches") or [])
                                 + len((score_doc.get("ledger") or {}).get("violations") or []))
    res["state"] = "scored-pass" if passed else "scored-fail"
    res["round"] = rec.get("round")
    if passed:
        res["message"] = "第 %s 轮审片复算通过（加权 %s）：绑定/证据/台账均合规" % (rec.get("round"), score_doc.get("weighted_score"))
        res["next"] = {"step": "signoff", "reason": "审片通过仅表示 review 回执闭环通过；还需按交付流程完成人工签核（review/release 等）",
                       "command": "python %s/render.py --stage accept --script film.json --work %s --out out/film.mp4 --gate review" % (rel_script, work_arg)}
    else:
        res["message"] = "第 %s 轮审片不通过：%s" % (rec.get("round"), score_doc.get("message") or "")
        res["next"] = {"step": "fix", "reason": "按 work/review/SCORE.json 的 codes/errors/mismatches/ledger 逐条修复；改完后重跑 render.py --stage review 并 reviewloop.py prepare 进入下一轮",
                       "command": "python %s/reviewloop.py history --work %s --json" % (rel_script, work_arg)}
    return res


def _score_doc_matches_archive(score_doc, rec, root, review_abs):
    """status 的只读交叉核对：当前 SCORE.json 必须等于归档原件，且顶层结论与 score 子结果自洽。"""
    if not isinstance(score_doc, dict) or not isinstance(rec, dict):
        return False
    archived_rel = rec.get("archive")
    if isinstance(archived_rel, str) and archived_rel.strip():
        archive = archived_rel if os.path.isabs(archived_rel) else os.path.join(root, archived_rel)
    else:
        archive = os.path.join(review_abs, "history", "round-%04d" % int(rec.get("round") or 0))
    original, ast_, _aerr = EP._read_json_file(os.path.join(archive, "SCORE.json"))
    if ast_ != "ok" or not isinstance(original, dict):
        return False
    try:
        if json.dumps(score_doc, ensure_ascii=False, sort_keys=True) != json.dumps(original, ensure_ascii=False, sort_keys=True):
            return False
    except (TypeError, ValueError):
        return False
    # 顶层判定与复算子结果自洽：passed/delivery_allowed 为 True 时，reviewscore 与闭环 ok 必须为真。
    raw = score_doc.get("score") if isinstance(score_doc.get("score"), dict) else {}
    if not isinstance(score_doc.get("passed"), bool) or not isinstance(score_doc.get("ok"), bool):
        return False
    if score_doc.get("passed") and not (score_doc.get("ok") and raw.get("passed") is True and not raw.get("errors") and not raw.get("mismatches")):
        return False
    if score_doc.get("delivery_allowed") and not (score_doc.get("passed") and raw.get("delivery_allowed") is True):
        return False
    if raw.get("passed") is True and not score_doc.get("passed"):
        return False
    return True


def history(work="work", film=None, review_dir=None, out=None, ledger_path=None):
    """只读评分历史。LOOP.json 损坏抛 ValueError（CLI 转成退出码 2）。"""
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    review_abs = paths["review"]
    files = _review_files(review_abs)
    state, had = _load_state(files["loop"])
    rounds = []
    for rec in state.get("history") or []:
        if not isinstance(rec, dict):
            continue
        rounds.append({"round": rec.get("round"), "at": rec.get("at"), "passed": rec.get("passed"),
                       "ok": rec.get("ok"), "weightedScore": rec.get("weightedScore"),
                       "receiptId": rec.get("receiptId"), "receiptSha256": rec.get("receiptSha256"),
                       "bundleSha256": rec.get("bundleSha256"), "ledgerWritten": rec.get("ledgerWritten"),
                       "codes": rec.get("codes") or [], "archive": rec.get("archive")})
    return {"ok": True, "schema": 1, "kind": KIND, "lastRound": state.get("lastRound", 0),
            "rounds": rounds, "message": ("共 %d 轮评分记录" % len(rounds)) if rounds else "还没有评分历史"}


# ---------------------------------------------------------------- 输出 / CLI
def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None or stream.isatty():
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                               # noqa: BLE001
            pass


def format_score(result):
    r = result or {}
    raw = r.get("score") or {}
    lines = ["[reviewloop] %s" % (r.get("message") or "")]
    if raw:
        for row in raw.get("dimension_rows") or []:
            sc = row.get("score")
            lines.append("  %-12s %-6s %s" % (row.get("id"), ("%.1f" % sc) if sc is not None else "null",
                                              str(row.get("evidence") or "（无）")[:70]))
        for key, title in (("errors", "报告错误"), ("mismatches", "自证不一致"), ("warnings", "提示")):
            for d in raw.get(key + "_details") or []:
                lines.append("  [%s][%s] %s" % (title, d.get("code"), str(d.get("message") or "")[:200]))
    ledger = r.get("ledger") or {}
    for d in ledger.get("violationDetails") or []:
        lines.append("  [台账] [%s] %s" % (d.get("code"), str(d.get("message") or "")[:220]))
    if r.get("warnings"):
        lines.append("  [闭环提示] " + " / ".join(r["warnings"]))
    if r.get("codes"):
        lines.append("  [闭环代码] " + " / ".join(r["codes"]))
    lines.append("  结论：%s（ok=%s · passed=%s · ledger.written=%s · round=%s%s）" % (
        "PASS" if r.get("passed") else "FAIL", r.get("ok"), r.get("passed"),
        ledger.get("written"), r.get("round"), " · replay" if r.get("replay") else ""))
    return "\n".join(lines)


def format_status(res):
    r = res or {}
    lines = ["[reviewloop] state=%s · ok=%s · stale=%s · round=%s" % (
        r.get("state"), r.get("ok"), r.get("stale"), r.get("round"))]
    lines.append("  " + str(r.get("message") or ""))
    if r.get("codes"):
        lines.append("  codes: " + " / ".join(r["codes"]))
    nxt = r.get("next") or {}
    if nxt.get("command"):
        lines.append("  下一步（%s）：%s" % (nxt.get("step"), nxt.get("command")))
    return "\n".join(lines)


def _emit(payload, as_json, formatter):
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    else:
        sys.stdout.write(formatter(payload) + "\n")


def _input_error(message, as_json):
    payload = {"ok": False, "state": "invalid", "error": "INPUT_INVALID", "message": str(message)}
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    else:
        sys.stderr.write("[reviewloop] 输入不合法：%s\n" % message)


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        prog="reviewloop.py",
        description="审片回执闭环：prepare 发绑定模板 / score 复算+台账+归档 / status / history（纯 stdlib，不调模型 API）",
        epilog="退出码：0 通过 / 1 不通过或回执不可信 / 2 输入不合法或写盘失败（skipped 不等于通过）")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("prepare", "score", "status", "history"):
        p = sub.add_parser(name)
        p.add_argument("--work", default="work", help="中间产物目录（相对 cwd；默认 work）")
        p.add_argument("--film", default="", help="film.json 路径（默认 <work>/../film.json）")
        p.add_argument("--review-dir", default="", help="评审目录（默认 <work>/review）")
        p.add_argument("--out", default="", help="成片路径（可省）")
        p.add_argument("--ledger", default="", help="问题台账 JSON 路径（默认 <work>/issues.json）")
        p.add_argument("--json", action="store_true", dest="as_json", help="stdout 只输出 JSON")
        if name == "score":
            p.add_argument("--revisions", default="", metavar="JSON",
                           help='本轮各 owner_stage 的 revision，如 {"visual": "r2"}')
    args = ap.parse_args(argv)
    common = dict(work=args.work, film=args.film or None, review_dir=args.review_dir or None,
                  out=args.out or None, ledger_path=args.ledger or None)
    if args.cmd == "prepare":
        try:
            payload = prepare(**common)
        except (OSError, ValueError) as exc:
            _input_error(exc, args.as_json)
            return 2
        _emit(payload, args.as_json, format_status)
        return 0
    if args.cmd == "score":
        revs = None
        if args.revisions:
            try:
                revs = json.loads(args.revisions)
            except ValueError as exc:
                _input_error("--revisions 不是合法 JSON：%s" % exc, args.as_json)
                return 2
            if not isinstance(revs, dict):
                _input_error("--revisions 必须是 JSON 对象，如 {\"visual\": \"r2\"}", args.as_json)
                return 2
        try:
            payload = score(revisions=revs, **common)
        except (OSError, ValueError) as exc:
            _input_error(exc, args.as_json)
            return 2
        _emit(payload, args.as_json, format_score)
        return 0 if payload.get("passed") else 1
    if args.cmd == "status":
        try:
            payload = status(**common)
        except Exception as exc:                         # noqa: BLE001
            _input_error("status 失败：%s: %s" % (type(exc).__name__, exc), args.as_json)
            return 2
        _emit(payload, args.as_json, format_status)
        return 0
    if args.cmd == "history":
        try:
            payload = history(**common)
        except (OSError, ValueError) as exc:
            _input_error(exc, args.as_json)
            return 2
        _emit(payload, args.as_json, lambda r: "[reviewloop] " + str(r.get("message") or ""))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
