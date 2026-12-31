# -*- coding: utf-8 -*-
"""factcheck.py — 上屏声明的机器事实草表 + 独立核查回执 + facts 闸签核。

定位：自动模式不能由制作方 policy:auto 直接签 facts（那等于伪造“已核对出处”）。
流程：
  draft     从 film.json 抽取版本号/日期/数字/技术标识，逐条在给定来源里找命中行；
            输出 work/FACTS-AUTO.md（草表，明确标注待独立核查）与 work/factcheck.json。
            找不到出处的主张如实标 unverified，不补引用、不猜。
  finalize  读独立事实核查员写的 work/factcheck.review.json（每条 claim 必须 verified），
            校验 film 与来源自 draft 后未变、由独立核查员署名，然后才写 FACTS.md 并以
            signer_kind=agent 签 facts 闸。任一 claim 未 verified 即拒绝签核（exit 1）。

自动编排方（OpenCode 的 agent）的职责：draft 后派一个干净上下文、非制作者的事实核查 subagent
只读 FACTS-AUTO.md、film.json 与来源，填 factcheck.review.json，再运行 finalize。
本工具不调用模型 API。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import gates as GT  # noqa: E402

SCHEMA = 1
IDENTIFIERS = ("tts.pronunciations", "tts.backend_module", "tts.voice", "tts.backend",
               "removed_voice_string", "work/project.json", "verify --delivery",
               "--no-subs --resume", "ffmpeg", "ffprobe", "native.python",
               "asset_license", "designkit")
TOKEN_RE = re.compile(r"(?P<date>\b\d{4}-\d{2}-\d{2}\b)|(?P<version>\b\d+\.\d+(?:\.\d+)*\b)|"
                      r"(?P<hash>\b[0-9a-f]{7,40}\b)|"
                      r"(?P<number>(?<![.\w])\d+(?:\.\d+)?\s*(?:条|个|项|次|年|月|日|%|％|分|秒|帧|人|倍|天)?)")
SOURCE_EXTS = (".md", ".txt", ".rst")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_film(path):
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    if not isinstance(d, dict):
        raise ValueError("film.json 顶层不是对象")
    return d


def default_sources(project_root, film_path):
    """项目根下常见说明文档作为默认来源；不把 film.json 自己当出处。"""
    out = []
    if not os.path.isdir(project_root):
        return out
    for name in sorted(os.listdir(project_root)):
        p = os.path.join(project_root, name)
        if not os.path.isfile(p) or os.path.abspath(p) == os.path.abspath(film_path):
            continue
        low = name.lower()
        if low.startswith("facts-auto") or low.startswith("qc-report") or low in ("delivery.md", "deliverables"):
            continue
        if (low.endswith(SOURCE_EXTS) and (low.startswith(("readme", "changelog", "sources", "source", "facts", "notice", "references"))
                                           or low in ("sources.md", "source.md"))) \
                or low in ("package.json", "pyproject.toml"):
            out.append(p)
    return out


def _walk_strings(obj, path):
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("id", "kind", "type", "chapter") or k.startswith("_"):
                continue
            yield from _walk_strings(v, path + [k])
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_strings(v, path + [str(i)])


def extract_claims(film, sources):
    """sources: list of {path, lines:[str]} -> (claims, decorative_skipped)"""
    claims, seen, decorative = [], set(), []
    for ln in film.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        lid = str(ln.get("id") or "?")
        for path, text in _walk_strings(ln, []):
            field = ".".join(path)
            for m in TOKEN_RE.finditer(text):
                raw = m.group(0).strip()
                kind = m.lastgroup or "number"
                # 00:04 之类的装饰时间码与 “· 01” 章节序号不当作事实主张
                if kind == "number" and (raw in ("0", "1") or re.match(r"\d{2}:\d{2}", text[max(0, m.start()-1):m.end()+1])):
                    pass
                prefix = text[:m.start()]
                if re.search(r"(?:·|\b)\s*$", prefix) and re.search(r"·\s*$", prefix) and len(raw.lstrip("0")) <= 2 and kind == "number":
                    decorative.append({"line": lid, "field": field, "token": raw})
                    continue
                if raw.endswith(":") or re.match(r"^\d{2}:\d{2}$", raw):
                    decorative.append({"line": lid, "field": field, "token": raw})
                    continue
                key = (lid, field, raw)
                if key in seen:
                    continue
                seen.add(key)
                found = []
                needle = raw.replace(" ", "").lower()
                for src in sources:
                    for no, sline in enumerate(src["lines"], 1):
                        if needle and needle in sline.replace(" ", "").lower():
                            found.append({"path": src["path"], "line": no, "text": sline.strip()[:180]})
                            if len(found) >= 3:
                                break
                    if len(found) >= 3:
                        break
                claims.append({"id": "F%03d" % (len(claims) + 1), "line": lid, "field": field,
                               "token": raw, "kind": kind, "status": "found" if found else "unverified",
                               "evidence": found})
            for ident in IDENTIFIERS:
                if ident.lower() in text.lower():
                    key = (lid, field, ident)
                    if key in seen:
                        continue
                    seen.add(key)
                    found = []
                    for src in sources:
                        for no, sline in enumerate(src["lines"], 1):
                            if ident.lower() in sline.lower():
                                found.append({"path": src["path"], "line": no, "text": sline.strip()[:180]})
                                if len(found) >= 3:
                                    break
                        if len(found) >= 3:
                            break
                    claims.append({"id": "F%03d" % (len(claims) + 1), "line": lid, "field": field,
                                   "token": ident, "kind": "identifier", "status": "found" if found else "unverified",
                                   "evidence": found})
    return claims, decorative


def load_sources(paths):
    out = []
    for p in paths:
        with open(p, encoding="utf-8", errors="replace") as fh:
            out.append({"path": os.path.relpath(p, os.getcwd()).replace(os.sep, "/"),
                        "abspath": os.path.abspath(p), "sha256": _sha256_file(p),
                        "lines": fh.read().splitlines()})
    return out


def _fact_json_path(work):
    return os.path.join(work, "factcheck.json")


def render_md(doc, claims, decorative, finalized=False):
    L = ["# 事实核查草表（FACTS-AUTO）" if not finalized else "# 事实核查表（FACTS）", ""]
    L.append("> 由 factcheck.py 自动从 film.json 抽取并在来源中查找命中行；机器只做字面匹配，"
             "结论由独立事实核查员逐条确认。未找到出处的条目标为 unverified，不补引用。" if not finalized
             else "> 由 factcheck.py 生成；每条主张经独立事实核查员确认后写入，并附 film 与来源指纹。")
    L += ["", "- film：`%s`（sha256 `%s`）" % (doc.get("film"), doc.get("filmSha256")),
          "- 生成时间：%s" % doc.get("generatedAt"),
          "- 机器初查：%d 条主张（found %d / unverified %d）；装饰序号跳过 %d 条" % (
              len(claims), sum(1 for c in claims if c["status"] == "found"),
              sum(1 for c in claims if c["status"] == "unverified"), len(decorative))]
    if doc.get("reviewer"):
        L.append("- 独立事实核查员：`%s`（%s，结论 %d 条 verified）" % (doc["reviewer"], doc.get("reviewedAt", ""), len(claims)))
    L += ["", "## 主张与出处", "", "| ID | 段 | 字段 | 主张 | 类别 | 机器初查 | 出处 |", "|---|---|---|---|---|---|---|"]
    for c in claims:
        ev = "；".join("`%s:%d`" % (e["path"], e["line"]) for e in c["evidence"]) or "（未找到，待核实）"
        L.append("| %s | %s | %s | `%s` | %s | %s | %s |" % (c["id"], c["line"], c["field"],
                 c["token"].replace("|", "/"), c["kind"], c["status"], ev))
    if decorative:
        L += ["", "## 跳过的装饰序号（非事实主张）", ""]
        for d in decorative[:20]:
            L.append("- %s / %s：`%s`" % (d["line"], d["field"], d["token"]))
    L += ["", "## 独立核查结论", ""]
    if doc.get("reviewer"):
        L.append("- 核查员：`%s`" % doc["reviewer"])
        for c in claims:
            L.append("- %s `%s`：%s%s" % (c["id"], c["token"], c.get("reviewerVerdict"),
                                            ("（" + c["reviewerEvidence"] + "）") if c.get("reviewerEvidence") else ""))
        if doc.get("reviewNote"):
            L.append("- 备注：%s" % doc["reviewNote"])
    else:
        L.append("尚未经独立事实核查员确认（待填 work/factcheck.review.json 后运行 finalize）。")
    L.append("" )
    return "\n".join(L)


def draft(film="film.json", work="work", sources=None, out=""):
    film = os.path.abspath(film)
    f = _load_film(film)
    project_root = os.path.dirname(film)
    work = os.path.abspath(work)
    if sources is None:
        sources = default_sources(project_root, film)
    loaded = load_sources(sources)
    claims, decorative = extract_claims(f, loaded)
    doc = {"schema": SCHEMA, "kind": "video-studio.factcheck", "state": "draft", "film": os.path.relpath(film, project_root).replace(os.sep, "/"),
           "filmSha256": _sha256_file(film), "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "sources": [{"path": s["path"], "sha256": s["sha256"]} for s in loaded],
           "claims": claims, "decorativeSkipped": decorative, "summary": {
               "total": len(claims), "found": sum(1 for c in claims if c["status"] == "found"),
               "unverified": sum(1 for c in claims if c["status"] == "unverified")}}
    os.makedirs(work, exist_ok=True)
    with open(_fact_json_path(work), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    md = render_md(doc, claims, decorative, finalized=False)
    out = out or os.path.join(work, "FACTS-AUTO.md")
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(md)
    return doc, out


def finalize(work="work", review_path="", film="") -> dict:
    work = os.path.abspath(work)
    jp = _fact_json_path(work)
    if not os.path.isfile(jp):
        raise ValueError("没有 work/factcheck.json：先运行 factcheck.py draft 并由独立核查员确认")
    with open(jp, encoding="utf-8") as fh:
        doc = json.load(fh)
    if film:
        film_abs = os.path.abspath(film)
    else:
        # draft 记的是相对项目根；work 的上一级是项目根，兼容直接 <project>/film.json
        cand = os.path.abspath(os.path.join(work, "..", doc.get("film") or "film.json"))
        film_abs = cand
    if not os.path.isfile(film_abs):
        raise ValueError("找不到 film.json：%s" % film_abs)
    if _sha256_file(film_abs) != doc.get("filmSha256"):
        raise ValueError("film.json 在 draft 之后已变：重新运行 factcheck.py draft 并请核查员复核")
    for s in doc.get("sources") or []:
        p = s["path"] if os.path.isabs(s["path"]) else os.path.join(os.getcwd(), s["path"])
        if not os.path.isfile(p):
            # sources 的 path 相对 draft 时 cwd；若 cwd 不同则尝试项目根
            p2 = os.path.join(os.path.dirname(film_abs), s["path"])
            p = p2 if os.path.isfile(p2) else p
        if not os.path.isfile(p) or _sha256_file(p) != s.get("sha256"):
            raise ValueError("来源 %s 在 draft 之后已变或缺失：重新 draft 并复核" % s["path"])
    rp = review_path or os.path.join(work, "factcheck.review.json")
    if not os.path.isfile(rp):
        raise ValueError("缺少独立核查回执 %s（由非制作者的事实核查员填写）" % rp)
    with open(rp, encoding="utf-8") as fh:
        rev = json.load(fh)
    if not isinstance(rev, dict) or rev.get("schema") != 1:
        raise ValueError("核查回执 schema 必须为 1")
    reviewer = str(rev.get("reviewer") or "").strip()
    if not reviewer or reviewer.lower() in ("user", "policy:auto", "lead"):
        raise ValueError("核查员署名无效：必须写独立核查者，不能冒用 user / policy:auto / lead")
    if rev.get("filmSha256") != doc.get("filmSha256"):
        raise ValueError("核查回执绑定的 filmSha256 与草表不一致")
    decisions = rev.get("decisions")
    if not isinstance(decisions, list):
        raise ValueError("核查回执 decisions 必须是数组")
    by_id = {}
    for d in decisions:
        if isinstance(d, dict) and d.get("id"):
            by_id[str(d["id"])] = d
    bad = []
    claims = doc.get("claims") or []
    if not claims:
        raise ValueError("草表没有可核查的数字/日期/版本/技术标识主张：无需机器核查；"
                         "若影片确有事实主张，请补来源后重跑 draft；若无，请人工写 FACTS.md 并签 facts")
    for c in claims:
        d = by_id.get(c["id"])
        if not d:
            bad.append("%s 缺少核查结论" % c["id"]); continue
        verdict = str(d.get("verdict") or "").lower()
        c["reviewerVerdict"] = verdict
        c["reviewerEvidence"] = str(d.get("evidence") or "").strip()
        if verdict != "verified":
            bad.append("%s %r 未被确认：%s" % (c["id"], c["token"], verdict or "空结论"))
        if c["status"] == "unverified" and verdict == "verified" and not str(d.get("evidence") or "").strip():
            bad.append("%s 机器未找到出处，核查员确认 verified 时必须写 evidence" % c["id"])
    if bad:
        raise ValueError("事实核查未全部通过，不签 facts：" + "；".join(bad[:8]))
    # 写项目根 FACTS.md（工作目录若是 <project>/work，上一级为项目根）
    project_root = os.path.dirname(film_abs)
    facts_path = os.path.join(project_root, "FACTS.md")
    doc["state"] = "finalized"
    doc["reviewer"] = reviewer
    doc["reviewerNote"] = str(rev.get("note") or "")
    doc["reviewedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    doc["reviewSha256"] = _sha256_file(rp)
    with open(facts_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_md(doc, claims, doc.get("decorativeSkipped") or [], finalized=True))
    doc["factsSha256"] = _sha256_file(facts_path)
    doc["factsPath"] = facts_path
    gj = os.path.join(work, "gates.json")
    if not os.path.isfile(gj):
        raise ValueError("缺少 work/gates.json：先跑 QA 形成门禁账本，才能签 facts")
    with open(gj, encoding="utf-8") as fh:
        gdoc = json.load(fh)
    ch = str(gdoc.get("contentHash") or "")
    if not ch:
        raise ValueError("work/gates.json 没有 contentHash")
    rec = GT.write_signoff(work, "facts", ch, verdict="approved", by=reviewer, signer_kind="agent",
                           note="独立事实核查员 %s 确认 %d 条主张；FACTS.md=%s" % (reviewer, len(claims), doc["factsSha256"][:12]),
                           basis="factcheck:%s film=%s" % (doc["reviewSha256"][:16], doc["filmSha256"][:16]),
                           artifacts=[facts_path])
    doc["signoff"], doc["signoffBy"], doc["signoffAt"] = rec.get("verdict"), rec.get("by"), rec.get("atText")
    with open(jp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    return {"ok": True, "reviewer": reviewer, "claims": len(claims), "facts": facts_path,
            "factsSha256": doc["factsSha256"], "contentHash": ch, "signed": True}


def main(argv=None):
    ap = argparse.ArgumentParser(description="上屏声明事实核查：draft 草表 / finalize 独立回执后签 facts")
    sub = ap.add_subparsers(dest="cmd")
    pd = sub.add_parser("draft"); pd.add_argument("--film", default="film.json"); pd.add_argument("--work", default="work")
    pd.add_argument("--source", action="append", default=None); pd.add_argument("--out", default=""); pd.add_argument("--json", action="store_true")
    pf = sub.add_parser("finalize"); pf.add_argument("--work", default="work"); pf.add_argument("--review", default=""); pf.add_argument("--film", default=""); pf.add_argument("--json", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "draft":
            doc, out = draft(film=a.film, work=a.work, sources=a.source, out=a.out)
            payload = {"ok": True, "state": doc["state"], "summary": doc["summary"], "claims": len(doc["claims"]),
                       "unverified": [c["id"] + ":" + c["token"] for c in doc["claims"] if c["status"] == "unverified"],
                       "factsAuto": out, "factcheck": _fact_json_path(os.path.abspath(a.work))}
            rc = 0
        elif a.cmd == "finalize":
            payload = finalize(work=a.work, review_path=a.review, film=a.film); rc = 0
        else:
            ap.print_help(); return 2
    except (OSError, ValueError, KeyError) as exc:
        payload = {"ok": False, "error": str(exc)}; rc = 2
    if getattr(a, "json", False) or getattr(a, "as_json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for k, v in payload.items():
            print("%s: %s" % (k, v))
    return rc


if __name__ == "__main__":
    sys.exit(main())
