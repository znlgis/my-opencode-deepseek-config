# Tier 0 静态预检（0 帧，秒级）

> 何时读：剧本写完、还没开始 `--stage all` 的时候；或出片后想解释「为什么这次没有被 G13/G9 抓到」。
> 命令：`python <SKILL_DIR>/scripts/precheck.py [film.json] [--design work/design.json] [--json]`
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

## 没查就明说

没有 `design.json` 时，转场/字幕/暗底三项**不会静默通过**：输出里有一条 `design_absent`，提示「这三项没查」。这是本项目的纪律：`skipped` 不等于通过。

## 什么时候可以跳过

- 纯修复（改一段台词、重跑受影响的段）且只动 `text`：`precheck` 会重点查容量与同句两现，仍有价值，建议跑（秒级）。
- 已经出过片、只想重跑 QA：`precheck` 不参与，直接用 `render.py --stage qa`。

## 与 Tier 1-3 的关系

`precheck` 是 Tier 0：它保证「结构上不可能出错」；Tier 1（抽帧目检）保证「看起来对」；Tier 2（一次全量 qa-quick）保证「门禁过」；Tier 3（交付档 + seal + 一轮评审）保证「拿得出手」。**Tier 2 过关后不要再改内容**——改一次就要重走 Tier 0 和 Tier 2。
