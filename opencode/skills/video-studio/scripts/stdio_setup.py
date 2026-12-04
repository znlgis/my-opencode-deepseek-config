# -*- coding: utf-8 -*-
"""stdio.py — 一个地方定义"日志输出怎么编码"，别再抄 21 份。

为什么需要它
------------
本仓库的每个入口脚本都要处理同一件事：Windows 控制台的默认代码页是 GBK，
日志一旦被管道/文件重定向，中文与 →/—/✓ 就会乱码甚至 UnicodeEncodeError。
历史实现抄了 21 份，且**语义并不一致**：
  * 有的只在非 tty（管道/日志）时切——正确，交互式终端保持用户编码；
  * 有的无条件切——连用户真终端也改掉，正是注释里警告过的事；
  * 有的不带 errors="replace"——遇到终端不支持的字符直接抛异常。

这里给唯一实现，各脚本保留一行 `_setup_stdio()` 薄包装（调用点不动）：

    from stdio_setup import setup_stdio

    def _setup_stdio():
        setup_stdio()

约束：只依赖标准库；Python 3.9 可运行；本模块被 import 时**不得**有副作用
（不能在模块级改 stdout，否则会污染 import 它的调用方）。
"""
from __future__ import annotations

import sys


def setup_stdio(streams=None):
    """把输出流切成 UTF-8（仅当输出被重定向时）。

    只在"非交互"（isatty() 为假）时切：Windows 下
    `python render.py ... | tee out.log` 的 stdout 默认是 GBK 代码页，
    日志里中文全是乱码；真实控制台保持系统编码，交互运行时中文照样正常。

    streams: 可传入自定义流序列（测试用）；缺省 (sys.stdout, sys.stderr)。
    """
    total = 0
    for stream in (streams if streams is not None else (sys.stdout, sys.stderr)):
        try:
            if stream is None or stream.isatty():
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
            total += 1
        except Exception:                                   # noqa: BLE001
            # 老 Python / 被替换过的流 / 已关闭的流：不致命，保持原样。
            pass
    return total


def setup_stdio_force(streams=None):
    """无条件切 UTF-8（给"输出永远进管道"的入口用，例如 selfcheck 的子进程）。

    与 setup_stdio 的差别只有一处：不看 isatty。慎用——交互式运行时它会把
    用户终端的编码也改掉；只有调用方明确知道自己从不面向真终端时才用。
    """
    total = 0
    for stream in (streams if streams is not None else (sys.stdout, sys.stderr)):
        try:
            if stream is None:
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
            total += 1
        except Exception:                                   # noqa: BLE001
            pass
    return total
