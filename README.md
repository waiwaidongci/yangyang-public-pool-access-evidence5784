# yangyang-public-pool-access-evidence

公共泳池升降台巡检记录和限时可用批件进入服务后，由游泳池无障碍升降台证据检索流程输出显示适用时段和有效巡检编号的入水指引。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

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
curl -fsS http://127.0.0.1:20018/health
docker compose down
```

Compose 默认绑定本机端口 20018，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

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
    handover.py        Shift review packs: six-slot drafts, preparation, corrections, signing basis, dominance and reader masking.
    index.py           Retrieve snapshot-local evidence and produce extractive, reader-bound proofs.
    releases.py        Stage immutable source snapshots and cut over atomically to a reviewed edition.
    workflow.py        Wire each guide's actions through the same transactional operator interface.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入（含 handover-pack.json 交班复核包场景）
scripts/             运维与验收脚本（load_review_packs.py：12 路 40 包 30 分钟浸泡）
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo、run、handover-demo 和 load-handover 快捷命令
```

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [交班复核包](docs/HANDOVER_PACK.md)：12 问询×5 核对、6 名额草稿/备料/签署、主导包规则、限阅遮蔽、重试去重与 12 路 40 包 30 分钟浸泡
- [备份与恢复](docs/OPERATIONS.md)

## 交班复核包快速体验

```sh
python3 -m service --db state/handover.sqlite3 seed-handover-shift --json '{}'
python3 -m service --db state/handover.sqlite3 demo --scenario fixtures/handover-pack.json
python3 scripts/load_review_packs.py --mode http-inproc --duration 20
```

`fixtures/handover-pack.json` 以 24 步走完 P1：6 项草稿 → 下一班备料 →
四份更正使 5 项转待补 → 班长按签署时点签署（保留草稿回看、决定依据与值班员
继续备料指引）→ 权限收窄后的三级遮蔽 → P2 因被 P1 主导而拒绝签署。
