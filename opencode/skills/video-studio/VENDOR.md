# Vendored from `dsh-video-studio-skill`

本技能从上游仓库收编，脚本主体保持原样；只有与 OpenCode 集成、以及 `schemas/` `tools/` 的目录位置有关的改动。

| 项 | 值 |
| --- | --- |
| 上游 | <https://github.com/znlgis/dsh-video-studio-skill> |
| 版本 | 4.1.0（`package.json` / `CHANGELOG.md`；tag `v4.1.0`，工作树 commit `4563c14`，2026-12-20） |
| 收编日期 | 2026-12-20（上一版 3.9.3，2026-12-09） |
| 上游许可 | MIT（见 `LICENSE`；三方致谢见 `THIRD_PARTY_NOTICES.md`） |

> 4.1.0 把 3.11.0–4.0.0 与 4.1.0 的全部改动一并发布（审片回执闭环与证据包、平台交付规格 G17、
> 受控修改实验、Windows 子进程 UTF-8、素材/hybrid 路由与外部配乐契约等）。tag `v4.1.0`
> 指向的提交即当前工作树。

## 收编了什么

- `skills/video-studio/` 全量：`SKILL.md`、`references/`（28 篇）、`scripts/`（63 个）、`assets/`（18 个文件）、`requirements.txt`
- 上游包根的 `schemas/*.json` → 本技能 `schemas/`（`design` / `film` / `footage` / `proposal` / `review` 五份）
- 上游包根的运行期工具 → 本技能 `tools/`（10 个，未增减）：`estimate.py`、`golden_frames.py`、`silhouette_qa.py`、
  `audio_similarity.py`、`audio_offset.py`、`asset_license.py`、`refscan.py`、`footage_selftest.py`、
  `matchstyle_selftest.py`、`scenes_hybrid_selftest.py`
- 上游包根的 `LICENSE` 与 `THIRD_PARTY_NOTICES.md` → 本技能根

3.9.3 → 4.1.0 的主要变化（重放补丁时按这些判断哪些是上游行为）：

- **审片回执闭环与只读证据包**（3.11.0）：新增 `scripts/reviewloop.py`、`scripts/evidencepack.py`、
  `schemas/review.schema.json`、`references/review-loop.md`。回执 `REVIEW.json` 绑定评审包材料、
  内容指纹、门禁状态摘要与 `QC-REPORT.md` 摘要；每份发放的回执只评一次、跨轮问题台账、
  有界证据索引；`render.py --stage review` 自动 `prepare` 并在带 `loop` 回执时走 `reviewloop.score`；
  `make.py next` 只读 `reviewloop.status`，未过审片闭环比人工签核优先。
- **平台交付规格 G17**（3.11.0 / 4.0.0）：新增 `scripts/platformcheck.py`；`precheck.py` 支持
  `--platform` / `--work` / `--intake` 并输出 `platform` 块；`render.py --stage qa` 写 G17、
  `work/platform.json` 与 `QC-REPORT.md`「三·六、平台交付规格」；`make.py` 的 `next/auto/verify/report`
  透传或摘要平台；`schemas/film.schema.json` 新增可选 `platform` 字段。
- **受控修改实验**：新增 `scripts/changekit.py`、`references/change-experiment.md`：
  `work/experiments/<id>/` 沙盒、JSON Pointer 补丁（`set` / `delete`）、`run` 用 `previewkit`
  出前后静帧并跑 `filmcheck` / `precheck`、`apply` 需显式 `--confirm` 且先备份。
- **4.0.0 补丁**：Windows 子进程文本解码补 `encoding="utf-8"`；`changekit` TOCTOU 校验；
  `compose.st_silent` 改 `silent.json` 指纹 sidecar；`sfx.enabled=false` 全局生效；
  证据包截断只计被丢弃行；`make.py` 缺题提示正则修正；`film.json` 顶层 `voice` 无消费者的
  子键标 `inert_key` WARN 并指向 `design.audio.voice`。
- **4.1.0 全面复审补丁**：`reviewloop.status` 核对 `history.archive` 一致性与 `SCORE_MISMATCH`；
  QC 报告结论行绑定门禁账本；`footage --strict-qa` 计入通用质检 errors 与 `qa_report` 失败；
  `qa_frames` 的 `judged` 只认同 kind；竖屏逐类停留缩放、`--segments`/`--only-stale` 隐含
  `--resume`、`--batch` 透传 `--jobs`；`voicekit` 失败关闭；`propose._cn_number` 百位/零占位；
  `make.py next/auto` 对 footage/hybrid 侧线直接给命令；外部配乐 `music.file` 真正接线；
  `asset_license` 拒绝非布尔 `commercial`；`refscan` 全抽帧失败不再输出 `ok:true` 的伪指标；
  以及工具链 schema 严格化（capabilities/costGate 只收规定形态）。
- 目录与计数：`scripts/` 63 个（+`changekit.py` / `evidencepack.py` / `platformcheck.py` /
  `reviewloop.py`）、`references/` 28 篇（+3 篇，另 `native-entry.md` 不收编，见下）、
  `schemas/` 5 份（+`review.schema.json`）、`assets/` 18 个文件；`selfcheck` 仍为 **141 条**
  （新断言并入既有编号，不新增条目）；`footage_selftest` 由 16 条增至 **19 条**。
  上游新增仓库级回归 `tools/changekit_selftest.py`（5）、`tools/platform_delivery_selftest.py`（27）、
  `tools/reviewloop_selftest.py`（26）、`tools/review_integration_selftest.py`（6），不随技能分发；
  收编时曾把它们临时复制到同构目录对本收编版运行，四组全部通过。

## 没搬什么

- 插件壳：`index.js`、`cordis.patch.yml`、`providers/`、`locale/`、`icon.svg`、`package.json`、
  `marketplace-entry.json`、`README*.md`（OpenCode 没有对应机制）。`SKILL.md` 里的
  「插件配置（apply(ctx, config)）」一节也一并删掉，因为本收编版没有加载期配置注入；
  路由执行侧改用 `--routing` / `LLM_ROUTING_JSON` / `assets/llm-routing.example.json`。
- 3.11.0 的 DSH 原生入口：`providers/native-entry.js`、`tools/native_entry_selftest.mjs`、
  `tools/native_entry_host_check.mjs`、`references/native-entry.md`。它注册 DSH 的 Host 工具
  （`video_status` / `video_next` / `video_evidence` / `video_preview` / `video_experiment`）
  与斜杠命令；OpenCode 没有这套 Host services，本收编版不提供插件壳也不分发该参考页，
  `SKILL.md` 目录表不再列 `native-entry.md`，`change-experiment.md` 只保留 CLI 用法。
- 仓库 / CI 专用：`tools/ci_check.py`、`tools/ci_dirty_stat.py`、`tools/clean_work.py`、`tools/drift_check.py`、
  `tools/selftest_noscipy.py`、`tools/plugin_entry_check.mjs`、`tools/host_contract_check.mjs`、
  `tools/reviewloop_selftest.py`、`tools/review_integration_selftest.py`、`tools/changekit_selftest.py`、
  `tools/platform_delivery_selftest.py`、`tools/compat_report.mjs`、`tools/diagnose*.mjs`（含 `native_entry_*.mjs`）、
  `.github/`、`docs/`、`pyproject.toml`（`clean_work.py` 是上游面向用户的 `work/` 清理工具，本收编版
  `SKILL.md` / `references/` 都未引用它，不随技能分发）
- 4.0.0 上游已移除的审片工作台（`clients/workbench-*.js`、工作台相关 `tools/*selftest.mjs`、
  `references/workbench.md`）本来就不在收编范围
- 证伪矩阵：`tools/falsify.py`、`tools/mutants/`、`docs/falsify.md`。它是上游仓库的维护工具：
  目标清单包含只有 `ci_check.py`（本收编版不分发）才有的检查项，报告与锁文件还写在包根 `work/` 下；
  本收编版以 `selfcheck` 作为唯一可用性判据，所以不把它放进技能目录。
- 只被 `ci_check.py` 使用的回归夹具：`assets/footage/regression/`（3 个文件约 190 KB，本收编版没有任何代码读它；
  `THIRD_PARTY_NOTICES.md` §4 已改写为「上游随包、本收编版未分发」）

## 与上游的差异（重新 vendor 时按这份清单重放）

1. **目录布局**：上游是「包根 `tools/` + `schemas/`，技能在 `<包根>/skills/video-studio/`」，本仓库把两者
   **挪进了技能目录**。受影响的路径计算：
   - `tools/estimate.py` ×3：`Path(__file__).resolve().parent.parent / "skills" / "video-studio" / "scripts"`
     → `Path(__file__).resolve().parent / "scripts"`（`parent` 已经是技能根）
   - `tools/audio_similarity.py`：`HERE.parent / "skills" / "video-studio" / "scripts"` → `HERE.parent / "scripts"`
   - `tools/golden_frames.py`、`tools/silhouette_qa.py`：`SKILL = os.path.join(ROOT, "skills", "video-studio")`
     → `SKILL = ROOT`（`ROOT = dirname(HERE)` 即技能根）
   - `tools/footage_selftest.py`、`tools/matchstyle_selftest.py`：`SCRIPTS = ROOT / "skills" / "video-studio" / "scripts"`
     → `ROOT / "scripts"`；`matchstyle_selftest.py` 里的 `ROOT / "skills" / "video-studio" / "assets"` 同改为 `ROOT / "assets"`
   - `tools/scenes_hybrid_selftest.py`：`SK = os.path.join(ROOT, "skills", "video-studio")` → `SK = ROOT`
   - `tools/audio_offset.py`：`os.path.join(here, "..", "skills", "video-studio", "scripts")`
     → `os.path.join(here, "..", "scripts")`
   - `tools/refscan.py`：`TOOLS / ".." / "skills" / "video-studio" / "scripts"` → `TOOLS / ".." / "scripts"`
   - `scripts/qaasr.py`：`os.path.join(HERE, "..", "..", "assets", "models", name)` → `os.path.join(HERE, "..", "assets", "models", name)`
     （上游注释写的是 `<repo>/skills/video-studio/assets/models`；挪进技能目录后正好对齐）
   - `scripts/selfcheck.py`：
     - 4 处 `root = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))` → `os.path.dirname(HERE)`
     - 2 处 `os.path.join(root, "skills", "video-studio", "assets", …)` → `os.path.join(root, "assets", …)`
     - 1 处 `skill = os.path.join(root, "skills", "video-studio")` → `skill = root`
     - 第 54 条（场景类型单真值）的 schema 路径：`HERE/../../../schemas/film.schema.json`
       → `HERE/../schemas/film.schema.json`，并保留「四处缺一即 FAIL」的断言
     - 第 102 条（schema required）的 `here/../../../schemas/design.schema.json` → `here/../schemas/design.schema.json`
     - 第 106 条（验收帧/音轨偏移）的 `_tools = HERE/../../tools` → `HERE/../tools`
     - 第 107 条（卡点/refscan）、第 108 条（镜头卡/asset_license）的 `root = HERE/../../..` → `HERE/..`
     - 第 22 条（web 页面契约）的回显用 `os.path.relpath(web, os.getcwd())`；技能装在 `C:`、
       工作目录在 `D:` 时抛 `ValueError: path is on mount 'C:', start on mount 'D:'`，整条检查判 FAIL。
       已加退化分支，跨盘符改用绝对路径（上游 2.0.0 修过、之后又回退；这条只在跨盘符下暴露）。
     - **漏改会静默 skip 或静默降级**（金帧/剪影/单真值/新工具门禁变成"永远没查"），
       所以改完不能只看 exit code，必须确认条数与 `FAIL 0`，并抽查第 51/54/55/76/102/106/107/108 条的详情行。
   - 新增脚本 `scripts/evidencepack.py`：`build_hint` 里的 `skills/video-studio/scripts/evidencepack.py`
     → `<SKILL_DIR>/scripts/evidencepack.py`
   - 新增脚本 `scripts/reviewloop.py`：`rel_script = "skills/video-studio/scripts"` → `"<SKILL_DIR>/scripts"`
     （`status()` 的 `next.command` 统一输出 `<SKILL_DIR>` 形式）
2. **提问工具**：`ask_user_question` → OpenCode `question`（`SKILL.md`、`scripts/intake.py`、`references/proposal.md`）。
3. **看图工具**：`read_image` → `read`（OpenCode 的 `read` 直接返回图片；命中 `SKILL.md`、`references/frame-qa.md`、
   `pipeline.md`、`quality-gates.md`、`assets/llm-prefix.md`）。
4. **设计台账默认路径**：`~/.dsh/video-studio/design-ledger.json` → `~/.config/opencode/video-studio/design-ledger.json`
   （`scripts/propose.py`、`scripts/neglib.py`、`SKILL.md`、`references/proposal.md`；`VIDEO_STUDIO_LEDGER` 环境变量与 `--no-ledger` / `--show-ledger` 行为不变）。
5. **路径占位符**：`<REPO>` 全部改成 `<SKILL_DIR>`；`<SKILL_DIR>` 的定义改成 OpenCode 的全局技能目录
   （`$env:USERPROFILE\.config\opencode\skills\video-studio`），并把「`tools/`/`schemas/` 在 `<REPO>` 下」那句改写成
   「两者都在 `<SKILL_DIR>` 下」。
   - **不要无脑全文替换**：`references/script-index.md` 里原本是「`<SKILL_DIR>` = resourceBase；`<REPO>` = 包根」，
     替换后会变成「`<SKILL_DIR>` = …；`<SKILL_DIR>` = 包根」这种自相矛盾的句子，必须按语义重写。
   - 散文/代码注释里的 `skills/video-studio/scripts/x.py:12` 这类**行号引用保留不动**：它仍是真实路径的后缀，
     且重写一遍只会在下次 vendor 时制造无意义 diff。`references/scene-grammar.md` 第 54 条的引用已改成函数名
     `t_scene_types_single_truth`，避免下次再漂。
   - 可执行命令与工具 docstring 里的 `python tools/...` 统一改成 `python <SKILL_DIR>/tools/...`；
     `python skills/video-studio/...` 改成 `python <SKILL_DIR>/...`；依赖安装命令改成 `<SKILL_DIR>/requirements.txt`。
   - 工具的用户可见错误提示里指向样例的路径也改成 `<SKILL_DIR>/...`（`tools/estimate.py` 的
     `skills/video-studio/assets/film.json` → `<SKILL_DIR>/assets/film.json`）。
   - 新增参考页 `review-loop.md` / `change-experiment.md` 的适用路径同样改成 `<SKILL_DIR>/...`，
     `review-loop.md` §6 的代码示例注释改为 `# <SKILL_DIR>/scripts/...`。
   - `references/review-loop.md` 的首段摘要压到 ≤60 字（`refindex.py --check` 对一句话摘要的硬上限）；
     路径清单放到下一段 `>` 引用。
6. **`ci_check` / `falsify` 引用**：删掉「仓库级体检」一节与散落的 `tools/ci_check.py` 提法，改成 selfcheck 是唯一可用性判据
   （`SKILL.md`、`references/audio-variation.md`、`quality-gates.md`、`machine-facts.md`、`scene-grammar.md`、
   `script-index.md`、`final-review.md`、`review-loop.md`、`requirements.txt`、`schemas/film.schema.json`、`THIRD_PARTY_NOTICES.md`，
   以及 `scripts/selfcheck.py` / `gates.py` / `reviewkit.py` / `reviewpacket.py` / `silhouette_qa.py` 的注释）。
   `scripts/refindex.py` 里 `tools/drift_check.py` 的提法同步改成「文档体检类脚本」，避免指向未分发的仓库工具。
   3.9.3 的 `tools/falsify.py` 与 4.x 的 `tools/reviewloop_selftest.py` 同样不指向：`SKILL.md` 新增的
   「改门禁后另跑 `<REPO>/tools/falsify.py`」已删除，`scripts/selfcheck.py` 的 `--case` 说明改成
   「给门禁证伪矩阵（mutant 注入）用」，不写工具路径；`references/review-loop.md` §7 的
   `tools/reviewloop_selftest.py` 说明改为「本收编版不分发上游的仓库回归工具」。
7. **插件专用文字**：`SKILL.md` 的「插件配置」整节及 `config.routing` 提法删除；`tools/` 与 `schemas/` 归入
   `<SKILL_DIR>` 的说明照旧。新增的 DSH 专属内容：`references/native-entry.md` 不随收编版分发，
   `SKILL.md` 目录表的 `native-entry.md` 链接删除；`references/change-experiment.md` 的
   `video_experiment` Host 工具段改成 CLI 口径；`references/review-loop.md`、`scripts/evidencepack.py`、
   `scripts/reviewloop.py`、`scripts/render.py` 里的 DSH/native 字样改成「只读入口」；
   `scripts/llmroute.py` 能力卡的「DSH 模型目录」提示改成 OpenCode；`assets/llm-routing.example.json`
   的三档实现改为本仓库唯一允许的 `deepseek/deepseek-flash` 及其 `#low` / `#high` / `#max` thinking 变体，
   `credentialRef` 改为 `opencode.provider.deepseek`，并保留上游新增的 `capabilities` 声明；
   `assets/llm-prefix.md` 的「DSH 的凭证管理」改成 OpenCode 的环境变量/宿主配置；
   `scripts/ctxbudget.py` 的 `index.js estimateTokens` 口径注释改成 `llmroute.estimate_tokens`。
8. **`studio.py`**：上游 3.5.0 已删除该 127 行门面；本收编版同步删除，所有入口指向 `make.py` 或原脚本。
9. **`audio_offset.py` 模块 docstring 补符号约定**：上游把「正值 = 音频晚」写在 `measure()` 的 docstring 里，
   但 selfcheck 第 106 条检查的是模块 `__doc__`，上游自身会 FAIL；收编时把同一句话补进模块 docstring。
10. **`references/scene-grammar.md`**：剪影门禁写成 `G13` 的地方改成 `S13`（账本 G13 是版式文字冲突）。
11. **`THIRD_PARTY_NOTICES.md` §4**：上游把 `assets/footage/regression/contact-sheet.jpg` 当作随包文件说明；
    本收编版没有搬这个目录，§4 已改写为「上游随包、本收编版未分发」，避免声称分发不存在的内容。
12. **文档总数**：`selfcheck` 141 条、`scripts/` 63 个、`references/` 28 篇、`schemas/` 5 份、`tools/` 10 个、
    `assets/` 18 个文件；`footage_selftest` 19 条；`filmkit --selftest` 20、`editlist --selftest` 57、
    `footagekit --selftest` 29、`qaasr --selftest` 19、`qa_frames --selftest` 25（后五组也由 selfcheck 第 141 条拉起）；
    `filmcheck assets/film.json` 为 0 error / 2 warning（`big` 与 `sub` 相同的演示夹具，不是回归）；
    `refindex.py --check` 为 0 error / 3 warn（三篇迁移式文档缺摘要句，warn 不阻断），`neglib.py --selftest` 26/26。
    `references/footage.md` 的 `footage_selftest` 用例数由上游的旧数字 16 改成实际的 19。
    `tools/asset_license.py` 生成的授权台账页脚路径指向 `<SKILL_DIR>/tools/asset_license.py`。

## 重新 vendor

从上游目标版本复制，然后重放上面的 1–12 条；改完必须跑：

先核对文件集合：上游 `skills/video-studio/` 的每个文件都要有对应（`assets/footage/regression/` 与
`references/native-entry.md` 除外），`tools/` 只取上面 10 个运行期工具；多出的 `__pycache__/`、`work/`、`out/` 等运行产物必须删掉再提交。

```powershell
$S = "$env:USERPROFILE\.config\opencode\skills\video-studio"   # 仓库内改完先跑 scripts\sync-config.ps1
# 跨盘符那条只有"技能在 C:、cwd 在 D:"时才暴露，本仓库的常规工作目录在 D:，所以这条务必就在 D: 下跑
cd D:\self\code\my-opencode-deepseek-config
python "$S\scripts\selfcheck.py"                    # PASS 139 / FAIL 0 / SKIP 2（本机 numpy 2.5.5 与基线 2.5.4 不同，#51/#76 金帧字节比对 SKIP；SKIP != 通过）
python "$S\tools\footage_selftest.py"               # 19 / 19（素材线 F1–F9，离线约 40 秒）
python "$S\tools\matchstyle_selftest.py"            # 5 / 5（hybrid 风格对齐 + 黑边回填）
python "$S\tools\scenes_hybrid_selftest.py"         # 6 / 6（形态 3 模板帧纯度）
python "$S\scripts\filmcheck.py" "$S\assets\film.json"   # 0 error / 2 warning（big/sub 相同是有意演示）
python "$S\scripts\refindex.py" --check             # 0 error / 3 warn / 28 篇（迁移式文档缺摘要句）
python "$S\scripts\neglib.py" --selftest            # 26 / 26
```

4.x 相关模块自测（selfcheck 第 141 条已包含 3.9.x 以来的五组；单独跑一遍便于定位）：

```powershell
python "$S\scripts\filmkit.py" --selftest           # 20 / 20
python "$S\scripts\editlist.py" --selftest          # 57 / 57
python "$S\scripts\footagekit.py" --selftest        # 29 / 29
python "$S\scripts\qaasr.py" --selftest             # 19 / 19（不加载 ASR 模型）
python "$S\scripts\qa_frames.py" --selftest         # 25 / 25（合成语料）
```

4.1.0 新增脚本（上游仓库级回归不随技能分发；需要复核时按同构目录复制到临时目录运行）：
`tools/changekit_selftest.py` 5 / 5、`tools/platform_delivery_selftest.py` 27 / 27、
`tools/reviewloop_selftest.py` 26 / 26、`tools/review_integration_selftest.py` 6 / 6。

**补丁方式**：逐行精确替换（改哪行动哪行），**不要整篇重写 Python 文件**——某些写入路径（包括直接调用
`edit` 工具的编辑器集成）会触发格式化器把全文重排，几百行无意义 diff 会把下次 vendor 的真正改动埋掉
（本项目踩过多次：`qaasr.py` / `selfcheck.py`；3.2.0 收编时的 `gates.py` / `reviewkit.py` /
`reviewpacket.py` / `studio.py` / `silhouette_qa.py` / `audio_offset.py` / `refscan.py`；3.8.0 收编时
`gates.py` / `ctxbudget.py` / `refindex.py` / `neglib.py`；3.9.3 收编时 `selfcheck.py` 又被整篇重排一次，
4.1.0 收编时 `tools/asset_license.py` 又被 `edit` 重排一次，均已用 `git merge-file`/逐行替换重建）。
**写入后必须用 `git diff --no-index --numstat` 对照上游，行数暴涨就是被格式化了。**

**行尾**：上游 git blob 是 LF，但 Windows 工作区在 `core.autocrlf=true` 时会 checkout 成 CRLF；复制后必须
统一转 LF（`\r\n` → `\n`），否则 `git diff` 会把整文件算成改动，把真实差异埋掉（3.6.0 收编时实测有 7 个
CRLF 文件需要归一；3.8.0 / 3.9.3 / 4.1.0 用 `git archive` 取出，全部是 LF）。
Python 补丁建议用 `str.replace` 脚本落盘（`newline=""`、UTF-8 无 BOM），改完用
`git diff --no-index --numstat --ignore-cr-at-eol <上游文件> <收编文件>` 核对：每个文件的差值应该等于
上面清单里点名的行数。

本仓库收编 4.1.0 时实测：Windows 11、Python 3.12.16、ffmpeg 9.1 full build、numpy 2.5.5、Pillow 13.0.0，
`selfcheck` **PASS 139 / FAIL 0 / SKIP 2**（横竖两个 profile 的金帧字节比对因本机 numpy 2.5.5 与基线
2.5.4 的指纹不同而 SKIP，未重录基线；第 51/54/55/76/102/106/107/108 条与第 139–141 条的新能力回归照常执行）；
`footage_selftest` 19/19、`matchstyle_selftest` 5/5、`scenes_hybrid_selftest` 6/6、`filmcheck` 0 error / 2 warning、
`refindex --check` 0 error / 3 warn（28 篇）、`neglib --selftest` 26/26；模块自测 filmkit 20/20、editlist 57/57、
footagekit 29/29、qaasr 19/19、qa_frames 25/25；上游仓库级回归 changekit 5/5、platform_delivery 27/27、
reviewloop 26/26、review_integration 6/6。`requirements.txt` 的 Pillow 上界是 `<14`，13.x 已在实测范围内。
