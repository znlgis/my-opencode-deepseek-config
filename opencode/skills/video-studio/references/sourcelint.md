# 源级确定性扫描 + 字体/许可体检（P1-7）

> 源码级确定性扫描与字体/许可/CJK 体检（均 advisory，不阻断）。

三个 advisory 工具：源码级确定性扫描 `scripts/sourcelint.py`（非确定性 API/联网/缺资源）、
`scripts/preflight.py` 的 `fonts` 报告（字体回退映射 + 文件哈希/许可提示 + CJK 就绪）、
`scripts/webengine.py fontcheck`（浏览器端字体就绪/@font-face/CJK 缺字启发式）。
真正的裁决仍是渲染后的字节级确定性校验（金帧、同帧两次截图 byte 相同）与门禁账本。

## 1. 为什么需要源级扫描

"同一输入必同输出"是项目底线。运行时门禁（同帧两次截图、金帧回归）能抓现行，但要渲完才报，
且只证明"这次碰巧一致"；`Date.now()` / `Math.random()` / `requestAnimationFrame` 驱动动画 /
CSS animation / 联网 / 计时器这些写法一旦进入 `scenes.py` 或 web 页面，就会在不同机器、
不同时刻、不同渲染速度下产出不同画面。sourcelint 在渲染前几毫秒指出 "文件:行:列 + 规则 + 原因"，
并允许用注释标记显式豁免（豁免会被记录，不算"通过"）。

**默认 advisory**：静态分析必然有误报/漏报；CLI 默认退出 0，即使有 error 级 finding 也只提示。
要把它当门禁用，必须显式 `--fail-on error|warn|info`（`--strict` 等价 `--fail-on warn`）。

## 2. 用法

    # 扫仓库默认场景脚本 assets/scenes.py
    python <SKILL_DIR>/scripts/sourcelint.py --scenes

    # 扫 web 入口 HTML 及其目录下的 .js/.css/.html
    python <SKILL_DIR>/scripts/sourcelint.py --web web/index.html

    # 扫任意文件（可重复）；组合 --scenes/--web/--file
    python <SKILL_DIR>/scripts/sourcelint.py --file assets/scenes.py --file web/film.js --json

    # 当门禁用（任一 warn 即失败；或只拦 error）
    python <SKILL_DIR>/scripts/sourcelint.py --scenes --web web/index.html --fail-on warn
    python <SKILL_DIR>/scripts/sourcelint.py --web web/index.html --fail-on error

    python <SKILL_DIR>/scripts/sourcelint.py --selftest     # 内置回归

| 参数 | 说明 |
| --- | --- |
| `--scenes [PATH]` | 扫 Python 场景脚本；不写 PATH 时用 `assets/scenes.py`。不给任何输入时默认扫它 |
| `--web INDEX_HTML` | 扫 web 入口 HTML 及同/子目录的 `.js/.css/.html`（跳过 node_modules/.git/frames/snaps/chunks，最多 80 个文件，入口页排第一） |
| `--file PATH` | 额外扫任意 `.py/.js/.mjs/.css/.html`（可重复） |
| `--json` | stdout 只有 JSON |
| `--fail-on LEVEL` | `error` / `warn` / `info`：达到该级别即 `gate=fail` 并退出 1；缺省 advisory 退 0 |
| `--strict` | 等价于 `--fail-on warn` |
| `--selftest` | 跑内置回归 |

退出码：默认 0（advisory）；`--fail-on` 触发时 1；参数错误 2。
JSON 结构：`{schema, advisory:true, ok, gate:"pass|fail", fail_on, findings[], exempted[],
exempt_files[], counts{error,warn,info,exempted}, scanned[]}`；`findings[]` 每项
`{file, line, col, rule, severity, message, snippet, advisory:true[, ref/via]}`。`ok = 无 error 级`；
`gate` 由 `fail_on` 阈值决定。

## 3. 规则表

### 3.1 Python（ast 扫描；行号为 1 起，`file` 为文件名）

| 规则 | 级别 | 命中 | 修复建议 |
| --- | --- | --- | --- |
| `nondet_random` | warn | `random.random/randint/choice/shuffle/sample/uniform/...`（含别名 import、from-import 别名）、`numpy.random.*`；独立 `random.Random(seed)` 不报 | 改用 `filmkit.hash2/hash3/vnoise(seed)` 或显式固定种子的 `random.Random(seed)` |
| `clock` | warn | `time.time/monotonic/perf_counter/strftime/...`、`datetime.now/today/utcnow` | 动画相位只由 `t`（帧时间）决定；需要时间戳就从参数显式传 |
| `nondet_entropy` | warn | `os.urandom`、`uuid.uuid1/uuid4`、`secrets.*` | 确定性 id 用内容哈希（hashlib） |
| `nondet_hash` | warn | 内建 `hash(...)`（字符串哈希受 PYTHONHASHSEED 影响） | 改用 hashlib/sha1/sha256 |
| `id_cache_key` | info | 内建 `id(...)`（内存地址） | 可作进程内缓存键，但不要写进产物/跨进程复用；现有 `scenes.py` 的 `id(script)` 属此类（info） |
| `dynamic_code` | info | `eval(...)` / `exec(...)` | 避免动态执行 |
| `syntax_error` | error | 无法 ast.parse | 先修语法 |

注意：`random.seed()` 单独记 info（全局种子仍受调用顺序影响）；同一文件里出现 `random.seed(...)` 时，
其余 `random.*` 调用降为 warn 但仍报（不静默放过）。`hashlib.*` 不报。

### 3.2 JS / HTML（入口页与 .js/.html）

| 规则 | 级别 | 命中 | 说明 |
| --- | --- | --- | --- |
| `network` | error | `fetch(`、`XMLHttpRequest`/`WebSocket`/`EventSource`/`sendBeacon`、外链 `src/href="http(s)://|//"`、CSS `@import`/`url()` 外链 | web-engine 硬约束：页面 file:// 离线可跑、不许连网络 |
| `nondet_random` | warn | `Math.random()`、`crypto.getRandomValues()` | 改用确定性哈希（模板的 `FK.hash/FK.rng(seed)`） |
| `wall_clock` | warn | `Date.now()`、`new Date()`（无参）、`performance.now()` | `new Date(ts)` 是确定性的，不报；动画相位只用 T |
| `rAF_animation` | warn | `requestAnimationFrame(` / `cancelAnimationFrame(` 作为动画驱动 | 页面时间轴必须由 `renderFrame(f)` + T 驱动；rAF 不能推进状态 |
| `rAF_wait` | info | 回拨体内只有 `res/resolve/cb/done/next(...)` 的 rAF（"等一帧绘制"） | 合法用法；降级为 info，不再同时报 rAF_animation |
| `timer` | warn | `setTimeout(`/`setInterval(`/`setImmediate(` | 计时器依赖真实时间，逐帧 seek 下不可复现 |
| `dynamic_code` | info | `eval(`、`new Function(` | 难审计 |
| `css_animation` | warn | `@keyframes`、`animation(-name/-duration/...):`、`transition(-*):`（.css 与 HTML `<style>` 块） | CSS 时钟不受逐帧 seek 控制；改用 JS 按 T 绘制 |
| `missing_asset` | error | HTML `src/href/poster`、CSS/内联 `url(...)`、JS 字符串里的本地资源路径（图片/音视频/字体/带目录的 js/css/json）在磁盘上找不到 | 补文件或改路径；外链由 `network` 报；`data:`/模板占位符/外链不报 |
| `read_error` | error | 文件不存在/读不了 | — |

**误报控制**：
- 注释（JS `//`、`/* */`、HTML `<!-- -->`、CSS `/* */`）先剥离再匹配（保留行号/列号），文档注释里写
  "不许用 Math.random" 不会触发规则；`http://` 字符串里的 `//` 不当行注释。
- `new Date(毫秒/字符串)` 确定，不报；`new Date()` 无参才报。
- wait-only rAF 记 `rAF_wait`（info）；真正用 rAF 推进动画的才报 `rAF_animation`。
- JS 资源路径必须"像路径"（无空格/中文标点），且 `.js/.mjs/.css/.json` 必须带 `./`、`../`、`/` 或目录前缀——
  避免把文案 `'Canvas2D · 不使用 GSAP / three.js'` 当资源引用（实测误报已修）。
- 仓库自带 `assets/scenes.py` 预期 0 error / 0 warn（仅 `id(script)` 的 info）；`assets/web/` 示例模板预期 0 error
  （引擎里等待一帧的 rAF 是 info；`engine.js` 的 `setTimeout(..., 0)` 兜底是 warn，必要时在该行加
  `// sourcelint: ignore[timer]` 显式豁免）。

### 3.3 豁免标记（白名单）

注释标记，**同行或上一行**生效；支持按规则名限定；文件前 10 行内写 `ignore-file` 整文件跳过：

    x = random.random()          # sourcelint: ignore
    # sourcelint: ignore[clock]
    y = time.time()
    // sourcelint: ignore[wall_clock,timer]
    const b = Date.now();
    /* sourcelint: ignore[network] */
    <!-- sourcelint: ignore[rAF_animation] -->
    # sourcelint: ignore-file      （Python；JS/CSS/HTML 用对应注释语法，放文件前 10 行）

- `sourcelint: ignore` 忽略该行全部规则；`ignore[rule1,rule2]` 只忽略列出的规则（其余照报）。
- 豁免的 finding 进 `exempted[]`（`exempt:true`，带 `exemptReason`），并在人类可读输出里打印
  `[IGNORED] 文件:行 规则`；整文件豁免进 `exempt_files[]`，输出里显式写"整文件豁免（不算通过，仅跳过）"。
- 为什么豁免要可见：静默过滤等于没检查。豁免是**显式声明**，评审时能查到谁在什么位置放行了什么。
- 新增 `assets/scenes.py` 等代码时请不要用 `ignore-file` 图省事；优先改确定性写法。

## 4. 接入建议（给维护者/门禁）

- `precheck.py` 或交付前检查里可调用纯函数：`import sourcelint as SL; res = SL.scan_paths(scenes=..., web=...)`；
  `res["counts"]` 与 `res["findings"]` 可直接转成 warn/advisory 行（**不要**改成阻断，除非显式门禁配置）。
- web 模式 render/preflight 里如果已有 entry 路径，可把 `--web entry` 的结果作为 advisory 附到 QC/交付报告。
- 收编版说明：`scripts/sourcelint.py` 与 `references/sourcelint.md` 已随本收编版分发并在 SKILL.md 点名；
  上游仓库级的 `tools/sourcelint_selftest.py` 与 `ci_check` 登记项不随本收编版分发。
- 测试：`python <SKILL_DIR>/scripts/sourcelint.py --selftest`（含规则/豁免/advisory/仓库扫描/preflight 字体/webengine font_ready）。

## 5. 字体/许可体检（preflight.py 扩展）

`preflight.py` 的既有六项检查（deps/script/glyphs/tts/fonts/web_page）与退出码**不变**；
`check()` 返回值新增 `fonts` 报告（`--json` 原样输出；人类可读输出多两行 `[font]`）：

    {
      "resolved": {"bold": {"name": "msyhbd.ttc", "bytes": 16882464, "sha256": "…",
                            "license_note": "Microsoft YaHei（Windows 系统字体）：仅本机渲染，不随片/包再分发；…",
                            "redistributable": false, "bundled": false}, "reg": …, "light": …},
      "cjk": {"ok": true, "sample": "中文测试", "weights": {"bold": {"ok": true, "missing": [], "font": "msyhbd.ttc"}, …}},
      "fallback_map": {"PingFang SC": ["Noto Sans SC", "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei"],
                       "Microsoft YaHei": ["Noto Sans SC", …], "Consolas": ["JetBrains Mono", …], …},
      "requested_families": ["Microsoft YaHei", "PingFang SC", …],
      "web": {"families": [...], "faces": [{"family": "MyBrand", "url": "fonts/brand.woff2", "exists": true, "bytes": …, "sha256": …, "license_note": …}], "missing": []},
      "bundled": false,
      "policy": "不打包/不内嵌字体；只给映射与许可提示，随片分发前请自行核对字体许可"
    }

- **回退映射**（`FONT_FALLBACK_MAP`，`font_fallbacks(name)`）：PingFang SC / Microsoft YaHei / 微软雅黑 / SimHei /
  SimSun / KaiTi / DengXian -> Noto Sans/Serif SC、Source Han Sans/Serif SC、LXGW WenKai 等 SIL OFL 开源字体；
  Consolas/Courier New/Arial/Helvetica/Segoe UI/Georgia/Times New Roman -> JetBrains Mono/Liberation/Noto/DejaVu。
  只是**建议替换**：跨平台（Linux CI / 无微软字体机器）或准备随片分发时，把设计/页面里的商业字体名换成开源替代。
- **文件哈希/许可**：对实际加载的 bold/reg/light 字体（`filmkit.font()`）记录 basename、字节数、sha256、
  按文件名前缀推断的许可提示与 `redistributable`（`msyh/simhei/simsun/simkai/deng/consola/pingfang` 标
  `redistributable:false`；`noto*/sourcehan*/dejavu/liberation/jetbrains/lxgw` 标 true；`wenquanyi/wqy` 标 null 提示核对 GPL；
  未知字体标 null 提示自行核对）。**不读取/不复制字体文件本身，不打包任何字体**（`bundled:false`）。
- **CJK 就绪**（`cjk_readiness(sample="中文测试")`）：复用 `filmkit.glyph_missing_chars` 对 bold/reg/light 逐字检测
  （不是新检测器），返回每字重 `{ok, missing, font}` 与总体 `ok`；filmkit/字体加载失败时 `ok:false` 并带 `error`。
- **web 字体**：`engine=web` 时解析入口 HTML 与同目录 CSS 的 `font-family` 和 `@font-face`：
  本地字体文件存在则记字节/sha256/许可；缺失则加 `web_font_missing` warning（不阻断，但进 preflight warnings 与报告）。
  `@font-face` 的外链/远程 URL 不在字体体检里报，由 sourcelint 的 `network` 规则提示。
- 既有行为兼容：`check()` 的 `ok/errors/warnings/checks/engine/script/work` 字段与退出码不变；
  新增的 `fonts` 字段只是附加信息。`--json` 输出仍为纯 JSON。

## 6. webengine fontcheck（可选，需 playwright）

    python <SKILL_DIR>/scripts/webengine.py fontcheck web/index.html [--out work/fontcheck.json] [--timeout-ms 5000]

或 Python 调用：`webengine.font_ready_report(html_path, style=None, width=1920, height=1080, timeout_ms=5000)`。

- 打开页面（确定性模式）后等待 `document.fonts.ready`（带超时），返回 `{ok, skipped, ready, fontsStatus,
  faces:[{family,status,weight,style}], bodyFont, cjk:{ok, detail, widths, fontStack}, reason}`。
- CJK 缺字用 canvas 比较 `中` 与私用区 `\uE000` 的 `measureText` 宽度：宽度不同 -> 疑似有 CJK 字形；
  相同 -> 疑似缺字形（**启发式**，仍以实际截图为准）。
- **playwright 未安装/浏览器不可用时不抛异常**：返回 `skipped:true, ok:false`，`reason` 指名 playwright；
  CLI `fontcheck` 打印结果并退出 2，明确 "skipped != 通过"。playwright 可用时 `ok=ready`，CLI 退出 0/1。
- 测试：上游仓库级的 `tools/sourcelint_selftest.py`（不随本收编版分发）第 7 条在无 playwright 环境验证 skipped 契约；有 playwright 时验证真实执行。

## 7. 局限与口径

- 静态扫描无法证明确定性：`hash2/vnoise` 之外的隐式依赖（字典/集合顺序、locale、字体渲染差异、GPU 光栅）
  不在规则内；最终以渲染后的字节级校验与门禁账本为准。
- 规则是启发式：`ignore` 标记是可审计的例外，不是"关闭检查"；整文件豁免会显式列出。
- 字体许可提示只是按文件名前缀的**提醒**，不是法律意见；随片/随包分发字体前请核对字体自带许可文本。
- 以上机制思路参考了 hyperframes（Apache-2.0，fontPreflight/源检查）、code-video-showcase（MIT，字体就绪/非确定性扫描）与
  huashu-motion（MIT，源码确定性检查）的公开文档；本仓库为净室重写，映射表/规则/提示文案均为本项目自定。
