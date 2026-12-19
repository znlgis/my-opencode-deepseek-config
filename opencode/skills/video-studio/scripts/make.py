# -*- coding: utf-8 -*-
"""make.py — 一条命令推进整条产线（低 token 编排器）。

为什么要有它
------------
这套技能的主链路有 6~8 个脚本、四百多个开关。模型每一步都要先读文档、拼命令行、
再解析上百行日志——真正花在"做视频"上的 token 反而占少数。这个脚本把"下一步该干什么"
交给确定性代码判断，每次只打印一条命令；auto 则把整条链跑完只回 5~10 行摘要。

它不改任何现有脚本的行为：所有动作都是**转发**（intake / propose / render），
失败时把子进程最后 20 行日志原样贴出来，不吞错、不重试、不猜。

用法（都是相对当前工程目录，产出在 work/ 与 out/）
    python <SKILL_DIR>/scripts/make.py next                  # 只读：现在到哪一步 + 只该跑的那条命令
    python <SKILL_DIR>/scripts/make.py next --json           # 机读（给 agent 用，省一轮解析）
    python <SKILL_DIR>/scripts/make.py new --title "一句话"   # 生成 film.json 骨架
    python <SKILL_DIR>/scripts/make.py auto --brief "题材/时长/气质" [--candidate A] [--set topic:...]
                                                             # 问诊→提案→确认→出片；缺输入就停
    python <SKILL_DIR>/scripts/make.py verify                # 只跑质检，回 5 行结论
    python <SKILL_DIR>/scripts/make.py fix                   # 只读：最小重跑命令
    python <SKILL_DIR>/scripts/make.py report                # 只读：交付摘要（照抄 QC 报告数字）

next 的状态：script → intake → propose → confirm → render → qa → review → done
（repair = 成片与 QC 在但 work/ 缺 timeline，需先重建；done = 五道人工签核齐且指纹一致）

设计约束
--------
1) **只读优先**：next / fix / report 绝不写盘（读不到就 SystemExit 级别地说明）。
2) **不猜**：问诊没答完、提案没确认时直接停，打印唯一该做的那件事；不假装能跳过（铁律 2/3）。
3) **输出预算**：每个子命令正常路径 ≤10 行。子进程日志全部落到 work/logs/make-*.log，
   只在失败时贴尾巴——日志是给人排障的，不该每轮都灌进上下文。
4) **零依赖**：只用标准库；Python 3.9 可运行（与仓库其他脚本同口径）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# --render-arg 的白名单：只放 render.py 的 argparse 真正认识的选项名。
# 改 render.py 参数要同步这里——make 是"转发器"，它得能当场说清"render 不认识这个参数、
# 它认识的有哪些"，而不是把拼错的参数丢过去让用户对着一段 argparse usage 猜错在哪。
RENDER_ARG_ALLOW = frozenset((
    "--scenes", "--strict-scenes", "--engine", "--jobs", "--plate", "--no-subs",
    "--resume", "--frame-chunks", "--reset-segments", "--force-tts", "--force-music",
    "--stills", "--gate", "--verdict", "--note", "--by", "--strict-gates",
    "--strict-stale", "--allow-stale", "--no-gate", "--require-proposal",
    "--llm-routing", "--llm-cache-min", "--llm-output-budget", "--no-cost",
    "--qa-quick", "--no-asr", "--vmaf", "--no-preflight", "--deterministic", "--run-id",
    "--platform",
    # 选择性重渲（v3.8.1）：段号 1-based + 只渲过时段。两个都必须进白名单——
    # 批量/一条命令路径下父进程解析完就丢，用户写 --render-arg=--segments 3 会被静默忽略，
    # 于是"我只动了第 3 段"变成整片重渲（这正是白名单存在的原因）。
    "--segments", "--only-stale",
))

# render.py 认识、但 make 不许透传的选项。
# 前五个是**编排事实**（剧本/工作目录/成片路径/阶段/画布），由 make 从 film.json 与自身
# 参数推出来，透传会打乱"一条命令跑完整条链"的语义；后两个会整体改变命令行为
# （--batch 走批量清单、--preview 只出预览片），会让 make 算好的 --out/--work 失效。
RENDER_ARG_BLOCKED = frozenset((
    "--script", "--work", "--out", "--stage", "--layout", "--batch", "--preview",
))


def _render_arg_hint():
    """拼错参数时贴出来的"能填什么"：按字母序，别让人滚屏找。"""
    return ("  可透传的 render.py 参数（白名单，改 render.py 参数要同步 make.py 顶部）：\n    "
            + " ".join(sorted(RENDER_ARG_ALLOW))
            + "\n  只能直接传给 render.py 的（make 自己算，不透传）：\n    "
            + " ".join(sorted(RENDER_ARG_BLOCKED)))


def _split_render_args(argv):
    """把 --render-arg 从 argv 里摘出来，展开成 render.py 的参数 token 列表。

    为什么必须在 argparse **之前**手工摘：`--render-arg --bogus` 里 --bogus 以 "-" 开头，
    argparse 会把它当成"下一个选项"而不是 --render-arg 的值，报"expected one argument"——
    用户看到的是命令行语法错误，永远看不到我们准备的白名单。先扫一遍再校验，
    才能兑现"拼错直接报错并列出允许列表"这条承诺。
    """
    rest, raw = [], []
    i = 0
    while i < len(argv):
        cur = argv[i]
        if cur == "--render-arg":
            if i + 1 >= len(argv):
                raise SystemExit("[render-arg] --render-arg 后面缺值（例如 --render-arg=--resume）\n"
                                 + _render_arg_hint())
            raw.append(argv[i + 1])
            i += 2
            continue
        if cur.startswith("--render-arg="):
            raw.append(cur.split("=", 1)[1])
            i += 1
            continue
        rest.append(cur)
        i += 1
    return rest, _expand_render_args(raw)


def _expand_render_args(values):
    """校验并展开 --render-arg 的值：一个值可以写多个参数（"--vmaf sample --no-asr"）。

    按 shell 引号规则切（shlex）而不是按空格切：stills 这类值里可能带空格/逗号，
    简单 split 会把一个参数拆坏。负数（--llm-cache-min -1）以 "-" 开头但不是选项名，
    必须当值放过，否则每一步带负数的透传都会被误判成"不认识这个参数"。
    """
    out = []
    for raw in values:
        _raw = str(raw)
        if os.name == "nt":
            # Windows 上反斜杠是**路径分隔符**，不是转义符；posix 模式的 shlex 会把
            # C:\x\r.json 吞成 C:xr.json（实测），于是 --llm-routing/--stills 这类
            # 带路径的透传会静默传到别的地方去。先把反斜杠加倍，让 posix 切分"还回"一个。
            _raw = _raw.replace("\\", "\\\\")
        try:
            tokens = shlex.split(_raw)
        except ValueError as e:
            raise SystemExit("[render-arg] 引号不配对，切不开 %r：%s" % (raw, e)) from e
        if not tokens:
            raise SystemExit("[render-arg] --render-arg 的值是空的\n" + _render_arg_hint())
        pending = None
        for tk in tokens:
            if tk.startswith("-") and not re.match(r"^-\d", tk):
                flag = tk.split("=", 1)[0]
                if flag in RENDER_ARG_BLOCKED:
                    raise SystemExit(
                        "[render-arg] %s 由 make 自己决定，不能透传（要单独用就直调 render.py）\n%s"
                        % (flag, _render_arg_hint()))
                if flag not in RENDER_ARG_ALLOW:
                    raise SystemExit("[render-arg] render.py 不认识参数 %r\n%s"
                                     % (flag, _render_arg_hint()))
                pending = flag
            elif pending is None:
                raise SystemExit("[render-arg] %r 前面没有选项名（值必须跟在参数后面）\n%s"
                                 % (tk, _render_arg_hint()))
            out.append(tk)
    return out


def _render_extra(a):
    """--render-arg 展开后的参数（缺省空）。单独抽出来，两个子命令用同一份。"""
    return list(getattr(a, "render_args", None) or [])


def _setup_stdio():
    """管道/重定向时固定 UTF-8，避免 Windows 下中文日志乱码（与 render/selfcheck 同口径）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _script(name):
    return os.path.join(HERE, name)


def _env():
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(name, args, log_name, tail=20, work="work", write_log=True):
    """跑一个技能脚本；返回 (rc, 末尾日志, 全量输出)。

    work: 日志落到 <work>/logs（跟 --work 走；以前写死 cwd/work，--work 指别处时日志
    会散落在当前目录，和"工程目录只有一个 film.json"的承诺打架）。
    write_log: 只读命令（next/fix/report）传 False——它们承诺不写盘。
    """
    log_dir = os.path.join(work, "logs")
    log_path = os.path.join(log_dir, log_name + ".log")
    if write_log:
        try:
            os.makedirs(log_dir, exist_ok=True)
        except OSError:
            pass
    cmd = [sys.executable, _script(name)] + [str(a) for a in args]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=_env())
        out, err, rc = p.stdout or "", p.stderr or "", p.returncode
    except OSError as e:
        return 127, "启动 %s 失败：%s" % (name, e), ""
    text = (out + ("\n" if out and err else "") + err)
    if write_log:
        try:
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("$ %s\n%s\n[exit=%d %.1fs]\n" % (" ".join(cmd), text, rc, time.time() - t0))
        except OSError:
            pass
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return rc, "\n".join(lines[-tail:]), text


def _json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def _first_json(text):
    """从任意输出里抠出**第一段完整 JSON**（pretty-printed 多行也算）。

    以前只认"整行就是一个 {...}"，于是 intake.py --questions --json（indent=1 输出多行）
    永远解析失败，把"还没问诊"错报成"[intake --questions] 失败（退出码 0）"。
    """
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _end = dec.raw_decode(text[i:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, (dict, list)):
            return obj
    return None


# ---------------------------------------------------------------- 状态判定
def _proposal_state(work):
    """复用 propose.proposal_state（唯一真源）；import 失败时退到文件级粗判。"""
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import propose as PP                                # noqa: PLC0415
        return PP.proposal_state(work)
    except Exception:                                       # noqa: BLE001
        d = _json(os.path.join(work, "proposal.json")) or {}
        if not d:
            return "absent", "没有 work/proposal.json"
        if str(d.get("status")) != "confirmed":
            return "draft", "rev%s 还没确认" % d.get("rev")
        if not os.path.exists(os.path.join(work, "design.json")):
            return "stale", "confirmed 但缺 work/design.json"
        return "confirmed", "已确认（粗判：不校验设计指纹）"


def _intake_state(work):
    """返回 (status, brief)：status ∈ absent / partial / ready / finalized。"""
    d = _json(os.path.join(work, "intake.json"))
    if not isinstance(d, dict):
        return "absent", ""
    answers = d.get("answers") if isinstance(d.get("answers"), dict) else {}
    # 三种来源按可信度取：intake.py 自己算的 missing（最准）> 顶层 questions 契约 >
    # 什么都没写但 status=draft（说明没答完，具体差哪题让它自己报）。
    need = [str(x) for x in (d.get("missing") or []) if str(x).strip()]
    if not need:
        qs = d.get("questions") if isinstance(d.get("questions"), list) else []
        need = [q.get("id") for q in qs if q.get("required") and q.get("id") not in answers]
    if not need and str(d.get("status") or "") == "draft":
        need = ["（见 intake.py --show）"]
    brief = ""
    try:
        with open(os.path.join(work, "intake.brief.txt"), encoding="utf-8") as fh:
            brief = fh.read().strip()
    except OSError:
        brief = ""
    if need:
        return "partial", "还差 %d 题：%s" % (len(need), "、".join(str(x) for x in need[:6]))
    if not brief:
        return "ready", "答完了，还没 --finalize"
    return "finalized", brief


def _signed_ids(work):
    """已签核（verdict=approved 且内容指纹一致）的闸 id 集合。

    只读 work/signoff.json 与 work/gates.json：不做签核、不改文件。
    内容指纹对不上 = 内容改过、旧签核失效（与 gates.signoff_state 同口径）。
    """
    d = _json(os.path.join(work, "signoff.json"))
    if not isinstance(d, dict):
        return set()
    signed = d.get("signed") if isinstance(d.get("signed"), dict) else {}
    g = _json(os.path.join(work, "gates.json"))
    cur = str((g or {}).get("contentHash") or "") if isinstance(g, dict) else ""
    out = set()
    for gid, rec in signed.items():
        if not isinstance(rec, dict) or str(rec.get("verdict")) != "approved":
            continue
        rec_hash = str(rec.get("contentHash") or "")
        if rec_hash and cur and rec_hash == cur:
            out.add(str(gid))
    return out


def _signoff_summary(work):
    """返回 (已签数, 应签闸 id 列表)。闸清单与 gates.GATE_ORDER 同源，避免两处漂移。"""
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import gates as GT                                # noqa: PLC0415
        order = tuple(GT.GATE_ORDER)
    except Exception:                                     # noqa: BLE001
        order = ("style", "stills", "facts", "review", "release")
    signed = _signed_ids(work)
    return len([g for g in order if g in signed]), list(order)


def _has(path):
    return os.path.exists(path)


def _side_line_cmds(mode, work, film, out):
    """素材线 / 混合线的下一步命令（单一真源，next 与 auto 共用）。

    - footage：footage.py 一条龙（契约 footage.json，不需要 film.json）；
    - hybrid 形态 3（默认）：footage.py 出底片 → 写 overlay.json → compose.py 叠层；
    - hybrid 形态 1（显式 --hybrid-form 1）：hybrid.py 按段拼接（需要 film.json）。
    不把 hybrid 一律指到 hybrid.py：intake 默认形态 3 走的是 compose，用户照着命令跑会进错形态。
    """
    base = "python <SKILL_DIR>/scripts/"
    footage = (base + "footage.py --footage footage.json --work %s --out %s --stage all"
               % (work, out))
    if mode == "footage":
        return [footage]
    form = _hybrid_form(work)
    if form == 1:
        return [base + "hybrid.py --footage footage.json --script %s --work %s --out %s --stage all"
                % (film, work, out)]
    return [footage,
            base + "compose.py --footage footage.json --overlay overlay.json --work %s --out %s --stage all"
            % (work, out)]


def _hybrid_form(work):
    """intake.json 里形态（hybridForm，3 默认 / 1 按段拼接）；读不到按默认 3。"""
    d = _json(os.path.join(str(work), "intake.json")) or {}
    try:
        form = int(d.get("hybridForm") or 3) if isinstance(d, dict) else 3
    except (TypeError, ValueError):
        form = 3
    return 1 if form == 1 else 3


def _state(film="film.json", work="work", out=""):
    """给 next/fix 用的一行判定：返回 dict(step, why, cmd, detail)。"""
    # 问诊定稿为 footage/hybrid 后，工程根本不需要 film.json（形态 1 的混合线除外，但同样先
    # 走本分支给对命令）：必须在"没有 film.json -> 先写剧本"之前分流，否则素材线用户会被
    # 要求新建一份零素材线的 film.json，next 永远停在 script、auto 也进不了问诊/素材线。
    _mode = _intake_mode(work)
    if _mode in ("footage", "hybrid") and _intake_state(work)[0] == "finalized":
        _cmds = _side_line_cmds(_mode, work, film, out)
        return dict(step=_mode,
                    why="问诊已定稿：走%s（不走零素材线的 propose/render）"
                        % ("素材剪辑线" if _mode == "footage" else "混合线形态 %d" % _hybrid_form(work)),
                    cmd="\n".join(_cmds),
                    detail="素材线契约见 references/footage.md；混合线见 references/hybrid-overlay.md")
    film_data = _json(film)
    if not isinstance(film_data, dict) or not (film_data.get("lines") or []):
        return dict(step="script", why="%s 读不出或没有 lines" % film,
                    cmd='python <SKILL_DIR>/scripts/make.py new --title "..." --force',
                    detail="按 film.json 契约重写；字段解释见 references/script-index.md")
    st, idesc = _intake_state(work)
    if st in ("absent", "partial", "ready"):
        # 注意：这里**不能**把 idesc 当 --brief 拼进命令。idesc 是诊断文本（"还差 2 题" /
        # "答完了，还没 --finalize"），照抄会把这句话写进 answers.topic（实测会把正确答案改掉）。
        if st == "ready":
            return dict(step="intake", why=idesc,
                        cmd="python <SKILL_DIR>/scripts/make.py auto --brief \"<一句话题材>\"",
                        detail="答案齐了：直接 auto --brief 会用推荐项补选项题并出方案；"
                               "想改成手工 brief 就先跑 intake.py --work %s --finalize" % work)
        if st == "partial":
            return dict(step="intake", why=idesc,
                        cmd="python <SKILL_DIR>/scripts/make.py auto --brief \"<一句话题材>\" "
                            "--set topic:... （缺的题它会用推荐项补）",
                        detail="已经答过的题不会丢；先看看还缺什么：intake.py --work %s --show" % work)
        return dict(step="intake",
                    why=idesc or "还没问诊（8 题一次问完；铁律 2：没答完不能提案）",
                    cmd="python <SKILL_DIR>/scripts/make.py auto --brief \"题材，时长，气质\"",
                    detail="不确定就加 --set topic:... 直接写答案；--json-questions 可拿到题目清单")
    pst, pdetail = _proposal_state(work)
    if pst in ("draft", "broken") and _proposal_candidates(work):
        first = _proposal_candidates(work)[0]
        return dict(step="confirm", why=pdetail,
                    cmd="python <SKILL_DIR>/scripts/make.py auto --candidate %s" % first,
                    detail="先看 " + _compare_hint(work) + "；换一个就改 --candidate（候选：%s）"
                           % " / ".join(_proposal_candidates(work)[:6]))
    if pst in ("absent", "draft", "broken", "stale"):
        return dict(step="propose", why=pdetail,
                    cmd='python <SKILL_DIR>/scripts/make.py auto --brief "%s"' % (idesc or "题材")[:80],
                    detail="出候选后亲眼看并排对比图（propose 结束时会打印 _compare.png 的实际路径），再 --candidate <id> 确认")
    out_path = out or os.path.join("out", "film.mp4")
    qc = os.path.join(os.path.dirname(out_path), "QC-REPORT.md")
    # 先看**成片**，再看 timeline：成片在而 work/ 被清掉是常见情形（换机、清理磁盘），
    # 以前只按 timeline 判断会说"还没出片"，让人把已经交付过的片子重渲一遍。
    if not _has(out_path):
        return dict(step="render", why="设计已确认，还没出片",
                    cmd="python <SKILL_DIR>/scripts/make.py auto",
                    detail="或分步：render.py --stage all --out %s" % out_path)
    if not _has(qc):
        detail = "出片后必须跑质检；skipped 不等于通过"
        if not _has(os.path.join(work, "timeline.json")):
            detail += "。注意 work/ 里没有 timeline.json：qa 需要它，verify 报错就先 --stage layout 重建"
        return dict(step="qa", why="成片在，但还没有交付凭据 %s" % qc,
                    cmd="python <SKILL_DIR>/scripts/make.py verify",
                    detail=detail)
    if not _has(os.path.join(work, "timeline.json")):
        # 成片与 QC 都在，但 work/ 被清理过：review / accept 都要 timeline，先重建它。
        # 直接推 review 会让人对着一条必挂的命令重试。
        return dict(step="repair", why="成片与 QC 报告都在，但 work/ 里缺 timeline.json（review/签核要用）",
                    cmd="python <SKILL_DIR>/scripts/render.py --stage tts,layout",
                    detail="重建 timeline 后再跑 make.py verify --review；不想重渲画面就别动 out/")
    # 结构化审片回执：只有存在闭环文件时才启用，不影响没有 REVIEW/SCORE/LOOP 的旧工程。
    # 闭环未通过（或过期）优先于人工签核；next 只读，不代评审填写或修改台账。
    rvdir = os.path.join(work, "review")
    if any(os.path.isfile(os.path.join(rvdir, n)) for n in ("REVIEW.json", "SCORE.json", "LOOP.json")):
        try:
            import reviewloop as _RL
            rv = _RL.status(work=work, film=film, out=out_path)
            rv_state = str(rv.get("state") or "")
            if rv_state in ("scored-fail", "stale"):
                nxt = rv.get("next") or {}
                cmd = str(nxt.get("command") or "").replace("skills/video-studio/scripts/", "<SKILL_DIR>/scripts/")
                return dict(step="review-fix", why="审片回执闭环未通过（%s）：%s" % (rv_state, rv.get("message") or ""),
                            cmd=cmd or "python <SKILL_DIR>/scripts/reviewloop.py prepare --work %s --json" % work,
                            detail="先处理 SCORE.json 的 codes/errors/ledger 阻断项；修后重出评审包并 prepare 下一轮。审片未过不能凭人工签核绕过；detail=%s" % (rv.get("codes") or [])[:6],
                            review=rv)
            if rv_state == "template":
                return dict(step="review", why="评审回执模板已发放、尚未完成独立评审与复算：%s" % (rv.get("message") or ""),
                            cmd="派独立评审者填好 work/review/REVIEW.json 后运行：python <SKILL_DIR>/scripts/reviewloop.py score --work %s --json" % work,
                            detail="保留模板的 loop 绑定块；没有视觉证据就不能给 visual 打分。回执未复算通过前不要签核。",
                            review=rv)
            if rv_state == "no-receipt":
                return dict(step="review", why="已有评审包但未发放结构化回执模板：%s" % (rv.get("message") or ""),
                            cmd="python <SKILL_DIR>/scripts/reviewloop.py prepare --work %s --json" % work,
                            detail="prepare 会刷新证据包并发放绑定当前材料的 REVIEW.json；之后交独立评审者填写并 score。",
                            review=rv)
        except Exception as _e:                              # noqa: BLE001
            pass
    n_sign, gates = _signoff_summary(work)
    if n_sign >= len(gates):
        return dict(step="done", why="成片、QC 报告与 %d 道人工签核都齐了" % n_sign,
                    cmd="python <SKILL_DIR>/scripts/make.py report",
                    detail="要改内容就重跑；改了任何内容指纹，旧签核会自动失效")
    missing = [g for g in gates if g not in _signed_ids(work)]
    return dict(step="review", why="成片与 QC 报告都在，人工签核 %d/%d 道" % (n_sign, len(gates)),
                cmd="python <SKILL_DIR>/scripts/make.py verify --review",
                detail="派干净上下文评审 work/review/PACKET.md，然后逐道签核："
                       + " / ".join(missing[:5]))


def _paths(a):
    film = a.script
    work = a.work
    out = a.out or os.path.join("out", "film.mp4")
    return film, work, out


def _layout_of(film, work="work"):
    """从 film.json / 已冻结的 design 推断画布：宽<高 = 竖屏，需要 --layout portrait。

    不写 design 也能判断：film.json 的 video 块就是最终交付尺寸。默认 ""（横屏）。
    """
    d = _json(film)
    video = (d or {}).get("video") if isinstance(d, dict) else None
    if isinstance(video, dict):
        try:
            w = float(video.get("width") or 0)
            h = float(video.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        if w and h:
            return "portrait" if h > w else "landscape"
    return ""


def _intake_mode(work):
    """问诊落的产线（mode.resolved：draw / footage / hybrid）。读不到返回 ""。"""
    d = _json(os.path.join(work, "intake.json"))
    if not isinstance(d, dict):
        return ""
    m = d.get("mode")
    if isinstance(m, dict):
        return str(m.get("resolved") or "").strip().lower()
    return ""


# ---------------------------------------------------------------- 子命令
def cmd_next(a):
    info = _state(a.script, a.work, a.out)
    plat = _platform_next_info(a.script, a.work)
    if plat is not None:
        info = dict(info, platform=plat)
    if a.json:
        print(json.dumps(info, ensure_ascii=False))
        return 0
    print("next: %s —— %s" % (info["step"], info["why"]))
    print("  " + info["cmd"])
    if info.get("detail"):
        print("  " + info["detail"])
    if plat is not None:
        print("  " + _platform_next_line(plat))
    return 0


def cmd_new(a):
    if _has(a.script) and not a.force:
        print("已存在 %s（要覆盖加 --force）" % a.script)
        return 2
    n = max(1, int(a.lines))
    lines = []
    for i in range(n):
        kind = "hook" if i == 0 else ("outro" if i == n - 1 else "body")
        chap = "%02d · %s" % (i + 1, "开场" if i == 0 else ("收尾" if i == n - 1 else "正文"))
        lines.append({"id": "l%02d" % (i + 1), "kind": kind, "chapter": chap,
                      "text": "TODO 这一句的口语旁白（12~40 字，会被 TTS 读出来）",
                      "sub": "TODO 上屏字幕（≤14 字）"})
    data = {"title": a.title.strip() or "未命名", "lines": lines}
    parent = os.path.dirname(os.path.abspath(a.script))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(a.script, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    print("已写 %s（%d 段）。下一步：把 text/sub/kind 换成真内容，再跑 make.py next" % (a.script, n))
    return 0


def _gate_summary(text, work="work", out=""):
    """从 render 日志 / QC 报告里抠出"门禁汇总 + 失败项 + 没执行项"。

    不解析就只剩一大段日志。三个来源各有分工：
      * counts：render stdout 的"门禁汇总：pass N · fail N · skipped N"（一行汇总）；
      * fails：stdout 里 `- [Gx] ...` 行（--strict-gates 时才有逐条列表）；
      * skips：**默认没有逐条列表**（stdout 只给一句"有 N 项没执行"），
        所以优先读同一次运行的 QC-REPORT.md 表格（"| 门禁 | ... | **skipped** |"），
        并且必须与 counts 的指纹/数量对得上；对不上就明说"明细不可用"，绝不猜。
    """
    m = re.search(r"门禁汇总：pass (\d+) · fail (\d+) · skipped (\d+)", text)
    counts = m.groups() if m else None
    fails = [ln.strip()[2:].strip() for ln in text.splitlines()
             if ln.strip().startswith("- [") and "本次**没有执行**" not in ln]
    skips = []
    want = int(counts[2]) if counts else 0
    if want <= 0:
        return counts, fails, skips
    qc = ""
    if out:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(out)), "QC-REPORT.md"),
                      encoding="utf-8") as fh:
                qc = fh.read()
        except OSError:
            qc = ""
    # 只读「门禁矩阵」那一节的表格：报告后半部分的「人工签核」表也有一堆 skipped 行，
    # 但它们已汇总进 signoff 一行，重复计入会变成"说 3 项却列出 8 项"。
    in_matrix = False
    for ln in qc.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            in_matrix = "门禁矩阵" in s
            continue
        if not in_matrix or not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) >= 4 and cells[2].replace("*", "") == "skipped":
            gid = cells[0].replace("**", "").replace("`", "").strip()
            if gid and gid not in skips:
                skips.append(gid)
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- [") and "本次**没有执行**" in s:
            gid = s[2:].split("：")[0].replace("**", "").strip()
            if gid and gid not in skips:
                skips.append(gid)
    if len(skips) > want:
        # QC 报告里 skipped 行还包含"门禁矩阵"下方的签核分项（style/stills/…），
        # 它们已汇总在 signoff 一行里；按汇总数截断，避免"说 3 项、列 8 项"。
        dropped = len(skips) - want
        skips = skips[:want]
        skips.append("另有 %d 项未逐条列出（见 QC-REPORT.md）" % dropped)
    elif len(skips) < want:
        skips.append("另有 %d 项未逐条列出（见 QC-REPORT.md）" % (want - len(skips)))
    return counts, fails, skips


def _platform_next_info(film="film.json", work="work"):
    """make next 的平台摘要：只读 film.json 与 work/intake.json（不跑 check_delivery）。"""
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import platformcheck as PLT
        data = _json(film)
        film_data = data if isinstance(data, dict) else {}
        resolved = PLT.resolve_platform(film=film_data, intake=PLT.load_intake(work))
    except Exception:                                   # noqa: BLE001
        return None
    out = {"id": resolved.get("id"), "origin": resolved.get("origin"),
           "inferred": bool(resolved.get("inferred")),
           "declared": bool(resolved.get("declared"))}
    if resolved.get("id"):
        try:
            spec = PLT.P.spec_for(resolved["id"])
            out["name"] = spec.get("name")
            out["spec_source"] = spec.get("source")
        except Exception:                               # noqa: BLE001
            pass
    return out


def _platform_next_line(plat):
    if not plat or not plat.get("id"):
        return "平台：未指定（G17 记 n/a / skipped，不等于通过；要查就加 --platform 或写 film.json 的 platform）"
    bits = "%s（%s）" % (plat.get("name") or plat["id"], plat["id"])
    if plat.get("inferred"):
        bits += " · 来自 intake 推断（未显式确认）"
    elif plat.get("origin") == "film":
        bits += " · film.json 声明"
    if plat.get("spec_source"):
        bits += " · 规格来源 %s" % plat["spec_source"]
    return "平台：%s（交付时 --stage qa 执行 G17）" % bits


def _note(a, msg):
    """人类可读的进度提示：--json 时走 stderr，避免污染机读 stdout。"""
    if getattr(a, "json", False):
        sys.stderr.write(msg + "\n")
    else:
        print(msg)


def _fail(step, rc, tail, log_name, a=None, work=
          "work"):
    """失败回报。给了 a 且 a.json 时，stdout 只放一条 JSON，人读文本走 stderr。

    为什么必须分开：`auto --json` 存在的唯一目的就是让编排方 json.loads(stdout)，
    省掉解析人读日志。以前失败分支无条件 print 到 stdout，于是最常见的两个停点
    （缺必答题、--set 写错题 id）都吐人读文本——编排方要么崩、要么回退去啃日志，
    正是这个开关要消灭的东西。成功路径早就走 _note 了，失败路径是漏网。
    """
    log_path = os.path.join(str(work), "logs", log_name + ".log")
    msg = "[%s] 失败（退出码 %d）。日志：%s" % (step, rc, log_path)
    if a is not None and getattr(a, "json", False):
        print(json.dumps(dict(ok=False, need="fail", step=step, rc=int(rc),
                              log=log_path, why=tail), ensure_ascii=False))
        sys.stderr.write(msg + "\n" + str(tail) + "\n")
        return 1
    print(msg)
    print(tail)
    return 1


def _brief_duration(brief):
    """从 brief 原话里抠出时长要求，转成 intake 能接受的 --set duration 值。

    为什么由 make.py 做这件事：brief 是**一句话**，用户会自然地写"30 秒科普""2 分钟讲完"，
    而 intake 的 duration 题只有预置档位 + 自定义文本两路。默认档位是"不少于 3 分钟"，
    于是一句"30 秒"会被默认值否掉，成片出来后 G15 用 180s 下限判 fail（实测 21s 差 159s）。
    解析器复用 propose.parse_duration_spec（唯一真源），认不出就返回空串、交给 --defaults。
    """
    if not str(brief or "").strip():
        return ""
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import intake as IT                                 # noqa: PLC0415
        return IT.duration_answer_text(brief)
    except Exception:                                       # noqa: BLE001 —— 解析器不可用就别拦流程
        return ""


def _ensure_intake(a, brief):
    """把问诊推到 finalized。

    两条路径分开，别混：
      - 有 --set / --brief：直接写答案（--brief 只填 topic，其余选项题用 --defaults 补齐，
        并在输出里明写"用推荐项补齐了 N 项"——这是显式调用 auto 的语义，不是静默替用户决定）。
      - 一条答案都没有：打印题目（--json-questions 时给 JSON）并返回 2，让调用方去问用户。
    注意 --questions 在 intake.py 里是**提前返回**的分支，跟 --set 一起传不会写盘，
    这正是第一版的坑。
    """
    sets = list(a.sets or [])
    st, detail = _intake_state(a.work)
    if st == "finalized":
        # 已定稿时**显式 --set 仍然要生效**：否则用户按 propose 的报错提示改答案
        # （"把 must_have 换成与配色同明暗的词 --set tone:... "）会静默无效果——
        # 实测 2026-12：intake.json 里 tone 仍是旧值，propose 继续按旧 brief 报同一条错，
        # 用户只能靠猜/直接删 intake.json 才能改。这里重新走一遍写盘 + finalize。
        if not sets:
            return 0, detail
        # 下面的写盘 + 定稿会保留所有已答的题，只覆盖 --set 点名的那几项
        # （intake 的 --defaults 只补空项，不会覆盖用户显式给的答案）。
    if not sets and brief:
        sets = ["topic:" + brief]
    if not sets:
        args = ["--work", a.work, "--questions"]
        if a.json_questions or a.json:
            args.append("--json")
        rc, tail, out = _run("intake.py", args, "intake-questions", work=a.work)
        q = _first_json(out)
        if isinstance(q, dict) and q.get("questions"):
            need = [x.get("id") for x in q["questions"] if x.get("required")]
            if a.json:
                # --json 的契约是 stdout 只有 JSON：人类可读提示一律走 stderr。
                sys.stderr.write("[intake] 先问用户这几题（一次问完）：%s\n"
                                 % "、".join(str(x) for x in need))
                print(json.dumps(dict(ok=False, need="intake", questions=q.get("questions"),
                                      why="还没回答问诊（8 题一次问完）",
                                      cmd="make.py auto --brief \"<一句话>\""),
                                 ensure_ascii=False))
            else:
                print("[intake] 先问用户这几题（一次问完）：%s" % "、".join(str(x) for x in need))
                print('  python <SKILL_DIR>/scripts/make.py auto --brief "<一句话>" '
                      '--set topic:<答案> [--set duration:30s ...]')
                if a.json_questions:
                    print(json.dumps(q, ensure_ascii=False))
            return 2, ""
        if rc == 0:
            # rc==0 却解析不出题目：说明 intake 的输出格式变了，不能当成"跑失败"去重试。
            print("[intake] 还没问答完，但题目解析失败（intake.py 的输出格式变了？）。"
                  "先跑：python <SKILL_DIR>/scripts/intake.py --work %s --questions" % a.work)
            return 2, ""
        return _fail("intake --questions", rc, tail, "intake-questions", a, a.work), ""
    if not any(str(s).startswith("topic:") for s in sets) and brief:
        sets = ["topic:" + brief] + list(sets)
    # brief 里写明的时长必须落到 duration 答案上：只给 --brief "30 秒科普" 时，
    # --defaults 会把 duration 填成 at_least_3m（推荐项），成片 21s 对下限 180s，
    # G15 必挂——而用户明明写了"30 秒"。已在 --set 里显式给 duration 的不覆盖。
    brief_dur = _brief_duration(brief or "")
    if brief_dur and not any(str(s).startswith("duration:") for s in sets):
        sets = list(sets) + ["duration:" + brief_dur]
    args = ["--work", a.work]
    for s in sets:
        args += ["--set", s]
    # 用户已经通过 --set 明确给了答案；**没给的选项题**用推荐项补齐（输出会明写补了几项）。
    # 以前只在"恰好只给 topic"时补，于是 `--set duration:at_least_1m` 这种会给答案但漏其他题的
    # 调用会停在"还缺 mode/tone/voice/music"——多一轮往返，正是这个脚本要消灭的东西。
    args.append("--defaults")
    rc, tail, out = _run("intake.py", args, "intake", work=a.work)
    if rc != 0:
        return _fail("intake --set", rc, tail, "intake", a, a.work), ""
    rc, tail, out = _run("intake.py", ["--work", a.work, "--finalize"], "intake-finalize", work=a.work)
    if rc == 2:
        # 还缺必答题：把缺的题名点出来（这是"要用户回答"，不是错误）
        m = re.search(r"还没答完（\d+）：([^\n]+)", out)
        _missing_hint = m.group(1) if m else "见日志"
        _next = ('python <SKILL_DIR>/scripts/make.py auto --brief "<一句话>" '
                 '--set topic:<答案> [--set duration:30s ...]')
        # --json 下 stdout 只留 JSON（缺必答题是最常见的停点，编排方要能直接解析）。
        if getattr(a, "json", False):
            print(json.dumps(dict(ok=False, need="intake", why="还缺必答题",
                                  missing=_missing_hint, cmd=_next), ensure_ascii=False))
            sys.stderr.write("[intake] 还缺必答题：%s\n  %s\n" % (_missing_hint, _next))
        else:
            print("[intake] 还缺必答题：%s" % _missing_hint)
            print('  ' + _next)
        return 2, ""
    if rc != 0:
        return _fail("intake --finalize", rc, tail, "intake-finalize", a, a.work), ""
    st, detail = _intake_state(a.work)
    if st != "finalized":
        print("[intake] 还没答完：%s" % detail)
        return 2, ""
    return 0, detail


def _compare_hint(work):
    """当前这一版候选的并排对比图路径（work/proposals/revN/_compare.png）。

    为什么不能写死 rev1：propose.py 收到改稿反馈时是**追加** rev2 而不是覆盖 rev1
    （历史必须留着，见 _next_rev 的说明），于是"改过一次再提案"的工程里 rev1 是上一版。
    写死 rev1 会让提示指向旧截图——用户照着旧图挑候选，看到的根本不是这次的三个方案；
    work 被清过而只剩 rev2 时，指向的还是个不存在的文件（实测两种都复现）。
    """
    rev = 0
    d = _json(os.path.join(str(work), "proposal.json"))
    if isinstance(d, dict):
        try:
            rev = int(d.get("rev") or 0)
        except (TypeError, ValueError):
            rev = 0
    if rev <= 0:
        base = os.path.join(str(work), "proposals")
        try:
            names = os.listdir(base)
        except OSError:
            names = []
        for name in names:
            if name.startswith("rev") and name[3:].isdigit():
                rev = max(rev, int(name[3:]))
    return os.path.join(str(work), "proposals", "rev%d" % (rev or 1), "_compare.png")


def _proposal_candidates(work):
    d = _json(os.path.join(work, "proposal.json")) or {}
    ids = []
    for c in (d.get("candidates") or []):
        cid = c.get("id") or c.get("label")
        if cid and str(cid) not in ids:
            ids.append(str(cid))
    return ids


def _confirmed_candidate(work):
    """已确认方案当前记录的候选 id（proposal.json.chosen）；读不到返回空串。"""
    d = _json(os.path.join(str(work), "proposal.json"))
    if isinstance(d, dict) and d.get("chosen"):
        return str(d.get("chosen"))
    return ""


def _ensure_proposal(a, brief):
    pst, pdetail = _proposal_state(a.work)
    if pst == "confirmed":
        chosen = _confirmed_candidate(a.work)
        # 已确认 A 后再传 --candidate B：不能静默当作已确认（那会拿 A 出片、用户以为选了 B）。
        # 换候选要走 propose.py --confirm --candidate <id>（会重新冻结 design.json）；这里明确停 2。
        if a.candidate and chosen and str(a.candidate).strip() != chosen:
            why = ("已确认的候选是 %s（%s）；传入的 --candidate %s 与之不同 —— 不会静默切换。"
                   "要换候选请重跑 propose.py --work %s --script %s --confirm --candidate %s"
                   % (chosen, pdetail, a.candidate, a.work, a.script, a.candidate))
            if a.json:
                print(json.dumps(dict(ok=False, need="confirm", why=why, chosen=chosen,
                                      requested=str(a.candidate),
                                      cmd="python <SKILL_DIR>/scripts/propose.py --work %s --script %s --confirm --candidate %s"
                                          % (a.work, a.script, a.candidate)), ensure_ascii=False))
            else:
                print("[propose] " + why)
            return 2
        return 0
    if pst in ("draft", "broken"):
        if not a.candidate:
            ids = _proposal_candidates(a.work)
            first = (ids or ["A"])[0]
            if a.json:
                print(json.dumps(dict(ok=False, need="confirm", why=pdetail,
                                      candidates=ids[:6],
                                      cmd="make.py auto --candidate " + first),
                                 ensure_ascii=False))
                return 2
            print("[propose] %s。挑一个（看完 %s）：" % (pdetail, _compare_hint(a.work)))
            print("  python <SKILL_DIR>/scripts/make.py auto --candidate " + first)
            if ids:
                print("  候选：" + " / ".join(ids[:6]))
            return 2
        # 必须带 --script：propose.py 按它算 scriptHash。不带的话它按 cwd 的 film.json 算，
        # --script 指向别处时"剧本改了"的 stale 保护会静默失效（实测 scriptHash 被清空）。
        rc, tail, out = _run("propose.py", ["--work", a.work, "--script", a.script,
                                            "--confirm", "--candidate", a.candidate],
                             "propose-confirm", work=a.work)
        if rc != 0:
            return _fail("propose --confirm", rc, tail, "propose-confirm", a, a.work)
        # --json 的契约是 stdout 只有 JSON：进度类提示走 stderr。
        _note(a, "[propose] 已确认候选 %s，设计冻结到 work/design.json" % a.candidate)
        return 0
    args = ["--work", a.work, "--script", a.script, "--brief", brief or a.brief or "未命名"]
    # 竖屏：propose 起渲静帧也要 --layout portrait，否则 film.json 的 1080x1920 与横屏画布冲突。
    if _layout_of(a.script) == "portrait":
        args += ["--layout", "portrait"]
    if a.seed:
        args += ["--seed", str(a.seed)]
    rc, tail, out = _run("propose.py", args, "propose", work=a.work)
    if rc != 0:
        return _fail("propose", rc, tail, "propose", a, a.work)
    ids = _proposal_candidates(a.work)
    first = ids[0] if ids else "A"
    if a.json:
        print(json.dumps(dict(ok=False, need="confirm", candidates=ids[:6],
                              cmd="make.py auto --candidate " + first,
                              compare=_compare_hint(a.work)),
                         ensure_ascii=False))
        return 2
    print("[propose] 候选已出（%s）。挑一个再确认：" % _compare_hint(a.work))
    print("  python <SKILL_DIR>/scripts/make.py auto --candidate " + first)
    return 2


def _forward_side_line(a, work, film, out):
    """问诊选的产线是素材线 / hybrid 时，只打印"该跑哪条命令"并返回 True。

    为什么不用 propose→render：素材线（footage.py）与按段拼接（hybrid.py）各有自己的契约与门禁，
    propose/render 那条链只服务零素材线。把它俩混起来，用户会得到一条"用代码画实拍题材"的片子。
    返回 True = 调用方应当直接 return 2（要人/要跑别的脚本）；False = 继续走零素材线。
    """
    mode = _intake_mode(work)
    if mode not in ("footage", "hybrid") or _intake_state(work)[0] != "finalized":
        return False
    cmd = "\n".join(_side_line_cmds(mode, work, film, out))
    msg = dict(ok=False, need=mode, why="问诊选的产线是 %s，不是零素材线" % mode,
               cmd=cmd, detail="素材线契约见 references/footage.md；混合线形态 3 走 compose.py、形态 1 才走 hybrid.py（references/hybrid-overlay.md）")
    if a.json:
        print(json.dumps(msg, ensure_ascii=False))
    else:
        print("[make] 问诊选的产线是 %s —— 这条线不走 propose/render：" % mode)
        for _line in cmd.splitlines():
            print("  " + _line)
        print("  " + msg["detail"])
    return True


def cmd_auto(a):
    if a.full and getattr(a, "qa_quick", False):
        raise SystemExit("[auto] --full 与 --qa-quick 冲突：一个要交付档完整 QA，一个要跳过"
                         " VMAF/ASR，只能选一个（默认就是快速档，不需要 --qa-quick）")
    film, work, out = _paths(a)
    info = _state(film, work, out)
    if info["step"] in ("footage", "hybrid"):
        # 已定稿为侧线：不要求 film.json，直接给对应脚本命令（footage.py / compose.py / hybrid.py）。
        if _forward_side_line(a, work, film, out):
            return 2
    if info["step"] == "script":
        # --json-questions 只问诊、不写剧本：还没 film.json 时也必须先把 8 道题交出来，
        # 不能因为"缺剧本"就只回一句先写 film.json（调用方就拿不到题目去问用户）。
        if getattr(a, "json_questions", False) and not (a.sets or a.brief):
            rc, _ = _ensure_intake(a, "")
            return rc or 2
        # 没有 film.json 但给了问诊输入：先把问诊答完并定稿——产线可能因此变成 footage/hybrid
        # （不需要 film.json）；只有定稿为 draw 才继续要求先写剧本。
        if not _has(film) and (a.sets or a.brief) and _intake_state(work)[0] != "finalized":
            rc, _ = _ensure_intake(a, a.brief or "")
            if rc:
                return rc
            info = _state(film, work, out)
            if info["step"] in ("footage", "hybrid"):
                if _forward_side_line(a, work, film, out):
                    return 2
        if a.json:
            print(json.dumps(dict(ok=False, need="script", why=info["why"], cmd=info["cmd"]),
                             ensure_ascii=False))
        else:
            print("[make] 先写剧本：" + info["why"])
            print("  " + info["cmd"])
        return 2
    # 问诊说走素材线 / hybrid 时，别把用户骗进画线（propose→render）。
    # 这里只**转发**到对应的现成脚本，不改它们的语义。
    # ⚠ 这里查一次不够：intake 可能**就是在本次 auto 里定稿的**（第一次调用时没有 intake.json），
    # 定稿后 mode 才写进 intake.json。所以 _ensure_intake 之后必须再查一次（见下面第二处）。
    if _forward_side_line(a, work, film, out):
        return 2
    brief = a.brief
    st, b = _intake_state(work)
    if st == "finalized" and not brief:
        brief = b
    if st == "finalized" and brief and b and brief.strip() != b.strip():
        # 已定稿后又给了**不同的** --brief：propose 以 intake 答案合成的 brief 为准
        # （_intake_gate 把两者合并、问诊优先），这句 --brief 只被当"额外补充"拼进去，
        # 于是改了题材也换不掉旧答案——实测"换一句 brief 重跑"仍按旧主题提案，
        # 且报的错还是上一轮那句（用户以为改的没生效）。
        # --brief 的文档语义是"问诊没答完时用"，所以这里**不改变行为**，只把这件事说出来，
        # 并给出真正能改答案的命令（与 3.8.0 修 --set 静默失效同一处置口径：不许静默）。
        _note(a, "[intake] 问诊已定稿，本次 --brief 只作补充；主题仍按 work/intake.json 的答案"
                 "「%s」走。要换主题：--set topic:...（或删掉 work/intake.json 重新问诊）" % b[:40])
    # 已定稿时**显式 --set 也要重新落盘**（否则用户按 propose 的报错改答案会静默无效，
    # 见 _ensure_intake 里的说明）。没有 --set 就完全不动问诊，维持"已定稿不再跑 intake"的语义。
    if st != "finalized" or (a.sets or []):
        rc, brief2 = _ensure_intake(a, brief)
        if rc:
            return rc
        brief = brief2 or brief
    # 定稿后重新判定产线：本次 auto 刚把 mode=footage/hybrid 写进 intake.json 时，
    # 上面那次（问诊前）读到的是空字符串，不重查就会把素材片骗进 propose→render 的零素材线——
    # 用户拿到一部"自己画"的片子，而他明明选了实拍素材线。
    if _forward_side_line(a, work, film, out):
        return 2
    rc = _ensure_proposal(a, brief)
    if rc:
        return rc
    out_dir = os.path.dirname(os.path.abspath(out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    args = ["--script", film, "--work", work, "--out", out, "--stage", "all"]
    # 竖屏片必须显式 --layout portrait（filmkit 会校验 16:9/9:16），从 film.json 的 video 块推。
    if _layout_of(film) == "portrait":
        args += ["--layout", "portrait"]
    # 默认快速档：迭代期跑全量 VMAF(≈130-180s)+ASR(≈40s) 是最大的单笔等待，而这两项
    # 只有"交付前"才有意义。交付凭据要求完整 QA 时加 --full（或之后 verify --strict）。
    quick = not a.full
    if quick:
        args += ["--qa-quick", "--vmaf", "off"]
    # 并行度：单进程渲一万帧是每改一句话都要等的那笔开销，把它接出来（render.py 本来就有）。
    if int(getattr(a, "jobs", 0) or 0) > 0:
        args += ["--jobs", str(int(a.jobs))]
    if getattr(a, "platform", ""):
        args += ["--platform", str(a.platform)]
    # 透传放在**最后**：argparse 后出现的值覆盖前面的，所以用户手写的 --render-arg
    # 能盖掉上面的默认档（例如 --render-arg=--vmaf=sample 做半量 VMAF 试跑）。
    # 编排参数（--script/--work/--out/--stage/--layout）不在白名单里，盖不掉。
    args += _render_extra(a)
    t0 = time.time()
    rc, tail, text = _run("render.py", args, "render-all", tail=40, work=work)
    if rc != 0:
        counts, fails, skips = _gate_summary(text, work, out)
        if a.json:
            print(json.dumps(dict(ok=False, stage="render", rc=rc, gates=counts,
                                  fails=fails, log="work/logs/render-all.log"),
                             ensure_ascii=False))
            return 1
        print("[render] 失败（退出码 %d，用时 %.0fs）。日志：work/logs/render-all.log"
              % (rc, time.time() - t0))
        for f in fails[:8]:
            print("  - " + f)
        if not fails:
            print(tail)
        return 1
    counts, fails, skips = _gate_summary(text, work, out)
    if a.json:
        print(json.dumps(dict(ok=True, out=out, seconds=round(time.time() - t0, 1),
                              gates=counts, skipped=skips,
                              report=os.path.join(os.path.dirname(os.path.abspath(out)),
                                                  "QC-REPORT.md")),
                         ensure_ascii=False))
        return 0
    print("[render] 成片：%s（用时 %.0fs%s）"
          % (out, time.time() - t0, "，快速档：跳过了 VMAF/ASR" if quick else ""))
    if counts:
        print("  门禁：pass %s · fail %s · skipped %s" % counts)
    if skips:
        print("  没执行（不等于通过）：" + " / ".join(skips[:6]))
    qc = os.path.join(os.path.dirname(os.path.abspath(out)), "QC-REPORT.md")
    if _has(qc):
        print("  交付凭据：" + qc)
    if quick:
        print("  交付前必跑：python <SKILL_DIR>/scripts/make.py verify --strict --full-qa"
              "（补 VMAF/ASR，skipped 也算失败）")
    else:
        print("  下一步：python <SKILL_DIR>/scripts/make.py verify")
    return 0


def cmd_verify(a):
    if a.full_qa and getattr(a, "qa_quick", False):
        raise SystemExit("[verify] --full-qa 与 --qa-quick 冲突：一个要补跑 VMAF/ASR，一个要跳过，"
                         "只能选一个")
    film, work, out = _paths(a)
    if not _has(out):
        print("没有 %s：先出片（make.py auto）" % out)
        return 2
    if a.review:
        rc, tail, text = _run("render.py", ["--script", film, "--work", work,
                                           "--out", out, "--stage", "review"], "review")
        if rc != 0:
            return _fail("review", rc, tail, "review", a, a.work)
        print("[review] 评审包已出：work/review/PACKET.md（派干净上下文评审者，15 分钟内给结论）")
        n, gates = _signoff_summary(work)
        missing = [g for g in gates if g not in _signed_ids(work)]
        print("  人工签核 %d/%d：%s" % (n, len(gates), "、".join(gates)))
        if missing:
            print("  还差：" + " / ".join(missing))
            print("  逐道签：python <SKILL_DIR>/scripts/render.py --script %s --work %s "
                  "--stage accept --gate <名字>" % (film, work))
        else:
            print("  签核齐了：make.py next 会报 done")
        return 0
    args = ["--script", film, "--work", work, "--out", out, "--stage", "qa"]
    if a.strict:
        args.append("--strict-gates")
    if a.full_qa:
        # 交付档：把默认快速档跳过的 G11 VMAF / G12 ASR 补跑回来（重跑 qa 会覆盖账本条目）
        args += ["--vmaf", "full"]
    if getattr(a, "qa_quick", False):
        args.append("--qa-quick")
    if int(getattr(a, "jobs", 0) or 0) > 0:
        args += ["--jobs", str(int(a.jobs))]
    if getattr(a, "platform", ""):
        args += ["--platform", str(a.platform)]
    # 透传最后追加（同上：用户显式给的覆盖默认档）。
    args += _render_extra(a)
    rc, tail, text = _run("render.py", args, "qa", tail=30, work=work)
    counts, fails, skips = _gate_summary(text, work, out)
    if counts:
        print("[qa] pass %s · fail %s · skipped %s" % counts)
    if fails:
        print("  未通过：")
        for f in fails[:10]:
            print("  - " + f)
    if skips:
        print("  没执行（不等于通过）：" + " / ".join(skips[:6]))
    if rc != 0:
        # 失败时直接把"最小重跑 / 该修什么"贴出来：省一次 `make.py fix`，也省模型自己翻日志。
        print("  下一步：python <SKILL_DIR>/scripts/make.py fix    # 最小重跑命令")
        print("  日志：work/logs/qa.log")
        return 1
    print("  报告：%s" % os.path.join(os.path.dirname(os.path.abspath(out)), "QC-REPORT.md"))
    for _ln in _qc_platform_lines(out):
        print("  " + _ln)
    return 0


def cmd_fix(a):
    film, work, out = _paths(a)
    if not _has(work):
        print("还没有 work/：先出片（make.py auto）")
        return 2
    # fix 是**只读**命令（SKILL.md 与 --help 都这么承诺：next / fix / report 绝不写盘）。
    # 两处原来都错了：write_log 默认 True 于是在 cwd 里建出 work/logs/explain.log；
    # 而且没传 work=，--work mywork 时日志落在 ./work/logs（不属于本工程）。
    rc, tail, text = _run("render.py", ["--script", film, "--work", work, "--stage", "explain"],
                          "explain", work=work, write_log=False)
    if rc != 0:
        return _fail("explain", rc, tail, "explain", a, work)
    bad = [ln for ln in text.splitlines() if ln.startswith("!!")]
    if not bad:
        print("[fix] 没有过时的阶段（work/manifest.json 判定）。")
        return 0
    print("[fix] %d 个阶段过时：" % len(bad))
    for ln in bad[:8]:
        print("  " + ln[3:].strip())
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- ") and ("重跑" in s or "python" in s):
            print("  " + s[2:])
            break
    return 0


def cmd_report(a):
    film, work, out = _paths(a)
    qc = os.path.join(os.path.dirname(os.path.abspath(out)), "QC-REPORT.md")
    if not _has(qc):
        print("没有 %s：先跑 make.py verify" % qc)
        return 2
    with open(qc, encoding="utf-8") as fh:
        txt = fh.read()
    keep = []
    for ln in txt.splitlines():
        s = ln.strip()
        if (s.startswith("| 门禁合计") or s.startswith("| 内容指纹") or s.startswith("| 引擎")
                or s.startswith("| 目标平台") or s.startswith("| 平台结论")
                or s.startswith("| 平台缺口") or s.startswith("| `G17`")):
            keep.append(s.replace("**", ""))
    print("交付摘要（照抄 out/QC-REPORT.md，不要自己编数字）：")
    for k in keep[:18]:
        print("  " + k)
    return 0


def _qc_platform_lines(out, max_lines=4):
    """从 QC-REPORT.md 里摘平台交付规格的关键行（只读；报告缺失返回空）。"""
    qc = os.path.join(os.path.dirname(os.path.abspath(out)), "QC-REPORT.md")
    try:
        with open(qc, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    keys = ("| 目标平台", "| 平台来源", "| 规格来源", "| 平台结论", "| 平台缺口")
    rows = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith(keys):
            rows.append(s.replace("**", ""))
        if len(rows) >= max_lines:
            break
    return rows


def main(argv=None):
    _setup_stdio()
    # --render-arg 要在 argparse 之前摘（理由见 _split_render_args 的注释），
    # 校验也在那里做：拼错的白名单参数不会走到任何子命令。
    raw, render_args = _split_render_args(list(sys.argv[1:] if argv is None else argv))
    ap = argparse.ArgumentParser(
        description="一条命令推进整条产线（低 token 编排器；转发给 intake/propose/render，不改它们的行为）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--script", default="film.json", help="剧本路径（默认 film.json）")
    common.add_argument("--work", default="work", help="中间产物目录（默认 work）")
    common.add_argument("--out", default="", help="成片路径（默认 out/film.mp4）")
    common.add_argument("--json", action="store_true", help="机读输出（next）")

    def _passthrough(parser):
        """auto / verify 共用的透传三件套（两处各抄一份必然漂移，抽成一处）。"""
        parser.add_argument("--render-arg", dest="render_arg", action="append", default=[],
                            metavar="ARG",
                            help="透传给 render.py 的参数（可多次，一个值可写多个参数），"
                                 "先过 make.py 顶部的白名单；拼错直接报错并列允许列表")
        parser.add_argument("--jobs", type=int, default=0,
                            help="渲染并行度（0=自动，传 render.py --jobs）")
        parser.add_argument("--platform", default="",
                            help="显式目标平台 id/别名（G17；缺省读 film.json.platform / work/intake.json 推断）")
        parser.add_argument("--qa-quick", action="store_true", dest="qa_quick",
                            help="快速档：G11 VMAF / G12 ASR 记 skipped（交付前别用）")

    p_next = sub.add_parser("next", parents=[common], help="只读：现在到哪一步 + 只该跑的那条命令")
    p_next.set_defaults(func=cmd_next)
    p_new = sub.add_parser("new", parents=[common], help="生成 film.json 骨架")
    p_new.add_argument("--title", default="", help="片子一句话标题")
    p_new.add_argument("--lines", type=int, default=3, help="预置段数（默认 3）")
    p_new.add_argument("--force", action="store_true", help="覆盖已存在的剧本")
    p_new.set_defaults(func=cmd_new)
    p_auto = sub.add_parser("auto", parents=[common], help="问诊→提案→确认→出片（缺输入就停）")
    p_auto.add_argument("--brief", default="", help="一句话需求（问诊没答完时用）")
    p_auto.add_argument("--set", dest="sets", action="append", default=[], metavar="ID:VALUE",
                        help="问诊答案（可多次），如 --set topic:... --set duration:30s")
    p_auto.add_argument("--candidate", default="", help="已看过的候选 id（A/B/C）；给了就确认并继续出片")
    p_auto.add_argument("--seed", default="", help="提案种子（复现某一次采样）")
    p_auto.add_argument("--fast", action="store_true",
                        help="（默认即快速档；保留此开关兼容旧命令）")
    p_auto.add_argument("--full", action="store_true",
                        help="出片时跑完整 QA（VMAF+ASR），交付档用；默认快速档")
    p_auto.add_argument("--json-questions", action="store_true", dest="json_questions",
                        help="问诊缺答案时打印题目 JSON")
    _passthrough(p_auto)
    p_auto.set_defaults(func=cmd_auto)
    p_ver = sub.add_parser("verify", parents=[common], help="只跑质检，回 5 行结论")
    p_ver.add_argument("--strict", action="store_true", help="skipped 也算失败（--strict-gates）")
    p_ver.add_argument("--full-qa", action="store_true", dest="full_qa",
                       help="补跑完整 QA（VMAF 全量 + ASR）；交付前用")
    p_ver.add_argument("--review", action="store_true", help="生成独立终检评审包")
    _passthrough(p_ver)
    p_ver.set_defaults(func=cmd_verify)
    p_fix = sub.add_parser("fix", parents=[common], help="只读：最小重跑命令")
    p_fix.set_defaults(func=cmd_fix)
    p_rep = sub.add_parser("report", parents=[common], help="只读：交付摘要")
    p_rep.set_defaults(func=cmd_report)

    a = ap.parse_args(raw)
    # argparse 看不到 --render-arg（已被摘掉），把校验过的 token 挂回去。
    a.render_args = render_args
    if render_args and getattr(a, "cmd", "") not in ("auto", "verify"):
        raise SystemExit("[render-arg] 只有 auto / verify 能透传 render.py 参数（当前子命令：%s）"
                         % (getattr(a, "cmd", "") or "无"))
    if not getattr(a, "cmd", None):
        ap.print_help()
        return 2
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
