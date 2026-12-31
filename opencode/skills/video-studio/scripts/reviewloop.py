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
import re
import subprocess
import sys
import time
import uuid

# 捕获引入时的 subprocess.run 引用：ffprobe 探测走它，不受测试/调用方 patch RL.subprocess.run 影响
# （否则 refresh_r1 的 mock 断言会把一次时长探测误算成一次内部子进程调用）。
_RAW_RUN = subprocess.run

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import evidencepack as EP                                  # noqa: E402
import issueledger as IL                                 # noqa: E402
import reviewkit as RK                                   # noqa: E402
import reviewpacket as RP                                # noqa: E402
import reviewscore as RS                                 # noqa: E402

SCHEMA = 1
KIND = "video-studio.reviewloop"
SCORE_KIND = "video-studio.reviewloop.score"
FRAME_EXTS = EP._FRAME_EXTS
HISTORY_MAX = 200
ISSUED_MAX = 200

# P0-6：规则/评估器版本随回执、评分、历史一起冻结（审片结论可追溯到当时口径）。
RULE_VERSION = "review-rules/2026-12"
EVALUATOR_VERSION = "reviewloop@1.3.0"
DURATION_TOLERANCE_S = 3.0     # 评审声称的时长与 ffprobe/默认时长偏差上限（秒）
QUOTE_MIN_HITS = 2             # 证据里引号引用的上屏文字必须在渲染材料/源文件里至少命中 2 次
CLAIM_STRICT_POLICY = "strict"   # 回执 loop.claimPolicy=strict 或 --strict-claims 才把锚点/引用/时长缺失升级为阻断
PAIRWISE_LIMIT = 2             # 换位双跑（A/B 交换各评一次）最多消耗的次数
SCHEMA_MAX_ATTEMPTS = 2        # 回执 schema 校验不通过最多给 2 次机会（首轮 + 重试 1 次），再不合格记 invalid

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


def _mutation_state(paths):
    """"改了什么"指纹（P0-6 verifiedAfterMutation）：剧本/时间轴/设计/人工覆盖层/成片登记。

    不纳入 gates/QC/证据索引：只关心"评审所看的材料/输入是否在评审后被改过"。
    不一致 -> 旧回执判 INPUTS_CHANGED_AFTER_REVIEW（不能拿改前结论结项）。
    """
    root = paths["root"]
    items = []
    for label, p in (("film", paths.get("film") or os.path.join(root, "film.json")),
                     ("timeline", os.path.join(paths["work"], "timeline.json")),
                     ("design", os.path.join(paths["work"], "design.json")),
                     ("overrides", os.path.join(paths["work"], "overrides.json")),
                     ("source", os.path.join(paths["review"], "_source.json"))):
        try:
            data = _read_bytes(p)
            items.append([label, _rel(p, root), len(data), _sha256_bytes(data)])
        except OSError:
            items.append([label, _rel(p, root), None, None])
    raw = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return {"sha256": _sha256_bytes(raw.encode("utf-8")), "files": items}


def _evidence_binding(review_abs, root, materials, paths):
    """证据代次/帧哈希（P0-6 旧图不得审新内容）：从 EVIDENCE.json 与当前帧材料汇总。

    返回 {fingerprint, generation, snapshotSha256, frameHashes:{rel:{sha256,generation}}, ok, reason}。
    旧工程没有 EVIDENCE.json 时 ok=False 但 generation 仍可由 _source.json 派生（兼容旧流程）。
    """
    ev_path = os.path.join(review_abs, "EVIDENCE.json")
    ev, status, _err = EP._read_json_file(ev_path) if os.path.isfile(ev_path) else (None, "missing", "")
    gen = None
    fp = None
    snap = None
    reason = ""
    if status == "ok" and isinstance(ev, dict) and ev.get("kind") == EP.KIND:
        gen = ev.get("generation")
        fp = ev.get("fingerprint")
        snap = ev.get("snapshotSha256")
    elif status != "missing":
        reason = "EVIDENCE.json 不可用（%s）" % status
    if not gen:
        try:
            meta, mst, _merr = EP._read_json_file(os.path.join(review_abs, "_source.json"))
            if mst == "ok" and isinstance(meta, dict):
                if meta.get("generation") not in (None, ""):
                    gen = str(meta.get("generation"))
                else:
                    core = [meta.get("mp4"), meta.get("size"), meta.get("mtime"), meta.get("frames")]
                    if any(x is not None for x in core):
                        raw = json.dumps(core, ensure_ascii=False, separators=(",", ":"))
                        gen = "gen-" + _sha256_bytes(raw.encode("utf-8"))[:12]
        except Exception:                               # noqa: BLE001
            pass
    hashes = {}
    for m in materials:
        role = str(m.get("role") or "")
        if not role.startswith("frame:"):
            continue
        hashes[m.get("path")] = {"sha256": m.get("sha256"), "bytes": m.get("bytes"),
                                  "generation": gen}
    return {"fingerprint": fp, "generation": gen, "snapshotSha256": snap,
            "frameHashes": hashes, "ok": status == "ok", "reason": reason}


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
    mut = _mutation_state(paths)
    evb = _evidence_binding(review_abs, root, materials, paths)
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
        "mutationSha256": mut["sha256"],
        "evidenceFingerprint": evb["fingerprint"],
        "evidenceGeneration": evb["generation"],
        "frameHashes": evb["frameHashes"],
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


def _derived_qc_conclusions(gates_doc, ignore_review_echo=False):
    """按 gates.render_report 的结论分支推出当前账本允许出现的结论类别集合；读不到返回 None。

    ignore_review_echo=True 时先去掉由 reviewloop 复算结果派生的 R1 行再推导。
    用途：R1 在评审通过后由 fail 翻成 pass 时，QC 结论会从“未通过”变成
    “有条件通过/通过”。旧回执绑定的是翻转前的 QC 文本，这一行是 R1 回声而不是
    对作品的篡改；两边的结论类别都应被视为合法自动结论。真正由 G 系列门禁失败
    推导出的“未通过”去掉 R1 后仍会推出“未通过”，不会因此被洗成“通过”。
    """
    if not isinstance(gates_doc, dict):
        return None
    items = gates_doc.get("items") if isinstance(gates_doc.get("items"), list) else []
    if ignore_review_echo:
        items = [x for x in items if not (isinstance(x, dict) and str(x.get("id") or "") == "R1")]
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
    # R1 回声豁免：评审通过后重跑 --stage review 会把 R1 从 fail 翻成 pass，QC 结论随之
    # 从“未通过”变为“有条件通过/通过”。旧回执绑定的是翻转前的自动结论行；只要该类别
    # 等于“去掉 R1 后账本推导出的结论”，就视作合法的自动回声并归一化，避免刚通过的回执
    # 被自己判成 QC_REPORT_CHANGED（实测 R14 通过后即因此被迫重评 R15）。
    echo = _derived_qc_conclusions(gates_doc, ignore_review_echo=True)
    r1_status = ""
    if isinstance(gates_doc, dict):
        for _it in (gates_doc.get("items") or []):
            if isinstance(_it, dict) and str(_it.get("id") or "") == "R1":
                r1_status = str(_it.get("status") or "")
                break
    # R1 已翻 pass 时，旧回执绑定的“未通过”只可能是 R1 fail 时期的回声：G 系列门禁若有
    # 真 fail，去掉 R1 后 echo 仍为“未通过”，不会落入这里的豁免。
    r1_echo_fail = bool(r1_status == "pass" and echo is not None and "未通过" not in echo)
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
                # 合法自动类别归一到同一个占位（不保留类别名），R1 翻转前后摘要稳定。
                s = "<auto-conclusion>"
            elif r1_status == "pass" and echo is not None and kind in echo:
                # 只有 R1 已翻 pass 时，旧回执里去掉 R1 后账本推出的类别才作为回声豁免；
                # R1 仍 fail/skipped 时不会拿 echo 放行手工改写（收紧，防借回声洗掉篡改）。
                s = "<auto-conclusion>"
            elif kind == "未通过" and r1_echo_fail:
                # 旧回执绑定的是 R1 fail 时期的“未通过”；刷新后当前结论已变为
                # “有条件通过/通过”，两边归一到同一占位。
                s = "<auto-conclusion>"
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
            "missingMaterials", "frameSource", "gatesStateSha256", "qcReportSha256",
            # P0-6：输入变更指纹 / 证据代次（旧发放记录缺这些键时按兼容口径跳过比对）
            "mutationSha256", "evidenceGeneration")
    return dict((k, bundle.get(k)) for k in keys)


def _mutation_codes(issued, meta_binding, bundle):
    """P0-6 verifiedAfterMutation：评审发放/评分后输入（时间轴/剧本/设计/覆盖层/成片登记）是否被改。

    只在发放记录带 mutationSha256 时比对（旧模板兼容）；mismatch -> INPUTS_CHANGED_AFTER_REVIEW。
    证据代次（evidenceGeneration）变化且发放记录带该字段 -> EVIDENCE_GENERATION_CHANGED。
    """
    codes = []
    if not isinstance(issued, dict):
        return codes
    for key, code in (("mutationSha256", "INPUTS_CHANGED_AFTER_REVIEW"),
                      ("evidenceGeneration", "EVIDENCE_GENERATION_CHANGED")):
        if key not in issued:
            continue
        want = issued.get(key)
        if key == "evidenceGeneration" and not want:
            continue
        mb = meta_binding.get(key) if isinstance(meta_binding, dict) else None
        if bundle.get(key) != want:
            codes.append(code)
        if mb is not None and mb != want:
            codes.append("RECEIPT_BINDING_MISMATCH")
    return codes


def _verified_after_mutation(issued, bundle):
    """当前材料相对发放时是否未被改动（True=评审看的就是现在这份；False=改过，旧结论不能结项）。"""
    if not isinstance(issued, dict) or "mutationSha256" not in issued:
        return True
    return issued.get("mutationSha256") == bundle.get("mutationSha256")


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
        # P1-1/P1-10：定位器 / 根因 id / 重确认标记原样带进台账适配层
        for key in ("locator", "root_cause_id", "reconfirm"):
            if issue.get(key) is not None:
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


def apply_review_to_ledger(prev_ledger, issues, round_no, stage_revisions, content_hash=None):
    """reviewscore issues -> issueledger.carry_forward 结果（**不写盘**）。

    返回 issueledger.carry_forward 的原样 dict：{ok, ledger, violations, violation_details, stale}。
    违规时调用方绝不能 save（本函数也不写）；issues 结构不合法抛 ValueError。
    content_hash（P1-1）：当前内容指纹，用于绑定问题并在内容变化时自动标 stale。
    """
    prev = prev_ledger if isinstance(prev_ledger, dict) else _empty_ledger()
    current = review_issues_to_current(issues, prev)
    return IL.carry_forward(prev, current, round_no, stage_revisions or {}, content_hash=content_hash)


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
        # 本轮合法目标状态（供评审者与预检参考）：闭环规则要求 VERIFIED 只能
        # 验证上轮已 RESOLVED 的同一 fix_revision；上轮 OPEN 的修复本轮最多先 RESOLVED。
        prev = str(row.get("status") or "OPEN").upper()
        if prev == "RESOLVED":
            item["legal_next"] = "RESOLVED / VERIFIED（必须沿用同一 fix_revision）"
        elif prev in ("VERIFIED", "WONT_FIX"):
            item["legal_next"] = prev
        else:
            item["legal_next"] = "OPEN / IN_PROGRESS / RESOLVED（本轮不可直接 VERIFIED） / WONT_FIX"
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


def _archive_loop_state(review_abs, loop_path):
    """把现有 LOOP.json 原样归档到 history/superseded/ 后再移除（--reset-loop 用）。

    损坏的 LOOP.json 不能直接删：里面可能还有可人工恢复的轮次/发放记录。先按字节
    备份（即使不是合法 UTF-8 也保留原样），写成功后才删除原文件；归档失败则抛 OSError，
    原 LOOP.json 保持不动（不留“已删但没备份”的窗口）。
    """
    if not os.path.isfile(loop_path):
        return ""
    hist = os.path.join(review_abs, "history", "superseded")
    os.makedirs(hist, exist_ok=True)
    dest = os.path.join(hist, "LOOP-%s.json" % _stamp())
    n = 1
    while os.path.exists(dest):
        n += 1
        dest = os.path.join(hist, "LOOP-%s-%d.json" % (_stamp(), n))
    with open(loop_path, "rb") as fh:
        raw = fh.read()
    with open(dest, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.remove(loop_path)
    return dest


def _stamp():
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


# ---------------------------------------------------------------- 评审真实性检查（P0-6）
def _schema_path():
    return os.path.normpath(os.path.join(_HERE, "..", "schemas", "review.schema.json"))


def _present(v):
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (list, tuple, dict)):
        return len(v) > 0
    return True


def validate_receipt_schema(body):
    """回执 JSON schema 校验：优先 schemas/review.schema.json + jsonschema（惰性导入）；
    缺 jsonschema 或 schema 文件时回退内置结构校验（与 reviewscore 的 error 口径对齐）。
    返回 {valid, errors:[...], validator, available}。
    """
    errs = []
    p = _schema_path()
    schema = None
    if os.path.isfile(p):
        data, st, _e = EP._read_json_file(p)
        if st == "ok" and isinstance(data, dict):
            schema = data
    try:
        import jsonschema  # type: ignore
    except Exception:                                   # noqa: BLE001
        jsonschema = None
    if schema is not None and jsonschema is not None:
        try:
            cls = getattr(jsonschema, "Draft7Validator", None) or jsonschema.validators.validator_for(schema)
            v = cls(schema)
            for err in sorted(v.iter_errors(body), key=lambda e: list(e.absolute_path)):
                loc = "/".join(str(x) for x in err.absolute_path) or "$"
                errs.append("%s: %s" % (loc, err.message))
            return {"valid": not errs, "errors": errs[:20], "validator": "jsonschema", "available": True}
        except Exception as exc:                        # noqa: BLE001
            errs.append("jsonschema 校验异常：%s" % exc)
    if not isinstance(body, dict):
        return {"valid": False, "errors": ["顶层不是对象"], "validator": "builtin", "available": True}
    if not isinstance(body.get("dimensions"), dict):
        errs.append("$: 缺 dimensions 对象")
    else:
        for dim in RS.DIMENSION_IDS:
            ent = body["dimensions"].get(dim)
            if ent is None:
                continue
            if not isinstance(ent, dict):
                errs.append("dimensions/%s: 必须是对象" % dim)
                continue
            sc = ent.get("score")
            if sc is not None and (isinstance(sc, bool) or not isinstance(sc, (int, float)) or sc < 0 or sc > 100):
                errs.append("dimensions/%s/score: 必须是 0-100 数字或 null" % dim)
    issues = body.get("issues")
    if issues is not None and not isinstance(issues, list):
        errs.append("issues: 必须是数组")
    for i, it in enumerate(issues or []):
        if not isinstance(it, dict):
            errs.append("issues/%d: 必须是对象" % i)
            continue
        if not isinstance(it.get("id"), str) or not it.get("id").strip():
            errs.append("issues/%d/id: 必须是非空字符串" % i)
        if it.get("severity") not in RS.SEVERITIES:
            errs.append("issues/%d/severity: 不在 %s 里" % (i, "/".join(RS.SEVERITIES)))
        if it.get("status") not in RS.ISSUE_STATUSES:
            errs.append("issues/%d/status: 不在 %s 里" % (i, "/".join(RS.ISSUE_STATUSES)))
        if it.get("status") == "RESOLVED" and not _present(it.get("fix_revision")):
            errs.append("issues/%d: RESOLVED 必须带 fix_revision" % i)
    claimed = body.get("claimed")
    if claimed is not None:
        if not isinstance(claimed, dict):
            errs.append("claimed: 必须是对象或 null")
        else:
            cw = claimed.get("weighted_score")
            if cw is not None and (isinstance(cw, bool) or not isinstance(cw, (int, float))):
                errs.append("claimed/weighted_score: 必须是数字或 null")
            if isinstance(claimed.get("blocking_issue_count"), bool) or not isinstance(claimed.get("blocking_issue_count"), int):
                errs.append("claimed/blocking_issue_count: 必须是整数")
            for f in ("passed", "delivery_allowed"):
                if not isinstance(claimed.get(f), bool):
                    errs.append("claimed/%s: 必须是布尔" % f)
    return {"valid": not errs, "errors": errs[:20], "validator": "builtin",
            "available": schema is None or jsonschema is None}


# ---- 锚点 / 引文 / 时长 / 预算 / pairwise ----
_ANCHOR_RE = r"(?:\d+(?:\.\d+)?\s*(?:s\b|秒)|\b\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\b|frame\s*#?\d+|帧\s*#?\d+|第\s*\d+\s*帧|[0-9]{2}_[^\s/]*\.(?:png|jpg|jpeg|webp))"
_QUOTE_RES = (r"\u201c([^\u201d]{2,40})\u201d", r"\u300c([^\u300d]{2,40})\u300d",
              r"\u300e([^\u300f]{2,40})\u300f", r'"([^"\n]{2,40})"')


def _has_anchor(text):
    return bool(re.search(_ANCHOR_RE, str(text or ""), re.I))


def _quotes_in(text):
    out = []
    raw = str(text or "")
    for pat in _QUOTE_RES:
        for m in re.finditer(pat, raw):
            q = m.group(1).strip()
            if q and q not in out:
                out.append(q)
    return out


def _text_corpus(work_abs, film=None, review_abs=None):
    """渲染材料/源文件里的文本集合（核对引号引用的上屏文字是否真存在）。"""
    chunks = []
    root = os.path.dirname(os.path.abspath(work_abs))
    paths = [film or os.path.join(root, "film.json"), os.path.join(work_abs, "timeline.json"),
             os.path.join(work_abs, "design.json"), os.path.join(work_abs, "overrides.json"),
             os.path.join(work_abs, "tts.json"), os.path.join(work_abs, "sub.srt"),
             os.path.join(work_abs, "storyboard.json")]
    if review_abs:
        paths.append(os.path.join(review_abs, "PACKET.md"))
    for p in paths:
        if not p or not os.path.isfile(p):
            continue
        try:
            if p.lower().endswith(".md") or p.lower().endswith(".srt"):
                chunks.append(_read_text(p))
            else:
                doc = json.loads(_read_text(p))
                chunks.append(json.dumps(doc, ensure_ascii=False))
        except (OSError, ValueError):
            continue
    return "\n".join(chunks)


def _probe_duration(mp4, timeout=20):
    """ffprobe 读成片时长（秒）；找不到 ffprobe/失败返回 None（不猜）。"""
    if not mp4 or not os.path.isfile(str(mp4)):
        return None
    try:
        import exec_locate as EL
        got = EL.locate("ffprobe")
        fp = got[0] if got and got[0] else None
    except Exception:                                   # noqa: BLE001
        fp = None
    if not fp:
        return None
    try:
        cp = _RAW_RUN([fp, "-v", "error", "-show_entries", "format=duration",
                             "-of", "default=nokey=1:noprint_wrappers=1", str(mp4)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        val = float((cp.stdout or "").strip().splitlines()[0])
        return round(val, 3) if val >= 0 else None
    except Exception:                                   # noqa: BLE001
        return None


def _budget_limits(receipt_budget=None, state=None):
    """预算上限合并：默认 RP.DEFAULT_BUDGET < LOOP.json.budgetLimits < 回执 budget.limits。"""
    limits = dict(RP.DEFAULT_BUDGET)
    cands = []
    if isinstance(state, dict):
        cands.append(state.get("budgetLimits"))
    if isinstance(receipt_budget, dict):
        cands.append(receipt_budget.get("limits"))
    for src in cands:
        if isinstance(src, dict):
            for k in RP.BUDGET_KEYS:
                v = src.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    limits[k] = v
    return limits


def _budget_used(state, receipt_budget=None):
    """预算已用量：LOOP.json 记录与回执自报 used 取较大者（不让人把自己报小）。"""
    base = dict((k, 0) for k in RP.BUDGET_KEYS)
    sb = state.get("budgetUsed") if isinstance(state, dict) and isinstance(state.get("budgetUsed"), dict) else {}
    for k in RP.BUDGET_KEYS:
        v = sb.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            base[k] = max(base[k], v)
    hist = state.get("history") if isinstance(state, dict) else None
    if isinstance(hist, list) and hist:
        base["visualRounds"] = max(base["visualRounds"], len(hist))
    if isinstance(receipt_budget, dict) and isinstance(receipt_budget.get("used"), dict):
        for k in RP.BUDGET_KEYS:
            v = receipt_budget["used"].get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                base[k] = max(base[k], v)
    return base


def _pairwise_check(receipt, state=None, limits=None):
    """换位双跑 pairwise（P0-6，可选）：A/B 交换各评一次，两次都选同一个非 tie 候选才采纳。

    receipt['pairwise'] 形如 {candidate:'B', baseline:'A', raters:[{order:'AB', preference:'A'},
    {order:'BA', preference:'A'}]}。返回 {requested, agree, adopted, orders, preferences, reason, budgetOk, used}。
    """
    out = {"requested": False, "agree": False, "adopted": None, "ok": False,
           "reason": "未启用 pairwise（默认关闭）", "used": 0, "limit": PAIRWISE_LIMIT}
    pw = receipt.get("pairwise") if isinstance(receipt, dict) else None
    if pw is None:
        return out
    out["requested"] = True
    if not isinstance(pw, dict):
        out["reason"] = "pairwise 必须是对象"
        return out
    raters = pw.get("raters") if isinstance(pw.get("raters"), list) else (pw.get("runs") or [])
    used = len(raters) if isinstance(raters, list) else 0
    st_used = 0
    try:
        st_used = int((state or {}).get("budgetUsed", {}).get("pairwise") or 0)
    except Exception:                                   # noqa: BLE001
        st_used = 0
    out["used"] = max(used, st_used)
    out["budgetOk"] = out["used"] <= PAIRWISE_LIMIT
    if not isinstance(raters, list) or len(raters) < 2:
        out["reason"] = "pairwise 需要两次换位评审（order=AB 与 order=BA）"
        return out
    orders, prefs = [], []
    for i, r in enumerate(raters[:2]):
        if not isinstance(r, dict):
            out["reason"] = "pairwise.raters[%d] 不是对象" % i
            return out
        order = str(r.get("order") or "").upper()
        pref = str(r.get("preference") if r.get("preference") is not None else (r.get("winner") or "")).upper()
        if order not in ("AB", "BA"):
            out["reason"] = "pairwise.raters[%d].order 必须是 AB 或 BA" % i
            return out
        if pref not in ("A", "B", "TIE"):
            out["reason"] = "pairwise.raters[%d].preference 必须是 A/B/TIE" % i
            return out
        orders.append(order)
        prefs.append(pref)
    out["orders"], out["preferences"] = orders, prefs
    if sorted(orders) != ["AB", "BA"]:
        out["reason"] = "pairwise 两次评审必须一次 AB 一次 BA（换位双跑）"
        return out
    if not out["budgetOk"]:
        out["reason"] = "pairwise 超出预算（已用 %d / 上限 %d）" % (out["used"], PAIRWISE_LIMIT)
        return out
    if prefs[0] == "TIE" or prefs[1] == "TIE" or prefs[0] != prefs[1]:
        out["reason"] = "两次换位评审结论不一致（%s vs %s）：不采纳" % (prefs[0], prefs[1])
        return out
    base = str(pw.get("baseline") or "A").upper()
    cand = str(pw.get("candidate") or "B").upper()
    adopted = base if prefs[0] == "A" else cand
    out.update({"agree": True, "adopted": adopted, "ok": True,
                "reason": "两次换位评审一致选择 %s：可采纳" % adopted})
    return out


def _model_claim_checks(body, paths, bundle, strict=False):
    """P0-6 评审声称核验：锚点 / 引文原文命中（>=2 次）/ 时长偏差（<=3s）。

    默认只记 warnings（advisory）；strict=True（回执 loop.claimPolicy=strict 或 --strict-claims）才升级为 codes。
    返回 {checks, warnings, codes}。
    """
    warnings, codes = [], []
    dims = body.get("dimensions") if isinstance(body.get("dimensions"), dict) else {}
    anchors_missing = []
    quotes = []
    for dim_id in RS.DIMENSION_IDS:
        ent = dims.get(dim_id)
        if not isinstance(ent, dict) or ent.get("score") is None:
            continue
        ev = ent.get("evidence")
        txt = ev if isinstance(ev, str) else json.dumps(ev, ensure_ascii=False)
        if not _has_anchor(txt):
            anchors_missing.append(dim_id)
        for q in _quotes_in(txt):
            if q not in quotes:
                quotes.append(q)
    for it in body.get("issues") or []:
        if isinstance(it, dict) and _present(it.get("evidence")):
            txt = it["evidence"] if isinstance(it["evidence"], str) else json.dumps(it["evidence"], ensure_ascii=False)
            for q in _quotes_in(txt):
                if q not in quotes:
                    quotes.append(q)
    corpus = _text_corpus(paths["work"], film=paths.get("film"), review_abs=paths["review"])
    quote_results = []
    for q in quotes[:20]:
        hits = corpus.count(q)
        quote_results.append({"quote": q, "hits": hits, "verified": hits >= QUOTE_MIN_HITS})
        if hits < QUOTE_MIN_HITS:
            warnings.append("REVIEW_CLAIM_QUOTE_UNVERIFIED")
            codes.append("REVIEW_CLAIM_QUOTE_UNVERIFIED")
    if anchors_missing:
        warnings.append("CLAIM_ANCHOR_MISSING:" + ",".join(anchors_missing))
        codes.append("CLAIM_ANCHOR_MISSING")
    # ---- 时长核验：ffprobe 成片 > packet.duration > timeline.total ----
    def _num(v):
        try:
            f = float(v)
            return f if f == f and f >= 0 else None
        except (TypeError, ValueError):
            return None
    mp4 = None
    meta, mst, _e = EP._read_json_file(os.path.join(paths["review"], "_source.json"))
    if mst == "ok" and isinstance(meta, dict) and isinstance(meta.get("mp4"), str):
        mp4 = meta["mp4"] if os.path.isabs(meta["mp4"]) else os.path.join(paths["review"], meta["mp4"])
    exp, src = None, "unavailable"
    if mp4:
        got = _probe_duration(mp4)
        if got is not None:
            exp, src = got, "ffprobe"
    pkt, pst, _pe = EP._read_json_file(os.path.join(paths["review"], "packet.json"))
    tl, tst, _te = EP._read_json_file(os.path.join(paths["work"], "timeline.json"))
    if exp is None and pst == "ok" and isinstance(pkt, dict) and _num(pkt.get("duration")) is not None:
        exp, src = _num(pkt.get("duration")), "packet"
    if exp is None and tst == "ok" and isinstance(tl, dict) and _num(tl.get("total")) is not None:
        exp, src = _num(tl.get("total")), "timeline"
    claimed_dur = None
    for key in ("observedDuration", "duration", "claimedDuration"):
        if body.get(key) is not None:
            claimed_dur = _num(body.get(key))
            break
    dur_check = {"expected": exp, "source": src, "claimed": claimed_dur, "tolerance": DURATION_TOLERANCE_S,
                 "status": "skipped", "ok": None}
    if exp is not None:
        if claimed_dur is None:
            dur_check.update({"status": "missing", "ok": None})
            warnings.append("CLAIM_DURATION_MISSING")
            codes.append("CLAIM_DURATION_MISSING")
        elif abs(claimed_dur - exp) <= DURATION_TOLERANCE_S:
            dur_check.update({"status": "pass", "ok": True, "delta": round(claimed_dur - exp, 3)})
        else:
            dur_check.update({"status": "fail", "ok": False, "delta": round(claimed_dur - exp, 3)})
            warnings.append("CLAIM_DURATION_MISMATCH")
            codes.append("CLAIM_DURATION_MISMATCH")
    if not strict:
        codes = []
    return {"checks": {"anchorsMissing": anchors_missing, "quotes": quote_results,
                       "duration": dur_check, "strict": bool(strict),
                       "policy": "enforce" if strict else "advisory"},
            "warnings": warnings, "codes": codes}

# ---------------------------------------------------------------- prepare
def prepare(work="work", film=None, review_dir=None, out=None, ledger_path=None, reset_loop=False,
            budget_limits=None):
    """刷新证据包并（必要时）发放绑定当前材料的新回执模板 -> dict（含 created/kept/round/binding...）。

    P0-6：先刷新 EVIDENCE 再 collect_bundle（证据代次/帧哈希进入 binding）；模板追加预算块、
    unverified[]、三问分开判、规则/评估器版本与 claimPolicy（默认 advisory）。
    """
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    root = paths["root"]
    review_abs = paths["review"]
    files = _review_files(review_abs)
    # 1) 先刷新只读证据包（只写 EVIDENCE.json/.md；失败不阻断模板发放，但如实报出）
    ev_summary = {}
    try:
        ev = EP.build(work=work, film=film, review_dir=review_dir, out=out)
        ev_summary = {"state": ev.get("state"), "ok": ev.get("ok"), "fingerprint": ev.get("fingerprint"),
                      "generation": ev.get("generation"), "error": ev.get("error")}
    except Exception as exc:                             # noqa: BLE001
        ev_summary = {"state": "error", "ok": False, "fingerprint": None, "generation": None,
                      "error": "%s: %s" % (type(exc).__name__, str(exc)[:160])}
    os.makedirs(review_abs, exist_ok=True)
    # 证据包刷新之后再打包材料：binding 里的证据代次/帧哈希才是当前这一版的
    bundle = collect_bundle(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    # LOOP.json 损坏时不能“就地重置”成默认状态：先归档原件，再由下面的流程重新发放
    # （旧 REVIEW/SCORE 会按普通过期回执归档，不丢原件）。仅在显式 --reset-loop 时走这条路。
    archived_loop = None
    if reset_loop:
        _archived = _archive_loop_state(review_abs, files["loop"])
        archived_loop = _rel(_archived, root) if _archived else None
    state, _had = _load_state(files["loop"])
    prev_ledger, _present = _load_ledger_file(paths["ledger"])
    if isinstance(budget_limits, dict):
        state["budgetLimits"] = _budget_limits({"limits": budget_limits}, state)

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
                       and meta["binding"].get("qcReportSha256") == bundle["qcReportSha256"]
                       and meta["binding"].get("mutationSha256") == bundle["mutationSha256"]
                       and meta["binding"].get("evidenceGeneration") == bundle["evidenceGeneration"])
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
        "状态迁移提示（模板每条 carried 带 legal_next）：上轮 OPEN 的问题即使本轮已修好，也只能先标 RESOLVED 并写 fix_revision，不能直接标 VERIFIED；上轮 RESOLVED 且同一 fix_revision 未变的，本轮核对后才可标 VERIFIED。填完先跑 python reviewloop.py check --work work --json 只读预检，再跑 score；预检不过时修正回执，避免评分后无法复评而作废一轮。",
        "只引用实际存在的证据文件；skipped / 无法验证不等于通过。不直调模型 API，本工具不做任何评审或放行决定。",
        "P0-6 真实性纪律：每条打分的 evidence 必须带帧文件名/时间码/帧号锚点（如 04.20s、00:00:04.200、00_s2_settle_04.20s.png）；引用上屏文字用引号标出，工具会核对原文命中（>=2 次）与时长偏差（<=3s，可用 observedDuration 填你读到的时长）。",
        "看不到/缺证据的维度：dimensions 写 score=null + evidence 写缺什么，并在 unverified[] 登记 {dimension, reason}；未验证维度不得打分（UNVERIFIED_DIMENSION_SCORED）。",
        "三问分开答（threeQuestions）：runs（工程能跑通）/ quality（视觉质量）/ after_edits（改完后仍正确）分别给结论与证据，不能互相顶替。",
        "预算块（budget）记录视觉轮次/听觉段数/重渲/导出上限；默认只警告，回执把 budget.enforce 设 true 或 score --enforce-budget 才阻断。",
        "review 闸（--stage accept --gate review）的语义是“独立终检结论已回收（无论通过还是不通过）”，不是“评审通过”；评审通过由 reviewscore + 本工具台账复算决定。不要在回执里把“review 闸未签”当成自己不能给出结论的理由。",
    ]
    budget_lim = _budget_limits(None, state)
    budget_used = _budget_used(state)
    budget_doc = RP.budget_block(budget_lim, budget_used, enforce=False)
    template = {
        "schema": 1,
        "ruleVersion": RULE_VERSION,
        "evaluatorVersion": EVALUATOR_VERSION,
        "loop": {"schema": 1, "receiptId": rid, "round": round_no, "issuedAt": issued_at,
                 "bundleSha256": binding["bundleSha256"], "contentHash": binding["contentHash"],
                 "binding": binding,
                 "claimPolicy": "advisory",
                 "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
                 "evidence": {"fingerprint": ev_summary.get("fingerprint"), "state": ev_summary.get("state"),
                              "generation": ev_summary.get("generation")}},
        "_instructions": instructions,
        "dimensions": dims,
        "issues": seeded,
        "claimed": None,
        "unverified": [],
        "threeQuestions": dict((k, {"verdict": None, "evidence": ""}) for k, _t, _q in RP.THREE_QUESTIONS),
        "budget": budget_doc,
    }
    _write_json(files["receipt"], template)
    state["issued"].append({"receiptId": rid, "round": round_no, "issuedAt": issued_at,
                            "bundleSha256": binding["bundleSha256"], "contentHash": binding["contentHash"],
                            "gatesStateSha256": binding["gatesStateSha256"],
                            "qcReportSha256": binding["qcReportSha256"],
                            "mutationSha256": binding.get("mutationSha256"),
                            "evidenceGeneration": binding.get("evidenceGeneration"),
                            "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION})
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
        "budget": budget_doc,
        "unverified": [],
        "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
        "carriedForward": [i.get("id") for i in seeded],
        "superseded": superseded,
        "supersededFiles": moved,
        "archivedLoop": archived_loop,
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


def score(work="work", film=None, review_dir=None, out=None, revisions=None, ledger_path=None,
          refresh_r1=False, amend=False, strict_claims=False, enforce_budget=False, pairwise=False):
    """复算一份已发放的回执 -> 评分结果 dict（写盘；输入/台账损坏抛 ValueError，写盘失败抛 OSError）。

    P0-6 可选参数（默认关闭，保持旧行为）：
      strict_claims   锚点/引文命中/时长核验缺失从警告升级为阻断码（也可由回执 loop.claimPolicy=strict 开启）
      enforce_budget  预算超限从警告升级为阻断码 REVIEW_BUDGET_EXCEEDED（也可由回执 budget.enforce=true 开启）
      pairwise        要求回执带 pairwise 换位双跑且两次一致才采纳（默认 off；开启后缺/不一致 -> PAIRWISE_* 码）
    """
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
    # 判据必须读**解包后的 body**：score 接受 {"review": {...}, "loop": {...}} 包装形态，
    # 读 raw 会把已填写的包装回执误判成“没有维度评分的空模板”（永远评不了）。
    _dims = body.get("dimensions") if isinstance(body.get("dimensions"), dict) else {}
    _scored = any(isinstance(v, dict) and v.get("score") is not None for v in _dims.values())
    # prepare 会给第 2 轮起的模板带入上轮未闭合项（每条带 carried=true）。它们只是种子，
    # 不代表评审者已作答：真正的作答要么给了任一维度分数，要么填了 claimed，要么新增/改写了
    # 非种子问题（carried 不为 True）。只认“没有任何非种子作答的模板”为空模板，
    # 否则有 OPEN 阻断项的工程从第 2 轮起，未填写的模板就会被当评分不通过归档掉。
    _issues = body.get("issues") if isinstance(body.get("issues"), list) else []
    _seeded_only = all(isinstance(it, dict) and it.get("carried") is True for it in _issues)
    if (not _scored and body.get("claimed") is None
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
    issued_pre, prior_pre = issued, prior    # 供下面的 schema 重试计数 / 归档判定使用
    amending = None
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
        # --amend 只纠正“未形成可信结论、尚未写台账”的失败回执（典型：VERIFY_BEFORE_FIX /
        # 字段错误导致 ok=false）。已通过或已写账的结论仍拒绝改后复评，保持防篡改。
        _amend_reason = ""
        if amend:
            old_base = os.path.join(root, prior.get("archive")) if prior.get("archive") else os.path.join(
                review_abs, "history", "round-%04d" % int(prior.get("round") or 0))
            old_doc, old_st, _old_err = EP._read_json_file(os.path.join(old_base, "SCORE.json"))
            if old_st == "ok" and isinstance(old_doc, dict):
                _ok = bool(old_doc.get("ok"))
                _passed = bool(old_doc.get("passed"))
                _written = bool((old_doc.get("ledger") or {}).get("written"))
                if _ok or _passed or _written:
                    _amend_reason = "该轮已形成可信结论或已写账（ok=%s passed=%s ledgerWritten=%s）：不得 amend，请重新 prepare 新一轮" % (_ok, _passed, _written)
                elif raw_round != prior.get("round") or int(state.get("lastRound", 0)) != int(prior.get("round") or 0) or issued.get("round") != raw_round:
                    _amend_reason = "该回执不是最近一轮未写账的失败回执（round=%r lastRound=%r issued=%r），不能 amend" % (raw_round, state.get("lastRound"), issued.get("round"))
                if not _amend_reason:
                    amending = prior
            else:
                _amend_reason = "找不到该回执的原评分归档，无法判断是否可 amend"
        if amending is None:
            return _invalid_result(["RECEIPT_ALREADY_SCORED"],
                                   (_amend_reason or "该回执已评分过（第 %s 轮），内容与评分时不同（评分后被修改）：不得复评；如要新一轮请重新 prepare")
                                   % (() if _amend_reason else (prior.get("round"),)), receipt_sha=receipt_sha,
                                   round_no=prior.get("round"), receipt_id=rid, stale=True)
    expected_round = int(state.get("lastRound", 0)) + 1
    if amending is not None:
        round_no = int(amending.get("round") or expected_round - 1)
    else:
        if raw_round != issued.get("round") or raw_round != expected_round:
            return _invalid_result(["RECEIPT_ROUND_STALE"],
                                   "回执轮次 %r 不是当前应评轮次 %s（发放时 %r）：该模板已过期，请重新 prepare"
                                   % (raw_round, expected_round, issued.get("round")),
                                   receipt_sha=receipt_sha, round_no=expected_round, receipt_id=rid, stale=True)
        round_no = expected_round

    # ---- P0-6：JSON schema 校验（一次重试后记 invalid，不消耗轮次的重试由 schemaAttempts 计数）----
    schema_doc = validate_receipt_schema(body)
    if not schema_doc.get("valid"):
        attempts = 0
        if isinstance(issued_pre, dict):
            try:
                attempts = int(issued_pre.get("schemaAttempts") or 0)
            except (TypeError, ValueError):
                attempts = 0
        attempts += 1
        retryable = attempts < SCHEMA_MAX_ATTEMPTS
        if isinstance(issued_pre, dict):
            issued_pre["schemaAttempts"] = attempts
            issued_pre["schemaErrors"] = list(schema_doc.get("errors") or [])[:10]
        if retryable:
            # 第 1 次不合格：只记录重试次数，不归档、不消耗轮次（评审员可直接修正回执再 score）
            _save_state(files["loop"], state)
            res = _invalid_result(["REVIEW_SCHEMA_INVALID"],
                                  "回执未通过 JSON schema 校验（第 %d/%d 次；可修正后重试 1 次）：%s"
                                  % (attempts, SCHEMA_MAX_ATTEMPTS, "；".join((schema_doc.get("errors") or [])[:4])),
                                  receipt_sha=receipt_sha, round_no=raw_round, receipt_id=rid, stale=False)
            res["schemaValidation"] = dict(schema_doc, attempts=attempts, status="retryable", retryable=True)
            res["ruleVersion"] = RULE_VERSION
            res["evaluatorVersion"] = EVALUATOR_VERSION
            return res
        # 第 2 次仍不合格：记 invalid 并归档（若本回执还没归档过），不写台账、不放行
        round_inv = int(raw_round) if isinstance(raw_round, int) and not isinstance(raw_round, bool) else 0
        if prior_pre is None and round_inv >= 1:
            inv_dir = os.path.join(review_abs, "history", "round-%04d" % round_inv)
            if os.path.exists(inv_dir):
                inv_dir = inv_dir + "-" + uuid.uuid4().hex[:4]
            try:
                os.makedirs(inv_dir, exist_ok=True)
                _atomic_write_text(os.path.join(inv_dir, "REVIEW.json"), raw_bytes.decode("utf-8"))
                rec_inv = {"round": round_inv, "at": _now(), "receiptId": rid, "receiptSha256": receipt_sha,
                           "bundleSha256": bundle["bundleSha256"], "passed": False, "ok": False,
                           "weightedScore": None, "ledgerWritten": False, "codes": ["REVIEW_SCHEMA_INVALID"],
                           "archive": _rel(inv_dir, root), "issueDimensions": {}, "invalid": "schema",
                           "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION}
                _write_json(os.path.join(inv_dir, "META.json"), rec_inv)
                _write_json(os.path.join(inv_dir, "SCORE.json"), res_inv := {
                    "schema": 1, "kind": SCORE_KIND, "generatedAt": _now(), "round": round_inv,
                    "receiptId": rid, "receiptSha256": receipt_sha, "stale": False, "ok": False,
                    "passed": False, "delivery_allowed": False, "weighted_score": None, "blocking": [],
                    "codes": ["REVIEW_SCHEMA_INVALID"], "warnings": [], "score": None,
                    "schemaValidation": dict(schema_doc, attempts=attempts, status="invalid", retryable=False),
                    "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
                    "replay": False, "message": "回执 schema 校验重试 %d 次后仍不合格，记 invalid" % SCHEMA_MAX_ATTEMPTS})
                _write_json(os.path.join(review_abs, "SCORE.json"), res_inv)
                state["lastRound"] = max(int(state.get("lastRound", 0) or 0), round_inv)
                state["history"].append(rec_inv)
                _save_state(files["loop"], state)
            except OSError:
                pass
        res = _invalid_result(["REVIEW_SCHEMA_INVALID"],
                              "回执 schema 校验连续 %d 次不合格：记 invalid，不写台账、不放行（请修正后 prepare 新一轮）"
                              % SCHEMA_MAX_ATTEMPTS, receipt_sha=receipt_sha, round_no=round_inv or raw_round,
                              receipt_id=rid, stale=True)
        res["schemaValidation"] = dict(schema_doc, attempts=attempts, status="invalid", retryable=False)
        res["ruleVersion"] = RULE_VERSION
        res["evaluatorVersion"] = EVALUATOR_VERSION
        return res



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
    mut_codes = _mutation_codes(issued, meta_binding, bundle)
    if mut_codes:
        codes.extend(mut_codes)
        stale = True
    codes.extend(_visual_codes(body, bundle))
    warnings = []
    if not bundle.get("sheet"):
        warnings.append("REVIEW_SHEET_MISSING")
    for name in bundle.get("missingMaterials") or []:
        warnings.append("PACKET_MATERIAL_MISSING:" + name)

    # ---- reviewscore 复算（规则不改）----
    raw_score = RS.evaluate(body)

    # ---- P0-6：未验证维度不得计为通过（显式 unverified[] 即使维度为 null 也要标出）----
    unv_rows = raw_score.get("unverified") or []
    explicit_unverified = bool(unv_rows)
    if explicit_unverified:
        dims_marked = [r.get("dimension") for r in unv_rows if isinstance(r, dict)]
        codes.append("REVIEW_UNVERIFIED_DIMENSIONS")
        warnings.append("未验证维度未计入通过：" + "、".join(str(d) for d in dims_marked))
    # ---- 三问分开判：显式把 run/quality/after_edits 任一判 FAIL -> 不放行 ----
    tq = body.get("threeQuestions") if isinstance(body.get("threeQuestions"), dict) else None
    tq_fail = []
    if tq:
        for k, _t, _q in RP.THREE_QUESTIONS:
            ent = tq.get(k)
            v = ent.get("verdict") if isinstance(ent, dict) else ent
            if isinstance(v, str) and v.strip().lower() in ("fail", "no", "false"):
                tq_fail.append(k)
    if tq_fail:
        codes.append("REVIEW_THREE_QUESTIONS_FAIL")
    # ---- P0-6 真实性核验：锚点 / 引文 / 时长（默认 advisory；strict 才升级为阻断码）----
    loop_policy = str((meta if isinstance(meta, dict) else {}).get("claimPolicy") or "").lower()
    body_policy = str((body.get("claimPolicy") if isinstance(body, dict) else "") or "").lower()
    strict = bool(strict_claims) or loop_policy == CLAIM_STRICT_POLICY or body_policy == CLAIM_STRICT_POLICY
    claim_res = _model_claim_checks(body, paths, bundle, strict=strict)
    for w in claim_res["warnings"]:
        if w not in warnings:
            warnings.append(w)
    for c in claim_res["codes"]:
        if c not in codes:
            codes.append(c)
    # ---- P0-6 预算跟踪：默认 advisory，显式 --enforce-budget 或回执 budget.enforce=true 才阻断 ----
    receipt_budget = body.get("budget") if isinstance(body.get("budget"), dict) else {}
    budget_enforce = bool(enforce_budget) or receipt_budget.get("enforce") is True
    budget_lim = _budget_limits(receipt_budget, state)
    budget_used = _budget_used(state, receipt_budget)
    budget_used["visualRounds"] = max(budget_used.get("visualRounds", 0), len(state.get("history") or []) + 1)
    budget_doc = RP.budget_block(budget_lim, budget_used, enforce=budget_enforce)
    if budget_doc["over"]:
        if budget_enforce:
            codes.append("REVIEW_BUDGET_EXCEEDED")
        else:
            warnings.append("REVIEW_BUDGET_OVER:" + ",".join(budget_doc["over"]))
    # ---- pairwise 换位双跑（默认关闭；--pairwise 开启时缺/不一致/超预算 -> 阻断码）----
    pw_res = _pairwise_check(body, state)
    if pairwise:
        if not pw_res["requested"]:
            codes.append("PAIRWISE_MISSING")
        elif not pw_res["agree"]:
            codes.append("PAIRWISE_NOT_AGREED")
        if pw_res["requested"] and not pw_res["budgetOk"]:
            codes.append("PAIRWISE_BUDGET_EXCEEDED")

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
            transition = apply_review_to_ledger(prev_ledger, issues, round_no, branches,
                                                content_hash=bundle.get("contentHash"))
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
    # ---- P0-6：FAIL 自动抽帧到 _failframes/（强制看帧；假片/缺 ffmpeg 如实记 skipped/failed，不影响评分）----
    fail_frames = {"dir": None, "attempted": 0, "extracted": [], "failed": [], "skipped": "本次未失败，无需抽 FAIL 帧"}
    if not passed and isinstance(issues, list):
        try:
            tl_doc, tl_st, _tl_e = EP._read_json_file(os.path.join(paths["work"], "timeline.json"))
            plan = RK.fail_frame_plan(issues, tl_doc if tl_st == "ok" else {})
            if plan:
                mp4 = None
                meta_s, ms, _me = EP._read_json_file(os.path.join(paths["review"], "_source.json"))
                if ms == "ok" and isinstance(meta_s, dict) and isinstance(meta_s.get("mp4"), str):
                    mp4 = meta_s["mp4"] if os.path.isabs(meta_s["mp4"]) else os.path.join(paths["review"], meta_s["mp4"])
                if not mp4 or not os.path.isfile(mp4):
                    fail_frames = {"dir": None, "attempted": len(plan), "extracted": [], "failed": [], "skipped": "成片不存在，无法自动抽 FAIL 帧"}
                elif os.path.getsize(mp4) < 2048:
                    # 占位/损坏的小文件不启 ffmpeg（夹具假片实测会拖慢评分）：如实标 skipped，不伪造帧
                    fail_frames = {"dir": None, "attempted": len(plan), "extracted": [], "failed": [],
                                   "skipped": "成片文件过小（%d 字节），疑似占位/损坏，未自动抽帧" % os.path.getsize(mp4)}
                else:
                    fail_frames = RK.extract_fail_frames(mp4, plan, os.path.join(paths["review"], "_failframes"))
                    if fail_frames.get("extracted"):
                        fail_frames["plan"] = plan
        except Exception as exc:                        # noqa: BLE001
            fail_frames = {"dir": None, "attempted": 0, "extracted": [], "failed": [],
                           "skipped": "FAIL 帧抽取异常：%s: %s" % (type(exc).__name__, str(exc)[:120])}
    result = {
        "schema": 1, "kind": SCORE_KIND, "generatedAt": _now(),
        "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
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
        # ---- P0-6 / P1-10 只增字段 ----
        "verifiedAfterMutation": bool(not stale and _verified_after_mutation(issued, bundle)),
        "mutation": {"sha256": bundle.get("mutationSha256"),
                     "issuedSha256": issued.get("mutationSha256"),
                     "files": [f[0] for f in ((bundle.get("mutationFiles") or []))]},
        "evidence": {"generation": bundle.get("evidenceGeneration"),
                     "frameHashes": bundle.get("frameHashes") or {},
                     "fingerprint": bundle.get("evidenceFingerprint")},
        "budget": budget_doc,
        "unverified": unv_rows,
        "threeQuestions": {"answers": tq or {}, "fail": tq_fail},
        "claimChecks": claim_res["checks"],
        "pairwise": pw_res,
        "schemaValidation": dict(schema_doc, attempts=int(issued.get("schemaAttempts") or 1) + 1,
                                 status="valid", retryable=False),
        "failFrames": fail_frames,
        "replay": False,
    }
    if amending is not None:
        result["amended"] = True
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
                   "archive": _rel(round_dir, root), "issueDimensions": issue_dims,
                   "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
                   "verifiedAfterMutation": result["verifiedAfterMutation"],
                   "budgetOver": budget_doc["over"],
                   "evidenceGeneration": bundle.get("evidenceGeneration")}
    if amending is not None:
        history_rec["amended"] = True
    _write_json(meta_path, history_rec)
    state["lastRound"] = round_no
    state["activeReceiptId"] = None
    state["history"].append(history_rec)
    _save_state(files["loop"], state)
    # 可选：评分通过后用同一命令刷新派生门禁 R1/QC 报告。默认保持旧行为（只复算），
    # CLI 的 --refresh-r1 显式开启；未通过不刷新，报告保持 fail。
    if refresh_r1:
        refresh = {"attempted": True, "rc": None, "ok": False, "message": ""}
        if not passed:
            refresh.update(attempted=False, message="本轮不放行：不刷新派生 R1（报告保持 fail）")
        else:
            render = os.path.join(_HERE, "render.py")
            film_path = film or os.path.join(paths["root"], "film.json")
            out_path = out or os.path.join(paths["root"], "out", "film.mp4")
            argv = [sys.executable, "-X", "utf8", render, "--script", str(film_path),
                    "--work", str(paths["work"]), "--out", str(out_path),
                    "--stage", "review", "--no-cost"]
            try:
                cp = subprocess.run(argv, cwd=paths["root"], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=300)
                refresh["rc"] = cp.returncode
                refresh["ok"] = cp.returncode == 0
                tail = (cp.stdout or "") + (cp.stderr or "")
                refresh["message"] = ("R1 已刷新" if cp.returncode == 0 else
                                      "R1 刷新失败，请手动运行 render.py --stage review") + "：" + tail.strip()[-400:]
            except Exception as exc:                     # noqa: BLE001
                refresh["message"] = "R1 刷新异常：%s: %s" % (type(exc).__name__, exc)
        result["r1Refresh"] = refresh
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
        "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
        "verifiedAfterMutation": None, "budget": None, "unverified": [], "claimChecks": None,
        "pairwise": None, "mutation": None,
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
        # 直接 prepare 会在 _load_state 处保留失败（坏 LOOP.json 不会被静默覆盖）；
        # 给出带 --reset-loop 的可执行恢复命令：先原样归档损坏状态到 history/superseded/，
        # 再发放新一轮回执（旧轮次历史留在归档里，不会悄悄丢）。
        res["next"] = {"step": "reset-loop",
                       "reason": "LOOP.json 损坏：用 --reset-loop 先把损坏状态原样归档到 work/review/history/superseded/，再重新 prepare 发放回执（不要直接删文件）",
                       "command": "python %s/reviewloop.py prepare --work %s --json --reset-loop" % (rel_script, work_arg)}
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
        mut_codes = _mutation_codes(issued, meta_binding, bundle)
        if mut_codes:
            codes.extend(mut_codes)
            stale = True
        res["binding"]["matches"] = not stale
        res["verifiedAfterMutation"] = bool(not stale and _verified_after_mutation(issued, bundle))
        res["mutation"] = {"sha256": bundle.get("mutationSha256"),
                           "issuedSha256": issued.get("mutationSha256")}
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
    # P0-6 只读体检：预算/未验证/三问/声称核验/pairwise（不改变既有 state 枚举与 stale 语义）
    try:
        rbud = (raw.get("budget") if isinstance(raw.get("budget"), dict) else {})
        res["budget"] = RP.budget_block(_budget_limits(rbud, state), _budget_used(state, rbud),
                                        enforce=(rbud.get("enforce") is True))
        res["unverified"] = raw.get("unverified") if isinstance(raw.get("unverified"), list) else []
        loop_policy = str(meta.get("claimPolicy") or "").lower()
        body_policy = str(raw.get("claimPolicy") or "").lower()
        res["claimChecks"] = _model_claim_checks(raw, paths, bundle,
                                                 strict=(loop_policy == CLAIM_STRICT_POLICY or body_policy == CLAIM_STRICT_POLICY))["checks"]
        res["pairwise"] = _pairwise_check(raw, state)
    except Exception:                                   # noqa: BLE001
        pass
    if stale:
        res["state"] = "stale"
        res["review"]["template"] = False
        res["message"] = "当前回执模板已过期或不可信（%s）：不能用于放行" % " / ".join(codes)
        reason = "材料已变/回执过期：归档旧回执并发放绑定当前材料的新一轮模板"
        # 只读提示：仅 QC 报告摘要变化时，区分“机器门禁结论变了”和“只是 R1 结论行回声”。
        # 不改绑定规则（仍要 prepare 发新轮），但把最小动作说清楚，避免把流程回声误当作品回归。
        if codes == ["QC_REPORT_CHANGED"]:
            res["message"] += "；仅 QC-REPORT 的规范化摘要变化（可能是 R1 由 fail 翻 pass 的结论行回声），G 系列门禁摘要未变"
            reason = ("仅 QC 报告内容摘要变化（如 R1 结论行回声）：归档旧回执后 prepare 发放新一轮；"
                      "若确认只是 R1 回声，无需改片，直接 prepare 并请评审同版复核")
        elif codes == ["GATES_STATE_CHANGED"]:
            reason = ("仅门禁结论状态变化（如重跑 QA 后某项结论翻转）：先查 work/gates.json 与 out/QC-REPORT.md 确认原因，"
                      "修好后 prepare 发放新一轮")
        res["next"] = {"step": "prepare", "reason": reason,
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
        blocking_now = list(score_doc.get("blocking") or [])
        ledger_now = score_doc.get("ledger") if isinstance(score_doc.get("ledger"), dict) else {}
        open_now = list(ledger_now.get("openBlocking") or [])
        only_signoff = bool(blocking_now == ["R-05"] and (not open_now or open_now == ["R-05"]))
        reason = "按 work/review/SCORE.json 的 codes/errors/mismatches/ledger 逐条修复；改完后重跑 render.py --stage review 并 reviewloop.py prepare 进入下一轮"
        if only_signoff:
            reason = ("评审加权已达线，唯一阻断是 R-05（人工签核尚未闭合）。review 闸语义是“独立终检结论已回收”，"
                      "不是“评审通过”：按 work/review/SCORE.json 与当前 review 结论由制作代理如实签 --stage accept --gate review --by <署名> 后，"
                      "reviewloop.py prepare 发新一轮，请评审同版复核 R-05；无需为它改片或改回执。")
        res["next"] = {"step": "fix", "reason": reason,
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


def check(work="work", film=None, review_dir=None, out=None, ledger_path=None, revisions=None):
    """只读预检：在 score 之前模拟回执填写与台账状态迁移，不写任何文件。

    重点拦截会导致已评分回执作废的台账违规（例如上轮 OPEN 直接写 VERIFIED），
    让评审员在提交前修正；不替代 score 的绑定校验与独立裁决。
    """
    paths = _paths(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    files = _review_files(paths["review"])
    out_doc = {"ok": False, "would_write": False, "round": None, "errors": [],
               "mismatches": [], "violations": [], "violationDetails": [],
               "blocking": [], "weighted_score": None, "legal": {}, "message": "",
               "ruleVersion": RULE_VERSION, "evaluatorVersion": EVALUATOR_VERSION,
               "schemaValidation": None, "claimChecks": None, "budget": None,
               "pairwise": None, "verifiedAfterMutation": None, "unverified": []}
    if not os.path.isfile(files["receipt"]):
        out_doc["message"] = "没有 REVIEW.json：先 prepare 并派独立评审填写"
        return out_doc
    try:
        raw = json.loads(_read_text(files["receipt"]))
    except (OSError, ValueError) as exc:
        out_doc["message"] = "REVIEW.json 读不了或不是合法 JSON：%s" % exc
        return out_doc
    if not isinstance(raw, dict):
        out_doc["message"] = "REVIEW.json 顶层不是对象"
        return out_doc
    if isinstance(raw.get("review"), dict):
        body = raw["review"]
    elif "dimensions" in raw:
        body = raw
    else:
        out_doc["message"] = "REVIEW.json 缺 dimensions 对象"
        return out_doc
    state, _ = _load_state(files["loop"])
    out_doc["round"] = int(state.get("lastRound", 0)) + 1
    try:
        branches = IL._coerce_revisions(revisions or {})
    except ValueError as exc:
        out_doc["message"] = "revisions 不合法：%s" % exc
        return out_doc
    prev_ledger, _ = _load_ledger_file(paths["ledger"])
    try:
        bundle = collect_bundle(work=work, film=film, review_dir=review_dir, out=out, ledger_path=ledger_path)
    except ValueError:
        bundle = None
    out_doc["schemaValidation"] = validate_receipt_schema(body)
    if not out_doc["schemaValidation"].get("valid"):
        out_doc["ok"] = False
        out_doc["message"] = "回执未通过 JSON schema 校验（score 第 1 次不消耗轮次，修正后可重试 1 次；再错记 invalid）：%s" % "；".join((out_doc["schemaValidation"].get("errors") or [])[:4])
        return out_doc
    if bundle is not None:
        meta = raw.get("loop") if isinstance(raw.get("loop"), dict) else {}
        issued = _find_issued(state, meta.get("receiptId")) if meta.get("receiptId") else None
        out_doc["verifiedAfterMutation"] = _verified_after_mutation(issued, bundle) if issued else None
        loop_policy = str(meta.get("claimPolicy") or "").lower()
        body_policy = str(body.get("claimPolicy") or "").lower()
        out_doc["claimChecks"] = _model_claim_checks(body, paths, bundle,
            strict=(loop_policy == CLAIM_STRICT_POLICY or body_policy == CLAIM_STRICT_POLICY))["checks"]
        rbud = body.get("budget") if isinstance(body.get("budget"), dict) else {}
        out_doc["budget"] = RP.budget_block(_budget_limits(rbud, state),
            dict(_budget_used(state, rbud), visualRounds=max(_budget_used(state, rbud).get("visualRounds", 0), int(state.get("lastRound", 0) or 0) + 1)),
            enforce=(rbud.get("enforce") is True))
        out_doc["pairwise"] = _pairwise_check(body, state)
        out_doc["unverified"] = body.get("unverified") if isinstance(body.get("unverified"), list) else []
    issue_rows = {str(r.get("id")): r for r in (prev_ledger.get("issues") or []) if isinstance(r, dict)}
    for iid, row in issue_rows.items():
        prev_status = str(row.get("status") or "OPEN").upper()
        if prev_status == "RESOLVED":
            out_doc["legal"][iid] = "本轮可 RESOLVED（同一 fix_revision=%s）或 VERIFIED（同版复核）" % row.get("revision")
        elif prev_status in ("VERIFIED", "WONT_FIX"):
            out_doc["legal"][iid] = "已关闭（%s）；无需重新打开" % prev_status
        else:
            out_doc["legal"][iid] = "上轮 %s：本轮修复最多先标 RESOLVED，不可直接标 VERIFIED" % prev_status
    raw_score = RS.evaluate(body)
    out_doc["weighted_score"] = raw_score.get("weighted_score")
    out_doc["blocking"] = list(raw_score.get("blocking") or raw_score.get("blocking_issue_ids") or [])
    out_doc["errors"] = list(raw_score.get("errors") or [])
    out_doc["mismatches"] = list(raw_score.get("mismatches") or [])
    issues = body.get("issues") if isinstance(body.get("issues"), list) else []
    try:
        transition = apply_review_to_ledger(prev_ledger, issues, out_doc["round"], branches,
                                            content_hash=(bundle or {}).get("contentHash"))
        out_doc["violations"] = list(transition.get("violations") or [])
        out_doc["violationDetails"] = list(transition.get("violation_details") or [])
        out_doc["would_write"] = bool(raw_score.get("ok") and not out_doc["errors"]
                                     and not out_doc["mismatches"] and not out_doc["violations"])
    except ValueError as exc:
        out_doc["violations"] = ["LEDGER_INPUT_INVALID"]
        out_doc["violationDetails"] = [{"code": "LEDGER_INPUT_INVALID", "issue_id": None, "message": str(exc)}]
    out_doc["ok"] = bool(not out_doc["errors"] and not out_doc["mismatches"] and not out_doc["violations"]
                          and any(isinstance(v, dict) and v.get("score") is not None
                                  for v in (body.get("dimensions") or {}).values()))
    if out_doc["ok"]:
        out_doc["message"] = "预检通过：回执自洽、台账迁移合法（weighted=%s, blocking=%s）；实际放行以 score 为准" % (
            out_doc["weighted_score"], out_doc["blocking"])
    else:
        hints = []
        if not issues and all(isinstance(v, dict) and v.get("score") is None or not v for v in (body.get("dimensions") or {}).values()):
            hints.append("回执还是未填写模板：先填写 dimensions/issues/claimed")
        for v in out_doc["violationDetails"]:
            hints.append("[%s] %s" % (v.get("code"), v.get("message")))
        out_doc["message"] = "预检未过（尚未写盘/不得 score 放行）：" + ("；".join(hints) if hints else "回执有字段错误或自证不一致")
    return out_doc


def format_check(d):
    r = d or {}
    lines = ["[reviewloop check] %s" % (r.get("message") or "")]
    if r.get("legal"):
        for iid, hint in r["legal"].items():
            lines.append("  %-6s %s" % (iid, hint))
    for v in r.get("violationDetails") or []:
        lines.append("  [台账预检][%s] %s" % (v.get("code"), str(v.get("message") or "")[:220]))
    lines.append("  预检：ok=%s · would_write=%s · round=%s" % (r.get("ok"), r.get("would_write"), r.get("round")))
    return "\n".join(lines)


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
                       "codes": rec.get("codes") or [], "archive": rec.get("archive"),
                       "ruleVersion": rec.get("ruleVersion"), "evaluatorVersion": rec.get("evaluatorVersion"),
                       "verifiedAfterMutation": rec.get("verifiedAfterMutation"),
                       "budgetOver": rec.get("budgetOver") or []})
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
    if r.get("verifiedAfterMutation") is not None:
        lines.append("  输入一致性（verifiedAfterMutation）：%s · 规则/评估器：%s / %s" % (
            r.get("verifiedAfterMutation"), r.get("ruleVersion"), r.get("evaluatorVersion")))
    lines.append("  结论：%s（ok=%s · passed=%s · ledger.written=%s · round=%s%s）" % (
        "PASS" if r.get("passed") else "FAIL", r.get("ok"), r.get("passed"),
        ledger.get("written"), r.get("round"), " · replay" if r.get("replay") else ""))
    return "\n".join(lines)


def format_status(res):
    r = res or {}
    if res.get("verifiedAfterMutation") is not None:
        lines = ["[reviewloop] state=%s · ok=%s · stale=%s · round=%s · verifiedAfterMutation=%s" % (
            res.get("state"), res.get("ok"), res.get("stale"), res.get("round"), res.get("verifiedAfterMutation"))]
    else:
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
    for name in ("prepare", "score", "check", "status", "history"):
        p = sub.add_parser(name)
        p.add_argument("--work", default="work", help="中间产物目录（相对 cwd；默认 work）")
        p.add_argument("--film", default="", help="film.json 路径（默认 <work>/../film.json）")
        p.add_argument("--review-dir", default="", help="评审目录（默认 <work>/review）")
        p.add_argument("--out", default="", help="成片路径（可省）")
        p.add_argument("--ledger", default="", help="问题台账 JSON 路径（默认 <work>/issues.json）")
        p.add_argument("--json", action="store_true", dest="as_json", help="stdout 只输出 JSON")
        if name in ("score", "check"):
            p.add_argument("--revisions", default="", metavar="JSON",
                           help='本轮各 owner_stage 的 revision，如 {"visual": "r2"}')
        if name in ("score", "check"):
            p.add_argument("--strict-claims", action="store_true", dest="strict_claims",
                           help="P0-6：把锚点/引文原文命中/时长核验缺失升级为阻断码（默认只警告）")
            p.add_argument("--enforce-budget", action="store_true", dest="enforce_budget",
                           help="P0-6：预算超限升级为阻断码 REVIEW_BUDGET_EXCEEDED（默认只警告）")
            p.add_argument("--pairwise", action="store_true",
                           help="P0-6：要求回执带 pairwise 换位双跑且两次一致才采纳（默认关闭）")
        if name == "score":
            p.add_argument("--refresh-r1", action="store_true", dest="refresh_r1",
                           help="评分通过后自动重跑 render --stage review 刷新 R1/QC 报告；未通过不刷新")
            p.add_argument("--amend", action="store_true",
                           help="纠正最近一轮尚未写账/未获可信结论的失败回执（只改状态/格式误填）；"
                                "已通过或已写账的回执仍拒绝复评")
        if name == "prepare":
            p.add_argument("--reset-loop", action="store_true", dest="reset_loop",
                           help="归档现有 LOOP.json（含损坏文件）后重新发放回执；旧状态保存在 history/superseded/LOOP-*.json")
            p.add_argument("--budget-limits", default="", dest="budget_limits", metavar="JSON",
                           help='覆盖预算上限，如 {"visualRounds":3,"audioSegments":6,"rerenders":2,"exports":1}')
    args = ap.parse_args(argv)
    common = dict(work=args.work, film=args.film or None, review_dir=args.review_dir or None,
                  out=args.out or None, ledger_path=args.ledger or None)
    if args.cmd == "prepare":
        try:
            blim = None
            _raw_bl = getattr(args, "budget_limits", "") or ""
            if _raw_bl:
                try:
                    blim = json.loads(_raw_bl)
                except ValueError as exc:
                    _input_error("--budget-limits 不是合法 JSON：%s" % exc, args.as_json)
                    return 2
                if not isinstance(blim, dict):
                    _input_error("--budget-limits 必须是 JSON 对象", args.as_json)
                    return 2
            payload = prepare(reset_loop=bool(getattr(args, "reset_loop", False)),
                              budget_limits=blim, **common)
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
            payload = score(revisions=revs, refresh_r1=bool(getattr(args, "refresh_r1", False)),
                            amend=bool(getattr(args, "amend", False)),
                            strict_claims=bool(getattr(args, "strict_claims", False)),
                            enforce_budget=bool(getattr(args, "enforce_budget", False)),
                            pairwise=bool(getattr(args, "pairwise", False)), **common)
        except (OSError, ValueError) as exc:
            _input_error(exc, args.as_json)
            return 2
        _emit(payload, args.as_json, format_score)
        return 0 if payload.get("passed") else 1
    if args.cmd == "check":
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
            payload = check(revisions=revs, **common)
            if getattr(args, "strict_claims", False):
                payload["claimChecks"] = dict(payload.get("claimChecks") or {}, strict=True, policy="enforce")
        except Exception as exc:                         # noqa: BLE001
            _input_error("check 失败：%s: %s" % (type(exc).__name__, exc), args.as_json)
            return 2
        _emit(payload, args.as_json, format_check)
        return 0 if payload.get("ok") else 1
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
