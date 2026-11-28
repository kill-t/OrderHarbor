# OrderHarbor · 电商订单智能客服 Agent

后端使用 **Python 3.12 + FastAPI**。MySQL 保存用户、商品和订单，Redis 保存缓存、客服会话和待确认操作。客服支持本地演示和兼容 Chat Completions 的模型网关。

- [客服能力](#客服能力)
- [运行与配置](#运行与配置)
- [接口与代码入口](#接口与代码入口)
- [测试](#测试)

## 客服能力

| 能力 | 实现与安全边界 |
| --- | --- |
| 查询商品、低库存商品 | `search_products`，由业务服务查询，不是模型编造库存 |
| 查询本人订单列表 | `list_my_orders`，身份来自后端鉴权，不接受模型指定用户 |
| 查询订单状态 | `get_order_status`，业务层再次校验归属 |
| 申请取消订单 | `prepare_cancel_order`，只准备确认操作，不立即修改订单 |
| 用户确认取消 | 后端验证单次、5 分钟有效且绑定用户/会话的令牌，再执行取消返库事务 |
| 售后和配送政策问答 | `search_knowledge`；默认使用 BM25，可开启 pgvector 与 RRF |
| 失败与人工转接 | 投诉、模型重复调用或达到工具调用上限时返回人工交接信息 |

“转人工”目前是返回交接信息，尚未接入真实坐席平台；不提供支付退款、实际退货、修改地址、发票或物流轨迹查询接口。知识库为模拟电商政策，不是实际商户承诺。

## 运行与配置

在仓库根目录启动 Docker Desktop，再执行以下命令。

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up -d --build --wait
```

Windows 也可以用 `./start-local.ps1` 启动、`./stop-local.ps1` 停止，或按 [本机启动说明](LOCAL_SETUP.md) 单独启动 Python API。演示账号为 `demo / demo123456`。部署前设置独立的 `AUTH_SECRET` 并更新演示账号密码。

| 地址 | 用途 |
| --- | --- |
| http://127.0.0.1:8080/user | 登录 |
| http://127.0.0.1:8080/agent | 客服对话、工具结果、取消确认 |
| http://127.0.0.1:8080/order | 订单管理 |
| http://127.0.0.1:8080/product/all | 商品管理 |
| `GET /health`、`GET /ready` | 存活与数据库就绪检查 |

默认 MySQL 和 Redis 分别绑定 `127.0.0.1:13307` 和 `127.0.0.1:16379`。可用 `ORDERHARBOR_API_PORT`、`ORDERHARBOR_MYSQL_PORT`、`ORDERHARBOR_REDIS_PORT` 调整宿主机端口。若 8080 已被占用，可在 `.env` 设置 `ORDERHARBOR_API_PORT=8081`。

示例配置使用本地模式。真实模型可在本机 `.env` 设置 `AI_PROVIDER`、`AI_API_KEY`、`AI_BASE_URL` 和 `AI_MODEL`，也支持 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`。

上下文策略、规则路由、可选 TypeSafe Jev 与向量检索的配置见 [Python 后端配置](docs/configuration.md#python-后端配置)。

## 接口与代码入口

客服 JSON 接口使用登录返回的 `Authorization: Bearer <token>`：

| 接口 | 用途 |
| --- | --- |
| `POST /agent/chat` | `{"message":"我的订单有哪些？","conversationId":"可省略"}` |
| `POST /agent/confirm` | 提交响应中的 `conversationId` 和确认 `token` |
| `POST /agent/reset` | `{"conversationId":"..."}` |
| `GET /agent/status` | 当前 Provider、模型和模式 |
| `GET /agent/metrics` | 请求、工具、Token 与路由计数 |

```text
orderharbor/main.py          FastAPI 入口、页面和健康检查
orderharbor/routes.py        用户、商品、订单 API
orderharbor/storage.py       MySQL 事务与 Redis 缓存
orderharbor/agent.py         客服工具、会话与确认
orderharbor/provider.py      模型网关与上下文预算
orderharbor/knowledge.py     BM25 知识检索
orderharbor/vector_knowledge.py  Embedding、pgvector 与 RRF
orderharbor/context.py       上下文窗口、工具结果压缩和历史摘要
orderharbor/jev.py           规则路由与 TypeSafe Jev 客户端
orderharbor/migrations.py    MySQL 旧表升级
```

## 测试

接口、订单并发、模拟网关、浏览器回归与 Python 评测命令见 [测试说明](tests/README.md)。默认 CI 使用本地模型运行 Python 测试。
