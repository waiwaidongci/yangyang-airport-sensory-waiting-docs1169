# yangyang-airport-sensory-waiting-docs

候机楼安静候机区时段和通达说明进入服务后，由机场候机空间指南权限回放流程输出附航站楼变更和可见范围的等候区查询交接。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/live.sqlite3 serve
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:19920/health
docker compose down
```

Compose 默认绑定本机端口 19920，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  domain/           持久化业务状态、约束和计算
    audiences.py       Maintain current audience profiles with sponsor and channel constraints.
    decisions.py       Use structured domain evidence and preserve exact quoted provenance.
    desk.py            Capture follow-up questions and enforce reviewed handoff state transitions.
    index.py           Retrieve snapshot-local evidence and produce extractive, reader-bound proofs.
    releases.py        Stage immutable source snapshots and cut over atomically to a reviewed edition.
    workflow.py        Wire each guide's actions through the same transactional operator interface.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 三块告示整套抄件核对

除安静候机区指南外，服务还承载“同一批 12 份抄件（4 套 × 3 块牌）、多套说法有出入的
整套抄件并入同一草案”的电话核对与排班流程：枚举自适应问牌决策树，给出最难一套的最坏通数
与按每份抄件加权的平均通数，按 Pareto 前沿和两头上限决定接班或退回草案；现场按返回的下一
问逐通核对，认定整套后才原子发布，柜台一次查询的三条引文同属认定套；迟到冲突回电按班号
留档双方原文且不改变当前版本。

```sh
python3 -m service --db state/boards-demo.sqlite3 demo --scenario fixtures/boards-demo.json
python3 -m unittest tests.test_board_verification -v
```

字段、动作别名、指标与并发性能约定见 [抄件核对流程说明](docs/BOARD_VERIFICATION.md)，
批次样例见 `fixtures/board-batch.json`。

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [三块告示抄件核对流程](docs/BOARD_VERIFICATION.md)
- [端到端演示](docs/SCENARIO.md)
- [备份与恢复](docs/OPERATIONS.md)
