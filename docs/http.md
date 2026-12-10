# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/dock/query | 必传 lot_id，返回 on_hand、reserved、available |
| GET | /v1/dock/orders | 可选 lot_id，列出领料单及实际占件数、裁决联 |
| GET | /v1/dock/reconcile | 必传 lot_id，核对各单占用之和与账面 reserved |
| POST | /v1/dock/register | 领料登记/留货：order_no、lot_id、quantity、可选 copies |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

码头领料留货另有一套以纸上 `order_no` 为全局凭据的幂等规则：`POST /v1/dock/register`
在同一 `order_no` 且同批次、同报领件数时重放首张留货结果（响应带 `replayed:true`），
不重复占货；同号不同内容返回 409；新 `order_no` 即使件数相同也独立留货。`copies` 接受
`{"仓库联":4,"车队联":2}` 或英文键 `warehouse`/`fleet`。联签冲突按
`app.dock.resolve_decision` 裁决，响应中的 `basis_copy`/`basis_label`/
`reserved_quantity`/`available`/`summary` 交代按哪一联留了多少块及留后可领余量；
余量不足返回 409 `insufficient_stock` 且整笔不生效。查询类 dock 接口任意登录角色可用，
登记需 editor 或 publisher 角色。
