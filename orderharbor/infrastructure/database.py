import os

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import URL, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine


def mysql_error(error: IntegrityError, code: int) -> bool:
    return bool(error.orig.args) and error.orig.args[0] == code


class Database:
    def __init__(self):
        url = URL.create(
            "mysql+aiomysql", username=os.getenv("MYSQL_USER", "root"),
            password=os.getenv("MYSQL_PASSWORD", "root"),
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            database=os.getenv("MYSQL_DATABASE", "product"),
            query={"charset": "utf8mb4"},
        )
        self.engine = create_async_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=10,
                                      isolation_level="READ COMMITTED", connect_args={"connect_timeout": 5})
        self.redis = Redis(host=os.getenv("REDIS_HOST", "127.0.0.1"),
                           port=int(os.getenv("REDIS_PORT", "6379")), decode_responses=True,
                           socket_timeout=1, socket_connect_timeout=1,
                           # A timed-out confirmation script might already have consumed the token.
                           retry=Retry(NoBackoff(), 0))

    async def close(self):
        try:
            await self.redis.aclose()
        finally:
            await self.engine.dispose()

    async def one(self, sql: str, **values):
        async with self.engine.connect() as conn:
            result = await conn.execute(text(sql), values)
            return result.mappings().first()

    async def list_page(self, sql: str, source: str, page: int, size: int, **values):
        async with self.engine.connect() as conn:
            total = await conn.scalar(text(f"SELECT COUNT(*) FROM {source}"), values)
            result = await conn.execute(
                text(f"{sql} ORDER BY ID DESC LIMIT :size OFFSET :offset"),
                {**values, "size": size, "offset": (page - 1) * size},
            )
            return {"items": [dict(row) for row in result.mappings()], "total": total, "page": page, "pageSize": size}
