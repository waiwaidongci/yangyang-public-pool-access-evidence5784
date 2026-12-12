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

## 交班复核包动作

交班复核包子系统新增 20 余个动作（完整字段、指标口径、权限遮蔽与主导规则见
[HANDOVER_PACK.md](HANDOVER_PACK.md)），包括：

- 播种与核对：`seed-handover-shift`、`register-handover-inquiry`、
  `record-handover-check`、`register-handover-retry`、
  `register-shift-handover-record`、`reconcile-shift-handover`；
- 包生命周期：`draft-review-pack`、`read-review-draft`、`get-review-pack`、
  `read-signed-review-pack`、`list-review-packs`、`compare-review-packs`、
  `acknowledge-review-draft`、`record-pack-preparation`、
  `list-pack-preparation`、`publish-handover-correction`、
  `enter-pack-signing`、`sign-review-pack`、`current-handover-list`。

这些动作与既有动作一样通过 `POST /v1/actions/{action}` 调用，响应包在
`{"result": …, "replayed": false}` 中；领域内同包号同选择的重复草稿与重复签署
返回结果体中的 `replayed:true`。主导冲突返回 409 `pack_dominated`，其
`error.details.dominating_packs` 给出主导包。
