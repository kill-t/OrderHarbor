# OrderHarbor 本机启动

在项目根目录运行 `./start-local.ps1` 启动默认 Python 后端，用 `./stop-local.ps1` 停止。登录地址为 http://127.0.0.1:8080/user，客服地址为 http://127.0.0.1:8080/agent。演示账号为 `demo / demo123456`。

首次运行时，将 `.env.example` 复制为 `.env`。模型配置从 `.env` 读取。MySQL 和 Redis 的本机端口为 13307 和 16379。

Docker 安装之外，也可以创建 Python 3.12 虚拟环境并单独启动 API：

```powershell
py -3.12 -m venv .venv
./dev-shell.ps1
python -m pip install -r requirements-python.txt
docker compose up -d mysql redis
python -m uvicorn orderharbor.main:app --host 127.0.0.1 --port 8080
```

数据卷及模型配置见 [配置说明](docs/configuration.md)。
