# Tier 0 静态预检（0 帧，秒级）

> 何时读：剧本写完、还没开始 `--stage all` 的时候；或出片后想解释「为什么这次没有被 G13/G9 抓到」。
> 命令：`python <SKILL_DIR>/scripts/precheck.py [film.json] [--design work/design.json] [--platform douyin] [--work work] [--json]`
> 退出码：`0` 通过 / `1` 有 error（或 `--strict` 下有 warning）/ `2` 用法或读文件失败。

## 它补的是哪一类坑

`filmcheck` 查的是「契约」（字段/枚举/引用/时长对账）；`precheck` 把**出片后才知道**的四类缺陷前移到 0 帧：

| 判据 | 为什么出片后才知道 | 判据来源 |
|---|---|---|
| `statement` 大字被截 | 绘制器 `_draw_statement` 用 `[:24]` 硬截，成片末尾缺字；G13 只查框相交/越界，查不到「框内被裁」 | `assets/scenes.py` 的 `STATEMENT_MAX_CHARS`（单一真源，filmcheck 源码读取） |
| 大与字幕同句 | `big` 与 `sub` 相同则底部字幕带重复一遍；片中若还有一句「同一句不会上屏两次」，就自证矛盾 | `dup_big_sub`（warn，不是 error） |
| 构图原料缺失 | 声明 `type=stat` 却没 `stats[]`，绘制器静默退回大字构图 | `scene_payload_missing` |
| 版式同质化 | 同 `type` 连续超过 3 段，画面几乎一样，只有独立评审看得出 | `type_run` |

另有两条设计层风险（需要 `--design`）：深色主题 + `transition.kind=wipe`（擦边帧会被 G9 判单帧闪烁，实测 4 处误报，每次都要全量重渲）；`dip` 时长小于 0.2 s（叠化太快等于硬切）。

## 平台交付规格（G17 静态侧）

`precheck` 在汇总前调用 `platformcheck.check_platform`（与 `render.py --stage qa` 的 G17 同一个
`platforms.check_delivery` 判定，不复制阈值）：

- 平台来源：`--platform` 显式 > `film.json` 的 `platform` 字段 > `--intake` / `<work>/intake.json`
  的 `platform`（intake 推断，带 `platform_inferred` 警告，不当作确认）。都没有 -> `status=n/a`，
  同时写 `platform_absent` 警告（**不默认 generic、不冒充通过**）。
- 尺寸取 `film.video`（`width/height` 优先，其次 `out_width/out_height`，缺省当前画布）；
  时长**只取 `<work>/timeline.json` 的 `total`**，没有就记 `platform_duration_unverified` 并把块记
  `skipped`（按字数猜时长是第二套真源，不做）。
- `check_delivery` 的 fail（尺寸/比例/时长超限）与未知平台 id 会成为 `platform_*` 开头的 **error**
  行（退出码 1）；规格来源 observed/inferred、时长上限未核对、intake 推断、布局安全区/字幕带超出
  平台经验安全区写成 `platform_*` 警告。`--strict` 下这些警告同样导致退出码 1。
- `--json` 输出新增顶层 `platform` 块（`status` / `gate_status` / `resolution` / `spec` / `measured` /
  `fails` / `warns` / `unverified` / `advice`）。`platformcheck.py` 可单独跑、可 `--out` 生成
  Markdown 交付检查单（不联网、不上传）。

## 没查就明说

没有 `design.json` 时，转场/字幕/暗底三项**不会静默通过**：输出里有一条 `design_absent`，提示「这三项没查」。这是本项目的纪律：`skipped` 不等于通过。

## 什么时候可以跳过

- 纯修复（改一段台词、重跑受影响的段）且只动 `text`：`precheck` 会重点查容量与同句两现，仍有价值，建议跑（秒级）。
- 已经出过片、只想重跑 QA：`precheck` 不参与，直接用 `render.py --stage qa`。

## 与 Tier 1-3 的关系

`precheck` 是 Tier 0：它保证「结构上不可能出错」；Tier 1（抽帧目检）保证「看起来对」；Tier 2（一次全量 qa-quick）保证「门禁过」；Tier 3（交付档 + seal + 一轮评审）保证「拿得出手」。**Tier 2 过关后不要再改内容**——改一次就要重走 Tier 0 和 Tier 2。
