# 受控修改实验（changekit.py）

> 适用：`<SKILL_DIR>/scripts/changekit.py`。

## 用途与边界

把“改一句台词/标题/设计参数后先看效果”变成可回退的实验，而不是直接覆盖正式工程：

- **输入范围**：只支持 `film.json` 与 `work/design.json` 的 JSON 改动；使用 JSON Pointer 补丁（`set` / `delete`）。不支持任意代码、模板注入、`scenes.py` 修改或二进制素材替换。
- **写入范围**：仅写 `work/experiments/<id>/`。`create` 保存基线副本；`patch` 只改候选副本；`run` 写该实验的对照报告与前后预览；正式 `film.json` / `work/design.json` 在 `apply` 前字节不变。
- **不调用模型 API**、不新增依赖。试渲使用 `previewkit.py` 的离线合成静帧与联系表；不是全片渲染、无旁白/配乐、不是正式 QA。
- **不做自动修复判断**：`run` 只跑 `filmcheck`（候选剧本契约）与 `precheck`（受限静态预检），不能代表 VMAF/ASR/版式/帧级等全部门禁通过；有歧义或未覆盖项必须人工复核。

## 典型流程

```bash
# 1) 建实验（默认 target=film.json；也可 work/design.json）
python <SKILL_DIR>/scripts/changekit.py create --project . --target film.json --json
# 2) 仅修改候选；ops 是 JSON 数组，path 以 / 开头，禁止修改内部/保留键
python <SKILL_DIR>/scripts/changekit.py patch --project . --id <exp-id> --json \
  --ops "[{\"op\":\"set\",\"path\":\"/title\",\"value\":\"新标题\"}]"
# 3) 写前后预览并比较 filmcheck/precheck（不改正式文件）
python <SKILL_DIR>/scripts/changekit.py run --project . --id <exp-id> --frames 2 --json
# 4) 用户看过并确认后才应用；must confirm，需 status=tested 且正式文件未变
python <SKILL_DIR>/scripts/changekit.py apply --project . --id <exp-id> --confirm --json
# 或放弃实验（只标记状态，保留证据）
python <SKILL_DIR>/scripts/changekit.py discard --project . --id <exp-id> --json
```

本收编版没有 Host 工具封装，直接用上面的 CLI：`apply` 不带 `--confirm` 一律拒绝，不写正式文件。

## 产物与判定

`work/experiments/<id>/` 下有：

- `META.json`：实验 id、目标、基线 sha256、状态（created/patched/tested/failed/applied/discarded）、轮次；
- `baseline/` 与 `candidate/`：基线、候选副本；
- `backup/`：仅成功应用前生成正式文件的备份；
- `runs/rN/COMPARE.json`：变更字段、两次检查摘要、前后预览的静帧/联系表路径与指纹；
- `runs/rN/before/`、`runs/rN/after/`：基线/候选预览帧与联系表。

`apply` 仅当实验状态为 `tested`（候选 `filmcheck` 通过且 `precheck` 未报错）、目标路径的当前 sha256 与创建时一致、并带显式确认时，先备份再写回；否则返回明确错误（`confirmation_required` / `not_passed` / `target_changed` / `already_applied` 等）。

## 预览限制（必须诚实说明）

- `previewkit.py` 使用离线合成时间轴与内置 1080p 画布/场景；竖屏或自定义 `scenes.py` 的实际成片效果可能与之不同。`COMPARE.json` 中预览失败/缺失不会冒充通过，且 `prechecks/filmcheck` 只覆盖静态预检和剧本契约。
- `run` 的候选检查通过 ≠ 成片门禁通过；应用后仍须按正常流程重新渲染受影响部分并验证指纹、签核与审片状态。
- 实验不改写评审包、台账或签核；正式内容变化后旧签核/回执自动失效的规则继续由既有流程负责。

## 合集（系列）工程里的边界

- 合集工程的单集 `work/design.json` 由 `series.py plan` 从系列锚点派生，**不要用本实验或手改去改它**：偏离必须写 `episodes/<id>/series-overrides.json`（按 strict/balanced/loose 白名单）后重跑 `plan`，否则 S1 风格身份门禁判 fail。详见 [series.md](series.md)。
- 受控修改实验只覆盖 `film.json` / `work/design.json` 的 JSON 补丁，不处理 `series.json`、`series/style.json`、模板或 `series-overrides.json`；合集级变更请走 `propose`→`confirm`→`plan` 流程。
