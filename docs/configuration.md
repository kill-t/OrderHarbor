# OrderHarbor 配置

## 本机数据

Compose 保留 `orderpilot-python` 标识，以便现有安装继续使用 `orderpilot-python_mysql_data` 和 `orderpilot-python_redis_data`。首次启动使用 `db/schema.sql` 和 `db/seed.sql` 初始化 MySQL。使用 `docker compose stop` 停止服务。

## 模型网关

示例配置使用本地客服。接入 DeepSeek 时，在 `.env` 配置 `AI_PROVIDER=deepseek`、`LLM_API_KEY`、`LLM_BASE_URL` 和 `LLM_MODEL`。也可以使用对应的 `AI_API_KEY`、`AI_BASE_URL` 和 `AI_MODEL`。DeepSeek 官方网关使用非思考模式执行工具调用。

## Python 后端配置

Python 启动时兼容旧版 MySQL 表，给历史订单补齐数量和幂等键。客服在 Redis 保存会话、确认状态和已核实的订单事实，包括用户暂缓取消和要求保留的订单。Redis 无法连接时，同一 API 进程可以用已有会话的缓存继续查询。缓存缺失的会话会返回暂不可用。Redis 恢复后，查询期间新增的消息会同步回原会话。调用方可以通过 `sessionMode` 查看当前存储方式。

原 Redis 会话仅在 Redis 可用时签发或消费确认令牌。故障期间新建的内存会话及其令牌仅在创建它的进程内有效。订单变更和返库使用 MySQL 事务，令牌绑定用户和会话，且只能操作当前用户拥有的待处理订单。

工具调用按会话限流，允许最多 5 次突发调用，此后每秒恢复 1 次额度。同一工具和参数在 2 分钟内去重。客服可以在生成待确认操作后继续执行同轮查询。遇到终止型工具错误或模型网关故障时，客服返回交接原因和已完成的工具。

| 配置 | 用途 |
| --- | --- |
| `AGENT_CONTEXT_STRATEGY` | 默认 `ours_full`，使用会话状态、历史摘要和工具结果压缩。评测可选择 `full_history`、`naive_truncation`、`dehydration_only`。 |
| `AGENT_CONTEXT_TOKEN_BUDGET` | 对序列化后的请求估算本地 Token 上限，默认 12000。默认策略会在裁剪历史后压缩超限的当轮工具结果，再检查预算。 |
| `AGENT_JEV_ENABLED`、`AGENT_JEV_SHADOW` | 默认启用规则路由。影子模式记录路由结果，由主模型使用完整工具集。显式人工请求和取消二次确认继续由后端处理。 |
| `JEV_EXTERNAL_ENABLED`、`TYPESAFE_API_KEY` | 同时配置才会调用 TypeSafe 的 `/systemone`。可配置地址、超时、置信度和独立代理。超时或分类结果不可靠时将请求交给主模型。 |
| `AI_PROVIDER_MAX_RETRIES` | 主模型遇网络失败、限流或上游服务异常时最多重试 0 至 3 次。默认 0。 |
| `PGVECTOR_DSN`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL` | 配置三项以启用向量索引，模型需要输出 1536 维。鉴权使用可选的 `EMBEDDING_API_KEY`。 |

向量模式在启动时索引模拟政策。运行时并行取关键词和向量排名，再用 RRF 合并，默认最多返回 32 条结果。任一路不可用时继续使用另一条，两路均失败时使用本地 BM25。首次索引会调用 Embedding 网关。相同语料和模型的索引可在后续启动中复用。

使用仓库内的 PostgreSQL 时，将 Compose 中的 DSN 指向 `pgvector:5432`，然后先启动 PostgreSQL 服务，再启动 API：

```powershell
docker compose --profile rag up -d --wait pgvector
docker compose --profile rag up -d --build --wait --wait-timeout 300
```
