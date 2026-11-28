# OrderHarbor 测试

## 接口与浏览器测试

在项目根目录使用本地演示模式启动后运行以下检查。

```powershell
$env:AI_PROVIDER='local'
docker compose up -d --build --wait
python -m pip install -r requirements-python.txt
python tests/api_smoke_test.py
python tests/python_integration.py -v
python -m unittest discover -s tests -p test_python_provider.py -v
npm ci
npx playwright install chromium
npm run test:e2e
```

HTTP 与浏览器测试默认访问 `http://127.0.0.1:8080`，可分别通过 `BASE_URL` 与 `API_BASE_URL` 修改。模拟网关集成测试默认连接 MySQL 13307 和 Redis 16379，可用 `PYTHON_TEST_MYSQL_PORT` 与 `PYTHON_TEST_REDIS_PORT` 修改。测试会创建订单和商品，请在测试数据库运行。自动检查流程见 [Python CI](../.github/workflows/python-smoke.yml)。

## Python 评测

```powershell
python tests/evaluate_python.py --output python-retrieval.json retrieval
python tests/evaluate_python.py --output python-context.json context
python tests/evaluate_python.py audit
python tests/evaluate_python.py scripted --repetitions 5
python tests/evaluate_python.py --output python-challenge.json replay --fixture challenge
python tests/evaluate_python.py load --requests 1000 --concurrency 8
```

前四项离线运行。检索评测使用冻结向量，上下文评测使用固定工具结果比较各策略、规则路由和工具消息配对，审计项检查原始 TypeSafe Checkpoint 的对照样本、用量、延迟和最终订单状态。`scripted` 通过模拟模型、数据库和临时会话重放工具轨迹，包括商品服务异常和非法参数。评测报告按各自的数据来源解释。

HTTP 回放可选择 `golden`、`challenge`、`trajectory_v1`、`long_context_challenges`，也可指定 `--url` 和 `--repetitions`。评测依赖各数据集对应的订单、商品与故障环境。使用一次性数据库准备这些样本。多轮确认会修改订单，运行前需显式传入 `--allow-confirm`。启用真实模型、外部 Jev 或 Embedding 后需要传入 `--allow-live`。分别保存多个策略的报告后，可用 `python tests/compare_agent_eval.py baseline.json candidate.json` 对比相同样本。

使用 `--checkpoint` 在每轮后保存进度。重新运行同一命令会保留原 Redis 会话，从下一轮继续。恢复前确认会话未过期，且后端配置和数据库保持相同。用 `--case` 指定场景，`--turn-limit` 限制本次运行的新轮数。若进程在请求已发出、结果尚未保存时中断，先按 Checkpoint 里的请求 ID 核对操作与账单。

使用 `--max-tokens` 设置回放预算，真实网关评测默认 500000 Token，旧参数 `--max-reported-tokens` 仍可用。每次发出主模型、Jev 或 Embedding 请求前都会预留预算，重试也需要重新预留。报告单独记录上游报告的用量、实际计入预算的用量和预算拦截。上游用量未知时按预留量计入。预算不足时，评测保存进度并暂停。
