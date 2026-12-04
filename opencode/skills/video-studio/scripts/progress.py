# -*- coding: utf-8 -*-
"""progress.py — 渲染进度心跳 + 取消令牌。

为什么需要它
------------
渲一个 8 分钟的片子要几分钟到几十分钟，而"渲到哪了"以前只有 render.py 的 stdout
在说。stdout 一旦被 `| tee` 进日志、或被 CI 的缓冲吞掉，等着的人就只剩"不动了"
这一个信号——分不清是慢、是卡死、还是进程已经崩了。

这里把进度降级成一个**任何进程都能随时读的小 JSON**：

  * 每次 tick 原子重写（同目录 .tmp + os.replace）：读端要么读到上一版、要么读到
    新版，绝不会读到半个 JSON；
  * 判"卡住"不靠猜，用文件的 mtime：超过 stale 秒数没更新就是 stale；没有心跳
    文件同样算 stale——"没在跑"不能当成"正在跑"；
  * 取消语义收在一处：CancelToken 把 SIGINT/SIGTERM 与"程序里主动要求停"汇成同一个
    布尔信号，渲染循环每一帧/每一段过一次 check()，被请求就抛 RuntimeError，让上层
    能写完"已取消"的收尾产物再退出。

三档语义在这里同样成立：read() 读不到时返回 None，绝不返回 {"done": 0} 的假进度——
"没有进度"和"进度为 0"是两件事。

CLI::

    python progress.py --show work/progress.json [--json] [--stale-seconds 120]
    python progress.py --selftest
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import signal
import sys
import tempfile
import threading
import time

DEFAULT_STALE_S = 120.0


def _setup_stdio():
    """输出被重定向时切 UTF-8；真终端保持用户编码（与仓库 stdio_setup 同口径）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            # 老 Python / 被替换过的流 / 已关闭的流：不致命，保持原样。
            pass


def _now():
    """带时区的 ISO 时间戳：跨机器读进度文件时，没有时区的本地时间没法比较。"""
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def _atomic_write_json(path, payload):
    """同目录 .tmp + os.replace：读端永远看不到半个文件。

    不 fsync：进度心跳的语义是"现在到哪了"，崩溃丢一条心跳可以接受；每次 tick 都
    fsync 会让 30fps 的逐帧回报变慢，而原子性本身来自 rename，不依赖落盘顺序。
    """
    target = os.path.abspath(str(path))
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(target) + ".", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, target)
    except Exception:
        # 写失败时别把 .tmp 留在地上：下一轮排查会把它当成"有另一个进程在写"。
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Progress:
    """进度心跳：每次 tick 把 {stage, done, total, pct, updatedAt, note} 原子写回。

    用法::

        with Progress("work/progress.json", total=300, stage="frames") as p:
            for i in range(300):
                frame()
                p.tick(1, note="第 %d 帧" % i)

    进入时先写一条 done=0（读端立刻知道"开始了"），退出时把最终态写回去；异常退出
    会在 note 里留下异常类型——"进度停在 120 且 note=异常退出"比"进程不见了"好排查。
    """

    def __init__(self, path, total, stage="frames"):
        self.path = str(path)
        self.stage = str(stage or "frames")
        try:
            self.total = int(total)
        except (TypeError, ValueError):
            raise ValueError("total 必须是整数（帧数/段数），收到 %r" % (total,)) from None
        if self.total < 0:
            raise ValueError("total 不能为负：%r" % (total,))
        self.done = 0
        self.note = ""

    def __enter__(self):
        self._write()
        return self

    def __exit__(self, exc_type, _exc, _tb):
        if exc_type is not None:
            self.note = "异常退出：%s" % getattr(exc_type, "__name__", str(exc_type))
        self._write()
        return False

    def pct(self):
        """完成百分比（0..100，一位小数）。

        total=0 时返回 0.0 而不是除零；done 超过 total 时 pct 封顶 100，但 done 照实
        记录——"计划帧数算少了"只能从 done 看出来，pct 看不出来。
        """
        if self.total <= 0:
            return 0.0
        return round(min(100.0, max(0.0, self.done * 100.0 / self.total)), 1)

    def snapshot(self):
        return {"stage": self.stage, "done": self.done, "total": self.total,
                "pct": self.pct(), "updatedAt": _now(), "note": self.note}

    def tick(self, n=1, note=""):
        """前进 n 并落盘；note 非空时替换当前备注。返回刚写下去的 dict。"""
        try:
            step = int(n)
        except (TypeError, ValueError):
            raise ValueError("tick 的步长必须是整数，收到 %r" % (n,)) from None
        self.done = max(0, self.done + step)
        if note:
            self.note = str(note)
        self._write()
        return self.snapshot()

    def _write(self):
        _atomic_write_json(self.path, self.snapshot())


def read(path):
    """读回进度；文件不存在/不是合法 JSON/不是对象一律返回 None。

    返回 None 而不是空 dict：调用方要能区分"还没开始/读不到"与"进度是 0"。
    """
    try:
        with open(str(path), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def stale(path, seconds=DEFAULT_STALE_S):
    """进度文件是否已超时没更新；文件不存在也算 stale（没有心跳 = 卡住）。

    判据用 mtime 而不是 JSON 里的 updatedAt：
      * 原子写每 tick 都会刷新 mtime，而 mtime 不需要解析文件内容，坏 JSON 也判得出；
      * 读端不需要和写端对时钟（NFS/容器里 updatedAt 可能来自另一台机器）。
    """
    try:
        limit = float(seconds)
    except (TypeError, ValueError):
        raise ValueError("seconds 必须是秒数，收到 %r" % (seconds,)) from None
    if limit < 0:
        raise ValueError("seconds 不能为负：%r" % (seconds,))
    try:
        age = time.time() - os.path.getmtime(str(path))
    except OSError:
        return True
    return age > limit


class CancelToken:
    """取消令牌：一个线程安全的布尔信号 + 一个必检点。

    为什么不用 threading.Event：Event 的 wait() 会把渲染线程挂住，而渲染循环要的是
    "每帧查一次、被请求就抛错、上层统一收尾"。check() 抛 RuntimeError 而不是
    SystemExit：前者能被调用方 catch 后写"已取消"产物、清理临时文件，后者会直接
    结束进程，把 finally 之外的东西留在半路。
    """

    def __init__(self, reason="用户中断"):
        self._lock = threading.Lock()
        self._requested = False
        self._reason = str(reason)
        self._prev = {}                                     # 信号 -> 原处理器（restore 用）

    @property
    def requested(self):
        return self._requested

    @property
    def reason(self):
        return self._reason

    def request(self, reason=None):
        """请求取消；幂等，重复请求保留第一次的原因（后续代码路径不该覆盖现场）。"""
        with self._lock:
            if self._requested:
                return False
            self._requested = True
            if reason:
                self._reason = str(reason)
            return True

    def check(self):
        """没取消就返回；已取消就抛 RuntimeError（消息固定以"已请求取消"开头）。"""
        with self._lock:
            if not self._requested:
                return
            reason = self._reason
        raise RuntimeError("已请求取消：%s" % reason)

    @classmethod
    def from_signal(cls, signals=None, reason="收到取消信号"):
        """把 SIGINT/SIGTERM 接到 token 上：Ctrl-C 与 kill 走同一条取消路径。

        Windows 上 SIGTERM 能注册但不会被系统主动发出（SIGBREAK 才有意义），容器里
        也可能没有权限改信号处理器——每个信号单独 try/except，注册失败就当没这个
        信号，不让"接信号"本身把进程搞崩。
        """
        token = cls(reason=reason)
        for name in (signals if signals is not None else _default_signal_names()):
            sig = getattr(signal, str(name), None) if isinstance(name, str) else name
            if sig is None:
                continue
            try:
                prev = signal.getsignal(sig)
                signal.signal(sig, token._on_signal)
                token._prev[sig] = prev
            except (OSError, RuntimeError, ValueError):
                # 非主线程 / 平台不支持 / 被别的框架占了：都只记"没接上"。
                token._prev.pop(sig, None)
        return token

    def _on_signal(self, signum, _frame):
        self.request("收到信号 %s" % _sig_name(signum))

    def restore(self):
        """把信号处理器还回去（测试、以及"取消后又决定继续"的场景需要）。"""
        for sig, prev in list(self._prev.items()):
            try:
                signal.signal(sig, prev)
            except (OSError, RuntimeError, ValueError):
                pass
            self._prev.pop(sig, None)


def _default_signal_names():
    names = ["SIGINT"]
    if os.name == "nt":
        names.append("SIGBREAK")
    names.append("SIGTERM")
    return names


def _sig_name(signum):
    try:
        return signal.Signals(signum).name
    except (ValueError, AttributeError):
        return str(signum)


def _show(path, as_json=False, stale_seconds=DEFAULT_STALE_S):
    """打印一份进度；读不到返回 2（"没有进度"是环境问题，不是门禁失败）。"""
    data = read(path)
    is_stale = stale(path, stale_seconds)
    if as_json:
        payload = {"path": str(path), "progress": data, "stale": is_stale,
                   "staleSeconds": stale_seconds}
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    elif data is None:
        print("[progress] 读不到进度：%s（还没开始写，或文件已损坏）" % path)
        return 2
    else:
        line = "%s  %s  %d/%d  %.1f%%" % (data.get("updatedAt", "?"), data.get("stage", "?"),
                                          data.get("done", 0), data.get("total", 0),
                                          float(data.get("pct") or 0.0))
        if data.get("note"):
            line += "  [%s]" % data["note"]
        print(line)
        if is_stale:
            print("[progress] 已超过 %.1f 秒没有更新（stale）：可能卡住或已退出" % stale_seconds)
    return 0 if data is not None else 2


def _selftest():
    """内置回归：原子写 / pct / 回读 / stale / 取消 / 信号，纯标准库、不联网、<3 秒。"""
    total = [0, 0]

    def check(name, ok, detail=""):
        total[0] += 1
        if not ok:
            total[1] += 1
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name, ("  -> " + str(detail)) if detail else ""))

    with tempfile.TemporaryDirectory(prefix="progress-selftest-") as tmp:
        path = os.path.join(tmp, "work", "progress.json")   # 子目录不存在：顺带测自动建目录
        with Progress(path, 10, stage="frames") as prog:
            snap = prog.tick(3, note="第 3/10 帧")
            leftover = [f for f in os.listdir(os.path.dirname(path)) if f.endswith(".tmp")]
            check("原子写不留 .tmp", os.path.isfile(path) and leftover == [],
                  "leftover=%r" % (leftover,))
            check("pct 计算", snap["pct"] == 30.0 and snap["done"] == 3 and snap["total"] == 10,
                  "pct=%r done=%r" % (snap["pct"], snap["done"]))
            over = prog.tick(20)
            check("done 超 total 时 pct 封顶 100", over["done"] == 23 and over["pct"] == 100.0,
                  "done=%r pct=%r" % (over["done"], over["pct"]))
        data = read(path)
        keys_ok = isinstance(data, dict) and set(data) == {"stage", "done", "total", "pct",
                                                           "updatedAt", "note"}
        parsed = False
        if keys_ok:
            try:
                datetime.datetime.fromisoformat(str(data["updatedAt"]))
                parsed = True
            except ValueError:
                parsed = False
        check("read 回读（六个字段 + 可解析时间戳）",
              keys_ok and parsed and data["done"] == 23 and data["note"] == "第 3/10 帧"
              and data["stage"] == "frames", "data=%r" % (data,))
        check("read 读不到时返回 None", read(os.path.join(tmp, "nope.json")) is None,
              "缺失文件应返回 None")
        bad = os.path.join(tmp, "bad.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("{不是 JSON")
        check("read 坏 JSON 返回 None（不假装配成 0 进度）", read(bad) is None, "坏文件应返回 None")

        fresh = os.path.join(tmp, "fresh.json")
        with Progress(fresh, 5) as prog:
            prog.tick(1)
        check("stale：刚写过不算超时", stale(fresh, 300) is False, "stale(300) 应 False")
        old = time.time() - 10
        os.utime(fresh, (old, old))
        check("stale：10 秒没更新、阈值 5 秒 -> 超时", stale(fresh, 5) is True, "stale(5) 应 True")
        check("stale：文件不存在也算超时", stale(os.path.join(tmp, "ghost.json"), 5) is True,
              "缺失文件应 True")

        boom = os.path.join(tmp, "boom.json")
        try:
            with Progress(boom, 4) as prog:
                prog.tick(2)
                raise KeyError("模拟渲染失败")
        except KeyError:
            pass
        data = read(boom)
        check("异常退出也写回最终态（note 标异常）",
              isinstance(data, dict) and data["done"] == 2
              and str(data.get("note", "")).startswith("异常退出"), "data=%r" % (data,))

    token = CancelToken()
    no_raise = True
    try:
        token.check()
    except RuntimeError:
        no_raise = False
    token.request("用户按了 Ctrl-C")
    raised = ""
    try:
        token.check()
    except RuntimeError as exc:
        raised = str(exc)
    check("未请求时 check() 不抛、请求后抛 RuntimeError",
          no_raise and token.requested and raised.startswith("已请求取消"),
          "raised=%r" % (raised,))
    check("重复请求幂等且保留第一次原因", token.request("第二次") is False
          and token.reason == "用户按了 Ctrl-C", "reason=%r" % (token.reason,))

    sig_token = CancelToken.from_signal()
    registered = len(sig_token._prev)
    sig_token._on_signal(signal.SIGINT, None)          # 模拟收到信号（不真的发 SIGINT）
    sig_raised = ""
    try:
        sig_token.check()
    except RuntimeError as exc:
        sig_raised = str(exc)
    check("from_signal 注册不崩且信号触发取消", registered >= 1 and sig_token.requested
          and sig_raised.startswith("已请求取消"),
          "registered=%d raised=%r" % (registered, sig_raised))
    sig_token.restore()
    check("restore 归还信号处理器", sig_token._prev == {}, "remaining=%r" % (sig_token._prev,))

    print("  %d 条用例：PASS %d / FAIL %d" % (total[0], total[0] - total[1], total[1]))
    return 0 if total[1] == 0 else 1


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(description="渲染进度心跳 + 取消令牌（原子写的小 JSON，任何进程可读）")
    ap.add_argument("--show", default="", metavar="PATH", help="读一份进度文件并打印")
    ap.add_argument("--stale-seconds", type=float, default=DEFAULT_STALE_S,
                    help="超过多少秒没更新算 stale（缺省 %.0f）" % DEFAULT_STALE_S)
    ap.add_argument("--json", action="store_true", help="stdout 只输出 JSON（机读）")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网、<3 秒）")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.show:
        ap.error("要么 --selftest，要么给 --show <进度文件>")
    return _show(a.show, as_json=a.json, stale_seconds=a.stale_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
