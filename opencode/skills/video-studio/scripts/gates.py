# -*- coding: utf-8 -*-
"""gates.py — 门禁账本 / 机读交付报告 / 人工签核。

解决三件事（都是"文档承诺了、代码没做"）：

1) **门禁账本**：每个 stage 把判据结果记成一条 {id, title, status, detail}，
   status 只允许 pass / fail / skipped 三档。"没执行"必须独立成 skipped，
   不许混进 pass——否则"看起来干净、其实没在查"会一路带进交付。
2) **机读交付报告** out/QC-REPORT.md：把账本渲染成 gate matrix + 实测值 +
   人工签核 + 耗时台账。在此之前，质检结论只活在 stdout 里，会话一断就没了。
3) **人工签核** work/signoff.json：风格/母版/事实/交付四道"必须由人看"的闸。
   签核绑 contentHash（剧本 + scenes.py + 引擎），内容一变旧签核自动失效。

设计约束：
  * 纯标准库（hashlib/json/time/os），不引第三方。
  * 账本与签核写 work/ 下，报告写 out/——渲染产物可整目录搬走。
  * 不改变既有退出码语义：默认 skipped 只告警，--strict-gates 才升级为 error
    （与 QA_REQUIRE_SYNC 同一套语义）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import time

SCHEMA = 1

# 人工签核的四道闸：id -> 人话标题
GATES = {
    "style": "风格与声线已确认（看 work/style.json / 试听声线）",
    "stills": "母版静帧已亲眼看过（work/qa/sheet.png）",
    "facts": "上屏数字已核对出处（FACTS.md）",
    "release": "成片已验收（音画 / 字幕 / 响度）",
    # 独立终检的**结论**必须落成一个可签核的记录：--stage review 只证明「评审包生成了」，
    # 不证明有人看过。R1 的 detail 自己写着「要人/评审 agent 看过才算过」，但系统里过去
    # 没有任何地方记「谁看过、结论是什么」——那 R1 就只是一句口号（v3.1.0 补上这道闸）。
    "review": "独立终检结论已回收（评审包已生成，且评审者给出过结论；无论结论是通过还是不通过，都不等于放行）",
}
GATE_ORDER = ("style", "stills", "facts", "review", "release")

OK, FAIL, SKIP = "pass", "fail", "skipped"

# advisory 门禁：fail 只进报告与修复建议，**不阻断成片输出**（也不因 --strict-gates 升级）。
# G16（LLM 成本）是 advisory：成本超支值得报警并给修法，但"片子本身没问题"
# 不该因为 agent 多花了几千 token 就交不出去。把它做成 pass/fail/skipped 三档而不是
# 单独的 warning 字段，是为了让"这次真的没查"（skipped）与"查了但超支"（fail）分得开。
# 2026-12 新增的 G18-G22 先以 advisory 落地（新判据需真实片单标定，默认只告警不阻断）：
#   G18 声明式变更校验（该变处变了/未声明处没变）、G19 首帧与钩子、G20 运动健康、
#   G21 屏幕文字真实性与可读性、G22 音画偏移统计门禁。标定后再决定是否升为阻断。
ADVISORY_GATES = ("G16", "G18", "G19", "G20", "G21", "G22")


def _sha1_text(s):
    return hashlib.sha1(str(s).encode("utf-8")).hexdigest()[:16]


def _sha1_file(path):
    """文件内容指纹；缺文件返回 'missing'，不抛异常。"""
    try:
        h = hashlib.sha1()
        with open(str(path), "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()[:16]
    except OSError:
        return "missing"


WEB_ASSET_EXT = (".js", ".mjs", ".html")
# web 引擎的画面逻辑在页面脚本里，不在 scenes.py 里。这几个后缀按文件名排序后逐个取
# sha1，再合并成一个指纹；不含 .css（样式改动不影响"画面语义"，也确实常见于调色试错）。


def web_asset_fingerprint(entry):
    """入口页面同目录下 .js/.mjs/.html 的内容指纹（按文件名排序后拼接）。

    返回 (combined, files)：combined 是 16 位 hex（目录读不了返回 "missing"）；
    files 是参与计算的 [文件名]，只用于报告/排错，不进指纹（避免绝对路径进 hash）。
    """
    if not entry:
        return "missing", []
    d = os.path.dirname(os.path.abspath(str(entry)))
    try:
        names = sorted(n for n in os.listdir(d) if n.lower().endswith(WEB_ASSET_EXT))
    except OSError:
        return "missing", []
    if not names:
        return "missing", []
    rows = []
    for n in names:
        rows.append("%s:%s" % (n, _sha1_file(os.path.join(d, n))))
    return _sha1_text("\n".join(rows)), names


def _layout_token():
    """当前生效画幅档的指纹（layoutkit profile 的几何 + 字号档）。

    为什么在这里惰性导入：gates.py 的约束是"纯标准库"，模块级 import layoutkit 会把
    这个文件绑到渲染栈上（selfcheck 的纯函数用例不需要那一整套）。

    只有**确实没有画幅概念**（layoutkit 根本不在这台机器上：裸机器 / 只拷了 gates.py）
    才返回空串。layoutkit 在、但导入或读属性失败，说明渲染栈坏了——这时返回空串会让
    contentHash 不含画幅，横屏签过 release 的片改 --layout portrait 重出后旧签核仍显示
    "已签"，与 content_hash 注释里"画幅必须进指纹"的承诺正好相反。所以这种失败必须
    抛出去让调用方看见（签核失效/显式报错），绝不静默把画幅从指纹里删掉。
    """
    try:
        import layoutkit as _LK
    except ImportError:
        if importlib.util.find_spec("layoutkit") is None:
            return ""       # 模块根本不存在：调用方也没有画幅概念，空串不影响结论
        # 模块在、导入失败：依赖缺失或模块自身出错，属于渲染栈故障，不许降级成"无画幅"。
        raise
    return "".join(str(x) for x in (_LK.PROFILE.get("key"), _LK.W, _LK.H,
                                    _LK.SAFE, _LK.SUB_BAND, _LK.TYPE_SCALE))


def content_hash(script=None, scenes_path="", script_path="", engine="pil", web_entry="",
                 work=""):
    """本次渲染的"内容身份"：剧本 + 场景代码 + 冻结设计 + 生成设计的引擎 + 引擎（web 时再加页面脚本）。

    只取与"这一版画面/声音"相关的量：
      * 剧本：去掉渲染期注入的 _path/_dir/_style 等私有键后规范化 json；
      * scenes.py：文件内容（画面逻辑变了，旧签核就得失效）；
      * design（work/design.json，存在才算）：冻结设计是"这一版长什么样"的唯一来源
        （propose.py --confirm 写出，designkit.design_to_plan 解析）。**只改配色
        visual.palette / 版式几何**也能让画面全变——不纳入的话旧签核继续有效，
        正是"内容变了旧签核自动失效"这条承诺的反例。按**文件字节** sha1，不重新
        json 规范化：规范化会把"字节不同但语义相同"的重写算成同一版，而写盘口径
        （propose.py 的输出）本身就是权威。design 不存在时省略该键（没确认过提案的
        legacy 项目不该被判"内容已变"）。
      * designkit / stylekit / grammar：生成与解析设计的源码（键名分开）。同一个
        design.json 在这三个模块改动后可能解析出不同计划，旧签核同样必须失效。
        注意**不含** filmkit.py：那是渲染内核，把它算进去会让每次技能升级都判
        "内容已变"，签核无故失效（与 web_assets 只算页面脚本同一条取舍）。
      * engine：pil 与 web 是两条渲染路径，产物不可互换；
      * web_entry：engine=web 时，入口页同目录的 .js/.mjs/.html 一起算。
        **pil 路线不参与**——否则老 PIL 项目每次升级都会被判"内容已变"，签核无故失效。
    """
    body = {}
    if isinstance(script, dict):
        for k, v in script.items():
            if str(k).startswith("_"):
                continue
            body[k] = v
    eng = str(engine or "pil")
    payload = {
        "script": _sha1_text(json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)),
        "script_file": _sha1_file(script_path) if script_path else "",
        "scenes": _sha1_file(scenes_path) if scenes_path else "",
        "engine": eng,
        # 画幅档（横屏 16:9 / 竖屏 9:16）必须进指纹：画布尺寸、安全区、字幕带、字号档
        # 全由 layoutkit profile 在导入期定死，同一份剧本在两种画幅下每一像素都不同。
        # 不纳入的话：横屏签过 release 的片，改 --layout portrait 重出后旧签核仍显示"已签"，
        # 等于人工验收被静默沿用到另一次交付上——正是"内容变了旧签核自动失效"的反例。
        "layout": _layout_token(),
    }
    design_path = os.path.join(str(work), "design.json") if work else ""
    if design_path and os.path.exists(design_path):
        payload["design"] = _sha1_file(design_path)
    # 人工覆盖层（work/overrides.json，P1-1）：内容相同但覆盖改了 = 画面/声音可能变了，
    # 旧签核必须失效。空覆盖/缺文件返回空串，不改变旧 contentHash（向后兼容）。
    if work:
        try:
            import overrides as _OV
            _ov_fp = _OV.fingerprint(work=str(work))
        except ImportError:
            _ov_fp = ""
        except ValueError as _e:
            # 坏 overrides.json 不能让指纹静默退化成“无覆盖”：把错误文本纳入指纹，
            # 使旧签核必然失效，由调用方/渲染阶段给出可读报错。
            _ov_fp = "invalid:" + _sha1_text(str(_e))
        if _ov_fp:
            payload["overrides"] = _ov_fp
    here = os.path.dirname(os.path.abspath(__file__))
    payload["design_engine"] = {name: _sha1_file(os.path.join(here, name + ".py"))
                                for name in ("designkit", "stylekit", "grammar")}
    if eng == "web":
        assets, _names = web_asset_fingerprint(web_entry)
        payload["web_assets"] = assets
    return _sha1_text(json.dumps(payload, sort_keys=True))


def _new_run_id(work):
    """生成这次运行的 runId：秒 + 毫秒，再用 work/runs/<id> 是否存在兜底加序号。

    为什么不能只用秒：同一秒内连跑两次（自检循环、CI、脚本重试）会算出同一个 runId，
    work/runs/<runId>/ 下的 run.json / gates.json / QC-REPORT.md 互相覆盖，事后查
    "上一版结论"看到的是这一版——归档的意义正好丢了。毫秒把同秒碰撞压到极低，
    目录存在性检查再兜一层，保证同一个 work 里不会出现两个相同的 runId。
    """
    base = time.strftime("r%Y%m%d-%H%M%S") + "-%03d" % int(time.time() * 1000 % 1000)
    rid, n = base, 1
    while os.path.isdir(os.path.join(str(work), "runs", rid)):
        n += 1
        rid = "%s-%d" % (base, n)
    return rid


class GateLedger:
    """一次运行内的门禁账本（多 stage 共用；--stage all 时是同一个对象）。"""

    def __init__(self, work, script=None, scenes_path="", script_path="", engine="pil",
                 web_entry="", run_id=""):
        self.work = str(work or "work")
        self.items = []
        self.t0 = time.time()
        # run_id 是"这一版"的标签（--run-id）。没给就按"秒+毫秒+目录去重"生成，
        # 保证每次运行在 work/runs/<runId>/ 下都有独立记录，而不是互相覆盖。
        self.run_id = str(run_id or "").strip() or _new_run_id(self.work)
        self.script = script or {}
        self.scenes_path = str(scenes_path or "")
        self.script_path = str(script_path or "")
        self.engine = str(engine or "pil")
        self.web_entry = str(web_entry or "")
        self.web_assets = []
        # work 必须一起传：冻结设计在 work/design.json 里，内容指纹要包含它。
        self.content_hash = content_hash(script, self.scenes_path, self.script_path,
                                         self.engine, web_entry=self.web_entry,
                                         work=self.work)
        if self.engine == "web":
            _fp, self.web_assets = web_asset_fingerprint(self.web_entry)
        self.bypassed = []          # --no-gate 绕过的记录（必须留痕）
        # G16 LLM 成本摘要（render.py 的 _qa_llm_cost_gate 写入）：metrics / fixes / thresholds。
        # 单独存一份而不是只塞进 detail：QC 报告要拿它渲染"成本修复建议"小节，
        # 而 detail 是一行给人看的字符串，装不下可执行的多条修法。
        self.llm_cost = None
        # G17 平台交付规格摘要（render.py 的 _qa_platform_gate 写入）：目标平台 / 来源 /
        # 规格 / 实测 / 缺口与建议。QC 报告读 gates.json 的 platform 块渲染专节。
        self.platform = None

    # ---- 记账 ----
    def add(self, gid, title, status, detail="", at=None, extra=None):
        """记一条门禁。同一个 gid 重复记时**后写覆盖**（stage 可重跑）。"""
        if status not in (OK, FAIL, SKIP):
            raise ValueError("门禁状态只能是 pass/fail/skipped，收到 %r" % (status,))
        item = dict(id=str(gid), title=str(title), status=status,
                    detail=str(detail or ""), at=float(at if at is not None else time.time()))
        # 机读质量元数据（schema 1 向后兼容）：measured/synthetic 区分"实测"与"兜底假设"；
        # remedy 给出一条可执行修复命令；ruleVersion 冻结判据版本。旧调用不传就不出现这些键。
        if extra and isinstance(extra, dict):
            for _k in ("measured", "synthetic", "remedy", "ruleVersion", "notes"):
                if _k in extra and extra[_k] is not None:
                    item[_k] = extra[_k]
        for i, old in enumerate(self.items):
            if old["id"] == item["id"]:
                self.items[i] = item
                return item
        self.items.append(item)
        return item

    def ok(self, gid, title, detail="", extra=None):
        return self.add(gid, title, OK, detail, extra=extra)

    def fail(self, gid, title, detail="", extra=None):
        return self.add(gid, title, FAIL, detail, extra=extra)

    def skip(self, gid, title, detail="", extra=None):
        return self.add(gid, title, SKIP, detail, extra=extra)

    def bypass(self, what, why=""):
        self.bypassed.append(dict(what=str(what), why=str(why or ""), at=time.time()))

    # ---- 判定 ----
    def fails(self):
        return [x for x in self.items if x["status"] == FAIL]

    def skips(self):
        return [x for x in self.items if x["status"] == SKIP]

    def counts(self):
        c = {OK: 0, FAIL: 0, SKIP: 0}
        for x in self.items:
            c[x["status"]] = c.get(x["status"], 0) + 1
        return c

    def exit_errors(self, strict=False):
        """该让命令失败吗：任何 fail 都失败；--strict-gates 下 skipped 也算失败。

        advisory 门禁（ADVISORY_GATES，目前是 G16）例外：它 fail 只进报告，
        不改变退出码；--strict-gates 也不升级——"成本超支"不该让成片交不出去。
        报告里的结论分支会单独写"有条件通过：advisory fail N 项"，不会假装全绿。
        """
        errs = ["[%s] %s %s" % (x["id"], x["title"],
                                ("— " + x["detail"]) if x["detail"] else "")
                for x in self.items
                if x["status"] == FAIL and x["id"] not in ADVISORY_GATES]
        if strict:
            errs += ["[%s] %s：本次**没有执行**（--strict-gates 下算失败）"
                     % (x["id"], x["title"]) for x in self.items
                     if x["status"] == SKIP and x["id"] not in ADVISORY_GATES]
        return errs

    # ---- 落盘 ----
    def to_dict(self):
        d = dict(schema=SCHEMA, at=self.t0, contentHash=self.content_hash,
                 runId=self.run_id,
                 engine=self.engine, counts=self.counts(),
                 items=list(self.items), bypassed=list(self.bypassed),
                 inputs=self.input_fingerprints())
        if self.engine == "web":
            # 审计用：让用户/CI 能看出这个指纹到底盖了哪些页面脚本（不进 hash，绝对路径不外泄）
            d["webAssets"] = list(self.web_assets)
        if self.llm_cost:
            # 只放摘要，不放账本原文（work/llm-cost.jsonl 才是原文；这里给报告用）
            d["llmCost"] = dict(self.llm_cost)
        if self.platform:
            d["platform"] = dict(self.platform)
        return d

    def input_fingerprints(self):
        """输入指纹快照：剧本 / scenes / 词级 / 本脚本。

        为什么要单独记：contentHash 是"一个 16 位 hex"，能判"变了没"，但**说不出
        变了哪个**。批量出片时最常见的问题是"这条用的还是上一版的词级时间戳"，
        有个逐项指纹才能在事后对账（也让 QT 报告能标出"本次跑的是哪一版输入"）。
        """
        return {
            "script": _sha1_file(self.script_path) if self.script_path else "missing",
            "scenes": _sha1_file(self.scenes_path) if self.scenes_path else "missing",
            "words": _sha1_file(os.path.join(self.work, "words.json")),
            # 审计用：设计改了 contentHash 会变，但说不清"变的是哪一项"。这里单记一条。
            "design": _sha1_file(os.path.join(self.work, "design.json")),
            # 键名必须与文件一致：以前叫 gates_py 却哈希 filmkit.py，事后对账会拿着
            # "gates.py 的指纹"去比另一个文件。这里只做审计（不进 contentHash）。
            "filmkit": _sha1_file(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                               "filmkit.py")),
        }

    def write_json(self):
        """work/gates.json —— 给程序读（QC-REPORT.md 只是它的渲染层）。"""
        os.makedirs(self.work, exist_ok=True)
        p = os.path.join(self.work, "gates.json")
        d = self.to_dict()
        d["wall_s"] = round(time.time() - self.t0, 2)
        _atomic_json(p, d)
        return p


def archive_run(work, ledger, artifacts=None, report_path=None):
    """把"这一版"的账本快照归档到 work/runs/<runId>/。

    只归档**小文件**（gates.json / QC-REPORT.md / run.json）。视频/音频/分块体积大，
    就地保留即可——这里要解决的是"跑了几版之后，谁都说不清上一版的门禁结论是什么"，
    不是备份媒体。返回 run 目录。
    """
    d = os.path.join(str(work), "runs", str(ledger.run_id))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:                                    # noqa: BLE001
        return "", "建目录失败：%s" % e
    info = dict(runId=ledger.run_id, at=ledger.t0,
                atText=time.strftime("%Y-%m-%d %H:%M:%S"),
                contentHash=ledger.content_hash, counts=ledger.counts(),
                inputs=ledger.input_fingerprints(),
                artifacts=[str(x) for x in (artifacts or [])])
    _atomic_json(os.path.join(d, "run.json"), info)
    bad = []
    for src, name in ((os.path.join(str(work), "gates.json"), "gates.json"),
                      (str(report_path or ""), "QC-REPORT.md")):
        try:
            if src and os.path.exists(src):
                with open(src, "rb") as fh:
                    data = fh.read()
                with open(os.path.join(d, name), "wb") as fh:
                    fh.write(data)
        except OSError as e:
            # 归档失败必须让调用方看见：这版账本会丢，事后就查不清"上一版结论是什么"。
            # 以前 except OSError: pass —— 归档目录缺文件，神不知鬼不觉。
            bad.append("%s（%s）" % (name, e))
    if bad:
        return d, "归档不完整：%s" % "；".join(bad)
    return d, ""


# ---------------------------------------------------------------- 签核账本
SIGNER_KINDS = ("user", "agent", "policy")


def infer_signer_kind(by, signer_kind=""):
    """谁在做这次签核。新记录显式写 signer_kind；旧记录按 by 推断。

    这不是身份认证，而是把「用户本人确认」「AI 技术复核」「自动验收」
    三种含义不同的记录分开；不能再把制作代理的复核写成用户签核。
    """
    kind = str(signer_kind or "").strip().lower()
    if kind:
        if kind not in SIGNER_KINDS:
            raise ValueError("未知 signer_kind %r（可选：%s）" % (kind, " / ".join(SIGNER_KINDS)))
        return kind
    who = str(by or "").strip()
    if who == "user":
        return "user"
    if who.lower().startswith("policy:"):
        return "policy"
    return "agent"


def signoff_path(work):
    return os.path.join(str(work), "signoff.json")


def read_signoff(work):
    """读签核账本；坏 JSON 当作"没有签核"，但把原因带出来（不静默吞掉）。"""
    p = signoff_path(work)
    if not os.path.exists(p):
        # 只报 basename：交付凭据里写绝对路径，等于把作者机器的临时目录
        # （%TEMP%\vs-smoke-xxxx）抄进用户仓库的 out/QC-REPORT.md。
        return {"schema": SCHEMA, "signed": {}}, "没有 %s（还没人签核过）" % os.path.basename(p)
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
    except (json.JSONDecodeError, OSError) as e:
        return {"schema": SCHEMA, "signed": {}}, "%s 读不了（%s）——当作没有签核" % (os.path.basename(p), e)
    if not isinstance(d, dict) or not isinstance(d.get("signed"), dict):
        return {"schema": SCHEMA, "signed": {}}, "%s 结构不对——当作没有签核" % os.path.basename(p)
    return d, ""


def write_signoff(work, gid, content_hash, verdict="approved", by="", note="", artifacts=None,
                  signer_kind="", basis=""):
    """写一条签核。verdict=approved / rejected；rejected 视为没签。

    by 必须显式给出：旧版允许省略并自动记成 "user"，那是把制作代理的
    技术复核伪装成用户本人确认。无人参与时请用 signer_kind="policy"、
    by="policy:auto" 并在 basis 写明采用的推荐值。
    """
    if str(gid) not in GATES:
        raise ValueError("未知的门禁 id %r（可选：%s）" % (gid, " / ".join(GATE_ORDER)))
    who = str(by or "").strip()
    if not who:
        raise ValueError("签核人 by 不能为空：请显式填写 --by <署名>；无人参与时用 --signer-kind policy --by policy:auto")
    if len(who) > 80:
        raise ValueError("签核人 by 过长（最多 80 字符）")
    kind = infer_signer_kind(who, signer_kind)
    if kind == "user" and who != "user":
        raise ValueError("signer_kind=user 时 by 必须为 user（不能让其他署名冒充用户）")
    if who == "user" and kind != "user":
        raise ValueError("by=user 只能对应 signer_kind=user；制作代理请用 --by <名字> --signer-kind agent")
    verdict = str(verdict or "approved").strip().lower()
    if verdict not in ("approved", "rejected"):
        raise ValueError("verdict 必须是 approved / rejected")
    d, _why = read_signoff(work)
    d.setdefault("schema", SCHEMA)
    d.setdefault("signed", {})
    d["signed"][str(gid)] = dict(
        verdict=str(verdict), at=time.time(),
        atText=time.strftime("%Y-%m-%d %H:%M:%S"), by=who,
        signerKind=kind, basis=str(basis or "").strip(),
        contentHash=str(content_hash or ""), note=str(note or ""),
        artifacts=[str(x) for x in (artifacts or [])],
    )
    os.makedirs(str(work), exist_ok=True)
    _atomic_json(signoff_path(work), d)
    return d["signed"][str(gid)]


def signoff_state(work, current_hash):
    """返回 (每道闸的判定, 因内容变化而失效的闸列表)。

    判定只有三档：pass（签了且内容一致）/ fail（明确 rejected）/
    skipped（没签过，或内容已变——"这一版还没签"，不是"签坏了"）。
    """
    d, why = read_signoff(work)
    signed = (d.get("signed") or {}) if isinstance(d, dict) else {}
    state, stale = {}, []
    for gid in GATE_ORDER:
        rec = signed.get(gid)
        if not isinstance(rec, dict):
            state[gid] = dict(status=SKIP, detail=why or "没签核过")
            continue
        if str(rec.get("verdict")) != "approved":
            state[gid] = dict(status=FAIL, detail="签核结论是 %r" % rec.get("verdict"))
            continue
        rec_hash = str(rec.get("contentHash") or "")
        if not rec_hash:
            # 签核本身没有内容指纹（gates.json 不存在时 --accept 写下的），无法核对
            # 是否属于这一版内容。旧逻辑拿 "" == "" 当"内容一致"，于是没跑过任何门禁
            # 的 work 里这条签核会在 QC 报告里显示 pass。
            state[gid] = dict(status=SKIP,
                              detail="签核没有绑内容指纹（签核时没有 gates.json），"
                                     "无法核对属于哪一版内容；先跑 --stage qa 再签")
            continue
        if not str(current_hash or ""):
            # 当前版本算不出内容指纹（还没有 gates.json / 刚被删）：同样不能判通过。
            state[gid] = dict(status=SKIP,
                              detail="当前还没有内容指纹（没跑过产出 gates.json 的阶段），"
                                     "签核无法核对是否属于这一版；先跑 --stage qa")
            continue
        if str(rec.get("contentHash") or "") != str(current_hash):
            state[gid] = dict(status=SKIP,
                              detail="内容已变（签核时 %s / 现在 %s），需重新签"
                                     % (str(rec.get("contentHash"))[:8], str(current_hash)[:8]))
            stale.append(gid)
            continue
        bits = [str(rec.get("atText") or "")]
        if rec.get("by"):
            try:
                kind = infer_signer_kind(rec.get("by"), rec.get("signer_kind") or rec.get("signerKind") or "")
            except ValueError:
                kind = "unknown"
            bits.append("类型=%s" % kind)
            bits.append(str(rec["by"]))
        if rec.get("note"):
            bits.append(str(rec["note"]))
        if rec.get("basis"):
            bits.append("依据=" + str(rec["basis"]))
        state[gid] = dict(status=OK, detail=" 已签（%s）" % " · ".join(bits))
    return state, stale


# ---------------------------------------------------------------- 耗时台账
def append_cost(work, stage, wall_s, **extra):
    """work/cost.jsonl —— 每 stage 一行实测（排期公式从没被验证过，这是它的对照）。"""
    os.makedirs(str(work), exist_ok=True)
    # 调用方传 run_id（Python 命名习惯），落盘统一成 camelCase 的 runId：
    # read_cost / render_report 按 "runId" 过滤，两边拼写不一致的话过滤永远读不到（实测踩过）。
    rid = extra.pop("run_id", extra.pop("runId", None))
    row = dict(at=time.time(), atText=time.strftime("%Y-%m-%d %H:%M:%S"),
               stage=str(stage), wall_s=round(float(wall_s), 3))
    if rid:
        row["runId"] = str(rid)
    for k, v in extra.items():
        if v is not None:
            row[k] = v
    p = os.path.join(str(work), "cost.jsonl")
    # 写不进去要抛出去：render._stage_end 会接住并打 WARN。以前这里静默 pass，
    # 于是"--cost 开了但 cost.jsonl 一直没写"没有任何痕迹。
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return p


def read_cost(work, run_id=""):
    """读 work/cost.jsonl；给了 run_id 就只回**这一轮**的行。

    为什么要过滤：cost.jsonl 是跨运行追加的（--resume / 改一句重渲 / 反复迭代都
    往同一个 work/ 写）。报告里的「三、耗时台账」若把历史全部加起来，一个迭代了
    十几次的工程会得到一张「合计 8 分钟」的账单，而本次运行实际只有 40 秒——
    数字看着精确、含义却是错的（实测同一 work 连跑三次：合计 47.4s，本次约 24s）。

    旧台账没有 runId 字段（升级前写的）：这时**不过滤**，由调用方在报告里注明
    「含历史运行」，而不是假装干净地算出一个小数字。
    """
    p = os.path.join(str(work), "cost.jsonl")
    rows = []
    try:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    want = str(run_id or "").strip()
    if not want or not rows:
        return rows
    # 有 runId 的行才算"可归因"。全是旧格式（没有 runId）时不过滤，
    # 由调用方在报告里注明"含历史运行"——那比假装算出一个干净的小数字诚实。
    if not any(isinstance(r, dict) and r.get("runId") for r in rows):
        return rows
    return [r for r in rows
            if isinstance(r, dict) and str(r.get("runId") or "").strip() == want]


def _cost_run_ids(rows):
    """台账里出现过的 runId（按首次出现顺序）。给报告判断「这一轮有没有信息」。"""
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("runId") or "").strip()
        if rid and rid not in out:
            out.append(rid)
    return out


# ---------------------------------------------------------------- 报告
def _fmt_s(sec):
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        return "-"
    if sec < 60:
        return "%.1fs" % sec
    m, s = divmod(sec, 60)
    if m < 60:
        return "%dm%02ds" % (int(m), int(s))
    h, m = divmod(m, 60)
    return "%dh%02dm" % (int(h), int(m))


def merge_status(statuses):
    """多行合成一行时的状态合并：fail > skipped > pass，取**最坏档**。

    为什么必须是这个顺序：G1 的判据由 G9 与 G13 两行承载。旧实现写成"两行都 pass
    才 pass，否则只要有一行 skipped 就 skipped"，于是 G9=fail 且 G13=skipped 时整行
    显示 skipped——**实测过的判据被"没执行"吞掉**，报告结论把"查了没过"说成"没查"，
    用户会去补跑而不是修问题。fail 必须压过 skipped，skipped 压过 pass。
    不认识的状态值按 fail 处理（与报告其余部分"未知状态按 fail 计"同口径，fail-closed）。
    """
    worst = OK
    for st in statuses:
        if st == FAIL or st not in (OK, SKIP):
            return FAIL
        if st == SKIP:
            worst = SKIP
    return worst


def render_report(work, out=None):
    """把 work/gates.json + signoff + cost.jsonl 渲染成 out/QC-REPORT.md。"""
    gj = os.path.join(str(work), "gates.json")
    g = {}
    if os.path.exists(gj):
        try:
            g = json.load(open(gj, encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            g = {}
    ch = str(g.get("contentHash") or "")
    items = list(g.get("items") or [])
    counts = {OK: 0, FAIL: 0, SKIP: 0}
    # 坏条目必须先归到"不通过"里，不能让它从三种计数里漏出去：
    # 以前 st 不是 pass/fail/skipped 时 counts 只加了个 count[x]，而结论分支只看
    # counts[FAIL] / counts[SKIP] —— 于是 "status": "warn"（或大小写写错、null）
    # 的条目在矩阵里照样列出来，结论却写"所有门禁本次都执行且通过"。
    # 这正是本模块开头要防的"看起来干净、其实没在查"，所以未知状态一律按 fail 计。
    # 两个坏条目计数器必须分开：非 dict 的垃圾**没有 status 可读**，三种计数
    # 一个都进不去；status 不认识的条目则已经按 fail 计入 counts[FAIL]。以前把
    # 两类合并成一个 bad_items，又在结论里从 counts[FAIL] 里减掉整个 bad_items——
    # 把没计入的也扣了："未判定"被双算，真 fail 条数会少报甚至减成负数。
    bad_entries = 0     # 根本不是 JSON 对象：无法判定，三种计数都不含它
    bad_status = 0      # 是对象但 status 不是三档：已按 fail 计入 counts[FAIL]
    for x in items:
        if not isinstance(x, dict):
            bad_entries += 1
            continue
        st = x.get("status")
        if st not in (OK, FAIL, SKIP):
            bad_status += 1
            counts[FAIL] += 1
            continue
        counts[st] += 1
    state, stale = signoff_state(work, ch)
    signed_n = sum(1 for v in state.values() if v["status"] == OK)

    L = []
    L.append("# QC 报告（成片交付凭据）")
    L.append("")
    L.append("> 本文件由 `render.py --stage qa` 自动生成，是**机器可读的交付结论**。")
    L.append("> 口径：`pass` = 本次真的查过且通过；`fail` = 查了没过；"
             "`skipped` = **本次没执行**（不等于通过）。")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append("| 内容指纹 | `%s` |" % (ch or "未生成"))
    L.append("| 运行编号 | `%s` |" % (g.get("runId") or "-"))
    L.append("| 引擎 | `%s` |" % (g.get("engine") or "-"))
    _inp = g.get("inputs") or {}
    if _inp:
        L.append("| 输入指纹 | script `%s` · scenes `%s` · words `%s` |"
                 % (_inp.get("script", "-"), _inp.get("scenes", "-"),
                    _inp.get("words", "-")))
    # at 正常是数字时间戳；外部/旧账本也可能写 ISO 字符串（如 "2026-12-20T02:00:00"）。
    # 以前直接 time.localtime(字符串) 会 TypeError，让整份 QC 报告写不出来。
    _raw_at = g.get("at")
    try:
        if isinstance(_raw_at, str) and _raw_at.strip():
            from datetime import datetime as _dt
            _ts = _dt.fromisoformat(_raw_at.strip().replace("Z", "+00:00")).timestamp()
        else:
            _ts = float(_raw_at) if _raw_at not in (None, "") else time.time()
    except (TypeError, ValueError, OverflowError, OSError):
        _ts = time.time()
    L.append("| 生成时间 | %s |" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_ts)))
    L.append("| 门禁合计 | pass %d · fail %d · skipped %d |"
             % (counts.get(OK, 0), counts.get(FAIL, 0), counts.get(SKIP, 0)))
    if bad_entries or bad_status:
        L.append("| 账本损坏条目 | %d 条（非对象 %d 条不计入三档；status 不认识 %d 条按 fail 计） |"
                 % (bad_entries + bad_status, bad_entries, bad_status))
    L.append("| 人工签核 | %d/%d 有效 |" % (signed_n, len(GATE_ORDER)))
    _plat = g.get("platform") if isinstance(g.get("platform"), dict) else None
    if _plat and _plat.get("id"):
        _pres = _plat.get("resolution") or {}
        L.append("| 目标平台 | %s（%s · 来源 %s%s） |"
                 % (_plat.get("name") or _plat.get("id"), _plat.get("id"),
                    _pres.get("label") or _pres.get("origin") or "-",
                    " · 推断未确认" if _pres.get("inferred") else ""))
    else:
        L.append("| 目标平台 | 未指定（G17 n/a，平台规格未查） |")
    L.append("")
    L.append("## 一、门禁矩阵")
    L.append("")
    if items:
        L.append("| 门禁 | 判据 | 结果 | 实测 / 说明 |")
        L.append("|---|---|---|---|")
        for x in items:
            if not isinstance(x, dict):
                # 坏条目不能让整份报告炸掉（.get 会 AttributeError，_finish_gates 只
                # 打一行 WARN，交付目录里就没有 QC-REPORT.md 了）：照实列成一行。
                L.append("| `?` | （账本条目损坏） | **fail** | %r |"
                         % (str(x)[:60].replace("|", "\\|"),))
                continue
            L.append("| `%s` | %s | **%s** | %s |"
                     % (x.get("id", "?"), x.get("title", ""), x.get("status", "?"),
                        (x.get("detail") or "-").replace("|", "\\|")))
    else:
        L.append("（没有门禁记录：先跑 `--stage qa`）")
    # G1–G3 是**方法论分组**（见 references/quality-gates.md 的两套编号说明），账本里没有
    # 独立条目：它们的判据分别落在其它行上。交付要求"G0–G17 全部有明确状态"，所以这里
    # 显式写出归属与现状，而不是让读者以为漏了三行。
    _by_id = {}
    for x in items:
        if isinstance(x, dict) and x.get("id"):
            _by_id[str(x["id"])] = x

    def _st_of(gid):
        it = _by_id.get(gid)
        return (it or {}).get("status") or "skipped"

    L.append("")
    L.append("### G1–G3 的归属（方法论分组，不是账本漏项）")
    L.append("")
    L.append("| 方法论门禁 | 账本承载行 | 状态 |")
    L.append("|---|---|---|")
    # G1 由 G9 + G13 两行承载，合成规则见 merge_status：fail > skipped > pass。
    # 以前写成"两行都 pass 才 pass，否则只要有一行 skip 就 skipped"，于是
    # G9=fail + G13=skipped 时整行被算成 skipped——查了没过的判据被"没执行"吞掉，
    # 报告结论会把人引去补跑而不是修问题。文案只列真进账本的承载行：
    # selfcheck 金帧用例是离线检查、不在账本里，写进"账本承载行"会让读者以为
    # 它的结果已经计进这一格的状态（实际根本没读）。
    L.append(("| G1 帧级（确定性 / 单帧预算 / 元素存在性） | `G9` 帧级深检 + `G13` 版式文字冲突 | **%s** |"
              % merge_status((_st_of("G9"), _st_of("G13")))))
    L.append("| G2 静帧目检（母版预览） | 人工签核的 `stills` 闸 | **%s** |"
             % (state.get("stills", {}).get("status") or SKIP))
    # G3 的状态只取 G5（响度 / 真峰）——文案必须与实现一致：以前还宣称
    # "sfxkit.qc + tools/audio_similarity.py"参与判定，但账本状态根本没读这两项，
    # 用户会以为音效与音频同质化也过了门禁。做不到的项从文案删掉，不借别的检查充数。
    L.append("| G3 音频（音效 / 混音 / 母带） | `G5` 响度 / 真峰 | **%s** |"
             % _st_of("G5"))
    L.append("")
    L.append("> 口径：G1/G2/G3 是「查什么」的方法论分组；账本按「哪一步判」编号，"
             "所以它们没有独立条目。上面三行把它们**映射到真正承载判据的行**，"
             "状态取该行的实际结果——不是补出来的假行。")
    L.append("")
    L.append("## 二、人工签核")
    L.append("")
    L.append("| 闸 | 要求 | 结果 | 说明 |")
    L.append("|---|---|---|---|")
    for gid in GATE_ORDER:
        v = state.get(gid, {})
        L.append("| `%s` | %s | **%s** | %s |"
                 % (gid, GATES[gid], v.get("status", "?"),
                    (v.get("detail") or "-").replace("|", "\\|")))
    if stale:
        L.append("")
        L.append("> 内容已变的签核：%s（改了剧本 / scenes.py / 引擎 / web 页面脚本，"
                 "旧签核自动失效，需重新签）"
                 % "、".join("`%s`" % x for x in stale))
    L.append("")
    L.append("## 三、耗时台账（`work/cost.jsonl` 实测，非估算）")
    L.append("")
    _all_cost = read_cost(work)
    rows = read_cost(work, g.get("runId") or "")
    _stale_rows = not any(isinstance(r, dict) and r.get("runId") for r in rows)
    # 作用域外还有几次运行，也在报告里点名：让读报告的人知道"小数字不是漏统计"。
    _other_runs = [r for r in _cost_run_ids(_all_cost)
                   if r != str(g.get("runId") or "")]
    if rows:
        if not _stale_rows and _other_runs:
            L.append("> 注：work/cost.jsonl 里还有 %d 次历史运行（%s），下表只统计本次运行 %s。"
                     % (len(_other_runs), "、".join("`%s`" % x for x in _other_runs[:4]),
                        "`%s`" % (g.get("runId") or "-")))
            L.append("")
        if _stale_rows:
            L.append("> 注：这批记录里没有 runId 字段（升级前的旧台账），下表是**全部历史运行**的合计，不等于本次运行耗时。")
            L.append("")
        L.append("| stage | 墙钟 | 备注 |")
        L.append("|---|---|---|")
        total = 0.0
        for r in rows:
            total += float(r.get("wall_s") or 0)
            note = " · ".join("%s=%s" % (k, r[k])
                              for k in ("frames", "n_tts", "n_cues", "rework")
                              if r.get(k) not in (None, ""))
            L.append("| `%s` | %s | %s |"
                     % (r.get("stage", "?"), _fmt_s(r.get("wall_s")), note or "-"))
        L.append("| **合计** | **%s** | |" % _fmt_s(total))
    else:
        L.append("（还没有台账：首次运行或未接入 cost.jsonl）")
    L.append("")
    # ---- advisory 门禁（G16）：单独一节，fail 不阻断交付但必须给修法 ----
    # 数据源是 gates.json 的 llmCost 块（render.py 的 _qa_llm_cost_gate 写进去）。
    # 没有这一块时退化成读账本条目本身——报告至少要说清"G16 是什么状态"。
    adv_fail = sum(1 for x in items
                   if isinstance(x, dict) and x.get("status") == FAIL
                   and x.get("id") in ADVISORY_GATES)
    lc = g.get("llmCost") or {}
    L.append("## 三·五、G16 LLM 成本（advisory：不阻断成片）")
    L.append("")
    if not lc and not any(isinstance(x, dict) and x.get("id") in ADVISORY_GATES
                          for x in items):
        L.append("（账本里没有 G16：本次没跑 --stage qa，或 llmroute.py 缺失——"
                 "**skipped != 通过**）")
    else:
        if lc.get("status"):
            L.append("| 项 | 值 |")
            L.append("|---|---|")
            L.append("| 结论 | **%s** |" % lc.get("status"))
            m = lc.get("metrics") or {}
            for key, label in (("inputTokens", "输入 token"), ("cacheHitTokens", "命中 token"),
                               ("cacheHitRate", "加权命中率"), ("cacheableRatio", "可缓存前缀占比"),
                               ("warmCalls", "命中过的调用数"), ("modelCalls", "模型调用数"),
                               ("outputTokens", "输出 token"), ("outputBudget", "输出预算")):
                if m.get(key) is not None:
                    val = m[key]
                    if key in ("cacheHitRate", "cacheableRatio"):
                        val = "%.1f%%" % (float(val) * 100.0)
                    L.append("| %s | %s |" % (label, val))
            if lc.get("durationSec"):
                L.append("| 片长 | %.1f s |" % float(lc["durationSec"]))
            L.append("")
            if lc.get("thresholds"):
                th = lc["thresholds"]
                L.append("> 阈值：可缓存占比/命中率 ≥ %.0f%% · output 预算 %s + %s/分钟 · "
                         "旧内容记录 %s"
                         % (float(th.get("cacheHitMin") or 0) * 100.0,
                            th.get("outputBudgetBase"), th.get("outputBudgetPerMinute"),
                            "fail" if th.get("staleIsFail") else "skipped"))
                L.append("")
        fixes = lc.get("fixes") or []
        if fixes:
            L.append("**可执行修复建议**（G16 fail 不阻断交付，但下一条片前必须处理）：")
            L.append("")
            for i, f in enumerate(fixes, 1):
                L.append("%d. %s" % (i, f))
            L.append("")
        elif lc.get("status") == "pass":
            L.append("成本结构达标：可缓存前缀占比与命中率都在阈值内，输出未超预算。")
            L.append("")
    # ---- G17 平台交付规格：目标平台 / 来源状态 / 缺口与建议 ----
    L.append("## 三·六、平台交付规格（G17）")
    L.append("")
    if _plat is None:
        L.append("（账本里没有平台检查记录：本次没跑 --stage qa，或 platformcheck.py 缺失——"
                 "**skipped != 通过**）")
        L.append("")
    else:
        try:
            import platformcheck as _PLT
            L.extend(_PLT.report_lines(_plat))
        except Exception:                               # noqa: BLE001
            # 供报告渲染的模块缺失时退化到最小事实，不让整份 QC 报告炸掉。
            L.append("| 项 | 值 |")
            L.append("|---|---|")
            L.append("| 平台结论 | **%s** |" % _plat.get("status", "?"))
            L.append("| 平台说明 | %s |" % str(_plat.get("detail") or "-").replace("|", "\\|"))
            L.append("")
    # ---- 其他 advisory 门禁（G18–G22）：与 G16 同一语义——fail 只告警、不阻断交付，
    # 但必须在交付报告里给出实测值、修复建议与规则版本；skipped 明写“未执行”。
    other_adv = [x for x in items if isinstance(x, dict)
                 and x.get("id") in ADVISORY_GATES and x.get("id") != "G16"]
    if other_adv:
        L.append("## 三·七、其他 advisory 门禁（G18–G22：新判据先告警、不阻断成片）")
        L.append("")
        L.append("| 门禁 | 状态 | 判据 | 实测 / 说明 | 修复建议 / 元数据 |")
        L.append("|---|---|---|---|---|")
        for x in other_adv:
            meta = []
            for _k in ("measured", "synthetic", "ruleVersion"):
                if x.get(_k) is not None:
                    meta.append("%s=%s" % (_k, x.get(_k)))
            if x.get("notes"):
                meta.append("notes=%s" % str(x.get("notes"))[:160])
            if x.get("remedy"):
                meta.insert(0, "remedy: %s" % str(x.get("remedy"))[:160])
            L.append("| `%s` | **%s** | %s | %s | %s |"
                     % (x.get("id", "?"), x.get("status", "?"), x.get("title", ""),
                        (x.get("detail") or "-").replace("|", "\\|"),
                        ("；".join(meta) or "-").replace("|", "\\|")))
        L.append("")
        L.append("> 这几项是 2026-12 新增的 advisory 判据：先记录实测值与建议，默认不改变退出码；"
                 "标定后再决定是否升为阻断。未执行的条目仍记 skipped（≠ 通过）。")
        L.append("")
    # ---- 降级/回退事件（P1-2）：运行期 fallback 的留痕；不改门禁三态，但报告必须看得见。----
    try:
        import degradations as _DG
        _dgl = _DG.report_lines(str(work), limit=8)
    except Exception:                                   # noqa: BLE001
        _dgl = []
    if _dgl:
        L.append("## 三·八、降级 / 回退事件（运行期 fallback，不改门禁三态）")
        L.append("")
        L.extend(_dgl)
        L.append("")
    if g.get("bypassed"):
        L.append("## 四、本次绕过的门禁（留痕，不是通过）")
        L.append("")
        for b in g["bypassed"]:
            L.append("- %s%s" % (b.get("what"), ("：" + b["why"]) if b.get("why") else ""))
        L.append("")
        nxt = "五"
    else:
        nxt = "四"
    L.append("## %s、结论（照抄，别自己发挥）" % nxt)
    L.append("")
    if not items:
        # 没有门禁记录 ≠ 全部通过。以前这里落到 else 分支打印"**通过**"，
        # 于是 gates.json 被删 / 写坏 / 根本没跑 qa 时，QC-REPORT.md 会是一份
        # 宣称通过的交付凭据——正是本模块开头要防的"看起来干净、其实没在查"。
        if not os.path.exists(gj):
            why = "没有 %s（本次没有跑过任何 stage，或 work/ 目录已丢）" % gj
        else:
            why = "%s 读不出来 / 里面 0 条门禁（JSON 损坏或并发写坏）" % gj
        L.append("- **未判定**：%s。**这不等于通过**——先跑 --stage qa（或 --stage all）"
                 "产出真实门禁再交付。" % why)
    elif counts.get(FAIL) - bad_status - adv_fail > 0:
        # counts[FAIL] 里含坏条目（上面按 fail 计）。真 fail 与"账本坏了"必须分开说：
        # 只有坏条目时不能宣称"查了没过"，那会把人引去修不存在的判据问题。
        # 扣减只用**确实计入 counts[FAIL]** 的 bad_status；非对象条目从没计入，
        # 再扣一次就会把"未判定"双算（真 fail 数少报，极端时减成负数）。
        L.append("- **未通过**：fail %d 项，按上表逐条修，别宣称完成。"
                 % (counts.get(FAIL) - bad_status - adv_fail))
    elif bad_entries or bad_status:
        # 条目损坏 / 状态值不认识：既不能算"通过"，也不该说成"查了没过"。
        L.append("- **未判定**：账本里有 %d 条损坏的记录（非对象 %d 条 / status 不认识 "
                 "%d 条），无法判断这些门禁到底查没查、过没过。"
                 "**这不等于通过**——重跑 --stage qa 重新产出账本。"
                 % (bad_entries + bad_status, bad_entries, bad_status))
    elif adv_fail:
        # advisory fail 不阻断交付，但绝不能写成"全部通过"：它是"片能交，账要修"。
        _adv_ids = [x.get("id") for x in items
                    if isinstance(x, dict) and x.get("status") == FAIL
                    and x.get("id") in ADVISORY_GATES]
        L.append("- **有条件通过**：advisory 门禁 fail %d 项（%s；不阻断成片，但必须按"
                 "对应修复建议逐条修或显式接受）。skip %d 项。"
                 % (adv_fail, "、".join(str(i) for i in _adv_ids) or "advisory",
                    counts.get(SKIP)))
    elif counts.get(SKIP):
        L.append("- **有条件通过**：skipped %d 项（明确没执行），交付时必须逐项说明原因。"
                 % counts.get(SKIP))
    else:
        L.append("- **通过**：所有门禁本次都执行且通过。")
    L.append("- 报告：`%s`；机器可读源：`%s`。"
             % (out or os.path.join("out", "QC-REPORT.md"), gj))
    L.append("")
    return "\n".join(L)


def write_report(work, out_path=None):
    p = str(out_path or os.path.join(os.path.dirname(str(work)) or ".", "out", "QC-REPORT.md"))
    d = os.path.dirname(os.path.abspath(p))
    if d:
        os.makedirs(d, exist_ok=True)
    text = render_report(work, out=p)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(text)
    return p


# ---------------------------------------------------------------- 原子写
def atomic_write_json(path, obj):
    """先写 .tmp 再 os.replace：断电 / 被杀不会留下半截 JSON。"""
    d = os.path.dirname(os.path.abspath(str(path)))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = "%s.%d.tmp" % (str(path), os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, str(path))


def _atomic_json(path, obj):
    return atomic_write_json(path, obj)


def _setup_stdio():
    """输出被重定向时切 UTF-8（唯一实现在 stdio_setup，见该模块头注释）。

    只在 __main__ 里调用：本模块被 render.py import，模块级改 stdout 会污染调用方。
    """
    from stdio_setup import setup_stdio
    setup_stdio()


if __name__ == "__main__":
    import argparse
    import sys

    _setup_stdio()
    ap = argparse.ArgumentParser(description="门禁账本 / 签核 / QC 报告")
    ap.add_argument("--work", default="work")
    ap.add_argument("--out", default="")
    ap.add_argument("--accept", default="",
                    help="签核一道闸：%s" % " / ".join(GATE_ORDER))
    ap.add_argument("--reject", default="", help="否决一道闸（同样记一条，但不算通过）")
    ap.add_argument("--note", default="")
    ap.add_argument("--by", default="")
    ap.add_argument("--signer-kind", default="", choices=("",) + SIGNER_KINDS,
                    help="签核主体类型：user 本人 / agent 技术复核 / policy 自动验收")
    ap.add_argument("--basis", default="", help="自动验收依据（采用的推荐值/规则版本）")
    ap.add_argument("--artifacts", default="", help="逗号分隔的证据文件路径")
    ap.add_argument("--json", action="store_true", help="打印账本 JSON")
    a = ap.parse_args()
    try:
        if a.accept or a.reject:
            gid = (a.accept or a.reject).strip()
            d, _why = read_signoff(a.work)
            ch = ""
            gj = os.path.join(a.work, "gates.json")
            if os.path.exists(gj):
                try:
                    ch = str(json.load(open(gj, encoding="utf-8")).get("contentHash") or "")
                except (json.JSONDecodeError, OSError):
                    ch = ""
            rec = write_signoff(a.work, gid, ch,
                                verdict="approved" if a.accept else "rejected",
                                by=a.by, note=a.note, signer_kind=a.signer_kind, basis=a.basis,
                                artifacts=[x.strip() for x in a.artifacts.split(",") if x.strip()])
            print("[签核] %s = %s（内容指纹 %s）" % (gid, rec["verdict"], ch or "未知"))
            if not ch:
                # 没有 gates.json = 没跑过任何产出账本的阶段。空指纹签核不算"这一版签过"，
                # QC 报告里会记 skipped；这里先把话说在前面，别让人以为签完就生效了。
                print("[WARN] 没有可用的内容指纹（work/gates.json 不存在）：这条签核"
                      "**不会**在 QC 报告里算通过，先跑 --stage qa 再签")
        p = write_report(a.work, a.out or None)
        print("[QC 报告]", p)
        if a.json:
            # 读磁盘上的账本，别现场 new 一个空的：GateLedger(work) 不传剧本时
            # contentHash 是按空剧本算的，打出来的 JSON 跟 work/gates.json 对不上、
            # items 永远是 [] —— 机读输出等于撒谎。
            gp = os.path.join(str(a.work), "gates.json")
            try:
                with open(gp, encoding="utf-8") as fh:
                    print(json.dumps(json.load(fh), ensure_ascii=False, indent=1))
            except (OSError, json.JSONDecodeError) as err:
                print(json.dumps(dict(ok=False, work=str(a.work),
                                      error="没有可读的 %s：%s" % (gp, err)),
                                 ensure_ascii=False, indent=1))
        sys.exit(0)
    except (ValueError, OSError) as e:
        print("[ERROR] %s" % e, file=sys.stderr)
        sys.exit(2)
