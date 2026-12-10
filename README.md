# 盐堤门窗·暴雨备件配货

沿海维护库在长雨前规划窗板安装，需核对孔距样式、厚度、抗压等级、禁发和运抵时刻。

交接结果为在安装时点可履约并注明替换依据的配货库存行。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

正常样例首条结果为 `SF-01`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 接收窗板工位的开孔样式。
- 并行对型号、适配与抽检表查询。
- 核查实存和时限。
- 抽检员暂停进水的备件批。
- 调度员选可替换备件。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19822，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 码头领料留货

码头以纸上的**领料单号**作为留货凭据，各接班岗交接时沿用同一号码。`app/dock.py`
提供 SQLite（WAL）持久化的留货台账，规则与题面情景一一对应：

- **同号同量重登幂等**：同一 `order_no`、同批次、同报领件数的重复登记（含留货回执
  丢失后的原单重试）读回同一张留货结果，只产生一笔实际占货；同号不同量/不同批返回
  409。四个接班岗重登 17 块批次上那笔 1 块的单，可领余量保持 16（旧的重复占货会错成
  12），而不是再扣 4 次。
- **新单同量仍留货**：换一个 `order_no`，即使件数相同也独立占货、独立对账。
- **双联签数裁决**：一单随附「仓库联」「车队联」两栏签数且不一致时，按
  `resolve_decision` 的显式规则裁决——无联签按单头报领；各联一致按一致数；联间冲突时
  优先采用与单头报领数互证的那一联；都不吻合则按最小签数保守留货并标记复核。
  末班情景（只剩 4 块，单头报领 2，仓库联填 4、车队联填 2）裁决为
  **按「车队联」留 2 块**：车队联的 2 与报领 2 互证，对应不可缓的装车刚需；仓库联的 4
  含头车可不带的 2 块防进水备板，按 4 留货会占满余量、挤掉后车两扇缺板窗。留货结果
  （`basis_copy="fleet"`、`basis_label="车队联"`、`reserved_quantity=2`、
  `available=2`、`summary`）写明依据，下一岗查到的可领余量即为 2；后车再开新单领 2
  后，两单 2+2 与账面已留 4 完全对账。
- **并发与性能**：登记在 `BEGIN IMMEDIATE` 事务内用条件更新原子占货，余量不足整笔失败、
  绝不超卖；8 岗各连查 24 次共 192 次查货的 p95 验收上限为 120ms（本机实测台账直连
  p95 约 3.6ms、HTTP 全栈约 8.4ms）。

一键复演全部情景并输出核验报告（13 项检查）：

```sh
python3 -m app --db data/dock.sqlite3 dock-scenario
```

也可以分步使用 JSON 命令（根参数 `--db` 须在子命令之前；输入文件可用 `-` 读标准输入）：

```sh
echo '{"lot_id":"WB-17","on_hand":17,"name":"窗板批"}' | python3 -m app --db data/dock.sqlite3 dock-lot -
python3 -m app --db data/dock.sqlite3 dock-register examples/dock-reservation.json
python3 -m app --db data/dock.sqlite3 dock-query WB-END
python3 -m app --db data/dock.sqlite3 dock-orders --lot WB-END
python3 -m app --db data/dock.sqlite3 dock-reconcile WB-END
python3 -m unittest tests.test_dock -v
```

HTTP 侧新增 `GET /v1/dock/query`、`GET /v1/dock/orders`、`GET /v1/dock/reconcile`
（任一角色可查）与 `POST /v1/dock/register`（需 editor/publisher 角色），
幂等身份是请求体内的 `order_no`。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  dock.py            码头领料单号留货台账：同号同量幂等、联签裁决、原子占货与对账
  dock_scenario.py   17块/双联4对2/192查货/丢回执重试的端到端情景核验
  requisition.py     领料（requisition）语义命名别名入口
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    compatibility.py 查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
