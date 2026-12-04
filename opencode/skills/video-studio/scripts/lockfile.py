# -*- coding: utf-8 -*-
"""lockfile.py — 跨进程文件锁 + 心跳（多窗口跑同一个 work 时防互相踩）。

为什么需要
----------
render.py 的断点续跑依赖 work/manifest.json 与分块文件。两个窗口同时对同一个 work
跑 --stage frames 时，彼此的分块会互相覆盖/删除，产物半新半旧，而两个进程都返回 0。

设计（与 dsh-lovideo 的 lock.js 同口径，但落到单文件 + 心跳）
-------------------------------------------------------------
  * 用 os.open(path, O_CREAT|O_EXCL) 建锁（原子），内容 {pid, instance, token, since}；
  * 判定陈旧：持有者进程已死（同机可判）**即**陈旧；锁里没有 pid 判不了时，才退回
    mtime 超时（stale_s，默认 30s）。mtime 单独不可靠，理由见 is_stale 的注释；
  * 抢锁时先写 claim 文件再删旧锁，避免两个进程同时"判定陈旧 -> 删除"互相踩；
  * **只删自己持有的锁**：release 时校验 token；
  * 心跳：持有期间每 heartbeat_s 刷新 mtime（touch），让别的进程判不出"陈旧"。

CLI::

    python lockfile.py --path work/.lock --acquire
    python lockfile.py --path work/.lock --status
    python lockfile.py --path work/.lock --release --token <token>
    python lockfile.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

DEFAULT_STALE_S = 30.0


def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _pid_alive(pid):
    """同机进程是否还活着（判不了时返回 True，即**偏向认为还活着**，不误删别人的锁）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
                return True
            # 打不开句柄**不等于**进程不存在：无权限查询别人的进程时同样拿不到句柄。
            # 以前这里一律 return False（判死），于是受保护/高权限的持有者会被当成死进程，
            # 第二个进程据此删锁抢进同一个 work 并发写分块——正是本模块要防的事故。
            # 必须看 GetLastError 再判：
            #   87 ERROR_INVALID_PARAMETER -> 没有这个 pid，判死；
            #   5  ERROR_ACCESS_DENIED     -> 进程在、只是无权查询，判活；
            #   其它错误（含句柄耗尽）同样偏向判活：误判"死"会删别人的锁，误判"活"只会
            #   让调用方多等一会儿，代价不对称。
            err = ctypes.windll.kernel32.GetLastError()
            return err != 87
        except Exception:                               # noqa: BLE001
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read(path):
    """读锁文件；不存在或坏 JSON 返回 None（坏锁文件视为没有锁，但要能说清）。"""
    try:
        with open(str(path), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def is_stale(path, stale_s=DEFAULT_STALE_S, *, now=None):
    """锁是否陈旧：文件不存在 -> True；持有者已死 -> True；pid 判不了才退回 mtime 超时。

    为什么 mtime 单独不可靠
    ----------------------
    mtime 只证明"这个文件多久没被写过"，**不证明持有者还活着**：render 的 frames 阶段
    是长跑，期间不会写锁文件（心跳要由持有方定期 touch）；只看 mtime 会把活锁判成陈旧，
    第二个进程于是删锁抢进同一个 work、并发写同一批分块，两边都返回 0、产物半新半旧。
    所以 pid 能判时以 pid 为准；只有锁里没有 pid（旧格式锁 / 别的机器写的锁）才退回 mtime。
    """
    p = str(path)
    if not os.path.exists(p):
        return True
    doc = read(p)
    pid = doc.get("pid") if doc else None
    if pid:
        # pid 能判时它就是权威：活着 -> 不陈旧（哪怕 mtime 超时——长跑渲染期间不写锁），
        # 死了 -> 陈旧。不再往下走 mtime 分支，否则上面那段注释说的
        # "活锁被 mtime 判死"依然会发生，第二进程照样能抢锁并发写同一个 work。
        return not _pid_alive(pid)
    try:
        age = (now if now is not None else time.time()) - os.path.getmtime(p)
    except OSError:
        return True
    return age > float(stale_s)


def acquire(path, *, stale_s=DEFAULT_STALE_S, instance=""):
    """抢锁。成功返回 token；已被活着的进程持有则返回 None（调用方据此停手）。"""
    p = str(path)
    d = os.path.dirname(os.path.abspath(p))
    if d:
        os.makedirs(d, exist_ok=True)
    token = uuid.uuid4().hex
    payload = json.dumps(dict(pid=os.getpid(), instance=instance or "local",
                             token=token, since=time.strftime("%Y-%m-%d %H:%M:%S"),
                             host=os.uname().nodename if hasattr(os, "uname") else ""),
                    ensure_ascii=False)
    for _ in range(3):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if not is_stale(p, stale_s):
                return None
            # 陈旧锁：先写 claim 再删（避免两个进程同时删）
            claim = p + ".claim"
            try:
                cfd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                # 别人正在收尸：等它；claim 自己也会陈旧
                try:
                    if time.time() - os.path.getmtime(claim) > 10:
                        os.remove(claim)
                except OSError:
                    pass
                return None
            try:
                try:
                    os.remove(p)
                except OSError:
                    pass
            finally:
                os.close(cfd)
                try:
                    os.remove(claim)
                except OSError:
                    pass
            continue
        else:
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            return token
    return None


def touch(path):
    """刷新 mtime（心跳）：持有者定期调用，别人才不会判成陈旧。"""
    try:
        os.utime(str(path), None)
        return True
    except OSError:
        return False


def release(path, token=""):
    """释放锁。**只删自己的**（token 缺失或不符一律拒绝，返回 False）。

    为什么空 token 必须拒绝：以前写成 if token and doc.get('token') and ... ——
    token 为空串、或锁文件里没有 token 时，整个校验被短路跳过，release 会把**任何人的**
    锁删掉。一个没抢到锁的进程（或参数漏传）因此能踢掉正在跑的渲染，第二进程随即抢锁
    并发写同一个 work。token 是唯一的所有权凭据，缺了它只能拒绝，不能"放过"。
    为什么 doc 为 None（锁文件坏 JSON / 读到一半）不删：读不出来不等于"没有锁"——
    删掉可能正好删的是别人刚写了一半的活锁。返回失败，把现场留给调用方诊断。
    """
    p = str(path)
    if not token:
        return False
    doc = read(p)
    if doc is None:
        return False
    if doc.get("token") != token:
        return False
    try:
        os.remove(p)
        return True
    except OSError:
        return False


def status(path, stale_s=DEFAULT_STALE_S):
    """返回 dict(exists, stale, holder)。给 --status 与诊断用。"""
    p = str(path)
    if not os.path.exists(p):
        return dict(exists=False, stale=True, holder=None)
    return dict(exists=True, stale=is_stale(p, stale_s), holder=read(p))


def _selftest():
    import tempfile
    import time as _t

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

    def t_acquire_release():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            tok = acquire(p)
            assert tok, "第一次抢锁必须成功"
            assert os.path.exists(p)
            assert release(p, tok), "释放自己的锁必须成功"
            assert not os.path.exists(p)

    def t_second_acquire_blocked():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            tok = acquire(p)
            assert tok and acquire(p) is None, "活着持有者未释放时必须抢不到"
            release(p, tok)

    def t_release_wrong_token():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            tok = acquire(p)
            assert not release(p, "wrong-token"), "token 不符必须拒绝（不许删别人的锁）"
            assert os.path.exists(p), "锁必须还在"
            release(p, tok)

    def t_stale_by_mtime():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            # 没有 pid 的旧格式锁 / 别的机器写的锁：pid 判不了，只能退回 mtime。
            # 有 pid 的锁不许再用 mtime 判陈旧（活进程长跑时 mtime 一直不刷新）。
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"token": "legacy"}, fh)
            old = _t.time() - 3600
            os.utime(p, (old, old))
            assert is_stale(p, 30), "无 pid 的锁 mtime 超时必须判陈旧"
            tok = acquire(p)
            assert tok, "陈旧锁应可被抢"
            release(p, tok)

    def t_live_pid_not_stale_by_mtime():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            # 当前进程活着，但把 mtime 拨回一小时前：模拟"长跑渲染没来得及心跳"。
            # 这档必须判活——否则第二个进程会把正在跑的锁删掉，并发写同一个 work。
            tok = acquire(p)
            assert tok, "第一次抢锁必须成功"
            old = _t.time() - 3600
            os.utime(p, (old, old))
            assert not is_stale(p, 30), "持有者 pid 活着时不许按 mtime 判陈旧"
            assert acquire(p) is None, "活着的持有者即使 mtime 超时也必须抢不到"
            release(p, tok)

    def t_release_empty_token_refused():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            tok = acquire(p)
            assert tok and not release(p, ""), "空 token 必须拒绝（无法证明所有权）"
            assert os.path.exists(p), "空 token 不许删锁"
            release(p, tok)

    def t_release_broken_json_refused():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("{ 坏 JSON")
            assert not release(p, "whatever"), "锁文件读不出来时必须返回失败"
            assert os.path.exists(p), "读不出来的锁不许删（可能正是别人在写的活锁）"

    def t_stale_by_dead_pid():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"pid": 999999999, "token": "x"}, fh)
            if os.name != "nt":
                assert is_stale(p, 3600), "持有者进程不存在必须判陈旧"

    def t_touch():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            # 心跳只对"pid 判不了"的锁有意义（有 pid 时活进程本来就不算陈旧）。
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"token": "legacy"}, fh)
            old = _t.time() - 100
            os.utime(p, (old, old))
            assert touch(p), "心跳应成功"
            assert not is_stale(p, 30), "心跳后不该判陈旧"

    def t_status():
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".lock")
            assert status(p)["exists"] is False
            tok = acquire(p)
            st = status(p)
            assert st["exists"] and not st["stale"] and st["holder"], st
            release(p, tok)

    for name, fn in [
        ("抢锁/释放", t_acquire_release),
        ("活跃锁抢不到", t_second_acquire_blocked),
        ("token 不符不许删", t_release_wrong_token),
        ("空 token 不许删", t_release_empty_token_refused),
        ("坏锁文件不许删", t_release_broken_json_refused),
        ("活进程不算陈旧", t_live_pid_not_stale_by_mtime),
        ("无 pid 才按 mtime", t_stale_by_mtime),
        ("持有者死亡判陈旧", t_stale_by_dead_pid),
        ("心跳刷新 mtime", t_touch),
        ("status 三态", t_status),
    ]:
        check(name, fn)
    print("-" * 60)
    print("PASS %d / FAIL %d（共 %d 条）" % (ok, len(fails), ok + len(fails)))
    return 0 if not fails else 1


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(description="跨进程文件锁（原子建锁 / 心跳 / 只删自己的锁）")
    ap.add_argument("--path", default="", help="锁文件路径（如 work/.lock）")
    ap.add_argument("--acquire", action="store_true", help="抢锁，成功打印 token")
    ap.add_argument("--release", action="store_true", help="释放锁（需 --token）")
    ap.add_argument("--status", action="store_true", help="查看锁状态")
    ap.add_argument("--touch", action="store_true", help="刷新心跳")
    ap.add_argument("--token", default="", help="释放时校验的 token")
    ap.add_argument("--stale", type=float, default=DEFAULT_STALE_S, help="陈旧阈值秒")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.path:
        ap.print_help()
        return 0
    if a.acquire:
        tok = acquire(a.path, stale_s=a.stale)
        if not tok:
            st = status(a.path, a.stale)
            print("抢锁失败：已被占用（holder=%r，stale=%s）" % (st.get("holder"), st.get("stale")))
            return 1
        print(tok)
        return 0
    if a.release:
        okr = release(a.path, a.token)
        print("已释放" if okr else "释放被拒（token 为空/不符，或锁文件不存在/读不出来）")
        return 0 if okr else 1
    if a.touch:
        return 0 if touch(a.path) else 1
    st = status(a.path, a.stale)
    if a.json:
        sys.stdout.write(json.dumps(st, ensure_ascii=False, indent=1) + "\n")
    else:
        print("存在：%s / 陈旧：%s / 持有者：%r" % (st["exists"], st["stale"], st["holder"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())