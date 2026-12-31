# 质量门禁（方法论 G0–G8）

Agent 看不见画面、听不见声音，所以**验收必须脚本化 + 静帧目检**双轨。

> ## ⚠ 两套编号别混用
>
> 本页的 `G0–G8` 是**方法论分组**（按"查什么"分类，写给写剧本/写场景的人看）。
> `render.py` 落进 `work/gates.json` 与 `out/QC-REPORT.md` 的，是**运行时账本 id**（按"哪一步判"排）。
> 两套编号**有重名但不同义**，看到 `G0` 先确认是哪一套：
>
> | 本页（方法论） | 账本 id（运行时） | 关系 |
> |---|---|---|
> | G0 内容门禁：上屏数字可溯源 | `G0` 渲染前资源预检 | **同名不同义**：账本 G0 查字形/字体/TTS/web 页，不核对数字出处 |
> | G1 帧级门禁（确定性/单帧预算/元素存在性） | — | 人工/代码评审，不进账本 |
> | G2 静帧门禁（母版预览目检） | `signoff`（`stills` 闸） | 目检结论走人工签核 |
> | G3 音频门禁（音效/混音/母带） | `G5` 响度/真峰 | 账本只查成片级的两个数 |
> | G4 成片门禁（容器/时长/锐度/字幕/黑帧） | `G4` 容器 · `G5` 响度 · `G6` 锐度比 · `G7` 字幕条数 · `G8` 黑帧 | 账本把 G4 拆成 5 行 |
> | G7 时间层门禁（闪烁/空窗/同步） | `G9` 帧级深检 | **同名不同义**：账本 G9 才是时间层 |
> | G8 页面层门禁（web 文字重叠/出画） | web 引擎 qa_text 结果 | 只有 `--engine web` 才有 |
> | — | `G10` 词级时间戳 · `G11` VMAF/SSIM · `G12` ASR 回读 · `G13` 版式文字冲突 · `G14` 卡点网格 · `G15` 时长下限 · `G17` 平台交付规格 · `R1` 独立终检评审包 | 详见 [delivery-gates.md](delivery-gates.md)、[word-timeline.md](word-timeline.md)、[frame-qa.md](frame-qa.md)（G13）与 `SKILL.md` §7 |
> | — | `S13` 跨设计剪影可区分（**离线检查，不进账本**） | 不是账本 id：`tools/silhouette_qa.py` 渲合成剧本比设计骨架，由 CI 与 selfcheck 第 55 条守判据 |
>
> 一句话记法：**本页 G0–G8 是"查什么"，账本 G0 + G4–G17（另 R1 独立终检）是"哪一行判"**；`S13` 是离线检查编号，
> 永远不进账本（早期文档把剪影写成 G13，与账本 G13 版式文字冲突撞车，v2.7.3 起统一为 S13）。
> 账本里**没有** `G1`/`G2`/`G3`：`G0` 之后直接从 `G4` 开始（容器），人工目检走 `signoff` 的 `stills` 闸，不进 gate matrix。

## G0 内容门禁：上屏数字可溯源

| 判据 | 做法 |
|---|---|
| 每个上屏的数字/年份对得回编号 | 建 MARK 表：数字 → 出处链接 |
| 无出处不上屏 | 单独黑名单文件，写清"为什么不行、实际是什么" |
| 口径一致 | 同一数字在剧本/字幕/画面里表述完全相同 |
| 因果表述正确 | 人工复核（这类错误最容易被评论区抓）；机制类断言先对真实数据跑只读探针再上屏（见下） |

真实收益：75 条主张 + 25 条黑名单，抓出 8 处硬伤。

探针纪律（2026-12-30 课程线沉淀，配合 `factcheck.py` / G21 数字溯源）：文案里的机制/因果断言
（“无效几何缓冲会自相交”“点判断会互相矛盾”一类）先写进按集工作目录的只读探针（如
`work/failure_facts.json`，记录 shapely/GEOS/pyproj/GDAL 本机版本）实测可复现性：**复现到的数字与现象
才允许上屏**并写进 FACTS；未复现的断言不得写成“实测”——改写为可复现的等价演示，或保留通用表述并在
FACTS 口径边界注明“通用风险，本机版本未复现 + 环境版本”。反例：口播“缓冲后自相交”在本机
shapely 2.2/GEOS 3.15 未复现（直接 buffer 不报错），按本纪律改为“buffer(0) 与 make_valid 结果不同”
的实测演示后，独立评审不再判阻断。

## G1 帧级门禁（渲染期）

| 判据 | 阈值 | 怎么查 |
|---|---|---|
| 确定性 | 0 处 random/time() | grep 统计 |
| 无状态 | 模块级只缓存静态几何 | 代码评审 |
| 单帧预算 | ≤ 150 ms（浏览器）/ ≤ 25 ms（PIL） | 代码里计时并打印 fps |
| 段尾停住 | 最后 2 s 两帧逐像素相同（关掉噪声后） | 断言 |
| 元素存在性 | 该有的标题/淡入都出现 | **最难，见下** |

**"元素存在性"是分水岭**：画面"能出图"时，最难发现的是"该有但没有"。字段改名（`act.t0` → `act.start`）后，全片十幕淡入与图名框静默失效，零报错。解法：改名后必须跑 `snap` 抽帧对比。

## G2 静帧门禁（每段交付前）

```bash
python -c "
import filmkit as K, scenes
from filmkit import snap
for t in (0.6, 3.0, 6.5):
    img = scenes.draw_frame(scene, t, 8.0, t, script, int(t*30))
    img.save('qa/scene_%s.png' % t)
"
```

必须检查四件事：没有空白帧、没有元素出画、字幕没被挡、构图有重心。
交付报告里要写"**已用 read 亲眼确认**"+ 预览文件名。这是把"agent 看不见"转成流程约束。

## G3 音频门禁

| 判据 | 阈值 |
|---|---|
| 单条音效 QC | **以 `sfxkit.qc()` 的实际判据为准**（削波 > 0、真峰 > -0.1 dBTP、直流 > 0.002、开头跳变 > 0.1、结尾残留 > 0.01、峰值 < -24 dBFS、10k 占比 > 25%、<60 Hz 占比 > 45%、频谱平坦度、机械感、包络起伏、左右相关） |
| 同 seed 双渲染 | 逐采样相同 |
| 无 NaN/Inf | 0 |
| 循环无缝 | 接缝跳变比 < 1.5 |
| 全程有声 | 每 20 s 窗口 RMS > 0.002 |
| 旁白突出 | 旁白窗 vs 间隙窗 RMS 差 ≥ 12 dB |
| 母带 | -16 ± 0.5 LUFS，真峰 ≤ -1 dBTP |

## G4 成片门禁（可复制）

```python
errors, warns = [], []
pr = K.probe(film); f = pr["format"]

# 容器
assert f["duration"] > 0
v = [s for s in pr["streams"] if s["codec_type"] == "video"][0]
# 比的是**交付规格**不是内部构图。qa_report(expect_w=, expect_h=, expect_fps=) 会从
# timeline.json 的 video 块取期望值；缺省回落 1920x1080@30。
assert (v["width"], v["height"]) == (W, H)   # W/H 这里代表交付宽高，不是 1920x1080 常量
assert any(s["codec_type"] == "audio" for s in pr["streams"]), "无音轨"

# 时长
assert abs(float(f["duration"]) - frames / FPS) < 0.5

# 响度
lo = K.loudness(film)
assert -17.5 <= lo["I"] <= -14.5, lo
# ⚠ 不要写 lo.get("TP", 0)：缺键时 0 会被当成"合格"，门禁静默失效
assert "TP" in lo, "真峰没测到（ebur128 需要 peak=true）: %s" % lo
assert lo["TP"] <= -1.0, lo

# 锐度比（编码损失）——比码率下限可靠
# ⚠ ref 必须是场景函数在 t=dur*0.3 重新渲染的原图；用成片自己抽帧会让 ratio 恒 ≈ 1.0
ref = draw_frame(scene_at(dur * 0.3), ...)          # 或 render.py 的 st_qa 传 ref_img=
q = K.encode_quality(film, None, at_sec=dur * 0.3, ref_img=ref)
assert q["ratio"] >= 0.85, q

# 字幕条数 = 剧本句数（查"静默丢字幕"）
assert K.write_srt(tl["scenes"], tmp_srt) == len(script["lines"])

# 黑帧（首尾之外）
assert K.detect_black(film) == 0
```

## G5 完整性与一致性

| 判据 | 做法 |
|---|---|
| 分块无缺口 | 按**绝对起始帧**命名，拼接前列出帧号区间找洞 |
| 字幕条数 = 句数 | `len(scenes) == len(script["lines"])` |
| 字幕时间不交叠 | `sub_window` 已保证，但仍要断言 |
| 末条字幕 ≤ 总时长 | 断言 |
| 上屏数字都在 MARK 表 | 解析画面文字与 FACTS 交集 |

## G6 交付清单

```
out/
  film.mp4            成片（CRF18 / -16 LUFS / faststart）
  film.srt            外挂字幕
  stills/             6–8 张剧照
  sheet.png           全片联系表
  QC-REPORT.md        上述所有判据的实测值
```

**交付文档要写实测值，不要写"已完成"**：
```
时长 30.37 s / 1920x1080 / h264+aac / 0.58 Mbps
响度 -16.6 LUFS / LRA 2.4
锐度比 0.93（原始帧 1204 vs 解码 1120）
字幕 4 条 = 剧本 4 句
黑帧 0 / 静音 0
```

## 编码质量门禁的实测依据

同一画面、三种导出方式（本机实测，1080p30，90 帧，payload 为渐变+卡片+文字）：

| 方式 | 耗时 | 速度 | 结论 |
|---|---|---|---|
| PIL → rawvideo 管道 → libx264 | 0.89 s | **100 fps** | 推荐 |
| PIL → cv2.VideoWriter(mp4v) → 重编码 | 1.71 s | 52 fps | 二次有损，慢一倍 |
| PIL → PNG image2pipe → libx264 | 2.76 s | 33 fps | PNG 编码开销大 |

默认走 rawvideo 直通；PNG 只在需要无损中间件时用。

## 码率不是质量指标

暗色简洁内容用 CRF18 出来只有 0.5–1 Mbps，这是正常的——x264 在低细节区域不需要更多比特。真实项目里踩过的坑：一条 1080p30 科普片用 `cv2.VideoWriter` 中间层 + CRF19 重编码，成片 1.1 Mbps，文字明显发软。

**用"锐度比"替代码率下限**：

```python
q = K.encode_quality("out/film.mp4", "work/qa/snap.png", at_sec=12.0)
# {'sharp_ref': 1204.0, 'sharp_dec': 1120.3, 'ratio': 0.9305}
```

- ratio ≥ 0.92：好
- 0.85–0.92：可接受（文字可能略软）
- < 0.85：**必须降 CRF 或提 preset**


---

# 时间层门禁（G7）与页面层门禁（G8）

> G0–G6 都是"某一帧/某一条音效"层面的检查。**时间层检查的是"看完全片才能发现的问题"**：
> 单看任何一帧都正常，整片看下来却"一帧白闪过去了""这段没东西看""这一下没有声音"。

## G7 时间层门禁（`qa_frames.py`）

```bash
python qa_frames.py out/film.mp4 --cues work/cues.json \
       --out work/qa/deep.json --png work/qa/deep.png
```

| 判据 | 阈值 | 报告字段 | 失败说明 |
|---|---|---|---|
| 单帧闪烁 | 0 条 | `flicker[]` | 只亮一帧、前后帧都正常（`bbox` 指出位置） |
| 画面空窗 | 首尾外 0 段 | `black_windows[]` | ≥0.8 s 平均亮度极低 |
| 音画同步 | `\|dt\| ≤ 60 ms` | `sync[]` | 视觉事件与 cue 的时间差 |
| **画面长时间静止** | 连续 6 s 内最活跃 8×8 块 0.5 s 漂移 ≤ 1.5 级灰度 | `warnings[]` | warning：可能卡帧，也可能是刻意定版 |
| 音画同步"没在查" | `sync[]` 为空且 `sync_info.judged == 0` | warning（默认）/ error（开 `QA_REQUIRE_SYNC=1`） | **最危险的一条：看起来零超差，其实一条都没查** |
| 时长复核 | 与预期差 ≤ 0.5 s | `errors[]` | error：独立于容器层再查一次 |
| 响度曲线 | 无 >12 s 低于 -40 LUFS | `loudness[]` | warning：长段无声 |

> **画面静止的判据是"最活跃 8×8 块在 0.5 s 内的漂移"**，详见 `references/frame-qa.md` §2.4b。
> 不要用"全帧平均亮度 3 s 波动 < 2%"这类公式：全帧均值对逐字入场/数字滚动这类局部动画
> 天生不敏感（自带示例片会误报 4 段）。

### 单帧闪烁的判据（照抄实测有效的做法）

```
d[t] = | F[t] - (F[t-1] + F[t+1]) / 2 |        # 逐帧、160×90 灰度、8×8 分块取最大块均值
异常 = d[t] > 阈值 且 d[t-1] 与 d[t+1] 都低于阈值（孤立性）
```

**必须排除"设计好的重击"**：闪白/震屏/冲击环会写进 `events`（web 引擎由页面导出，
PIL 引擎写进 `cues.json`），检出的时刻与之相差 < 0.2 s 就不算缺陷。

实测参考值（同一部片子）：正常运动画面 d ≤ 6，真正的单帧 bug d = 10–15。
**没有量过一次的片子，不要凭感觉定阈值。**

### 常见的三类单帧 bug（都踩过）

1. **位移/推力没归零**：某段结束时还挂着 0.8 个单位位移，下一帧跳回原位——所有粒子多画一帧径向拖尾。
   → 让推力在结束前 0.05 s 平滑归零。
2. **粒子贴镜头过曝**：按面积补偿亮度时，离镜头 1 个单位的粒子被放大 70 倍。
   → 补偿封顶 + 3.5 单位内淡出。
3. **转速/相位突变**：换参照轴、改转速后一帧跳一截。
   → 连续积分而非查表；平滑半径与突跳分量分离。

## G8 页面层门禁（仅 `--engine web`）

```bash
python webengine.py textqa ./web/index.html --step 0.2
```

| 判据 | 阈值 | 说明 |
|---|---|---|
| 文字重叠 | 0 处（重叠面积比 ≥ 8% 才算） | 卡片/标注/HUD 互相压住 |
| 出画 | 0 处 | 包围盒超出 1920×1080 边界 6 px |
| 一闪而过 | 0 处 | 存在时长 < 0.6 s 的文字没人读得完 |
| 从没露面 | 0 处 | 有文字内容的元素全片没显示过（改名后最容易静默失效） |

**"元素存在性"是分水岭**：画面"能出图"时，最难发现的是"该有但没有"。
字段改名（`act.t0` → `act.start`）后，全片十幕淡入与图名框静默失效、零报错。
页面层的 `never` 列表就是专门抓这个的。

## 三层质检合起来的交付话术

交付时不要写"已完成"，写实测值：

```
容器：1920x1080 / 30 fps / h264+aac / 48 kHz / 时长 389.02 s
信号：-16.3 LUFS / 真峰 -1.2 dBTP / 锐度比 0.94 / 黑帧 0 / 字幕 86 条 = 剧本 86 句
时间：单帧闪烁 0 / 画面空窗 0 / 音画同步最大偏差 38 ms
页面：文字重叠 0 / 出画 0 / 一闪而过 0 / 从没露面 0
自检：python selfcheck.py -> PASS <实测条数> / FAIL 0 / SKIP 0
```

`<实测条数>` 照 selfcheck.py 的真实输出填（当前 **150 条**），**不要抄示例里的旧数字**：
这一行写死过两个过时值（先是 70、后来 85），而 selfcheck.CASES 早已不是那个数——
死数字正是文档漂移的源头。仓库里总数口径的唯一真源是 `selfcheck.CASES`；
本收编版没有 CI 的文档总数门禁，改总数时以脚本实际输出为准。
SKIP 必须写成 0 或逐项说明原因：SKIP != 通过。

## 附：SKILL.md 正文迁入（原 4 画质清单（这几项决定像不像专业片））

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 4. 画质清单（这几项决定"像不像专业片"）

- **亮度与层次**：暗底 (`#0a1420`) + 顶部亮 accent；不要纯黑纯白，用户屏幕会吃掉渐变。
- **字重与字号**：大字 84–96px、副标题 34–38px、字幕 46px；中文用 `msyhbd.ttc`（微软雅黑粗体）。
- **字幕**：≤ 2 行、单行约 24 个中文字、带半透明背板、`y ≥ 872`。
  实际折行看的是**像素宽度**（`fit_sub_lines` 按 `max_w=1560 px` 自动折），24 字是"大致上限"并非硬校验
  ——`SUB_MAX_CHARS=24` 这个常量目前**没有被任何代码引用**，别指望它拦你。
- **节奏**：每 3–6 秒要有视觉变化（新卡片 / 位移 / 数字滚动）；静止超过 6 秒观众就走。
- **镜头**：只做 3–15% 缓推，不要大幅拉远拉近。
- **调色**：整片一个主色 + 一个强调色，别超过 4 个色相。
- **音频**：母带 -16 LUFS / 真峰 ≤ -1 dBTP；旁白比间隙响 12 dB 以上；AAC 前留 1.4 dB 余量。

**素材线 / hybrid 底片还要过 F8、F10、F11 与素材预算**（F1–F11 查素材治理、成片对齐、台账/区间/词级不变量与接缝静音：F8 量"画面够不够"，F10 查源哈希台账/区间不重叠/粗剪映射一致，F11 以 advisory 量接缝静音；细则见 [references/footage.md](footage.md)）：

- **素材预算**（`footagekit.source_budget`，按片长反算独立来源数）：
  `recommended = max(3, ceil(分钟数 × 3))`（推荐 **3 个独立来源/分钟**）、
  `minimum = min(recommended, max(3, ceil(分钟数 × 2)))`（硬下限 **2 个/分钟**），
  两条线都再夹一个**绝对下限 3 个**。低于硬下限时 `--stage edl` 就直接 `SystemExit`，不等切完镜。
- **F8 素材多样性**（`footageqa.f8_source_variety`，已注册进 `GATES`，素材线门禁集是 F1–F11）：
  `distinct < 硬下限` → **fail**；`< 推荐` → **pass + warning**；单源连续 ≥3 镜、重复取景窗 >0 → warning。
  `footage.json` 写 `"licensing": {"allow_sparse_sources": true, "why": "..."}` 才记 **skipped**。
- **F10 素材台账 + EDL 不变量**（`footageqa.f10_footage_ledger`，硬门禁）：每个被 EDL 用到的源算 sha256 记 `work/source-ledger.json`（首次入账为基线；换源哈希不一致 → **fail**，重跑仍报，删台账才重新入账）；非图片源同一 EDL 里区间 `[at,at+len)` 重叠 >0.05s → **fail**（图片复用合法；确需复用视频段在 `edl.json` 顶层写 `reuse_allow: {why}` 显式降级为提示）；有词级时间戳时核对映射误差 ≤6ms / 词落本镜窗口 / 成片时间轴单调（切点切词只进 advisory）；套用粗剪的 EDL 必须与 `work/roughcut.json` 的 `confirmed`/`candidate_sig`/timemap 一致。
- **F11 接缝静音（advisory）**（`footageqa.f11_seam_silence`，`ADVISORY_GATES`）：成片 16k/10ms 帧、阈值=底噪+6 dB；相邻旁白句接缝的前后语音间隙对照 joincheck 目标——句间 **0.17–0.30s**（成片按 `pacing.lead+tail` 排轴时并上 `pacing_gap±0.10s` 核对）、句内 **0.05–0.15s**；超区间 status=fail 但**不阻断交付、`--strict-qa` 不升级**，报告写"有条件通过"并保留告警。
- **粗剪决策层**（`footage.py --stage roughcut`）：只产候选写 `work/roughcut.json`（默认 `confirmed=false`，`--list` 只列不写、`--audition` 出接缝试听与切点联系表）；单源删除 >35% 或 >400 段直接 fail（`RoughcutCapError`，提示先 `--list`）；接缝气口句间 0.18s（0.17–0.30）/句中 0.11s（0.05–0.15）；中文口癖只认独立成句/句首；`--confirm` 后 `edl` 才按 timemap 把 `shot.at` 从原片秒数映射到粗剪后时间轴，未确认不消费。
- **字幕阅读负载提示档**（`sublint.py`）：17 CPS 仍是硬上限（`cps_too_high` error）；中文/日文 8 CPS、英文 12 CPS 为 advisory 提示线（`level='warn'`、`code='cps_warn_high'`），默认调用不产 warn 行（既有输出/退出码不变），需显式 `--warn-cps 8` 或 `--language zh` 启用；只有 warn 时 CLI 仍 exit 0。
- 逃生口：`footage.py --allow-sparse-sources`（低于硬下限也继续，F8 仍记 fail 的旁路说明）、
  `--allow-missing-sources`（有源下载失败也继续；默认 fail-closed）、`--ignore-roughcut`（不套用已确认粗剪）、`--stage roughcut --filler-lang none` / `--max-remove-ratio` / `--max-cuts`（粗剪规则与硬上限）。

## 附：SKILL.md 正文迁入（原 11 验收话术）

> 以下是 SKILL.md 瘦身时**原样迁移**的内容（为避免「精简即丢信息」，一字未改）；与本文上文重复处以上文细则为准。

## 11. 验收话术（不要自我宣称"做好了"）

交付时必须能贴出：
1. `ffprobe` 的时长/分辨率/码率
2. `ebur128` 的积分响度与**真峰**（两个数都要，只有响度不算）
3. 编码锐度比（≥0.85）**并说明参考帧来自场景函数重新渲染**
4. 联系表路径 + "已用 read 亲眼确认"的**具体观察**（不是"看起来不错"）
5. 字幕条目数 = 剧本句数（无静默丢失）
6. `python selfcheck.py` 的 PASS 计数
7. **帧级深检的三个数**：单帧闪烁 N 条 / 画面空窗 N 段 / 音画同步超差 N 条
   （有 web 引擎时再加页面层的 文字重叠 / 出画 / 一闪而过 / 从没露面 四项）
8. **新门禁的数**：G10 词级（N 句 / M 词、末词偏差）、G11 的 **VMAF 与 SSIM**（外加用了多少帧）、
   G12 的**字符召回**。这三项若在报告里是 `skipped`，要说明为什么没跑（模块缺失 / web 引擎 / 显式关闭），
   **不能只字不提**。

> **不要口头复述这些数字**：`out/QC-REPORT.md` 是机器生成的交付凭据，
> 照抄报告里的"实测值"即可；报告里的 `skipped` 项必须逐项说明为什么没执行。
>
> 完整示例（本技能自带示例片的实测，可以照这个格式抄；**数字每次跑会差一点**——
> TTS 实测时长、AAC 编码都会让真峰/响度/锐度在小范围内浮动，别 chasing 小数点）：
> ```
> 容器：1920x1080 / 30 fps / h264+aac / 48 kHz / 时长 30.10 s / 1.00 Mbps
> 信号：-16.0 LUFS / 真峰 -1.2 dBTP / 锐度比 1.01 / 黑帧 0 / 字幕 4 条 = 剧本 4 句
> 时间：单帧闪烁 0 / 画面空窗 0 / 音画同步超差 0（本条为 web 引擎或写了 visual_at 时才有意义）
> 词级：4 句 / 64 词 / 末词偏差最大 0.09 s（G10）
> 画质：VMAF 97.22 / SSIM 0.9928 / 870 帧（G11，参考帧由场景函数重渲）
> 回读：字符召回 0.803（G12，faster-whisper small；中英混排专名会掉分，< 0.72 才 fail）
> 自检：selfcheck PASS <实测条数> / FAIL 0 / SKIP 0
> 音频：work/score.json 的 variation 非 0（指纹参与了结构变奏）、audio_similarity --strict 全 PASS
> 目检：work/qa/sheet.png，四帧分别为开场星射线、五步成片卡片、画质三件事卡片、收尾居中大字；
>       字幕黑底白字不压正文，大字边距均匀，无空洞帧。
> ```
>
> 总数别从示例里抄：发版前跑一遍把真实值填进去。真源是 `selfcheck.CASES`（当前 150 条断言）；
> 本收编版没有 `ci_check.py` 的自动比对，写文档时以脚本实际输出为准。

> 自查口令：如果一条门禁从来没失败过，先确认它是不是根本测不到。


---

## 2026-12 门禁补强索引（G18–G22 + P1-10）

| 项 | 模块 | 文档 |
|---|---|---|
| 运动健康 / 首帧 / 纯色闪 / 冻结×有声 / 母版前静止探针 | `qa_frames.py`（`report` 新增 `motion_health`/`hook`/`first_frame`/`flash_colors`/`freeze_audio`；`pre_freeze_probe`；`--no-motion`/`--pre-freeze`） | frame-qa.md §7 |
| 屏幕文字真实性体检（对比度/最小等效字号/遮挡/数字可追溯） | `qatext.audit_scan`（G21；落 `work/qa/text_audit.json`；`filmkit.subtitle_meta_*` 字幕框钩子） | delivery-gates.md §8.4 |
| 声明式变更校验（SSIM/PSNR + 0.1 s 音频 RMS/相关） | `changecheck.py`（G18；`--expect-changed`/`--expect-audio-changed`/`--expect-removed`；落 `work/qa/changecheck.json`） | delivery-gates.md §8.1 |
| VMAF v1 / CAMBI / 最差帧 / dist-delay / 非有限指标拒绝 | `qavmaf.py`（默认 v0 不变；`--vmaf-model`/`--vmaf-model-path`/`--cambi`/`--dist-delay`） | delivery-gates.md §8.6 |
| 字幕逐词高亮（可选，默认关）+ 切缝丢词 advisory | `filmkit.draw_subtitle(highlight=, t=, highlight_color=)` / `highlight_kwargs`；`qaasr.cut_word_loss` | word-timeline.md §7、delivery-gates.md §8.5 |

**判据版本提示**：新判据均为 advisory，规则版本随报告字段（`qa_frames.__version__`、`qavmaf.__version__`、
`changecheck/1`、`text-audit/1`、`qaasr/1`）落盘；升级阈值时请同步更新本文档与对应模块常量注释。

