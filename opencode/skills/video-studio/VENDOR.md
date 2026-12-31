# Vendored from `dsh-video-studio-skill`

本技能从上游仓库收编，脚本主体保持原样；只有与 OpenCode 集成、以及 `schemas/` `tools/` 的目录位置有关的改动。

| 项 | 值 |
| --- | --- |
| 上游 | <https://github.com/znlgis/dsh-video-studio-skill> |
| 版本 | 4.8.1（tag `v4.8.1`，commit `999a6ad8c702cdad544ffc05e180b1a651d8aff8`，上游发布 2026-12-30） |
| 收编日期 | 2026-12-31（上一版 4.1.0，2026-12-20） |
| 上游许可 | MIT（见 `LICENSE`；三方致谢见 `THIRD_PARTY_NOTICES.md`；两文件自上一版起未变，本仓库对后者的改写原样保留） |

> 上一版 4.1.0 → 4.8.1 的一轮收编带来 12 个新脚本、5 篇新 reference、2 份新 schema（新增项见下节）。
> 上一版及更早的特性（审片回执闭环 `reviewloop.py` / `evidencepack.py`、平台交付规格 G17
> `platformcheck.py`、受控修改实验 `changekit.py`）仍在树内。

## 收编了什么

- `skills/video-studio/` 全量：`SKILL.md`、`references/`（33 篇）、`scripts/`（75 个）、`assets/`（18 个文件）、`requirements.txt`
- 上游包根的 `schemas/*.json` → 本技能 `schemas/`（`design` / `film` / `footage` / `proposal` / `review` / `series` / `series-style` 七份）
- 上游包根的运行期工具 → 本技能 `tools/`（10 个，未增减）：`estimate.py`、`golden_frames.py`、`silhouette_qa.py`、
  `audio_similarity.py`、`audio_offset.py`、`asset_license.py`、`refscan.py`、`footage_selftest.py`、
  `matchstyle_selftest.py`、`scenes_hybrid_selftest.py`
- 上游包根的 `LICENSE` 与 `THIRD_PARTY_NOTICES.md` → 本技能根
- 合计 148 个文件 = 根 5（`LICENSE` `SKILL.md` `THIRD_PARTY_NOTICES.md` `VENDOR.md` `requirements.txt`）
  + `scripts/` 75 + `references/` 33 + `schemas/` 7 + `assets/` 18 + `tools/` 10

上一版 4.1.0 → 4.8.1 的主要变化（重放补丁时按这些判断哪些是上游行为）：

- **新增 12 个脚本**：`tts_local.py`（可选本地 TTS 后端与配音时长适配，edge 仍是默认）、`sourcelint.py`（源级
  确定性扫描 + 字体/许可体检）、`series.py`（合集/系列生产）、`scriptjudge.py`（生成前剧本四维评审）、
  `refbreak.py`（参考片逆向取证）、`publishkit.py`（本地发布物料）、`overrides.py`（人工覆盖层
  `work/overrides.json`）、`factcheck.py`（事实核查与 facts 签核）、`degradations.py`（降级账本
  `work/degradations.json`）、`checkcache.py`（昂贵检查结果缓存）、`changecheck.py`（声明式变更校验
  G18，advisory）、`callledger.py`（外部调用纪律）。
- **新增 5 篇 reference**：`narration-anchors.md`、`reference-remake.md`、`script-judge.md`、`series.md`、
  `sourcelint.md`。
- **新增 2 份 schema**：`series.schema.json`、`series-style.schema.json`。
- `tools/` 10 个文件名未变，其中 6 个上游有更新。

## 没搬什么

- 插件壳：`index.js`、`cordis.patch.yml`、`providers/`、`locale/`、`icon.svg`、`package.json`、
  `marketplace-entry.json`、`README*.md`（OpenCode 没有对应机制）。`SKILL.md` 里的
  「插件配置（apply(ctx, config)）」一节也一并删掉，因为本收编版没有加载期配置注入；
  路由执行侧改用 `--routing` / `LLM_ROUTING_JSON` / `assets/llm-routing.example.json`。
- DSH 原生入口：`providers/native-entry.js`、`tools/native_entry_selftest.mjs`、
  `tools/native_entry_host_check.mjs`、`references/native-entry.md`。它注册 DSH 的 Host 工具
  （`video_status` / `video_next` / `video_evidence` / `video_preview` / `video_experiment`）与斜杠命令，
  读 `DSH_*` 环境变量；OpenCode 没有这套 Host services，本收编版不提供插件壳也不分发该参考页，
  `SKILL.md` 目录表不列 `native-entry.md`，`change-experiment.md` 只保留 CLI 用法。
- 仓库 / CI 专用：`tools/ci_check.py`、`tools/ci_dirty_stat.py`、`tools/clean_work.py`、`tools/drift_check.py`、
  `tools/selftest_noscipy.py`、`tools/plugin_entry_check.mjs`、`tools/host_contract_check.mjs`、
  `tools/reviewloop_selftest.py`、`tools/review_integration_selftest.py`、`tools/changekit_selftest.py`、
  `tools/platform_delivery_selftest.py`、`tools/compat_report.mjs`、`tools/diagnose*.mjs`（含 `native_entry_*.mjs`）、
  `.github/`、`docs/`、`pyproject.toml`（`clean_work.py` 是上游面向用户的 `work/` 清理工具，本收编版
  `SKILL.md` / `references/` 都未引用它，不随技能分发）
- 上游仓库级证伪工具：`tools/fault_inject.py` 与上游 `tools/` 的其余部分（上游 `tools/` 是 59 个文件的树，
  含 `tools/mutants/`；本收编版只取上面 10 个运行期工具）。它们是仓库维护者的故障注入/证伪夹具，
  目标清单指向只有 `ci_check.py`（不分发）才有的检查项。
- `references/evals.md`：上游仓库维护者用的评测索引，链的 `docs/EVAL.md` 不随包分发，页内也只点名未分发的
  仓库工具；因此不收编，`SKILL.md` 目录表也不列它（否则 `refindex.py --check` 报 `bad_link`）。
- 4.0.0 上游已移除的审片工作台（`clients/workbench-*.js`、工作台相关 `tools/*selftest.mjs`、
  `references/workbench.md`）本来就不在收编范围
- 证伪矩阵：`tools/falsify.py`、`tools/mutants/`、`docs/falsify.md`。它是上游仓库的维护工具：
  目标清单包含只有 `ci_check.py`（本收编版不分发）才有的检查项，报告与锁文件还写在包根 `work/` 下；
  本收编版以 `selfcheck` 作为唯一可用性判据，所以不把它放进技能目录。
- 只被 `ci_check.py` 使用的回归夹具：`assets/footage/regression/`（上一版起未变；本收编版没有任何
  代码读它，`THIRD_PARTY_NOTICES.md` §4 已改写为「上游随包、本收编版未分发」）

## 与上游的差异（重新 vendor 时按这份清单重放）

1. **目录布局**：上游是「包根 `tools/` + `schemas/`，技能在 `<包根>/skills/video-studio/`」，本仓库把两者
   **挪进了技能目录**。受影响的路径计算（「向上三级」→「向上一级」）落在 `scripts/selfcheck.py`、
   `scripts/qaasr.py`、`scripts/reviewloop.py::_schema_path`、`scripts/callledger.py::_load_asset_license`、
   `scripts/refbreak.py`、`scripts/intake.py`，以及 10 个 `tools/*.py`；具体形态：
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
   - `scripts/evidencepack.py`：`build_hint` 里的 `skills/video-studio/scripts/evidencepack.py`
     → `<SKILL_DIR>/scripts/evidencepack.py`
   - `scripts/reviewloop.py`：`rel_script = "skills/video-studio/scripts"` → `"<SKILL_DIR>/scripts"`
     （`status()` 的 `next.command` 统一输出 `<SKILL_DIR>` 形式）
   - `scripts/refbreak.py`、`scripts/intake.py`：命令与提示里的 `skills/video-studio/...` /
     `tools/...` 统一改成 `<SKILL_DIR>/...`
2. **提问工具**：`ask_user_question` → OpenCode `question`（`SKILL.md`、`scripts/intake.py`、`references/proposal.md`）。
3. **看图工具**：`read_image` → `read`（OpenCode 的 `read` 直接返回图片；命中 `SKILL.md`、`references/frame-qa.md`、
   `pipeline.md`、`quality-gates.md`、`assets/llm-prefix.md`）。
4. **设计台账默认路径**：`~/.dsh/video-studio/design-ledger.json` → `~/.config/opencode/video-studio/design-ledger.json`
   （`scripts/propose.py`、`scripts/neglib.py`、`SKILL.md`、`references/proposal.md`；`VIDEO_STUDIO_LEDGER`
   环境变量与 `--no-ledger` / `--show-ledger` 行为不变）。
5. **路径占位符**：`<REPO>` 全部改成 `<SKILL_DIR>`；`<SKILL_DIR>` 的定义改成 OpenCode 的全局技能目录
   （`$env:USERPROFILE\.config\opencode\skills\video-studio`），并把「`tools/`/`schemas/` 在 `<REPO>` 下」那句改写成
   「两者都在 `<SKILL_DIR>` 下」。
   - **不要无脑全文替换**：`references/script-index.md` 里原本是「`<SKILL_DIR>` = resourceBase；`<REPO>` = 包根」，
     替换后会变成「`<SKILL_DIR>` = …；`<SKILL_DIR>` = 包根」这种自相矛盾的句子，必须按语义重写。
   - 散文/代码注释里的 `skills/video-studio/scripts/x.py:12` 这类**行号引用保留不动**：它仍是真实路径的后缀，
     且重写一遍只会在下次 vendor 时制造无意义 diff。`references/scene-grammar.md` 的对应引用已改成函数名
     `t_scene_types_single_truth`，避免下次再漂。
   - 可执行命令与工具 docstring 里的 `python tools/...` 统一改成 `python <SKILL_DIR>/tools/...`；
     `python skills/video-studio/...` 改成 `python <SKILL_DIR>/...`；依赖安装命令改成 `<SKILL_DIR>/requirements.txt`。
   - 工具的用户可见错误提示里指向样例的路径也改成 `<SKILL_DIR>/...`（`tools/estimate.py` 的
     `skills/video-studio/assets/film.json` → `<SKILL_DIR>/assets/film.json`）。
   - `references/review-loop.md` / `change-experiment.md` 的适用路径同样改成 `<SKILL_DIR>/...`，
     `review-loop.md` 的代码示例注释改为 `# <SKILL_DIR>/scripts/...`。
6. **`ci_check` / `falsify` 引用**：删掉「仓库级体检」一节与散落的 `tools/ci_check.py` 提法，改成 selfcheck 是
   唯一可用性判据（`SKILL.md`、`references/audio-variation.md`、`quality-gates.md`、`machine-facts.md`、
   `scene-grammar.md`、`script-index.md`、`final-review.md`、`review-loop.md`、`requirements.txt`、
   `schemas/film.schema.json`、`THIRD_PARTY_NOTICES.md`，以及 `scripts/selfcheck.py` / `gates.py` /
   `reviewkit.py` / `reviewpacket.py` / `silhouette_qa.py` 的注释）。
   `scripts/refindex.py` 里 `tools/drift_check.py` 的提法同步改成「文档体检类脚本」，避免指向未分发的仓库工具。
   凡是保留下来点名仓库工具的句子（`SKILL.md` 的续集/复核说明、`references/review-loop.md` 的回归工具段、
   `scripts/selfcheck.py` 的 `--case` 说明），一律标「上游仓库工具，本收编版不分发」。
7. **插件专用文字**：`SKILL.md` 的「插件配置」整节及 `config.routing` 提法删除；`tools/` 与 `schemas/` 归入
   `<SKILL_DIR>` 的说明照旧。DSH 专属内容：`references/native-entry.md` 不分发、`SKILL.md` 目录表不列它；
   `references/change-experiment.md` 的 `video_experiment` Host 工具段改成 CLI 口径；
   `references/review-loop.md` 的 DSH/native 字样改成「只读入口」/ OpenCode 口径；
   `scripts/llmroute.py`、`ctxbudget.py`、`filmkit.py`、`evidencepack.py`、`reviewloop.py`、`render.py`、
   `factcheck.py` 的宿主措辞改成 OpenCode；`assets/llm-routing.example.json` 的三档实现改为本仓库唯一允许的
   `deepseek-flash` 及其 `#low` / `#high` / `#max` thinking 变体、`credentialRef` 改为
   `opencode.provider.deepseek`（上游新增的 `capabilities` 声明保留）；`assets/llm-prefix.md` 的
   「DSH 的凭证管理」改成 OpenCode 的环境变量/宿主配置；`assets/web/film.js` 与 `index.html` 的 DSH 标题改掉。
   **保留**上游归因串 `dsh-montagex` / `dsh-lovideo` / `dsh-metaontic-video` / `dshfaketool*`（它们是引用来源，
   不是宿主文案）。
8. **`studio.py`**：上游 3.5.0 已删除该 127 行门面；本收编版同步删除，所有入口指向 `make.py` 或原脚本。
9. **`audio_offset.py` 模块 docstring 补符号约定**：上游把「正值 = 音频晚」写在 `measure()` 的 docstring 里，
   但 selfcheck 第 106 条检查的是模块 `__doc__`，上游自身会 FAIL；收编时把同一句话补进模块 docstring（保留）。
10. **`references/scene-grammar.md`**：剪影门禁写成 `G13` 的地方改成 `S13`（账本 G13 是版式文字冲突）。
11. **`THIRD_PARTY_NOTICES.md` §4**：上游把 `assets/footage/regression/contact-sheet.jpg` 当作随包文件说明；
    本收编版没有搬这个目录，§4 已改写为「上游随包、本收编版未分发」（两文件自上一版起未变，改写原样保留）。
12. **文档内硬编码计数对齐实测值**：`selfcheck` 150 条、`scripts/` 75 个、`references/` 33 篇、`schemas/` 7 份、
    `tools/` 10 个、`assets/` 18 个文件；`footage_selftest` 25 条；`filmcheck assets/film.json` 为 0 error / 2 warning
    （`big` 与 `sub` 相同的演示夹具，不是回归）；`refindex.py --check` 为 0 error / 2 warn（`pitfalls.md` /
    `scene-authoring.md` 首段是小标题，warn 不阻断）。`tools/asset_license.py` 生成的授权台账页脚路径指向
    `<SKILL_DIR>/tools/asset_license.py`。
13. **`reviewloop._schema_path()`**：`_HERE/../../../schemas` → `_HERE/../schemas`。不改就在这里静默降级——
    schema 校验变成 `available:false`（没有报错，只是从此没查）。
14. **`callledger._load_asset_license()`**：`here, os.pardir×3, "tools"` → `here, os.pardir, "tools"`，
    并把 docstring 的「仓库内」改成「技能内」。
15. **仓库级测试工具不分发**：`scripts/selfcheck.py` 第 150 条改为断言 `select_cases` / `--case` 选项存在
    （不再断言 `tools/fault_inject.py` 存在），用例总数仍是 150；`references/script-judge.md` 的 §6/§7 相应改写
    （行为评测答案键 `docs/EVAL.md` 与上游仓库评测工具都不随本收编版分发）。
16. **不在索引表**：`references/evals.md`、`references/native-entry.md` 不进 `SKILL.md` 的 reference 目录表，
    也不被任何 reference 链接——否则 `refindex.py --check` 报 `bad_link`。
17. **补摘要行**：`references/pipeline.md`、`script-judge.md`、`series.md` 首段补 ≤60 字摘要行——上游 `> 适用…`
    首行超过 `refindex.SUMMARY_MAX_CHARS`，纯净导出会有 5 条 `summary_too_long`。
18. **残留上游仓库工具提及统一标「不分发」**：`references/series.md` 2 处、`references/sourcelint.md:171`、
    `references/pipeline.md:411`、`schemas/series.schema.json` 的 `$comment`。
19. **`scripts/factcheck.py`**：「DSH Agent」→「OpenCode 的 agent」。
20. **4.8.1 新增文档按既有偏离 1/5/6/7 处理**，实例：`references/audio.md` 838–845、`references/reference-remake.md` §10、
    `references/sourcelint.md` §4、`references/script-index.md` 117–123、`scripts/selfcheck.py` 的 ci_check 注释、
    `scripts/llmroute.py` 的 `index.js` / `ci_check` docstring、`scripts/ctxbudget.py` 的 `index.js` 引用、
    `references/footage.md:423`。
21. **上游自带的计数漂移不追**：`references/frame-qa.md:44` / `:430`、`pipeline.md:284`、`sfx-design.md:234`、
    `machine-facts.md:82` 与实测不符，按上游原样保留（改本地只会制造下一轮 vendor 的无意义 diff）。

## 重新 vendor

从上游目标版本复制（4.8.1 起共 148 个文件），然后重放上面的 1–21 条；改完必须跑：

先核对文件集合：上游 `skills/video-studio/` 的每个文件都要有对应（`assets/footage/regression/`、
`references/native-entry.md`、`references/evals.md` 除外），`tools/` 只取上面 10 个运行期工具，
`schemas/` 取 7 份（含 `series.schema.json`、`series-style.schema.json`）；多出的 `__pycache__/`、`work/`、`out/`
等运行产物必须删掉再提交。**权威差异清单可以由「纯净上游导出 vs 上一份收编快照」的 diff 重新算出**
（`git diff --no-index --numstat`），本文件只记要点与判据。

```powershell
$S = "$env:USERPROFILE\.config\opencode\skills\video-studio"   # 仓库内改完先跑 scripts\sync-config.ps1
# 跨盘符那条只有"技能在 C:、cwd 在 D:"时才暴露，本仓库的常规工作目录在 D:，所以这条务必就在 D: 下跑
cd D:\self\code\my-opencode-deepseek-config
python "$S\scripts\selfcheck.py"                    # PASS 148 / FAIL 0 / SKIP 2（150 例；SKIP 是本机 numpy 与基线指纹不同，SKIP != 通过）
python "$S\scripts\refindex.py" --check             # 0 error / 2 warn / 33 篇（pitfalls / scene-authoring 首段是小标题）
python "$S\scripts\filmcheck.py" "$S\assets\film.json"   # 0 error / 2 warning（big/sub 相同是有意演示）
python "$S\scripts\neglib.py" --selftest            # 26 / 26
python "$S\tools\footage_selftest.py"               # 25 / 25（素材线 F1–F9，离线）
python "$S\tools\matchstyle_selftest.py"            # 5 / 5（hybrid 风格对齐 + 黑边回填）
python "$S\tools\scenes_hybrid_selftest.py"         # 6 / 6（形态 3 模板帧纯度）
python "$S\scripts\llmroute.py" --print-routing     # fast=deepseek-flash#low, balanced=deepseek-flash#high, quality=deepseek-flash#max
python "$S\scripts\llmroute.py" --budget            # SKILL.md 4037 tok（正文 3813 + frontmatter 224）、稳定前缀 1007 tok、contracts 1020、固定小计 6064
python -m compileall -q "$S\scripts" "$S\tools"     # 退出码 0；跑完删净 __pycache__
```

模块自测（单独跑一遍便于定位失败项）：

```powershell
python "$S\scripts\filmkit.py" --selftest           # 24 / 24
python "$S\scripts\editlist.py" --selftest          # 57 / 57
python "$S\scripts\qaasr.py" --selftest             # 21（不加载 ASR 模型）
python "$S\scripts\qa_frames.py" --selftest         # 28（合成语料）
python "$S\scripts\qavmaf.py" --selftest            # 14
python "$S\scripts\sublint.py" --selftest           # 18
python "$S\scripts\voicekit.py" --selftest          # 6
python "$S\scripts\sourcelint.py" --selftest        # 10 / 10
python "$S\scripts\scriptjudge.py" --selftest       # 17
python "$S\scripts\changecheck.py" --selftest       # 8
python "$S\scripts\musicgen.py" --selftest          # 27
python "$S\scripts\sfxkit.py" --selftest            # 17
```

上游仓库级回归（`tools/*_selftest.py`、`tools/fault_inject.py`、`falsify`、`ci_check` 等）不随技能分发；
需要复核时按同构目录临时复制到出口再跑，跑完删掉，不进提交。

**残留闸门**（在技能目录内 grep，`VENDOR.md` 自身除外）：

- `ci_check|falsify|ask_user_question|read_image|<REPO>|docs/EVAL|native-entry|evals.md` —— 只应剩标注
  「本收编版不分发」的说明行（当前 10 行）；出现未标注的提法就是漏改。
- `"..", "..", ".."`、连续三次 `os.pardir`、`.dsh` —— 0 命中。
- `DSH`（区分大小写）—— 归因串 `dsh-*` 是小写不计；2026-12-31 复核 0 命中
  （`references/review-loop.md:65` 的「DSH 的 subagent 工具」已按第 7 条改成「OpenCode 的 subagent 工具」）。

**补丁方式**：逐行精确替换（改哪行动哪行），**不要整篇重写 Python 文件**——某些写入路径（包括直接调用
`edit` 工具的编辑器集成）会触发格式化器把全文重排，几百行无意义 diff 会把下次 vendor 的真正改动埋掉
（本项目踩过多次：`qaasr.py` / `selfcheck.py`；3.2.0 收编时的 `gates.py` / `reviewkit.py` /
`reviewpacket.py` / `studio.py` / `silhouette_qa.py` / `audio_offset.py` / `refscan.py`；3.8.0 收编时
`gates.py` / `ctxbudget.py` / `refindex.py` / `neglib.py`；3.9.3 收编时 `selfcheck.py` 又被整篇重排一次，
4.1.0 收编时 `tools/asset_license.py` 又被 `edit` 重排一次，均已用 `git merge-file`/逐行替换重建）。
**写入后必须用 `git diff --no-index --numstat` 对照上游，行数暴涨就是被格式化了。**

**行尾**：上游 git blob 是 LF，但 Windows 工作区在 `core.autocrlf=true` 时会 checkout 成 CRLF；复制后必须
统一转 LF（`\r\n` → `\n`），否则 `git diff` 会把整文件算成改动，把真实差异埋掉（3.6.0 收编时实测有 7 个
CRLF 文件需要归一；3.8.0 / 3.9.3 / 4.1.0 / 4.8.1 用 `git archive` 取出，全部是 LF）。
Python 补丁建议用 `str.replace` 脚本落盘（`newline=""`、UTF-8 无 BOM），改完用
`git diff --no-index --numstat --ignore-cr-at-eol <上游文件> <收编文件>` 核对：每个文件的差值应该等于
上面清单里点名的行数。

本仓库收编 4.8.1 时实测（2026-12-31）：`selfcheck` **PASS 148 / FAIL 0 / SKIP 2**（150 例，两例因本机 numpy
与金帧基线指纹不同 SKIP，未重录基线；第 51/54/55/76/102/106/107/108 条照常执行）；
`refindex --check` 0 error / 2 warn（33 篇）、`filmcheck assets/film.json` 0 error / 2 warning、
`neglib --selftest` 26/26、`tools/footage_selftest.py` 25/25、`matchstyle_selftest.py` 5/5、
`scenes_hybrid_selftest.py` 6/6；模块自测 filmkit 24/24、editlist 57/57、footagekit 29、qaasr 21、
qa_frames 28、qavmaf 14、sublint 18、voicekit 6、sourcelint 10/10、scriptjudge 17、changecheck 8、
musicgen 27、sfxkit 17；`llmroute --print-routing` 三档为 `deepseek-flash#low` / `#high` / `#max`，
`--budget` 为 SKILL.md 4037 tok（正文 3813 + frontmatter 224）、稳定前缀 1007 tok、contracts 1020、固定小计 6064。
`requirements.txt` 的 Pillow 上界是 `<14`，13.x 已在实测范围内。
