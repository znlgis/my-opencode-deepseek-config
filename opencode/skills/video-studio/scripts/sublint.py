# -*- coding: utf-8 -*-
"""sublint.py — 字幕可读性 lint（"字幕读不完 / 看不全"的唯一检查点）。

为什么需要这一层
----------------
qatext.py（G13）查的是**半透明色块相交**：两个文字框重叠、越出安全区、压字幕带。
它查不到"这一条 3 个字但只有 0.3 秒"、"这一行 26 个字但从没折行"——成片里人根本
来不及读，而所有门禁全绿。反过来，容器层只数条数（G7：字幕条数 = 剧本句数），
也不管每条能不能读完。

四条硬阈值（来自 dsh-montagex 的 SRT lint 与中文阅读速度实测）
------------------------------------------------------------
  * 单行 <= 16 个字（竖屏 <= 12）：再长在手机上一行放不下；
  * <= 17 字/秒（CPS）：超过这个速度人眼跟不上（不是语速上限，是**阅读**上限）；
  * 单条 >= 0.83 秒：太短等于闪一下，观众只能看到残影；
  * 单条 <= 7 秒：太久会让字幕"糊"在屏幕上，也让时间轴失去意义。

拆句不丢字
----------
split_text 按 。！？； -> ，、： -> 硬切 三级切分，**保证拼回去（去标点）等于原文**。
这条被 selfcheck 与内置用例同时钉住：字幕被"优化"掉字是最难发现的事故。

CLI::

    python sublint.py --srt work/sub.srt
    python sublint.py --srt work/sub.srt --max-chars 12 --cps 17
    python sublint.py --text "一句话，用来预览怎么拆"
    python sublint.py --selftest
"""
from __future__ import annotations

import argparse
import re
import sys

# 横屏 16 字 / 竖屏 12 字：竖屏窄，一行多两个字就会折行或缩小字号。
MAX_CHARS_PER_LINE = 16
MAX_CHARS_PER_LINE_PORTRAIT = 12
MAX_CPS = 17.0
MIN_DUR_S = 0.83
MAX_DUR_S = 7.0
# 分语种阅读负载提示线（advisory warn，不阻断）：中文/日文 8 CPS、英文 12 CPS 是"开始读得急"
# 的参考线；17 CPS 的硬上限（MAX_CPS）不变。不传 warn_cps / language 时**不产 warn 行**，
# 既有输出与退出码逐字节不变（render.py 等调用方用默认参数不受影响）。
CPS_WARN_BY_LANG = {"zh": 8.0, "ja": 8.0, "en": 12.0}

# 句子级标点（优先在这些位置断开）
_SENT_SEPS = "。！？；!?;"
# 分句级标点（句子还是太长时在这些位置断开）
_CLAUSE_SEPS = "，、：,:、"

_TIME_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*"
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*$")


def _setup_stdio():
    """非 tty 时切 UTF-8（与仓库其它脚本同口径）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _strip_punct(text):
    """去掉所有标点与空白，只留内容字：用于"拆句不丢字"的比对。"""
    out = []
    for ch in str(text or ""):
        if ch.isalnum():
            out.append(ch)
    return "".join(out)


def disp_len(text):
    """显示宽度（中文/全角算 1，ASCII 算 0.5）——按"字"数判行宽比按字符数公平。"""
    n = 0.0
    for ch in str(text or ""):
        n += 0.5 if ord(ch) < 128 else 1.0
    return n


def parse_srt(text):
    """解析 SRT 文本 -> [{index, start, end, text}]；坏块**抛错并指出第几块**，不跳过。

    跳过坏块等于"少一条字幕但没人知道"——正是本仓库最忌讳的静默失效。
    """
    src = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not src:
        raise ValueError("SRT 是空的（0 条字幕）")
    blocks = [b for b in src.split("\n\n") if b.strip()]
    cues = []
    for bi, block in enumerate(blocks, 1):
        lines = [ln.rstrip() for ln in block.split("\n")]
        if len(lines) < 2:
            raise ValueError("SRT 第 %d 块少于 2 行（缺时间码或正文）：%r" % (bi, block[:60]))
        # 序号行可缺（有些工具不写），所以按"哪一行匹配时间码"定位
        ti = None
        for i, ln in enumerate(lines[:2]):
            if _TIME_RE.match(ln):
                ti = i
                break
        if ti is None:
            raise ValueError("SRT 第 %d 块找不到时间码行：%r" % (bi, lines[0][:60]))
        m = _TIME_RE.match(lines[ti])
        t0 = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4).ljust(3, "0")) / 1000.0
        t1 = int(m.group(5)) * 3600 + int(m.group(6)) * 60 + int(m.group(7)) + int(m.group(8).ljust(3, "0")) / 1000.0
        body = "\n".join(lines[ti + 1:]).strip()
        if not body:
            raise ValueError("SRT 第 %d 块正文为空（时间轴 %s）" % (bi, lines[ti]))
        idx = bi
        if ti == 1:
            try:
                idx = int(lines[0].strip())
            except ValueError:
                idx = bi
        cues.append(dict(index=idx, start=t0, end=t1, text=body))
    return cues


def split_text(text, max_chars=MAX_CHARS_PER_LINE):
    """把一条字幕拆成若干条，**保证不丢字**。

    三级策略：① 按 。！？； 断句；② 仍超长按 ，、： 断分句；③ 还超长就硬切（按显示宽度）。
    标点跟着前一段走（中文习惯），所以拼回去去标点必须等于原文去标点。
    """
    s = str(text or "").strip()
    if not s:
        return []
    limit = float(max(1, int(max_chars)))
    if disp_len(s) <= limit:
        return [s]

    def _cut_by(seps):
        parts, cur = [], ""
        for ch in s:
            cur += ch
            if ch in seps:
                parts.append(cur)
                cur = ""
        if cur:
            parts.append(cur)
        return [p for p in parts if p.strip()]

    for seps in (_SENT_SEPS, _CLAUSE_SEPS):
        parts = _cut_by(seps)
        if len(parts) <= 1:
            continue
        if all(disp_len(p) <= limit for p in parts):
            return parts
        # 有超长片段：先按这一级切开，再把超长的片段硬切
        out = []
        for p in parts:
            out.extend(_hard_cut(p, limit))
        if all(disp_len(p) <= limit for p in out):
            return out
    return _hard_cut(s, limit)


def _hard_cut(text, limit):
    """按显示宽度硬切（不丢字、不拆 emoji 代理对）。"""
    out, cur, w = [], "", 0.0
    for ch in str(text or ""):
        cw = 0.5 if ord(ch) < 128 else 1.0
        if cur and w + cw > limit:
            out.append(cur)
            cur, w = ch, cw
        else:
            cur += ch
            w += cw
    if cur:
        out.append(cur)
    return [p for p in out if p.strip()]


def lint_cues(cues, *, max_chars=MAX_CHARS_PER_LINE, max_cps=MAX_CPS,
              min_dur=MIN_DUR_S, max_dur=MAX_DUR_S, warn_cps=None, language=None):
    """逐条判可读性。返回 [{cue, code, level, message}]；code 是稳定字符串（可机读）。

    level: error = 必须改；warn = 建议改（例如两条之间只有 0.05s 空档）。

    warn_cps / language（可选，默认都不给）：阅读负载提示档。显式 warn_cps 优先；只给
    language（zh/ja/en）时查 CPS_WARN_BY_LANG。cps 落在 warn 线..max_cps 之间且未超硬上限时
    追加 level='warn'、code='cps_warn_high' 的行；超过 max_cps 仍是 cps_too_high error（不重复报）。
    默认不产 warn 行：既有调用方/既有测试期望的错误集与输出保持不变。"""
    rows = []
    prev = None
    warn_thr = None
    if warn_cps is not None:
        warn_thr = float(warn_cps)
    elif language:
        warn_thr = CPS_WARN_BY_LANG.get(str(language).strip().lower())
    if warn_thr is not None and warn_thr <= 0:
        warn_thr = None
    lang_label = str(language or "自定义").strip().lower() or "自定义"
    for c in cues:
        idx = c.get("index")
        dur = float(c.get("end", 0)) - float(c.get("start", 0))
        body = str(c.get("text") or "")
        if not body.strip():
            rows.append(dict(cue=idx, code="empty_text", level="error", message="字幕正文为空"))
            continue
        if dur <= 0:
            rows.append(dict(cue=idx, code="bad_time", level="error",
                             message="时间码非法（end-start=%.3fs，<=0）" % dur))
        elif dur < float(min_dur):
            rows.append(dict(cue=idx, code="too_short", level="error",
                             message="只有 %.2fs，短于 %.2fs：观众只能看到残影" % (dur, min_dur)))
        elif dur > float(max_dur):
            rows.append(dict(cue=idx, code="too_long", level="warn",
                             message="%0.2fs 超过 %.1fs：字幕糊在屏幕上" % (dur, max_dur)))
        for i, line in enumerate(body.split("\n"), 1):
            n = disp_len(line)
            if n > float(max_chars):
                rows.append(dict(cue=idx, code="line_too_long", level="error",
                                 message="第 %d 行显示宽 %.1f 字 > %.0f（手机一行放不下）"
                                 % (i, n, max_chars)))
        if dur > 0:
            cps = disp_len(body.replace("\n", "")) / dur
            if cps > float(max_cps):
                rows.append(dict(cue=idx, code="cps_too_high", level="error",
                                 message="%.1f 字/秒 > %.0f：来不及读" % (cps, max_cps)))
            elif warn_thr is not None and cps > warn_thr:
                rows.append(dict(cue=idx, code="cps_warn_high", level="warn",
                                 message="%.1f 字/秒 > %.1f（%s 阅读负载提示线；硬上限 %.0f）："
                                         "读起来偏快，快节奏可保留"
                                         % (cps, warn_thr, lang_label, max_cps)))
        if prev is not None:
            gap = float(c.get("start", 0)) - float(prev.get("end", 0))
            if gap < -1e-6:
                rows.append(dict(cue=idx, code="overlap", level="error",
                                 message="与上一条（#%s）时间重叠 %.2fs" % (prev.get("index"), -gap)))
        prev = c
    return rows


def weighted_cues(text, start, end, *, max_chars=MAX_CHARS_PER_LINE, min_dur=0.4):
    """把一句话按**字数占比**分配时长切成多条 cue。返回 [{text, start, end}]。

    为什么按字数而不是均分：均分会让"7 个字的短句"和"16 个字的长句"各占一半时间，
    短句显得拖、长句读不完。末条对齐 end（字幕不能比语音晚退场）。
    总时长太短导致分配不出 min_dur 时，退化成**一条整句**并把时长写实（不硬塞）。
    """
    pieces = split_text(text, max_chars=max_chars)
    t0, t1 = float(start), float(end)
    total = max(0.0, t1 - t0)
    if not pieces:
      return []
    if len(pieces) == 1:
        return [dict(text=pieces[0], start=t0, end=t1)]
    weights = [max(0.5, disp_len(_strip_punct(p))) for p in pieces]
    wsum = sum(weights)
    n = len(pieces)
    if total < min_dur * n:
        return [dict(text=str(text or "").strip(), start=t0, end=t1)]
    # 先把每条的保底 min_dur 扣掉，再把剩余时长按权重分给所有条。
    # 旧实现先按原权重给前面的条分时长、不足 min_dur 时再把 cur 直接抬到 +min_dur，
    # 但后面仍按原 total 的比例累加 → cur 可越过 t1，最后一条只把 end 改回 t1，
    # 得到 start>end 的负时长尾条（实测 total=1.25 权重 1/7/2 → -0.025s）。
    # 单趟分配 + 尾部兜底（不足处从前面已分配的余量里挤？不，这里直接按剩余配额夹紧）：
    extra = total - min_dur * n
    raw = [min_dur + extra * (w / wsum) for w in weights]
    out, cur = [], t0
    for i, p in enumerate(pieces):
        if i == n - 1:
            nxt = t1
        else:
            # 前面已经为后面每条预留 min_dur；这里再夹一次防止浮点误差把尾条挤成负的。
            remains_min = min_dur * (n - 1 - i)
            nxt = min(t1 - remains_min, cur + raw[i])
            nxt = max(cur, nxt)
        out.append(dict(text=p, start=round(cur, 3), end=round(nxt, 3)))
        cur = nxt
    if out:
        out[-1]["end"] = round(t1, 3)
    return out


def lint_srt_text(text, **kw):
    """便捷：SRT 文本 -> 问题列表。"""
    return lint_cues(parse_srt(text), **kw)


def _selftest():
    ok = 0
    fails = []

    def check(name, fn):
        nonlocal ok
        try:
            fn()
            ok += 1
            print("  PASS", name)
        except AssertionError as e:
            fails.append((name, str(e)))
            print("  FAIL %s  -> %s" % (name, e))

    def t_split_16():
        s = "一二三四五六七八九十一二三四五六"   # 16 字
        assert len(split_text(s)) == 1, "16 字正好一行，不该拆"

    def t_split_17():
        s = "一二三四五六七八九十一二三四五六七"  # 17 字
        out = split_text(s)
        assert len(out) >= 2, "17 字必须拆成多条（%r）" % out
        assert all(disp_len(x) <= 16 for x in out), out

    def t_split_no_lost_chars():
        s = "这是一个比较长的句子，用来验证拆句之后绝对不会丢字。" * 2
        out = split_text(s, max_chars=10)
        assert _strip_punct("".join(out)) == _strip_punct(s), "拆句丢字了：%r" % out

    def t_split_keeps_sentence_punct():
        s = "第一句。第二句！第三句？"
        out = split_text(s, max_chars=4)
        assert out[0].endswith("。"), "句号应跟在前一段末尾：%r" % out

    def t_lint_line_too_long():
        rows = lint_cues([dict(index=1, start=0.0, end=3.0, text="一" * 20)])
        assert any(r["code"] == "line_too_long" for r in rows), rows

    def t_lint_cps():
        rows = lint_cues([dict(index=1, start=0.0, end=0.9, text="一" * 16)])
        assert any(r["code"] == "cps_too_high" for r in rows), rows

    def t_lint_short():
        rows = lint_cues([dict(index=1, start=0.0, end=0.5, text="短")])
        assert any(r["code"] == "too_short" for r in rows), rows

    def t_lint_ok():
        rows = lint_cues([dict(index=1, start=0.0, end=2.0, text="这是一条正常字幕")])
        assert not rows, rows

    def t_lint_overlap():
        rows = lint_cues([
            dict(index=1, start=0.0, end=2.0, text="前一条"),
            dict(index=2, start=1.5, end=3.0, text="后一条")])
        assert any(r["code"] == "overlap" for r in rows), rows

    def t_parse_bad_block():
        try:
            parse_srt("1\nnot-a-time\n正文\n")
        except ValueError as e:
            assert "第 1 块" in str(e), str(e)
            return
        raise AssertionError("坏块必须抛 ValueError 并指出第几块")

    def t_parse_ok():
        srt = "1\n00:00:01,000 --> 00:00:03,500\n第一句\n\n2\n00:00:04,000 --> 00:00:06,000\n第二句\n"
        cues = parse_srt(srt)
        assert len(cues) == 2 and cues[0]["start"] == 1.0 and cues[1]["end"] == 6.0, cues

    def t_weighted():
        got = weighted_cues("短句。这是一个明显更长的第二句，字数多很多。", 0.0, 6.0, max_chars=8)
        assert len(got) >= 2, got
        assert abs(got[-1]["end"] - 6.0) < 1e-6, "末条必须对齐 end：%r" % got[-1]
        assert abs(got[0]["start"]) < 1e-9, got[0]

    def t_weighted_too_short():
        got = weighted_cues("一二三四五六。七八九十", 0.0, 0.2, max_chars=4)
        assert len(got) == 1, "总时长不足时必须退回一条整句：%r" % got

    def t_weighted_no_negative():
        # 回归：权重 1/7/2、总时长 1.25 曾产生 [0.4, 0.875, -0.025] 的负时长尾条。
        txt = "甲。乙乙乙乙乙乙乙。丙丙"
        for total in (1.2, 1.25, 1.3, 2.0, 5.0):
            got = weighted_cues(txt, 0.0, total, max_chars=8, min_dur=0.4)
            durs = [c["end"] - c["start"] for c in got]
            assert all(d > 0 for d in durs), "出现非正时长：%r（total=%r）" % (durs, total)
            assert abs(got[0]["start"]) < 1e-9 and abs(got[-1]["end"] - total) < 1e-9, got
            for a, b in zip(got, got[1:]):
                assert b["start"] >= a["end"] - 1e-9, "首尾重叠：%r / %r" % (a, b)
            assert "".join(c["text"] for c in got) == txt, "拆条丢字/改字：%r" % got

    def t_portrait_limit():
        rows = lint_cues([dict(index=1, start=0.0, end=2.0, text="一" * 14)], max_chars=12)
        assert any(r["code"] == "line_too_long" for r in rows), "竖屏 12 字必须生效"

    def t_warn_default_unchanged():
        # 16 字 / 1.6s = 10 CPS：默认（不传 warn_cps/language）不得多出 warn 行（历史输出不变）
        cue = [dict(index=1, start=0.0, end=1.6, text="一" * 16)]
        assert not lint_cues(cue), "默认参数不该产 warn 行：%r" % lint_cues(cue)
        assert lint_cues(cue, language="zh") and all(
            r["level"] == "warn" and r["code"] == "cps_warn_high"
            for r in lint_cues(cue, language="zh")), lint_cues(cue, language="zh")
        assert any(r["code"] == "cps_warn_high" for r in lint_cues(cue, warn_cps=8.0))
        assert not lint_cues(cue, warn_cps=11.0), "10 CPS 不该过 11 CPS 提示线"
        # 英文 12 CPS 提示线：32 个 ASCII = 16 显示字 / 1.3s = 12.3 CPS（>12 才提示）
        en_cue = [dict(index=1, start=0.0, end=1.3, text="abcdefghijklmnopqrstuvwxyzabcdef")]
        assert any(r["code"] == "cps_warn_high" for r in lint_cues(en_cue, language="en"))
        assert lint_cues([dict(index=1, start=0.0, end=1.5, text="abcdefghijklmnopqrstuvwxyzabcdef")],
                         language="en") == [], "16 显示字 / 1.5s = 10.7 CPS 低于 en 12 不该提示"

    def t_warn_error_precedence():
        # 16 字 / 0.9s = 17.8 CPS > 17：只报 error（cps_too_high），不重复报 warn
        rows = lint_cues([dict(index=1, start=0.0, end=0.9, text="一" * 16)],
                         language="zh", warn_cps=8.0)
        codes = [r["code"] for r in rows]
        assert "cps_too_high" in codes and "cps_warn_high" not in codes, rows

    def t_warn_cli():
        import os
        import subprocess
        import tempfile
        srt = ("1\n00:00:00,000 --> 00:00:01,600\n" + "一" * 16 + "\n\n"
               "2\n00:00:02,000 --> 00:00:05,000\n正常字幕\n")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        py = sys.executable
        me = os.path.abspath(__file__)
        with tempfile.TemporaryDirectory(prefix="sublint_") as td:
            p = os.path.join(td, "a.srt")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(srt)
            r0 = subprocess.run([py, me, "--srt", p], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", env=env)
            assert r0.returncode == 0 and "cps_warn_high" not in r0.stdout, r0.stdout
            r1 = subprocess.run([py, me, "--srt", p, "--warn-cps", "8"], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", env=env)
            assert r1.returncode == 0, "只有 warn 不该让 CLI 失败：%r / %r" % (r1.stdout, r1.stderr)
            assert "cps_warn_high" in r1.stdout and "0 error / 1 warn" in r1.stdout, r1.stdout
            r2 = subprocess.run([py, me, "--srt", p, "--language", "zh", "--json"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
            assert r2.returncode == 0, r2.stderr
            import json as _json
            rows = _json.loads(r2.stdout)
            assert len(rows) == 1 and rows[0]["code"] == "cps_warn_high" and rows[0]["level"] == "warn", rows
            # 有 error 时仍 exit 1（error 语义不变）
            bad = "1\n00:00:00,000 --> 00:00:00,900\n" + "一" * 16 + "\n"
            pb = os.path.join(td, "b.srt")
            with open(pb, "w", encoding="utf-8") as fh:
                fh.write(bad)
            r3 = subprocess.run([py, me, "--srt", pb, "--warn-cps", "8"], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", env=env)
            assert r3.returncode == 1 and "cps_too_high" in r3.stdout, r3.stdout

    for name, fn in [
        ("16 字不拆", t_split_16),
        ("17 字必须拆", t_split_17),
        ("拆句不丢字", t_split_no_lost_chars),
        ("标点跟句末", t_split_keeps_sentence_punct),
        ("行超长 error", t_lint_line_too_long),
        ("CPS 超限 error", t_lint_cps),
        ("时长过短 error", t_lint_short),
        ("正常字幕零问题", t_lint_ok),
        ("时间重叠 error", t_lint_overlap),
        ("坏块报错并指块号", t_parse_bad_block),
        ("SRT 正常解析", t_parse_ok),
        ("按字数分配时长", t_weighted),
        ("权重分配不产生负时长/重叠尾条", t_weighted_no_negative),
        ("总时长不足退回整句", t_weighted_too_short),
        ("竖屏 12 字阈值", t_portrait_limit),
        ("阅读负载提示档默认不变/zh 8 CPS", t_warn_default_unchanged),
        ("超硬上限只报 error 不重复 warn", t_warn_error_precedence),
        ("CLI --warn-cps/--language 提示档与退出码", t_warn_cli),
    ]:
        check(name, fn)
    print("-" * 60)
    print("PASS %d / FAIL %d（共 %d 条）" % (ok, len(fails), ok + len(fails)))
    return 0 if not fails else 1


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="字幕可读性 lint（行宽 / 字每秒 / 时长 / 重叠）+ 拆句与按时长分配")
    ap.add_argument("--srt", default="", help="要检查的 SRT 文件")
    ap.add_argument("--text", default="", help="预览一条文案怎么拆（不读文件）")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS_PER_LINE,
                    help="单行最大显示宽度（竖屏建议 12）")
    ap.add_argument("--cps", type=float, default=MAX_CPS, help="每秒最多几个字")
    ap.add_argument("--warn-cps", type=float, default=None,
                    help="阅读负载提示线（warn，不阻断；中文建议 8）；不给则不出 warn 行（默认输出不变）")
    ap.add_argument("--language", "--lang", dest="language", default="",
                    choices=("", "zh", "ja", "en"),
                    help="按语种取提示线（zh/ja 8、en 12）；显式 --warn-cps 优先；单独该参数就会启用提示档")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例")
    a = ap.parse_args(argv)

    if a.selftest:
        return _selftest()
    if a.text:
        for i, p in enumerate(split_text(a.text, max_chars=a.max_chars), 1):
            print("%d. %s（%d 字）" % (i, p, int(disp_len(p))))
        return 0
    if a.srt:
        try:
            with open(a.srt, encoding="utf-8", errors="replace") as fh:
                rows = lint_cues(parse_srt(fh.read()), max_chars=a.max_chars, max_cps=a.cps,
                                 warn_cps=a.warn_cps, language=(a.language or None))
        except (OSError, ValueError) as e:
            print("[sublint] 读不了 %s：%s" % (a.srt, e))
            return 2
        if a.json:
            import json as _json
            sys.stdout.write(_json.dumps(rows, ensure_ascii=False, indent=1) + "\n")
        else:
            if not rows:
                print("[sublint] %s：0 个可读性问题" % a.srt)
            for r in rows:
                print("  [%s] #%s %s：%s"
                      % (r["level"].upper(), r["cue"], r["code"], r["message"]))
            errs = [r for r in rows if r["level"] == "error"]
            print("  结论：%d error / %d warn" % (len(errs), len(rows) - len(errs)))
        errs = [r for r in rows if r["level"] == "error"]
        return 1 if errs else 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
