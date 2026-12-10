# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 三块告示整套抄件核对

同一服务还提供“多套说法有出入的整套抄件 → 自适应电话核对树 → 两指标 Pareto 排班 →
认定后原子发布 → 迟到回电按班留档”的动作族，完整字段、指标语义与示例见
[BOARD_VERIFICATION.md](BOARD_VERIFICATION.md)。规范动作：

`stage-board-copy-draft`、`plan-board-verification`、`schedule-board-verification`、
`next-board-question`、`submit-board-report`、`publish-verified-board-set`、
`query-current-board-notices`、`record-late-board-callback`、`get-verification-shift`、
`list-board-copy-drafts`、`list-board-verification-shifts`、`simulate-board-verification`。

这些动作另注册了大量 kebab-case 别名（如 `stage-board-copies`、`plan-copy-verification`、
`open-board-verification-shift`、`get-next-board-question`、`answer-board-question`、
`publish-board-notices`、`find-board-notices`、`record-late-callback`、
`lookup-shift-by-number`）；未显式注册但包含该领域词汇的动作名还会经过保守的模糊解析。
`GET /v1/actions` 返回全部已注册名称。端到端回放：

```sh
python3 -m service --db state/boards-demo.sqlite3 demo --scenario fixtures/boards-demo.json
```

