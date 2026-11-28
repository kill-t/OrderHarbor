# OrderHarbor

OrderHarbor 是一个独立的 Python 电商订单与智能客服项目。你可以在网页上管理商品和订单，通过客服查询库存、订单状态与配送规则，并在二次确认后取消订单、恢复库存。

**技术栈** · Python 3.12 · FastAPI · Jinja2 · MySQL 8 · Redis 7 · Docker Compose

## 快速启动

先安装并启动 Docker Desktop，或者准备带 Compose 插件的 Docker Engine。默认演示模式在本地查询业务数据，无需模型 API Key。

```sh
git clone https://github.com/kill-t/OrderHarbor.git
cd OrderHarbor
```

首次启动时复制配置模板。已有 `.env` 时保留其中的配置。

| 环境 | 复制配置 |
| --- | --- |
| Windows PowerShell | `Copy-Item .env.example .env` |
| macOS / Linux | `cp .env.example .env` |

```sh
docker compose up -d --build --wait --wait-timeout 300
```

打开 [登录页面](http://127.0.0.1:8080/user)，使用本地演示账号 **demo** 和密码 **demo123456**。可以通过 [就绪检查](http://127.0.0.1:8080/ready) 确认 API 已连接数据库。8080 端口被占用时，可在 `.env` 中设置 `ORDERHARBOR_API_PORT=8081`，并改用 8081 访问页面。

运行 `docker compose stop` 可停止服务，数据继续保存在 Compose 数据卷中。Windows 本机开发方式见 [本机启动说明](LOCAL_SETUP.md)。

## 操作演示

截图使用独立演示数据库。页面中的订单号会随实际数据变化。

### 1. 创建待处理订单

登录后打开 [订单管理](http://127.0.0.1:8080/order)。在右侧选择商品、输入数量，点击 **创建待处理订单**。在订单列表记下新订单的编号。

![订单管理页面展示待处理订单与创建表单](docs/screenshots/orders.png)

### 2. 用智能客服查询和取消订单

打开 [智能客服](http://127.0.0.1:8080/agent)。点击 **最近订单**、**低库存商品** 或 **配送规则**，右侧可以查看工具结果。需要取消时，发送「取消订单 1」，将 1 换成刚创建的订单号。

核对订单号后点击 **确认取消**。完成后可以回到订单页查看「已取消」状态，并在 [商品管理](http://127.0.0.1:8080/product/all) 查看返库后的库存。

![智能客服展示取消申请、确认按钮和本轮工具结果](docs/screenshots/agent-confirmation.png)

## 功能与模块

| 功能 | 实现 |
| --- | --- |
| 商品与订单管理 | MySQL 保存业务数据。下单、取消和库存变更使用数据库事务。 |
| 智能客服 | 查询本人订单、库存和业务规则。客服确认令牌绑定用户和会话，单次有效，5 分钟后过期。 |
| 知识检索 | 默认 BM25，可启用 pgvector 与 RRF 混合检索。配送和售后规则使用演示语料。 |
| 会话与异常处理 | Redis 保存对话、订单事实和工具去重记录。模型或工具故障可返回人工交接信息。 |

客服会生成交接信息，供接入坐席系统时使用。

```text
orderharbor/
  main.py          FastAPI 入口与依赖装配
  web.py           页面路由
  agent/           对话编排、工具、会话、模型路由和知识检索
  business/        用户、商品、订单和库存业务
  infrastructure/ MySQL、Redis 和数据库迁移
  templates/       Jinja2 页面
  static/          CSS 和浏览器脚本
docs/              架构、配置和 API 说明
tests/             接口、浏览器及客服评测
```

## 配置与开发

- **模型网关** 可在本机 `.env` 设置 `AI_PROVIDER`、`AI_BASE_URL`、`AI_MODEL` 和 `AI_API_KEY`。DeepSeek、TypeSafe Jev、向量检索和上下文预算见 [配置说明](docs/configuration.md)。
- **接口** 查看运行时的 [Swagger 文档](http://127.0.0.1:8080/docs) 或 [OpenAPI 文件](docs/openapi.yaml)。调用 `/agent/chat` 和 `/agent/confirm` 时使用登录返回的 Bearer Token。
- **测试** 接口检查、模拟网关集成测试、Playwright 和离线评测见 [测试说明](tests/README.md)。
- **部署** 将模型密钥和数据库凭据保存在本机 `.env` 或部署环境中。部署到可被其他人访问的环境前，请更换 `AUTH_SECRET`、数据库密码及演示账号密码。
