# 视频合集（系列）生产（series.py）

> 合集/系列层：一次确认风格锚点，逐集派生，跑 S1–S5 系列门禁。

> 适用：`skills/video-studio/scripts/series.py`（合集/系列层），系列契约 `schemas/series.schema.json` / `schemas/series-style.schema.json`（上游仓库级自检 `tools/series_selftest.py` 不随本收编版分发）。
> 定位：单集管线（`propose.py` / `render.py` / `gates.py`）保持原样；合集只多一层“**一次确认系列风格锚点 → 每集派生 → 系列门禁 S1–S5 → 系列评审包 → 系列发布物料**”。
> P1-9 起支持**混合产线合集**：`episodes[].mode` = `draw`（默认，零素材自绘）/ `footage`（素材剪辑）/ `hybrid`（素材打底 + overlay.json 叠加）。素材线 / hybrid 集不派生视觉 design，系列锚点只锁声音/节奏/字幕/叠加参数，并复用 F1–F9 门禁（见 §11）。

## 0. 合集是什么、适合谁

同一主题、同一视觉/声音身份的 N 集系列（科普连载、课程分集、连载解说）如果用单集管线逐集做，会出现：配色/字体/声线/配乐各集漂移、下集预告靠手写、集间时长忽长忽短、开场第一句雷同、没有“整套合集”的验收凭据。

合集层的做法：

1. 只在合集级做**一次提案 + 一次确认**：`series.py propose` 出多个锚点候选（每个候选都带**多集并排预览**），用户看 `_compare.png` 后 `confirm --candidate`。
2. `series/style.json` 冻结一份完整 design DSL 作为**风格锚点**（`anchorHash` 绑定 series 的 `level` / `format` / 设计块，改任何一个都会让旧锚点过期）。
3. 每集只写自己的 `episodes/<id>/film.json`（台词与画面数据）；`series.py plan` 从锚点派生 `work/design.json`（id/label/pitch/配乐 seed/版式轮换按集区分）+ `work/series-film.json`（有效剧本：模板注入片头、下集预告、大结局收束）+ `work/proposal.json`（绑定锚点与 override 的已确认提案）。
4. 每集仍由 `render.py` 独立出片（`--stage all --require-proposal`）并产生单集 `work/gates.json` / `out/QC-REPORT.md`；`series.py render` 只做**全量预检 + 逐集隔离调度 + 增量复用**。
5. `series.py verify` 跑 **S1–S5** 系列门禁（风格身份、声音一致、节奏结构、交付规格、观看体验），写 `series/gates.json` + `series/QC-REPORT.md`；`--review` / `--full-qa` 生成系列评审包；`publish` 生成系列发布物料。

### 命令全流程（唯一推荐顺序）

```bash
python series.py new --title "合集标题" --episodes 3 --brief "系列风格要求"
# 编辑 episodes/ep01/film.json …（只写 lines 台词与画面字段；不要写 voice/music/sfx/design 等锚点字段）
python series.py propose --brief "系列风格要求"   # 多集并排候选图 series/proposals/rev1/_compare.png
python series.py confirm --candidate A            # 确认并冻结 series/style.json
python series.py plan                             # 派生每集 design / 有效剧本 / proposal
python series.py render --full                    # 逐集出片；默认快速档，交付档 --full
python series.py verify --strict --full-qa --review  # S1–S5 + 系列评审包 + 写 gates.json / QC-REPORT.md
python series.py receipt                          # 生成 REVIEW.template.md 并显示回执绑定状态（不代替评审）
python series.py publish                          # 系列封面/简介/分集索引/播放顺序
python series.py report                           # 只读交付摘要（照抄 QC 报告数字）
```

`next` 的终态是 `done` 只在「严格全量验收通过 + 发布物料就绪 + `series/review/REVIEW.md` 回执 `complete`」时出现；回执缺失/过期/未填完时 `next` 停在 `review` 并给出 `python series.py receipt`。

任何时候卡住先跑 `python series.py next`（只读：现在到哪一步 + 唯一该跑的命令）；`status` 看全量状态；`report` 看交付摘要。在合集根目录跑 `make.py next` 也会转发到 `series.py next`；`make.py auto` 在合集目录会拒绝并提示改用 `series.py`（合集不是单集工程）。

退出码：`0` 完成 / `2` **需要人**（缺配置、要确认候选、override 不合规、缺剧本、校验失败）/ `1` 执行失败（如预检或渲染有集失败、`publish` 封面失败）。

## 1. 目录结构（合集根）

```text
my-series/
  series.json                    合集清单（集序、格式、档位、模板、QA 阈值、发布配置）
  scenes.py                      （可选）合集统一 scenes.py：全系列共用；各集 scenes.py 若哈希不同 S1/S4 会拦
  episodes/<id>/
    film.json                    本集剧本（唯一内容真源；只写台词与画面字段）
    series-overrides.json        （可选）单集偏离锚点的显式申请（balanced/loose 档白名单）
    scenes.py                    （可选，不建议）与合集根 scenes.py 或内置渲染器不一致时 S1 会拦
    work/
      design.json                plan 从锚点派生的本集设计（不要手改；改则 S1 拦）
      series-film.json           有效剧本（模板注入后的 film；render 用这份）
      proposal.json              plan 写出的已确认提案（绑定 anchorHash / designHash / overrideHash）
      timeline.json / tts/ / sub.srt / gates.json / QC-REPORT.md 等单集产物
      backup/                    锚点/override 变化时 plan 自动备份旧 design.json
  series/
    style.json                   已确认冻结的系列风格锚点（design + anchorHash + confirmedBy…）
    proposal.json                最新一版系列提案（候选、对比图、chosen、确认记录）
    proposals/rev<N>/            每版提案留档（A/…/_sheet.png、_compare.png、proposal.json）
    gates.json                   最近一次 verify 的 S1–S5 机器可读结果
    QC-REPORT.md                 系列验收报告（交付凭据）
    render-report.json           最近一次 render 的预检/逐集/汇总台账
    logs/<id>-render.log         逐集 render 子进程日志
    state.json                   plan / render / verify / publish 的增量状态
    backup/                      旧锚点（style-*.json）与 new --force 备份
    review/                      --review/--full-qa 生成的系列评审包（PACKET.md、packet.json、REVIEW.template.md、frames/、_sheet.png）与独立评审回执 REVIEW.md
  episodes/<id>/out/<id>.mp4     成片；QC 报告在同目录 episodes/<id>/out/QC-REPORT.md
  out/publish/                   系列发布物料（series-publish.json/.md、series-index.md、playlist.json、封面）
```

路径规则：`episodes[].script / work / out / dir / overrides` 允许覆写，但必须是**合集根内相对路径**（绝对路径与 `..` 一律拒绝，`_safe_rel` 校验）。

## 2. series.json 字段（fail-closed）

未知键、类型不符、越界、重复 id/order、路径逃逸全部报错（`validate_series`）；以 `_` 开头的键视为注释放行。

| 字段 | 必填 | 说明 |
|---|---|---|
| `schema` | 是 | 固定整数 `1` |
| `id` | 是 | 合集 id，`^[a-z0-9][a-z0-9._-]{1,63}$`（缺省 `series-<标题+brief 短哈希>`） |
| `title` | 是 | 合集标题（非空） |
| `brief` | 否 | 系列风格/题材要求（提案器用；字符串） |
| `level` | 是 | `strict` / `balanced` / `loose`（见 §4） |
| `format` | 是 | `layout`=`landscape`/`portrait`；`video`={`width`,`height`,`fps`}；`platform`（可选平台 id，`platforms.py` 校验）；`episode_seconds`（3~1800，名义单集秒数，只用于推导 QA 范围与采样，**不设 G15 硬下限**） |
| `templates` | 否 | `intro` / `outro` 模板块（见下表），覆盖默认值 |
| `qa` | 否 | 系列 QA 阈值（见下表），覆盖默认值 |
| `publish` | 否 | `cover`（默认 true）、`index`（默认 true）、`description`（自定义系列简介）、`platforms`（可选平台键数组，如 `["douyin","bilibili"]`；显式给出才生成多平台系列物料，见 §11.4） |
| `episodes` | 是 | 非空数组；每项 `id`（`^[a-z0-9][a-z0-9._-]{0,31}$`，唯一）、`order`（≥1 连续整数，唯一）、`title`（非空）、可选 `mode`（`draw`/`footage`/`hybrid`，缺省 `draw`；见 §11）、`script`/`work`/`out`/`dir`/`overrides` |

### 2.1 画幅与帧率

- `landscape` 允许 `1920x1080` / `1280x720` / `960x540`；`portrait` 允许 `1080x1920` / `720x1280` / `540x960`（与 `layoutkit` / `designkit` 同源；**只许同比例下采样**，上采样直接报错）。
- 允许 fps：`24 / 25 / 30 / 50 / 60`。
- `new` 时 `--layout` 与 `--width/--height` 不一致直接报错；未给宽高按 `1920x1080`（竖屏 `1080x1920`）、fps 默认 30。

### 2.2 `templates`（默认开启）

默认模板（`_default_templates`）：

```json
{
  "intro": {"enabled": true, "type": "hero", "kind": "hook", "chapter": "00 · 系列开场", "kicker": "SERIES",
            "text": "欢迎来到《{series_title}》，第 {episode_no} 集：{episode_title}。",
            "sub": "《{series_title}》· 第 {episode_no} 集", "big": "{episode_title}"},
  "outro": {"enabled": true, "next_preview": true, "next_chapter": "99 · 下集预告", "next_kicker": "NEXT",
            "next_text": "下一集，{next_title}，我们接着讲。", "next_sub": "下一集 · {next_title}", "next_big": "{next_title}",
            "end_chapter": "99 · 合集完结", "end_kicker": "FINALE", "end_text": "《{series_title}》合集完结，感谢一路同行。",
            "end_sub": "合集完结 · 感谢观看", "end_big": "合集完结"}
}
```

- `intro` 模板行固定注入 id `sx-intro`（放在最前）；`outro` 注入：非末集且 `next_preview` 为真 → `sx-next`（下集预告）；末集且有 `end_text` → `sx-finale`（大结局收束）。三个保留 id 不允许出现在用户 `film.json`。
- 模板占位符：`{series_title}` `{series_id}` `{episode_id}` `{episode_title}` `{episode_no}`（两位序号，如 01） `{episode_number}`（整数集号） `{total}`（总集数） `{total_no}` `{next_title}` `{next_id}` `{next_no}` `{next_number}`（末集为空/0）。未知占位符直接报错并列出可用字段；字面花括号写 `{{ }}`。
- 模板只接受 `LINE_SPEC` 认得的字段（`kind`/`type`/`chapter`/`kicker`/`text`/`sub`/`big`）；`text` 必须非空，否则报错。
- 允许键：`intro`：`enabled` `text` `sub` `big` `kicker` `chapter` `type` `kind`；`outro` 额外：`next_preview` 以及 `next_*` / `end_*` 对应字段（`next_text` `next_sub` `next_big` `next_kicker` `next_chapter` `next_type` `next_kind` 与 `end_*` 同构）。
- 首尾 `kind` 按**有效剧本**（模板注入后）判定：S3/S5 检查首行 `kind=hook`、末行 `kind=outro`。模板开启时由注入的 `sx-intro`（默认 `kind=hook`）与 `sx-next`/`sx-finale`（默认 `kind=outro`）满足，用户 `film.json` 本身不必以 `hook` 开头、`outro` 结尾；只有 `templates.intro.enabled=false` / `templates.outro.enabled=false`（或模板把 `kind` 覆盖成别的值、非末集 `next_preview=false`、末集 `end_text` 为空而未注入收束行）时，才需要用户剧本自己保证首尾 `kind`。

### 2.3 `qa` 默认阈值

`episode_seconds` 默认 45；`new` 时 `qa.duration_min/max` 默认取 `round(sec*0.6,2)` / `round(sec*1.5,2)`，可用 `--duration-min/--duration-max` 覆盖。

| 键 | 默认 | 用途 / 校验 |
|---|---|---|
| `duration_min` / `duration_max` | `ep*0.6` / `ep*1.5` | 单集成片总时长范围（含片头/预告）；3~1800s；min < max |
| `avg_scene_min` / `avg_scene_max` | `1.2` / `16.0` | 平均镜头时长（`timeline.total / scenes 数`） |
| `cps_min` / `cps_max` | `2.8` / `6.8` | 有效剧本口播语速（有效字符 ÷ 语音时长） |
| `sub_min_dur` | `0.5` | sub.srt 最短字幕停留秒数 |
| `sub_cps_max` | `9.0` | sub.srt 字幕峰值阅读速度 |
| `duration_spread_max` | `1.8` | 集间时长离散度上限（最长/最短） |
| `duplicate_line_max` | `0` | 跨集重复台词允许组数（默认 0） |
| `opening_similarity_max` | `0.92` | 相邻任意两集开场第一句最大相似度（difflib 比值） |
| `loudness_min` / `loudness_max` / `true_peak_max` | `-17.0` / `-15.0` / `-1.0` | 从各集 G5 实测提取 LUFS / dBTP 后复核 |

`qa` 只认表中键；`duration_min/max` 必须 3~1800 且 min<max；`cps_min/max`、`sub_min_dur`、`sub_cps_max`、`duration_spread_max`、`avg_scene_min/max` 必须 >0；`loudness_min<loudness_max`。

## 3. 命令参考

### 3.1 `new` — 建合集与分集骨架

```bash
python series.py new --title "合集标题" --episodes 3 --brief "系列风格要求" --level balanced \
  --layout landscape --platform bilibili --episode-seconds 45 --dir my-series
```

- 写 `series.json`，建 `series/` 与每集 `episodes/<id>/film.json` 骨架（4 行 TODO：hook / body / body / outro）、`episodes/<id>/out/`。
- 常用参数：`--title`（必填）、`--id`、`--brief`、`--episodes`（1~100，默认 3）、`--episode-ids`（逗号分隔，覆盖 `--episodes`）、`--episode-titles`（逗号分隔）、`--episode-seconds`、`--duration-min`、`--duration-max`、`--level`、`--layout`、`--width`、`--height`、`--fps`、`--platform`（默认 `bilibili`，传空串不指定）、`--dir`（合集根，默认当前目录）、`--force`（覆盖已有 series.json，先备份到 `series/backup/series.new-<时间戳>.json`；先建 `series/backup/` 目录，同秒重名自动追加 `-2`、`-3`…）。
- 已有 `film.json` 不覆盖（`_write_skeleton_film` 只补缺）。

### 3.2 `add` / `remove` / `reorder` — 维护集序

```bash
python series.py add --id ep04 --title "第四集标题" [--insert-after ep02] [--script episodes/ep04/film.json] [--work ...] [--out ...]
python series.py remove --id ep03
python series.py reorder ep02,ep01,ep03
```

- `add` 追加到末尾或插到 `--insert-after` 之后，自动重排 order；新集按需要生成 film.json 骨架（已存在则保留）。
- `remove` 只从 `series.json` 移出并重排其余集，**磁盘文件保留不删**；至少保留 1 集。
- `reorder` 的 `ids` 必须恰好包含全部现有集各一次。
- 三者改完都要重新跑 `plan`：**集序变化会改变配乐 seed 派生与版式轮换**。

### 3.3 `propose` — 多集并排的系列锚点候选

```bash
python series.py propose --brief "系列风格要求" --n 3 --seed 42 --frames 3 --preview-episodes 3
python series.py propose --brief "..." --no-preview   # 无 Pillow 时逃生口，不推荐
```

- 复用 `designkit.sample_designs` 采样 N 个候选（2~8，默认 3），每个候选规整为系列锚点（`id` 合法化、画幅/帧率对齐 `format.video`、`structure.target_sec/target_mode` 置空，避免单集时长硬下限误杀短集）。
- 每个候选对前 `--preview-episodes` 集（默认 `min(3, 集数)`）用 `previewkit` 做离线多集预览（不联网、不合成旁白），`--frames` 为每个预览集每个候选的静帧数，范围 1~4，**默认 3（首/中/尾三帧）**；产出 `series/proposals/rev<N>/<候选>/_sheet.png`、跨候选并排 `_compare.png`、`proposal.json`，并复制为最新 `series/proposal.json`。多集并排对比图的中文标签用内置 CJK 字体渲染（`_label_font`，优先系统 CJK 字体、可用 `VSTUDIO_COVER_FONT` 指定，找不到回落默认字体）。
- 候选行含 `design`、`anchorHash`、`episodeDesigns`（各集派生设计指纹）、`diversity`（与其他候选的设计距离 `min_n`）、`preview`、`unmatched`（brief 里没被采样器接住的要求）。
- 提案会快照 `level` / `format`；之后改这两处或改 brief 需重新 `propose`（`confirm` 会拦）。`--seed` 可复现候选；不传每次新 nonce。
- `--no-preview` 需显式给，否则缺 Pillow 直接报错。`--json` 输出机读摘要（rev、compare、候选 id/hash/sheet）。

### 3.4 `confirm` — 确认候选并冻结锚点

```bash
python series.py confirm --candidate A --by user
```

- 校验候选存在、`level`/`format` 未在提案后改过、锚点设计过 `validate_design` 与 `design_to_plan`；写 `series/style.json`（含 `anchorHash`、`confirmedAt`、`confirmedBy`、`candidate`、`proposalRev`、`level`、`format`、`design`、`briefText`、`unmatched`），更新 `series/proposal.json` 状态为 `confirmed`。
- 旧锚点哈希变化时自动备份到 `series/backup/style-<时间戳>.json`，并提示需重新 `plan`。
- `anchorHash` 绑定：`schema`、`series.id`、`level`、`format`（layout/video/platform）与 `design` 的 `structure` / `visual` / `audio` / `pacing` 四块；任一变化即 `stale`。

### 3.5 `plan` — 从锚点派生每集设计/有效剧本/提案

```bash
python series.py plan
```

- 前置：锚点已确认且未过期。逐集做：读 `film.json` + `series-overrides.json` → `derive_episode_design`（校验 override 白名单与取值、`validate_design`、`design_to_plan`）→ `_effective_script`（拒绝禁用字段、注入模板）→ 写 `work/design.json`、`work/series-film.json`、`work/proposal.json`（`status=confirmed`，绑定 `anchorHash` / `designHash` / `overrideHash` / `overridePaths`）→ 更新 `series/state.json`（保留输入未变的 render 记录）。
- **纯校验失败时零写入**（全部集校验通过后才落盘）；旧 design 变化时备份到 `work/backup/design.before-series-plan-*.json`。
- 非 `strict` 档要求各集配乐 seed 互异，重复直接报错（用 override 改 `audio.music.seed`）。
- 输出会标出：override 生效字段、设计已变（旧成片/QA 将判过期）、剧本仍有 TODO 占位。

### 3.6 `render` — 全量预检 + 逐集隔离调度 + 增量复用

```bash
python series.py render [--episodes ep01,ep03] [--jobs 4] [--full | --qa-quick] [--resume] [--force] \
  [--strict-gates] [--no-publish] [--no-subs] [--reset-segments] [--engine pil]
```

- 默认快速档（透传 `--qa-quick --vmaf off`，跳过 G11/G12）；`--full`（或别名 `--full-qa`）为全量 QA；`--full` 与 `--qa-quick` 互斥。
- 流程：① 检查锚点就绪、选中集的 `design`/`proposal` 与锚点同步（不同步提示先 `plan`，不会偷偷改设计）；② 重写选中集 `work/series-film.json`；③ 逐集 `filmcheck` + `precheck` 预检，**一条不过则一条都不跑**（返回 1，写 `render-report.json` 的 `phase=preflight`）；诊断条目统一提取（兼容 `{path,message}` / `{msg}` / 纯字符串，输出 `路径: 信息` 或 `信息`；解析不到结构化条目时回退到截断的 stdout/stderr），逐集写入 `render-report.json` 的 `episodes[].errors/warnings`；④ 逐集起子进程 `render.py --stage all --require-proposal`（带 `--layout`、可选 `--platform`/`--scenes`/`--jobs` 与透传开关），**单集失败不阻断其余**，日志落 `series/logs/<id>-render.log`；⑤ 写 `render-report.json`（逐集 status/exit/wall_s/log/tail 与 summary），有失败返回 1。
- **增量复用**：每集渲染指纹 = `{qaMode, engine, layout, video, platform, 有效剧本哈希, design 哈希, scenes 哈希}`。复用条件是：非 `--force`、成片与单集 `QC-REPORT.md` 存在、`work/gates.json` 的 `inputs.script/design/scenes` 与当前一致，且已有渲染档位满足请求（`series/state.json` 的 render 记录 `qaMode ∈ quick/full`、`engine` 一致、按记录档位重算的指纹一致；或 `engine=pil` 时从单集 `gates.json` 推断：G11/G12 均 `pass` 才推断为 `full`，否则 `quick`）。**`full` 记录可复用给 `quick` 请求（full 是超集），`quick` 记录不能冒充 `full` 请求（请求 `--full` 会重渲）**；`--force` 忽略复用强制重渲。改了某一集只重渲该集；`--episodes` 可只选部分集。
- **scenes 一致性**：各集解析到的 `scenes.py` 内容哈希必须一致（都不写则共用内置渲染器），不一致在开跑前报错。
- `--engine` 默认 `pil`；web 引擎需自备页面（见 [web-engine.md](web-engine.md)）。

### 3.7 `verify` — S1–S5 系列门禁与系列报告

```bash
python series.py verify [--strict] [--full-qa] [--review] [--no-review]
```

- 跑 S1–S5（见 §6），写 `series/gates.json`（含 `snapshotHash`、`anchorHash`、`strict`、`fullQa`、`counts`、`items`、`conclusion`、可选 `review`、`reviewReceipt`）与 `series/QC-REPORT.md`（门禁矩阵、分集指标、失败/未完成明细、结论、评审包指针），并更新 `series/state.json` 的 `verify` 块。`reviewReceipt` 为回执状态快照（见 §8）；**回执缺失/过期/未填完不会让 `verify` 的 `passed` 变 false**——机器门禁与独立评审分开，`next` 会在回执未完成时把交付门禁停在 `review`。
- `--strict`（别名 `--strict-gates`）：`skipped` 也视为失败；`--full-qa`：要求每集 G11 VMAF 与 G12 ASR 为 `pass`（S4），并**默认**生成系列评审包（`--no-review` 可关）。
- 退出码：`0` = 无 fail 且（非 strict 或 无 skipped）且交付档未要求评审包或评审包生成成功；`1` = 有 fail、strict 下有 skipped，或交付档（`--strict`/`--full-qa`）下评审包生成失败（`review.ok=false` → `passed=false`、`reviewFailed=true`，结论写明原因）；`--json` 输出机读结果。
- `snapshotHash` 覆盖 `series.json`、`series/style.json`、模板与每集的 `script/effective/design/gates/out` 文件内容：任一变化都会让上次验收/评审包/发布物料过期。

### 3.8 `next` / `status` / `report` — 只读排程与摘要

- `next`：按状态给唯一下一步（`confirm` → `propose` → `script`（缺剧本或仍是 TODO）→ `plan` → `render` → `verify` → `fix` → `publish` → `review` → `done`），`--json` 机读（`step`/`why`/`cmd`/`detail`/`episodes`，`review` 步骤另带 `reviewReceipt`）。`review` 步骤对应 §8 的回执状态机（missing/unbound/stale/incomplete）；回执 `complete` 才给 `done`。
- `status`：合集/锚点/提案/逐集（缺剧本、TODO、设计、有效剧本、成片 fresh/missing/stale/blocked、override、QA 计数）/上次验收/发布物料/回执状态 `reviewReceipt`/下一步；`--json` 机读。
- `report`：读 `series/gates.json` 打印交付摘要（快照/锚点、门禁三档计数、结论、逐集指标、发布物料与评审包状态、终检回执状态）；`--json` 机读；没有 `gates.json` 时提示先 `verify`。
- 合集根执行 `make.py next` 会转发到 `series.py next`（只读）。

### 3.9 `publish` — 系列发布物料（本地，不上传）

```bash
python series.py publish [--no-cover]
```

- 要求锚点就绪且每集成片存在（缺成片报错）；写 `out/publish/`：
  - `series-publish.json`：合集元数据、分集（order/id/title/duration/out/qc）、描述、封面列表、`files`、`verification`（`snapshotHash`、`anchorHash`、各集成片 sha256）、`note`（本地生成，不自动上传、不调平台 API）。
  - `series-publish.md`：发布文案；`series-index.md`：分集索引表（成片/QC 相对链接）；`playlist.json`：播放顺序与总时长。
  - 封面（默认开启，`publish.cover=false` 或 `--no-cover` 跳过）：复用 `publishkit.render_cover` 与锚点调色板/字体，生成 1920×1080 与 1146×717 的 PNG+JPG（`series-cover-bilibili-*`）；封面渲染失败报 Failure（可关闭跳过）。
- 未通过交付档验收时只给警告，不阻断生成；`next` 会先在验收不达标时要求补 `verify`。

### 3.10 `receipt` — 终检回执模板与绑定状态

```bash
python series.py receipt [--json]
```

- 写 `series/review/REVIEW.template.md`（若已有 `PACKET.md`/`gates.json`，模板自动带上当前 `snapshotHash` 与 `anchorHash`），并**只读**校验 `series/review/REVIEW.md` 的回执状态（见 §8）。
- 不代替评审：`receipt` 不写 `REVIEW.md`、不把状态改成 `complete`；`--json` 输出 `template` / `receipt` / `snapshotHash` / `anchorHash` / `status` / `reason`。
- 退出码固定 0（生成模板成功即 0；回执状态只读展示，由 `next` 停在 `review` 提示继续）。

## 4. 三档一致性（strict / balanced / loose）

| 档位 | 配乐 seed | 版式轮换 | 单集 override | 额外推导 |
|---|---|---|---|---|
| `strict` | 各集都等于锚点 seed | 保持锚点原样 | **禁止**（任何 override 都报错） | 锚点原封不动派生 |
| `balanced`（默认） | `锚点 seed + order - 1`（每集互异） | 以 `order-1` 为起点循环旋转 `layout_cycle` | 允许白名单字段（见 §5） | 全部集 override 后仍须通过校验 |
| `loose` | 同 balanced | 同 balanced | 允许 balanced 白名单 + `audio.music.bpm`（锚点 ±12 BPM）、`audio.music.mood`（`designkit.MOODS` 内）、`visual.palette`（同色系校验） | 同上 |

不论哪个档位，以下**始终锚点锁定**（S2 复核）：`audio.voice` 整块、`audio.music` 的 `mode` / `scale` / `key` / `gain_db` / `duck_db`（`loose` 另放开 `bpm` / `mood`，但 `mode`/`scale`/`key`/`gain_db`/`duck_db` 仍锁定）、`audio.sfx` 的 `enabled` / `density` / `gain_db`、`pacing`、`visual` 其余字段与 `structure` 其余字段。

### 4.1 什么字段会按集自动变化（不算 override）

- `design.id`（`<series-id>-<ep-id>` 合法化）、`design.label`（锚点 label + 集 id，截断 40）、`design.pitch`（锚点 pitch + 集序/标题，截断 120）。
- 非 `strict` 档：`audio.music.seed += order-1`；`visual.layout_cycle` 按 `(order-1) % len(cycle)` 旋转。

## 5. series-overrides.json（单集偏离锚点的唯一合法入口）

**不允许手改 `work/design.json`**（S1 会拿它和锚点派生结果逐字段 diff 并判 fail）。要偏离就写 `episodes/<id>/series-overrides.json` 后重跑 `plan`：

```json
{
  "schema": 1,
  "reason": "第 2 集是数据盘点，时长压到 40 秒并用另一种版式",
  "design": {
    "structure": {"target_sec": 40, "target_mode": "at_least"},
    "visual": {"layout": "stat"}
  }
}
```

- 文件只认 `schema`(=1) / `reason`（非空）/ `design`（非空对象）；其它键报错。
- `design` 的**叶子路径**（字典逐层展开；非空字典递归，列表整体算一个叶子，如 `visual.layout_cycle`、`visual.palette.bg`）必须在档位白名单内：
  - `balanced`：`structure.target_sec`、`structure.target_mode`、`audio.music.seed`、`visual.layout`、`visual.layout_cycle`。
  - `loose`：上述五项 + `audio.music.bpm`、`audio.music.mood`、`visual.palette`（及其子键）。
  - `strict`：无（写任何 override 都报错）。
- 取值校验（`_override_problems`）：
  - `structure.target_sec`：数字，且落在系列 `[qa.duration_min, qa.duration_max]` 秒内。
  - `structure.target_mode`：`exact` 或 `at_least`。
  - `audio.music.seed`：非负整数，且非 strict 档各集 seed 必须互异。
  - `visual.layout`：必须在锚点允许版式集合内（锚点 `visual.layout` 与 `visual.layout_cycle` 的并集）。
  - `visual.layout_cycle`：≥2 种不同版式，且全部在锚点允许版式集合内。
  - `loose` `audio.music.bpm`：数字，与锚点 bpm 相差 ≤ 12.0。
  - `loose` `audio.music.mood`：必须在 `designkit.MOODS` 内。
  - `loose` `visual.palette`：`bg` 色相与锚点差 ≤ 25°，`accent` 色相与锚点差 ≤ 35°，且底色深浅族（`_bg_is_dark`）必须与锚点一致。
- 合并方式：先把按集推导后的 design 深合并 override，再 `validate_design` + `design_to_plan`；不通过报 NeedUser（退出码 2），不写任何文件。
- `work/proposal.json` 记录 `overrideHash`（override `design` 块短哈希）与 `overridePaths`；S1 会用当前 override 重新派生并比对。

## 6. 有效剧本规则（film.json 能写什么、不能写什么）

单集 `film.json` 只写**内容与画面数据**（`title`、`lines[]` 及行内字段如 `kind`/`type`/`chapter`/`kicker`/`text`/`sub`/`big`/`items`/`stats` 等）与 `tts.pronunciations`；以下字段**只要出现就拒绝（空值 / `null` 也不行）**，防止绕过系列锚点：

`design`、`style`、`voice`、`rate`、`pitch`、`bpm`、`seed`、`music`、`sfx`、`whoosh`、`whoosh_amp`、`lead`、`tail`、`min_dur`、`hold`（顶层）、`pacing`、`visual`。

其他硬规则：

- `tts` 只允许 `pronunciations`（及 `_` 注释键）；出现其它键（如 `tts.voice`，含空值 / `null`）即拒绝。
- `lines` 至少 1 行；`lines[].id` 不得是保留 id `sx-intro` / `sx-next` / `sx-finale`。
- `lines[].voice` 只要出现就拒绝（含 `null`；禁止逐句换声线）；已废弃的 `lines[].persona` 禁止出现。
- `film.video` 只允许 `width`/`height`/`fps`，且若写了必须与 `series.format.video` 一致（否则删掉）。
- `film.platform` 若写了必须与 `series.format.platform` 一致（按 `platforms.canonical_id` 归一后比较）；否则由系列统一写入或删除。
- 逐句停留写 `lines[].hold`（允许）；节奏/停顿/停留的全局字段走锚点 `pacing`。
- 有效剧本 `work/series-film.json` 由 `_effective_script` 生成：保留用户行，强制写入系列 `video` 与 `platform`，在最前插入 `sx-intro`、末尾插入 `sx-next` 或 `sx-finale`；**不改用户原 `film.json`**。
- 当前只支持零素材自绘线：若 `work/intake.json` 的 `mode.resolved` 为 `footage`/`hybrid`，或 `episodes/<id>/` 下存在 `footage.json` / `overlay.json`，S1 直接判 fail（素材线/hybrid 留待后续扩展）。

## 7. 系列门禁 S1–S5（判据与阈值）

`verify` 一次跑完五项，每项状态三档：`pass` 真查了且过 / `fail` 查了没过 / `skipped` 本次没执行（缺证据；**不等于通过**）。`--strict` 下 `skipped` 算失败。结论由 `_conclusion` 生成：有 fail → 未通过；严格档有 skipped → 未通过；非严格档有 skipped → 有条件通过；无 fail/skip 且非全量 → 通过（迭代档），全量 → 通过（严格档 + 全量 QA）。

### S1 风格身份（锚点 / 派生 / override 绑定）

锚点可用（`_anchor_state` 为 `ok`）否则直接 fail。逐集检查：

- 用当前锚点 + 当前 `series-overrides.json` 重新派生 design，与磁盘 `work/design.json` 逐字段比对（禁止手改）；override 校验失败、`validate_design` 失败都记 issue。
- `work/design.json` 存在且为合法 JSON；`work/proposal.json` 存在、`status=confirmed` 且有 `chosen`；`proposal.designHash == design.json 指纹`；`proposal.series.anchorHash` 等于当前 `anchorHash`；`proposal.series.episode` 等于当前集 id。
- **有效剧本新鲜度**：用当前 `film.json` + 当前模板重算有效剧本，必须与磁盘 `work/series-film.json` 一致；改过剧本或模板但未重跑 `plan` 时 S1 判 fail（给出「先跑 python series.py plan」），避免旧有效剧本 + 旧 `gates.json` 冒充通过。
- `intake` 模式为 `footage`/`hybrid` 或存在 `footage.json`/`overlay.json` → fail。
- 各集解析到的 `scenes.py` 内容哈希必须一致（否则 fail，提示统一放合集根 `scenes.py` 或全部用内置渲染器）。
- 证据里给出各集 override 路径与 designHash；通过条件：无任何 fail。

### S2 声音一致（声线 / 配乐参数与 seed / 响度）

逐集检查 `design.json`：

- `audio.voice` 整块与锚点完全一致；`audio.sfx` 的 `enabled`/`density`/`gain_db` 与锚点一致。
- 锁定配乐参数与锚点一致：`mode` / `scale` / `key` / `gain_db` / `duck_db`；非 `loose` 档另锁定 `bpm` / `mood`。
- 配乐 seed 必须是整数；`strict` 档各集 seed 必须等于锚点 seed，非 `strict` 档各集 seed 必须互异。
- 响度实测来自各集 `work/gates.json` 的 `G5`（解析 detail 中的 `LUFS` 与 `dBTP`）：G5 fail 直接 fail；否则实测必须满足 `qa.loudness_min ≤ LUFS ≤ qa.loudness_max` 且 `dBTP ≤ qa.true_peak_max`。
- 缺 `gates.json` / 缺 G5 / G5 无可解析实测 → 该集记入 `missing`。状态：有 fail → fail；否则有 missing → skipped；否则 pass。

### S3 节奏结构（时长 / 镜头密度 / 语速 / 字幕可读性）

- 用**当前 `film.json` 在内存重算有效剧本**（不依赖磁盘残留）：首行 `kind=hook`，末行 `kind=outro`；剧本缺失记 missing，其他拒绝记 fail。
- 读 `work/timeline.json`（缺失/坏/无 scenes → missing）：`total` 必须在 `[qa.duration_min, qa.duration_max]`；平均镜头时长 `total / len(scenes)` 在 `[avg_scene_min, avg_scene_max]`；语速 `cps = Σ有效字符(text 或 sub) / Σ max(0.05, voice_end - voice_start)` 在 `[cps_min, cps_max]`（有效字符 = 去掉空白与标点）。
- 读 `work/sub.srt`（缺失 → missing）：最短停留 ≥ `sub_min_dur`；峰值阅读速度（有效字符/时长）≤ `sub_cps_max`；解析不出字幕条 → fail。
- 状态：有 fail → fail；否则有 missing → skipped；否则 pass。

### S4 交付规格（单集门禁 / 画幅 / 平台 / 全量 QA）

逐集检查：

- 成片 `out/<id>.mp4` 存在且非空；单集 `QC-REPORT.md` 存在且非空；`work/gates.json` 可读且非空。
- **输入指纹新鲜度**：`gates.inputs.script/design/scenes` 必须分别等于当前 `work/series-film.json` / `work/design.json` / 解析到的 `scenes.py` 的 sha1 短哈希（否则判旧 QA/旧成片过期）。
- 单集门禁条目：`fail` 一律 fail；`skipped` 记入该集 skipped（`--full-qa` 下 G11/G12 的 skipped 也记 fail 侧：`--full-qa` 要求 G11、G12 均为 pass，缺失或非 pass 直接 issue）；`G16` 为 advisory 跳过（不阻断也不计 skipped）；其他未知状态记 fail。
- `G4` 必须存在且 `pass`，detail 能解析 `宽x高@帧率`，且与 `series.format.video` 完全一致（fps 误差 ≤ 0.05）。
- `format.platform` 非空时：`G17` 缺失 → 记 missing；fail → issue；skipped → 记 skipped。
- 状态：有 issue → fail；否则有缺失/跳过 → skipped；否则 pass。

### S5 观看体验（集序 / 去重 / 时长离散 / 片头·下集预告）

- 集序必须从 1 连续。
- 集标题（归一化后）不能重复。
- 跨集重复台词：按归一化 `lines[].text` 分组（跳过保留 id 的模板行），重复组数 > `qa.duplicate_line_max`（默认 0）→ fail；报告重复占比。
- 开场第一句相似度：各集第一行有文本的归一化 `text` 两两 `difflib.SequenceMatcher.ratio()`，最大值 > `opening_similarity_max`（默认 0.92）→ fail。
- 时长离散度（≥2 集时）：各集 `timeline.total` 的最大/最小 > `duration_spread_max`（默认 1.8）→ fail；缺 timeline 记 missing。
- 模板结构（逐集用有效剧本）：首行 `kind=hook`、末行 `kind=outro`；`templates.intro.enabled` 时首行 id 必须是 `sx-intro`；非末集且 `outro.next_preview` 时末行 id 必须是 `sx-next` 且其 `text/sub/big` 拼起来必须包含下一集标题（归一化后）；末集且 `end_text` 非空时末行 id 必须是 `sx-finale` 且 `text` 与模板渲染结果一致。
- 状态：有 fail → fail；否则有 missing → skipped；否则 pass。

## 8. 系列评审包与独立评审回执

- 生成时机：`verify --review`，或 `verify --full-qa`（默认开启，`--no-review` 关闭）；`--full-qa` 验收未通过也会生成，供评审对照。
- 产物 `series/review/`：`PACKET.md`（这一版是什么、逐集证据表、门禁摘要、审查清单 X1–X10 + 逐集画面项、回执格式模板）、`packet.json`（机读，含 `snapshotHash`/`anchorHash`/`generatedFrames`/`preservedFrames`）、`REVIEW.template.md`（可直接填写的回执模板）、`frames/<id>/`、`_sheet.png`（总联系表）。
- 评审帧来源顺序：优先复用 `episodes/<id>/work/review/frames/*.png` 或 `work/stills/*.png`（最多 4 张）；否则用 ffmpeg 从成片按 12% / 50% / 88% 抽 3 帧；都拿不到则记入 `packet.json` 的 `framesMissing` 并在 PACKET 标明“无抽帧→无法验证”。**找不到 ffmpeg 时不会伪造抽帧**，缺帧项必须如实写无法验证或先出 stills。
- **重跑时保护用户帧**：重新生成评审包只清理本工具上次生成的帧（旧 `packet.json` 的 `generatedFrames` 与 `episodes[].frames` 中记录的，或符合 `frames/<epId>/<epId>_NN_*.png` 命名约定的），用户自行放入 `frames/` 的任何文件（自命名 PNG、笔记、截图等）一律保留，并登记到新 `packet.json` 的 `preservedFrames`（PACKET 会注明）。不再整目录 `rmtree`。
- 审查清单 X1–X10：风格身份一致、声音身份一致、节奏统一、有变化不过界、开场与收尾识别（下集预告指向正确）、内容不重复、单集质量完整、每集画面亲眼看、发布物料一致、可复现与指纹一致。
- **生成包 ≠ 评审完成**：必须由未参与制作的**干净上下文评审者**只读 `series/review/`（及其中引用的证据）逐条给「✓ / ✗ / 无法验证」+ 证据（集 id + 帧文件名 / 报告行 / 实测数值），写入 `series/review/REVIEW.md`；禁止只写整体感觉。回执格式见 `PACKET.md` 第五节与 `REVIEW.template.md`（评审者/上下文、被审 `snapshotHash` 与 `anchorHash`、X1–X10 与逐集画面项结论、阻断问题、通过/需修订结论）。评审操作可参考单集独立终检的一般纪律：[final-review.md](final-review.md)。
- **回执绑定快照（不得拿旧回执冒充）**：`series/review/REVIEW.md` 必须写明**当前** 16 位 `snapshotHash` 与 `anchorHash`（从最新 `PACKET.md` / `REVIEW.template.md` 抄写）。`series.py` 的状态机（`_review_receipt_state`）：

  | 状态 | 判定 |
  |---|---|
  | `missing` | 没有 `series/review/REVIEW.md` |
  | `unbound` | 仍有未填写的 `<...>` 占位符，或没写明被审快照/锚点哈希 |
  | `stale` | 回执写的快照/锚点与当前不一致（改过任何受快照覆盖的输入、重跑过 verify/publish 后旧回执不算数） |
  | `incomplete` | X1–X10 缺结论、出现 `✗` 或 `无法验证` 但没写证据、缺总结论，或总结论为“需修订” |
  | `complete` | 全部 X1–X10 有结论（`✓`；`✗`/`无法验证` 均附证据）、总结论明确“通过交付”且非“需修订” |

- **状态与门禁的关系**：`verify` 把回执状态写入 `gates.json` 的 `reviewReceipt` 并打印，但回执未完成**不影响** `verify.passed`（机器门禁与独立评审分离）；`next` 在严格全量验收通过且发布物料就绪后，若回执不是 `complete` 则给 `step=review`（`cmd=python series.py receipt`，带 `reviewReceipt`），回执 `complete` 才给 `done`。`status`/`report` 同步显示 `reviewReceipt`。
- 评审完成前不得宣称系列已通过独立终检；`verify` 通过只代表机器门禁通过，`done` 也不等于评审已被外部认可（回执是自证字段，需真实干净上下文评审者填写）。

## 9. 增量复用与改动影响

- 单集 `render` 复用判定（§3.6）：`qaMode/engine/layout/video/platform` + 有效剧本/design/scenes 哈希一致 + `gates.inputs` 与当前文件一致 + 成片与单集 QC 存在；`full` 记录可复用于 `quick` 请求，`quick` 记录不能冒充 `full` 请求（请求 `--full` 会重渲补齐全量 QA）。
- `plan` 重派生时：旧 design 指纹变化 → 备份旧 design，render 记录失效（因 designHash 变）；design 未变 → 保留 render 记录。
- 改锚点（重新 `confirm` 不同候选或 `level`/`format` 变化）→ 全部集 stale，需 `plan` → `render` → `verify` → `publish`。
- 改 `film.json` 某集 → `plan` 后该集有效剧本哈希变 → 只重渲该集（`next` 会给出 `render --episodes ...`）。
- 改 `series.json` 的 `templates` / `qa` / `episodes` 标题/集序 → 快照变，旧验收与发布物料过期；集序变化还会连带配乐 seed 与版式轮换，需重新 `plan`。
- 改 `series-overrides.json` → 重新 `plan`（校验白名单）；S1 会比对派生结果与当前 design。
- 改动后统一先跑 `python series.py next`，按它给的命令执行；交付前跑 `verify --strict --full-qa --review`。单集内部的阶段影响见 [change-impact.md](change-impact.md)。

## 10. 已真实验证与已知边界

- **真实 ffmpeg 端到端已验证（2026-12-28，Windows 11 + ffmpeg 9.1-full + edge-tts + faster-whisper small）**：完整跑通 `new → propose（真实预览）→ confirm A → plan → render --full → verify --strict --full-qa --review → receipt → publish` 的样片：
  1. 2 集 1280×720@30《城市清晨》（未指定平台）：30.09s / 31.21s；VMAF 97.09 / 97.11、ASR 召回 0.815 / 0.946、G5 −16.0 LUFS / −2.7 dBTP；抽帧 6 张、publish 8 文件。
  2. 3 集 1920×1080@30《海风来处》（`--platform bilibili`）：30.23s / 30.37s / 32.23s；**真实 G17 平台门禁 pass**；VMAF 97.24 / 97.24 / 97.25、ASR 召回 0.866 / 0.845 / 0.857；S1–S5 全 pass、抽帧 9 张（`framesMissing=[]`）、publish 生成 8 文件。G17 提醒字幕带底部超出 B 站经验安全区 80px（画面内可见，仅提醒不阻断）。
  3. 2 集竖屏 1080×1920@30《深夜热汤》（`--layout portrait --platform douyin`）：34.07s / 35.39s；真实 G17（douyin）pass；S1–S5 全 pass、抽帧 6 张。**竖屏真实渲染暴露并修复**：`_draw_statement` 的 1400/1180 与 `_draw_list` full 分支的 1620 宽度常量在 1080 宽下撑出 ~1295px、触发 G13 10 处越界/压盖 → 竖屏改用 `SAFE`/竖屏 profile 宽度，并按含字距的实际行宽收缩字号（`scenes.py`）；修复后竖屏两集渲染通过并亲眼看帧确认无裁切。
  4. 换字体族（serif 宋体）副本：`propose --seed 11` 选出 serif 锚点 → 2 集全量渲染 + verify 全 pass + publish；手改单集 `visual.family` 被 S1 明确拦截（`'sans' != 'kai'`），`plan` 恢复。首轮独立评审发现两处阻断并修复：① `_draw_outro` 横线 y 沿用横屏上限 840，竖屏居中布局下横线穿字（serif 两集尾段抽帧实测）→ 竖屏改为跟随自身 `bottom` 并钳在 `_BODY_LIMIT` 内，副标题折行宽也改用竖屏 SAFE；② 评审抽帧固定 12%/50%/88% 撞上 wash 转场空窗（50% 帧全空）→ `_extract_episode_frames` 改为优先用 `lookrange.plan_range` 取时间轴各场景中段，无合法 timeline 才回退固定分位。修复后重渲两集、重跑 verify/publish，由新的干净上下文评审者复审。
  5. 素材线 / hybrid 边界（历史）：未声明 `mode` 的 draw 集若 `intake.json` mode=footage/hybrid 或存在 `footage.json`/`overlay.json` 仍被 S1 fail 拒绝（用例 7.11 保留）；P1-9 起显式声明 `mode: footage/hybrid` 的集走 §11 的素材线校验与 F 门禁路径。
  6. **干净上下文独立评审已真实发生**：两名独立子代理评审者（未参与制作、只读证据与帧图、亲眼看抽帧、独立复算快照/锚点/成片哈希）分别评审《海风来处》与《深夜热汤》，X1–X10 与逐集画面项均 ✓、无阻断问题，写入绑定当前快照的 `REVIEW.md`；重跑 `verify --strict --full-qa --review` 后 `receipt=complete`、`next=done`。评审身份为独立子代理（非人类评审），未做真人听审/真实平台播放器预览。
  7. **真实端到端暴露并修复的其它缺陷**：硬切边界被 G9 误判单帧闪烁（`render._qa_deep` 未把 timeline 切点传给 `qa_frames` 的 `shots_json` 降级通道；修复后《海风来处》ep01 的 15.033s 候选按切点降级并单列 `flicker_shot_cut=1`、G9 skipped 不再 fail，补用例 88 替身验证透传）；系列 `totalDuration` 与分集四舍五入之和不一致（69.45 vs 69.46 → 改为分集两位小数之和，补 10.1 断言）；`timeline.json` 顶层 `voice` 在无 `script.voice` 时误记默认 Yunxi（改为取声线计划主声线，与 design/tts 一致）。
  - 回执状态机：空模板 → `unbound`；绑定当前快照并填完 → `complete`、`next=done`；评审期间若发生并发改动，旧 gates 会如实报 S1/S4 fail，重跑 verify 后快照回到回执绑定值即恢复 `complete`；真实项目最终未把自测回执当独立评审。
  - 评审帧保护：真实目录放入 `user-shot.png` 与 `notes.txt` 后重跑 `verify --review`，用户文件原样保留并记入 `preservedFrames`，旧生成帧被替换。
  - 评审非阻断观察（未在本次修复）：单集 `out/publish` 仍默认 B 站 16:9 封面（系列封面固定 1920×1080/1146×717，未生成 9:16 竖版封面）；标题数据中的 ASCII 单引号会带进发布文案；G16 属 advisory 未列 waived；G9 音画同步对照在 pil 路线因 cues 无 events 仍未判定。
- **真实端到端暴露并修复的缺陷**：① `_gate_s4` 曾把真实单集按设计 skipped 的 `signoff/G9/G14/G16/G17` 一律当未完成，导致 `--strict --full-qa` 永远失败 → 引入 `S4_SKIPPABLE_IDS` 豁免并在 S4 detail/`episodes[].waived` 记录（已声明平台时 G17 skipped 仍阻断，G11/G12/G5 等仍阻断；用例 7.10）；② `REVIEW.template.md` 尾注自带 `<...>` 字样，导致按模板填完仍判 `unbound` → 改尾注措辞并补真实模板填写回归（用例 9.4）。
- **混合产线（P1-9，离线夹具验证）**：上游仓库级回归 `tools/series_footage_selftest.py`（不随本收编版分发）用合成产物覆盖 1 draw + 1 footage + 1 hybrid 合集、锚点锁定反例、F 门禁 fail/skipped、`--from-episode` 反提与系列多平台发布；**尚未用真实 ffmpeg 素材线端到端跑过混合合集**（真实素材线出片仍需 footage.py 的素材与 F 门禁产物；见 §11.6）。
- **无 ffmpeg 时的降级**：`series.py` 本身不编码；评审包抽帧会依次回退到复用 `work/review/frames`/`work/stills`，再回退到 ffmpeg；都不可用则 `framesMissing`，PACKET 写“无抽帧→无法验证”。本机 2026-12-28 已在带 ffmpeg/字体/依赖环境完成真实端到端（见上），换机仍需按本机条件重跑确认。
- **竖屏为 experimental**：`format.layout=portrait` 支持 `1080x1920`/`720x1280`/`540x960` 与 24/25/30/50/60fps，但版式与节奏未按系列逐集复核（参见 [portrait-and-motion.md](portrait-and-motion.md)）。
- `publish` 只生成本地物料，不自动上传、不调用平台 API；封面渲染依赖 `publishkit` 与可用字体，失败即报错（可 `publish.cover=false` 或 `--no-cover`）。
- **已补验（2026-12-28 第二轮）**：真实干净上下文评审者填写 `REVIEW.md`（独立子代理，非人类）；3 集横屏 `--platform bilibili` 与 2 集竖屏 `--platform douyin` 的真实 G17 验收；serif 字体族变体。仍未验证：人类评审者/真实平台播放器预览、3 集以上竖屏、不同机器与 Pillow/numpy 版本的像素级一致性。
- **ffmpeg 定位**：`exec_locate` 支持 `FILMKIT_FFMPEG` / `FILMKIT_FFPROBE` 显式覆盖，Windows 下自动加 `%LOCALAPPDATA%\Microsoft\WinGet\Links`（winget 新装、旧终端 PATH 未刷新时也能找到）；`series.py` 的评审抽帧与 `render.py` 同用此定位。
- 契约文件 `schemas/series.schema.json` 与 `schemas/series-style.schema.json` 描述 `series.json` / `series/style.json` 字段，执行校验仍以 `series.py` 的 `validate_series` / `_anchor_state` 为准。

---

## 11. 混合产线合集（P1-9）：footage / hybrid 集、反提锚点与多平台发布

### 11.1 `episodes[].mode` 与产物位置

| mode | 画面来源 | 单集契约 / 产物 | 系列锚点作用 | 单集门禁 |
|---|---|---|---|---|
| `draw`（默认，缺省） | 代码逐帧自绘 | `film.json` + 派生 `work/design.json` + `scenes.py`；`work/gates.json`、`work/sub.srt`、`QC-REPORT.md` | 全量 design（视觉/声音/节奏均派生） | G0–G17（与旧版完全一致） |
| `footage` | `footage.json` 登记的素材 + EDL | `episodes/<id>/footage.json`（或 `work/footage.json`）→ `footage.py --stage all`；`work/timeline.json`（`lines[]`）、`work/edl.json`、`work/sub.ass`、`work/footage-gates.json`、`out/QC-REPORT-footage.md` | **只锁声音/节奏/字幕参数**（见 §11.2），不派生 `design.json` | F1–F9（复用 `footage-gates.json`）+ 规格/平台核对 |
| `hybrid` | 素材打底 + `overlay.json` 小面积叠加（compose.py 形态 3） | `footage.json` + `overlay.json`（图层 png 相对集目录或绝对路径；`subtitle` 相对 work）→ `footage.py --stage all` + `compose.py --stage all`；产物同上 | 同 footage（叠加外观由 overlay 的 png 决定；锚点调色板/字体在绘制叠层图时参考） | F1–F9 + overlay 结构校验 + 规格/平台核对 |

- 找不到 `footage.json`（hybrid 还要求 `overlay.json`）→ `plan` 直接报错（NeedUser，退出码 2），不会静默回落到 draw。
- **未声明 `mode` 的 draw 集**若出现 `footage.json` / `overlay.json` 或 `intake.json` 的 mode=footage/hybrid，仍按旧规则被 S1 拒绝（不静默绕过锚点）。
- `_episode_asset()` 优先取集目录下的 `footage.json` / `overlay.json`，其次 `work/`；两份都有时以集目录为准。

### 11.2 锚点对素材线 / hybrid 集锁定什么（明确边界，避免「以为锁了其实没生效」）

| 锚点字段 | 素材线/ hybrid 对应 | 判据 |
|---|---|---|
| `audio.voice` | `footage.audio.voice` | 必须显式等于锚点声线 id（锚点为 `{mode:"edge_id",id:...}` 取 `id`；`wav` 模式无法映射 → S1 fail） |
| `audio.music.mode` | `params` → `audio.music{...}`；`file` → `audio.music_file` 同 basename；`off` → `music_gain=0` 且无 `music_file` | 三种模式分别校验 |
| `audio.music` 参数 | `footage.audio.music.{bpm,key,scale,mood}` | `strict`/`balanced` 锁 bpm+key+scale+mood；`loose` 锁 key+scale+mood（bpm 可偏离） |
| `audio.music.seed` | `footage.audio.music.seed` | 必须整数；`strict` 全等于锚点 seed，非 strict 每集互异（`footageedit` 无 seed 派生：由 `plan` 校验/作者按集写 `seed`） |
| `audio.music.duck_db` | `footage.audio.voice_duck_db`（缺省 6.0） | 写了 `duck_db` 就要求显式一致 |
| `pacing.lead` / `pacing.tail` | `footage.pacing.lead` / `.tail`（缺省 0.35 / 0.55） | 与锚点相等（量纲同为秒） |
| `visual.subtitle.size` / `.family` | `footage.subtitle.size`（缺省 46）/ `.family`（缺省 sans） | 字号相等；锚点指定字族时必须显式一致，未指定时仅接受缺省/`sans` |
| **不锁** | `audio.music.gain_db`、`audio.sfx`、`visual` 的版式/母题/字体/调色板 | `music_gain`（线性 0.05，受 F6「旁白/间隙 ≥12 dB」约束）与 `gain_db` 量纲不同不硬映射；素材线没有音效总线；画面来自素材本身 |

- S2（声音一致）对素材线集把 `footage.json` 投影成同一比较口径（`_footage_design_view`），响度/真峰取 `footage-gates.json` 的 `general.loudness.{I,TP}` 对照系列 `qa.loudness_min/max`、`true_peak_max`。
- S1 还会核对：`footage.video` 的宽/高/fps 与 `format.video` 一致；`footage.json` 的 title/lines(id 唯一、text 非空、shot.source 在 sources 内、shot.at 非负数字)/sources(id 唯一、path 或 url 非空)/kind 合法；hybrid 的 `overlay.json` layers[].png 存在、每层有 `bind` 或 `at`、声明的 `subtitle` 在 work 下存在；`work/footage-gates.json` 含 F1–F9 全部条目。

### 11.3 门禁与渲染

- **S3**：素材线集读 `work/timeline.json` 的 `lines[]`（总时长/镜头数取 `edl.json` 的 shots 数/语速按 `end-start` 或 `voice_*`），字幕可读性解析 `work/sub.ass` 的 `Dialogue:` Main 条（忽略 Note 出处卡）；系列模板片头/下集预告**不注入**素材线集。
- **S4**：素材线 / hybrid 集不读 `work/gates.json`，改读 `work/footage-gates.json`：F1–F9 任一 fail → S4 fail；F 门禁 skipped → 记「未完成」（非严格档 S4=skipped，`--strict` 下整体不通过）；另外复算 `footageqa._fingerprint(foot, edl)` 必须等于 `footage-gates.fingerprint`、`footage-gates.out` 必须指向本集成片（防旧 QA 冒充）；声明了 `format.platform` 时按平台规格复核交付尺寸+时长。draw 集的 G4/G17/G11/G12 判据保持原样。
- **S5**：素材线集台词读 `footage.json` 的 `lines`（若同时存在 `film.json` 一并纳入去重），不检查模板行；重复台词/开场相似度/标题去重/时长离散度照旧。
- **render**：`footage` 集执行 `footage.py --stage all`；`hybrid` 集先 `footage.py --stage all` 再 `compose.py --stage all`（`--root` = 集目录）。增量复用判据：成片与 F 门禁新鲜（指纹一致、文件存在）+ `state.json` 记录的素材输入指纹（`footage.json` + `overlay.json` + 锚点哈希）一致。预检不跑 filmcheck/precheck，改跑 §11.2 的素材线校验（一条不过→整批不跑）。
- **plan**：素材线 / hybrid 集不写 `design.json` / `series-film.json` / `proposal.json`，只写 `state.episodes.<id>.plan = {mode, assetHash, plannedAt}`；`propose` 的预览只取 draw 集（素材线集不伪造自绘预览帧）。
- 快照（`_snapshot`）：素材线 / hybrid 集额外纳入 `footage.json` / `overlay.json` / `footage-gates.json` 的 sha256（改素材、改叠加层、改 F 门禁都会让快照变 → 旧 verify/发布物料/回执过期）。

### 11.4 系列多平台发布（P1-8 系列侧）

`publish` 在原有 `series-publish.json/.md`、`series-index.md`、`playlist.json` 与 B 站横屏封面上追加：

- **竖屏封面**：`format.layout=portrait` 时保留旧 4 个 B 站横屏文件，另出 `out/publish/series-cover-portrait-1080x1920.png/.jpg`（`kicker="竖屏合集 · 9:16"`）。
- **多平台矩阵**（仅当 `series.publish.platforms` 非空或 CLI `--platforms` 显式给出；缺省不生成，保持旧产物集合）：
  - 每个平台键（`douyin`/`xiaohongshu`/`shipinhao`/`kuaishou`/`bilibili`；`shipinhao` 在 platforms.py 是 `wechat-channels` 的别名）写 `out/publish/series-platforms/<key>-series-publish.json/.md`：标题候选、简介、分集章节（按分集累计时长）、话题标签（由系列/分集标题启发式切段）、平台规格（来源档位原样保留）、交付核对（按 `format.video` 画布 + 总时长调 `platforms.check_delivery`）、启发式编辑档位标注；
  - 各平台封面 `out/publish/cover-series-<key>-<w>x<h>.png/.jpg`（尺寸取 platforms.py 的该平台画布；竖屏布局时 B 站另出 `cover-series-bilibili-1080x1920`）；
  - 单页规格表 `out/publish/publish-spec.md` 与校验清单 `out/publish/series-publish-manifest.json`（每文件 sha256+大小 + 快照/锚点/各集成片 sha256）。`status.publish` 在清单存在时逐项复验，文件被改/成片变化即 `stale`；`series.py publish --platforms douyin,bilibili` 可临时指定平台。

### 11.5 `--from-episode`：从一集已验收成片反提锚点候选（只读 + 人工确认）

```bash
python series.py --from-episode ep01 --dry-run          # 只读：打印候选 R 的 anchorHash 与和当前锚点的差异路径
python series.py --from-episode ep01                     # 写 draft 提案（候选 R）到 series/proposal.json 与 series/proposals/rev<N>/；不碰 style.json
python series.py from-episode ep01 --json                # 等价子命令写法
python series.py confirm --candidate R                   # 人工确认后才切换锚点（旧锚点自动备份）
```

- 前置：该集是 `draw` 模式且有 `work/design.json` 与成片；本集 `work/gates.json` 无 fail；若已有 `series/gates.json`，最近一次 verify 未 fail 且快照与当前一致（避免从有问题的集提取锚点）。不满足 → `NeedUser`（退出码 2）并说明原因。
- 反提流程：把该集 `design.json` 按 `_normalize_anchor` 规整成系列锚点形状（id=`<series>-anchor-r`、画幅对齐 `format.video`、去 `target_sec`）→ `validate_design`/`design_to_plan` → 算 `anchorHash` → 记录 `sourceEpisode`、`diffFromCurrent`（与当前锚点的 `_diff_paths`）与来源文件 sha256。
- **绝不自动覆盖** `series/style.json`：提案 `status=draft`、`chosen=null`；只有 `confirm --candidate R` 才写入。若反提候选与当前锚点 `anchorHash` 相同（同源派生），`confirm` 幂等登记候选、不改锚点设计、不产生备份；不同才备份旧锚点并提示受影响集数。
- 切换锚点后 draw 集需重跑 `plan` 重新派生；素材线 / hybrid 集需按新锚点参数同步 `footage.json`（S1 会点名偏离字段），并重跑 render/verify。

### 11.6 已知边界

- 只支持 hybrid **形态 3**（`footage.json` + `overlay.json` → `compose.py`）；hybrid 形态 1（`hybrid.py` 按段拼接）不在本次系列支持范围。
- 素材线集没有 `design.json` / `series-film.json` / `proposal.json`；`propose` 的锚点预览不包含素材线集。
- 素材线集的配乐 seed 不自动派生（`footageedit` 没有 seed 偏移参数）：非 strict 档由作者按集写 `footage.audio.music.seed`，S2 校验互异；strict 档要求全部等于锚点 seed。
- 混合合集目前只有上游仓库级回归 `tools/series_footage_selftest.py`（不随本收编版分发）的离线合成验证，未做真实 ffmpeg 素材线端到端；真实素材线出片前请按 [footage.md](footage.md) 先确保 F1–F9 产物齐全（含 `--stage accept` 让 F7 pass）。
