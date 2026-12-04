# -*- coding: utf-8 -*-
"""_bootstrap.py — 入口脚本在 **import 业务模块之前** 必须做的两件事。

1) early_layout：把 `--layout portrait` 写进 VIDEO_STUDIO_LAYOUT。
   为什么必须赶在 import 之前：scenes.py 写的是 `from filmkit import W, H`，而 filmkit
   的 W/H 来自 layoutkit —— 值在**导入那一刻**就绑死了。等 argparse 解析完再设环境变量，
   此时画布早就定了，`--layout portrait` 会静默失效（最坏的那种 bug：以为在出竖屏，
   实际出的是横屏）。历史上这段逻辑抄了 4 份（render / filmcheck / preflight / propose），
   其中只有 render 那份带白名单校验——另三份会把非法值灌进环境变量，让 filmkit 在 import
   期抛 RuntimeError traceback，argparse 的 choices 报错永远到不了用户眼前。

2) setup_stdio：输出被重定向时切 UTF-8（实现在 stdio_setup.py，这里只做转出，
   让入口脚本 import 一次就够）。

用法（放在所有业务 import 之前）：

    from _bootstrap import bootstrap
    bootstrap()                       # 等价于 early_layout() + setup_stdio()

    # 或者只做其中一件：
    from _bootstrap import early_layout
    early_layout()

约束：只依赖标准库；Python 3.9 可运行；import 本模块本身不得有副作用。
"""
from __future__ import annotations

import os
import sys

# argparse 允许的两个画布值。非法值一律不落进环境变量：否则 filmkit 在 import 期
# 抛 RuntimeError，用户看到的是 traceback 而不是"--layout 只能是 landscape/portrait"。
LAYOUTS = ("landscape", "portrait")


def early_layout(argv=None):
    """扫 argv 里的 `--layout X` / `--layout=X`，合法值写进 VIDEO_STUDIO_LAYOUT。

    只认这两个写法，别的参数一概不碰；返回值是实际写入的值（"" 表示没写）。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    want = ""
    for i, tok in enumerate(args):
        if tok == "--layout" and i + 1 < len(args):
            want = args[i + 1]
            break
        if tok.startswith("--layout="):
            want = tok.split("=", 1)[1]
            break
    if want in LAYOUTS:
        os.environ["VIDEO_STUDIO_LAYOUT"] = want
        return want
    return ""


def setup_stdio(*_a, **_kw):
    """转出 stdio_setup.setup_stdio（延迟 import：让本模块 import 保持零副作用）。"""
    from stdio_setup import setup_stdio as _impl
    return _impl(*_a, **_kw)


def bootstrap(argv=None):
    """入口脚本一句话：先定画布（必须在业务 import 之前），再定输出编码。"""
    layout = early_layout(argv)
    setup_stdio()
    return layout
