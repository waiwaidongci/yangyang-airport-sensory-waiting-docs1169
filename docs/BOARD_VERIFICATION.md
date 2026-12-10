# 三块告示整套抄件核对与排班（Board-copy verification）

西厅咨询台引用的三块告示（固定三块牌：开放时间、无台阶通达、临时关闭窗）曾因把同一摞抄件
按录入顺序倒放而整体换文。本流程把**几份说法有出入的整套抄件**放进同一个草案：编目员按
`(整套, 牌)` 登记每份抄件原文；送达顺序、复制件编号和“整摞多印一遍”都不影响计划与下一问。

现场保证候选整套中**恰有一套三块牌原文全对**。每通电话只问一块牌、只报一块牌的原文。值班员
按系统每次给出的下一问逐通核对，候选集合按答复过滤；只剩一套时立即认定并收线。

实现位于 [`service/domain/board_verification.py`](../service/domain/board_verification.py)，
动作在 `service/domain/workflow.py` 注册为 12 个规范动作及一百多个兼容别名，CLI 与 HTTP
（`POST /v1/actions/{action}`）共用同一事务入口。示例批次见
[`fixtures/board-batch.json`](../fixtures/board-batch.json)，可回放场景见
[`fixtures/boards-demo.json`](../fixtures/boards-demo.json)：

```sh
python3 -m service --db state/boards-demo.sqlite3 demo --scenario fixtures/boards-demo.json
```

## 草案形状

规范输入是一个草案对象（也接受 `draft` 信封、`copies/items/sheets`、`sets/variants/stacks`
等别名，字段名同时接受英文与中文）：

```json
{
  "draft_id": "board-batch-12",
  "batch_id": "batch-20261210-12",
  "scope": "west-hall-counter",
  "board_order": ["hours", "stepfree", "closure"],
  "board_labels": {"hours": "开放时间牌", "stepfree": "无台阶通达牌", "closure": "临时关闭窗牌"},
  "copies": [
    {"copy_id": "CP-alpha-hours", "set_id": "set-alpha",
     "board": "hours", "text": "西厅安静区 06:00–23:00 开放"}
  ]
}
```

同批 12 份抄件 = 4 套 × 3 块牌。归一化规则：

- 文本做 NFC 规范化并去除首尾空白，按 `(set_id, board)` 精确匹配；
- 草案指纹只覆盖“牌序 + 每套每牌原文”的矩阵，**与抄件顺序、`copy_id`、重复印次无关**；
- 同一套同一块牌出现两种不同原文会拒绝入库（说明分组错误，应拆成不同候选套）；
- 三块牌文本完全相同的两套视为同一说法（整摞重复录入），合并为一个认定单元并保留 `members`；
- 每份抄件在平均指标中各计一次权重（整套未附抄件时按每牌一份计权）。

## 两个排班数与 Pareto 选择

对草案枚举所有**自适应决策树**：每个节点选一块仍能分割当前候选格的牌，分支按答复原文展开，
叶节点为唯一整套。对每棵树计算：

- `worst_calls`（最难核的一套要打几通）= 最深叶深度；
- `average_calls`（把每份抄件各当一次真本的平均通数）= 按抄件权重加权的叶深度均值，
  同时返回精确分数 `average_calls_exact = {numerator, denominator}` 与等权套均值
  `average_set_calls`。

所有策略先做精确有理数的 Pareto 剔除：若另一问法在两个数上都不更大且至少一头更小，
该问法不会进入排班。`plan-board-verification` 返回：

- 选中策略的两个数（顶层 `worst_calls` / `average_calls`，及 `metrics` 与大量别名字段）；
- `first_question` / `first_board`：拨第一通前要问的牌；
- `frontier`：全部 Pareto 点（含每策略的树与每套通话数）；
- `by_first_board`：按首问牌分组的最优指标，便于排班员比较“先问哪块牌”。

选择规则可用 `prefer`（`worst` 默认：先最小化最坏通数再最小化均值；`average`；
`balanced`）、`first_board` 或显式 `strategy_id` 固定。

### 工时上限与接班/退回

`schedule-board-verification`（别名 `open-board-verification-shift`、
`accept-board-shift`、`schedule-board-shift` 等）在开班前接收两头上限：

- 通话数上限：`max_worst_calls` / `max_average_calls`（及 `worst_calls_cap` 等别名）；
- 工时上限：`worst_time_cap_minutes` / `average_time_cap_minutes` 或
  `worst_work_hours` / `average_work_hours`，配合 `minutes_per_call`（默认 1 分钟/通）。

在 Pareto 前沿中按所选偏好挑出**同时守住两头**的问法：成功则创建班（`shift_no` 为班号），
返回 `accepted:true`、`shift_id/shift_no/班号`、两个兑现数与第一问；没有任何问法能同时守关时
返回 HTTP 200 业务决定 `accepted:false`、`decision:"return_to_draft"`、`reason:"caps_exceeded"`
及前沿与违约明细，且不创建班。

## 现场核对循环

1. `schedule-board-verification` 返回第一问（`next_board` / `first_question.board`）。
2. 值班员照问，电话回报一块牌原文后调用 `submit-board-report`
   （别名 `answer-board-question`、`report-board-text`、`advance-board-verification` 等），
   入参 `shift_id`（或 `shift_no`/`班号`）、`board`、`text`；可用 `expected_call` 做回合 CAS。
3. 响应给出下一问（`status:"asking"` + `next_board`）或认定结果
   （`status:"identified"`、`set_id`、`identified_set`、`call_number`）。
4. 也可用只读的 `next-board-question`（别名 `get-next-board-question` 等）传入
   `answers` 重放任意答复序列而不落库；相同答复在相同归一化草案与同一棵树上必得相同下一问。
5. `simulate-board-verification` 把每个候选套分别当作真本走完整棵树，返回每条路径的通数与
   `metrics_are_realized`，用于核对“两个数都兑现”。

## 发布与柜台查询

- 核对期间 `query-current-board-notices`（别名 `find-board-notices`、
  `counter-board-query` 等）始终返回当前已发布版；新班认定前指针不动。
- 认定后调用 `publish-verified-board-set`（别名 `publish-board-notices`、
  `publish-board-set` 等）原子切到该套：`bv_current` 按 `scope` 单调换代，
  `bv_publications` 保留每代快照；响应与查询结果里三块牌的引文
  （`citations[*].set_id`）全部出自同一认定套，带 `reference` 指印与整结果 `proof`。
- 重复发布同一班返回 `changed:false`，不产生新代。

## 迟到回电与班号查档

`record-late-board-callback`（别名 `record-late-callback`、`submit-late-callback` 等）
按班记录迟到回电；若同一牌的原文与本班已采信答复不同，置 `conflict:true` 并保存
`accepted_text` 与 `late_text` 双方原文。该记录**不改变**班的认定、不移动发布指针，
柜台继续引用最近已核清的版本。`get-verification-shift`（别名
`lookup-shift-by-number`、`board-shift-transcript` 等）凭 `shift_id` 或数字 `shift_no`
（也接受中文键 `班号`）返回已采信答复时间线、全部迟到回电与冲突双方原文。

## 并发与性能

状态全部在 SQLite（WAL，`synchronous=NORMAL`），每个动作一个 `BEGIN IMMEDIATE` 事务；
计划是纯函数且规模为 3 块牌、12 份抄件（4 套），下一问只做树重放与少量主键查询。
`tests/test_board_verification.py` 的两柜台 HTTP 并发用例断言每次取下一问端到端
低于 180 ms（本机实测中位约 2–5 ms、并发直连分派最大约 16 ms）。

## 动作速查

| 规范动作 | 用途 |
| --- | --- |
| `stage-board-copy-draft` | 归一化并持久化多套抄件草案（同 id 同内容可重放） |
| `plan-board-verification` | 计算两个数、Pareto 前沿、首问与完整策略树 |
| `schedule-board-verification` | 按两头上限接班（开班返回第一问）或退回草案 |
| `next-board-question` | 读取/重放下一问（只读，可带 answers） |
| `submit-board-report` | 提交一通电话的一块牌原文，返回下一问或认定整套 |
| `publish-verified-board-set` | 认定后原子发布该套为柜台当前版 |
| `query-current-board-notices` | 柜台一次查询返回当前版三块牌统一引文 |
| `record-late-board-callback` | 登记迟到回电并标记与已采信答复的抵触 |
| `get-verification-shift` | 凭班号查双方报过的原文与核对时间线 |
| `list-board-copy-drafts` | 列出草案 |
| `list-board-verification-shifts` | 列出核对班 |
| `simulate-board-verification` | 逐套模拟路径，校验两个数兑现 |
