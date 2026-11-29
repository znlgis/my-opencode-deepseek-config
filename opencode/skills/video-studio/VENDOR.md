# Vendored from `dsh-video-studio-skill`

本技能从上游仓库收编，脚本主体保持原样；只有与 OpenCode 集成、以及 `schemas/` `tools/` 的目录位置有关的改动。

| 项 | 值 |
| --- | --- |
| 上游 | <https://github.com/znlgis/dsh-video-studio-skill> |
| 版本 | 3.2.0（`package.json` / `CHANGELOG.md`，commit `f2d5701`，2026-11-28） |
| 收编日期 | 2026-11-29（上一版 2.7.3，2026-11-23） |
| 上游许可 | MIT（见 `LICENSE`；三方致谢见 `THIRD_PARTY_NOTICES.md`） |

## 收编了什么

- `skills/video-studio/` 全量：`SKILL.md`、`references/`（25 篇）、`scripts/`（38 个）、`assets/`、`requirements.txt`
- 上游包根的 `schemas/*.json` → 本技能 `schemas/`（`design` / `film` / `footage` / `proposal` 四份）
- 上游包根的运行期工具 → 本技能 `tools/`（10 个）：`estimate.py`、`golden_frames.py`、`silhouette_qa.py`、
  `audio_similarity.py`、`audio_offset.py`、`asset_license.py`、`refscan.py`、`footage_selftest.py`、
  `matchstyle_selftest.py`、`scenes_hybrid_selftest.py`

2.7.3 → 3.2.0 的主要变化（重放补丁时按这些判断哪些是上游行为）：

- **2.8.0 独立终检**：`reviewkit.py`（每镜 enter/settle 验收帧）、`reviewpacket.py`（七组 22 条评审包）、
  `reviewbrief.py`、`--stage review`、门禁 `R1`、`references/aesthetic-rules.md`、
  `tools/audio_offset.py`（音轨偏移实测，正值 = 音频晚）。
- **2.9.0 卡点**：`beatgrid.py`（纯 numpy BPM 网格）、`--stage beats`、`beat:`/`bar:` cue 锚点、
  门禁 `G14`、`references/beat-sync.md`、`tools/refscan.py`（参考片逆向三列表）。
- **2.10.0 交接**：`shotcards.py`（10 张镜头卡）、`editlist.py` + `--stage editlist`、
  `jianying.py` + `--stage jianying`（缺 `pyJianYingDraft` 降级为计划）、`tools/asset_license.py`、
  `references/shot-cards.md`、`export-handoff.md`、`final-review.md`。
- **3.0.0 全面审查**：修 20 处真缺陷（G11 ffmpeg 解析顺序、G13 单跑 qa 恒 skipped、F2/F3 部分检查
  记 pass、content_hash 不含画幅、web 引擎显式 DURATION 被丢弃等）；selfcheck 108 → **110 条**。
- **3.1.x**：strict-gates 口径统一、layout 陈旧闸、process 构图压盖、G13 钳回、节拍网格绑 music.wav、
  终检签核；素材线晚段图层静默消失、CFR、片尾卡压字幕、旁白侧链。selfcheck **110 → 116 条**。
- **3.2.0 素材线实测复审**：日志 cp936 乱码、probe 全缺返回 0、图片源死图（`treatment.motion`）、
  按源 `treatment`、`sources[].clean` 三态、F6 默认音量、`--stage cut,mix` / `--from` / `--no-deep`、
  联系表分页、`estimate --footage`、素材线 `accept`/`explain`。`footage_selftest` **10 → 16 条**。
- `footage.schema.json` 同步扩展（其余三份与 2.7.3 相同）；`selfcheck` 116 条；`studio.py` 现场读 `selfcheck.CASES`，不写死条数。

## 没搬什么

- 插件壳：`index.js`、`cordis.patch.yml`、`locale/`、`icon.svg`、`package.json`、`marketplace-entry.json`、
  `README*.md`（OpenCode 没有对应机制）。`SKILL.md` 里的「插件配置（apply(ctx, config)）」一节也一并删掉，
  因为本收编版没有加载期配置注入。
- 仓库 / CI 专用：`tools/ci_check.py`、`tools/selftest_noscipy.py`、`tools/plugin_entry_check.mjs`、
  `tools/compat_report.mjs`、`tools/diagnose*.mjs`、`.github/`、`docs/`、`pyproject.toml`
- 只被 `ci_check.py` 使用的回归夹具：`assets/footage/regression/`（3 个文件约 190 KB，本收编版没有任何代码读它；
  `THIRD_PARTY_NOTICES.md` §4 已改写为「上游随包、本收编版未分发」）

## 与上游的差异（重新 vendor 时按这份清单重放）

1. **目录布局**：上游是「包根 `tools/` + `schemas/`，技能在 `<包根>/skills/video-studio/`」，本仓库把两者
   **挪进了技能目录**。受影响的路径计算：
   - `tools/estimate.py` ×3：`Path(__file__).resolve().parent.parent / "skills" / "video-studio" / "scripts"`
     → `.parent.parent / "scripts"`（`parent.parent` 已经是技能根）
   - `tools/audio_similarity.py`：`HERE.parent / "skills" / "video-studio" / "scripts"` → `HERE.parent / "scripts"`
   - `tools/golden_frames.py`、`tools/silhouette_qa.py`：`SKILL = os.path.join(ROOT, "skills", "video-studio")`
     → `SKILL = ROOT`（`ROOT = dirname(HERE)` 即技能根）
   - `tools/footage_selftest.py`、`tools/matchstyle_selftest.py`：`SCRIPTS = ROOT / "skills" / "video-studio" / "scripts"`
     → `ROOT / "scripts"`；`matchstyle_selftest.py` 里的 `ROOT / "skills" / "video-studio" / "assets"` 同改为 `ROOT / "assets"`
   - `tools/scenes_hybrid_selftest.py`：`SK = os.path.join(ROOT, "skills", "video-studio")` → `SK = ROOT`
   - `tools/audio_offset.py`（3.x 新增）：`os.path.join(here, "..", "skills", "video-studio", "scripts")`
     → `os.path.join(here, "..", "scripts")`
   - `tools/refscan.py`（3.x 新增）：`TOOLS / ".." / "skills" / "video-studio" / "scripts"` → `TOOLS / ".." / "scripts"`
   - `scripts/qaasr.py`：`os.path.join(HERE, "..", "..", "assets", "models", name)` → `os.path.join(HERE, "..", "assets", "models", name)`
     （上游注释写的 `<repo>/skills/video-studio/assets/models`，实际解析到了 `skills/assets`；挪进技能目录后正好对齐）
   - `scripts/selfcheck.py`：
     - 4 处 `root = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))` → `os.path.dirname(HERE)`
     - 2 处 `os.path.join(root, "skills", "video-studio", "assets", …)` → `os.path.join(root, "assets", …)`
     - 1 处 `skill = os.path.join(root, "skills", "video-studio")` → `skill = root`
     - 第 54 条（场景类型单真值）的 schema 路径：上游 3.x 是 `HERE/../../../schemas/film.schema.json`
       （= `<包根>/schemas`，3.0.0 起四处缺一即 FAIL）；收编后 schemas 在技能目录，改成
       `HERE/../schemas/film.schema.json`，并保留「四处缺一即 FAIL」的断言。
     - 第 102 条（schema required）的 `here/../../../schemas/design.schema.json` → `here/../schemas/design.schema.json`
     - 第 106 条（验收帧/音轨偏移）的 `_tools = HERE/../../tools` → `HERE/../tools`
     - 第 107 条（卡点/refscan）、第 108 条（镜头卡/asset_license）的 `root = HERE/../../..` → `HERE/..`
     - 第 22 条（web 页面契约）的回显用 `os.path.relpath(web, os.getcwd())`；技能装在 `C:`、
       工作目录在 `D:` 时抛 `ValueError: path is on mount 'C:', start on mount 'D:'`，整条检查判 FAIL。
       已加退化分支，跨盘符改用绝对路径（上游 2.0.0 修过、2.7.1 / 2.7.3 / 3.2.0 都回退了；这条只在跨盘符下暴露）。
     - 以上 selfcheck 的几处**漏改会静默 skip 或静默降级**（金帧/剪影/单真值/新工具门禁变成"永远没查"），
       所以改完不能只看 exit code，必须确认 `PASS 116 / FAIL 0 / SKIP 0`，并抽查第 51/54/55/76/102/106/107/108 条的详情行。
2. **提问工具**：`ask_user_question` → OpenCode `question`（`SKILL.md`、`scripts/intake.py`、`references/proposal.md`）。
3. **看图工具**：`read_image` → `read`（OpenCode 的 `read` 直接返回图片；命中 `SKILL.md` 与 `references/frame-qa.md`、
   `pipeline.md`、`quality-gates.md`）。
4. **设计台账默认路径**：`~/.dsh/video-studio/design-ledger.json` → `~/.config/opencode/video-studio/design-ledger.json`
   （`scripts/propose.py`、`SKILL.md`、`references/proposal.md`；`VIDEO_STUDIO_LEDGER` 环境变量与 `--no-ledger` / `--show-ledger` 行为不变）。
5. **路径占位符**：`<REPO>` 全部改成 `<SKILL_DIR>`；`<SKILL_DIR>` 的定义改成 OpenCode 的全局技能目录
   （`$env:USERPROFILE\.config\opencode\skills\video-studio`），并把「`tools/`/`schemas/` 在 `<REPO>` 下」那句改写成
   「两者都在 `<SKILL_DIR>` 下」。
   - **不要无脑全文替换**：`references/script-index.md` 里原本是「`<SKILL_DIR>` = resourceBase；`<REPO>` = 包根」，
     替换后会变成「`<SKILL_DIR>` = …；`<SKILL_DIR>` = 包根」这种自相矛盾的句子，必须按语义重写。
   - 散文/代码注释里的 `skills/video-studio/scripts/x.py:12` 这类**行号引用保留不动**：它仍是真实路径的后缀，
     且重写一遍只会在下次 vendor 时制造无意义 diff。`references/scene-grammar.md` 第 54 条的行号已改成函数名
     `t_scene_types_single_truth`，避免下次再漂。
   - 3.x 新增文档里的可执行命令（`export-handoff.md`、`beat-sync.md`）也要把 `python tools/...` 改成
     `python <SKILL_DIR>/tools/...`；表格里的工具路径同样按 `<SKILL_DIR>/tools/...` 写。
6. **`ci_check` 引用**：删掉「仓库级体检」一节与散落的 `tools/ci_check.py` 提法，改成 selfcheck 是唯一可用性判据
   （`SKILL.md`、`references/audio-variation.md`、`quality-gates.md`、`machine-facts.md`、`scene-grammar.md`、
   `script-index.md`、`final-review.md`、`requirements.txt`、`scripts/selfcheck.py` / `gates.py` / `reviewkit.py` /
   `reviewpacket.py` / `tools/silhouette_qa.py` 的注释）。
7. **文档里的总数与门禁编号**：上游 3.2.0 文档已把 selfcheck 更新到 116 条、脚本 38 个，但仍有几处漂移，收编时一并修：
   - `references/script-index.md` 的 selfcheck 行只列到第 97 条 → 补 98–116（G13 纯函数 / 场景文字采集 /
     章节卡与要点列表不重叠 / 局部 stage 保留交付账本 / schema required 对齐 / voice mode=wav / persona 移除 /
     SAFE 钳回 / 验收帧与音轨偏移 / 卡点与动效 / 镜头卡与交接 / render stage 完整性 / ffmpeg 优先级 /
     画面字段陈旧闸 / 节拍网格指纹 / strict-gates 在 pil 下可过 / process 不压盖 / G15 + 终检签核 /
     评审任务单与手挑静帧）。
   - `references/script-index.md` 把 `footage.py` 写成 10 个 stage、F1–F8 → 改为 12 个 stage（含 accept/explain）、F1–F9。
   - `references/scene-grammar.md` 把剪影门禁写成「G13 的覆盖范围」→ 改为 `S13`（账本 G13 是版式文字冲突）。
8. **文档里的可执行命令**：
   - `SKILL.md` 的 `estimate.py` 示例、`footage_selftest.py`、`audio_similarity.py`、`references/footage.md`、
     `audio.md`、`audio-variation.md`、`machine-facts.md`、`pipeline.md` 里的 `tools/` 路径统一改成 `<SKILL_DIR>/tools/…`。
   - `references/audio.md`、`audio-variation.md`、`SKILL.md` 里 `tools/` 命令后面的「（在包根执行）」全部删掉——收编后没有"包根"。
   - `SKILL.md` 的依赖安装命令 `pip install -r skills/video-studio/requirements.txt` → `<SKILL_DIR>/requirements.txt`。
9. **`studio.py` 的计数**：3.2.0 的 `scripts/` 实为 38 个，上游文件头仍写 31 → 改成 38（两处）；
    `studio.py` 速查里的 render stage 数仍写 14 → 改成 17（3.x 的 `render.py` 实际 17 个 stage）。
10. **`audio_offset.py` 模块 docstring 补符号约定**：上游把「正值 = 音频晚」写在 `measure()` 的 docstring 里，
    但 selfcheck 第 106 条检查的是模块 `__doc__`，上游自身会 FAIL；收编时把同一句话补进模块 docstring。
11. **`THIRD_PARTY_NOTICES.md` §4**：上游把 `assets/footage/regression/contact-sheet.jpg` 当作随包文件说明；
    本收编版没有搬这个目录，§4 已改写为「上游随包、本收编版未分发」，避免声称分发不存在的内容。

## 重新 vendor

从上游目标版本复制，然后重放上面的 1–11 条；改完必须跑：

```powershell
$S = "$env:USERPROFILE\.config\opencode\skills\video-studio"   # 仓库内改完先跑 scripts\sync-config.ps1
# 跨盘符那条只有"技能在 C:、cwd 在 D:"时才暴露，本仓库的常规工作目录在 D:，所以这条务必就在 D: 下跑
cd D:\self\code\my-opencode-deepseek-config
python "$S\scripts\selfcheck.py"                    # PASS 116 / FAIL 0 / SKIP 0
python "$S\tools\footage_selftest.py"               # 16 / 16（素材线 F1–F9，离线约 40 秒）
python "$S\tools\matchstyle_selftest.py"            # 5 / 5（hybrid 风格对齐 + 黑边回填）
python "$S\tools\scenes_hybrid_selftest.py"         # 6 / 6（形态 3 模板帧纯度）
python "$S\scripts\filmcheck.py" "$S\assets\film.json"   # 0 error / 0 warning
```

**补丁方式**：逐行精确替换（改哪行动哪行），**不要整篇重写 Python 文件**——某些写入路径（包括直接调用
`edit` 工具的编辑器集成）会触发格式化器把全文重排，几百行无意义 diff 会把下次 vendor 的真正改动埋掉
（本项目踩过三次：`qaasr.py` / `selfcheck.py`，以及 3.2.0 收编时的 `gates.py` / `reviewkit.py` /
`reviewpacket.py` / `studio.py` / `silhouette_qa.py` / `audio_offset.py` / `refscan.py`）。
Python 补丁建议用 `str.replace` 脚本落盘（`newline=""`、UTF-8 无 BOM），改完用
`git diff --no-index --numstat --ignore-cr-at-eol <上游文件> <收编文件>` 核对：每个文件的差值应该等于
上面清单里点名的行数。

本仓库收编 3.2.0 时实测：Windows 11、Python 3.12.16、ffmpeg 9.1 full build、numpy 2.5.4、Pillow 13.0.0，
`selfcheck` **PASS 116 / FAIL 0 / SKIP 0**（含横竖两个 profile 的金帧像素比对、第 51/54/55/76/102/106/107/108 条）。
`requirements.txt` 的 Pillow 上界是 `<14`，13.x 已在实测范围内。
