import json
import logging
import os

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from sqlalchemy import URL, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from .http import APIError

logger = logging.getLogger(__name__)

PRODUCTS = "SELECT ID AS id, productName, productNum, productImage, productUrl FROM product"
ORDERS = "SELECT ID AS id, userID AS userId, productID AS productId, quantity, idempotencyKey, orderStatus FROM `order`"
USERS = "SELECT ID AS id, NickName AS nickName, Username AS userName, HashPassword FROM `User`"
PRODUCT_CACHE = "product:all"


def mysql_error(error: IntegrityError, code: int) -> bool:
    return bool(error.orig.args) and error.orig.args[0] == code


class Store:
    def __init__(self):
        url = URL.create(
            "mysql+aiomysql", username=os.getenv("MYSQL_USER", "root"),
            password=os.getenv("MYSQL_PASSWORD", "root"),
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            database=os.getenv("MYSQL_DATABASE", "product"),
            query={"charset": "utf8mb4"},
        )
        self.db = create_async_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=10,
                                      isolation_level="READ COMMITTED", connect_args={"connect_timeout": 5})
        self.cache = Redis(host=os.getenv("REDIS_HOST", "127.0.0.1"),
                           port=int(os.getenv("REDIS_PORT", "6379")), decode_responses=True,
                           socket_timeout=1, socket_connect_timeout=1,
                           # A timed-out confirmation script might already have consumed the token.
                           retry=Retry(NoBackoff(), 0))

    async def close(self):
        try:
            await self.cache.aclose()
        finally:
            await self.db.dispose()

    async def cache_call(self, method, *args, **kwargs):
        try:
            return await getattr(self.cache, method)(*args, **kwargs)
        except RedisError:
            logger.warning("Redis cache %s failed", method)
            return None

    async def invalidate_inventory(self):
        await self.cache_call("delete", PRODUCT_CACHE)

    async def one(self, sql: str, **values):
        async with self.db.connect() as conn:
            result = await conn.execute(text(sql), values)
            return result.mappings().first()

    async def list_page(self, sql: str, source: str, page: int, size: int, **values):
        async with self.db.connect() as conn:
            total = await conn.scalar(text(f"SELECT COUNT(*) FROM {source}"), values)
            result = await conn.execute(
                text(f"{sql} ORDER BY ID DESC LIMIT :size OFFSET :offset"),
                {**values, "size": size, "offset": (page - 1) * size},
            )
            return {"items": [dict(row) for row in result.mappings()], "total": total, "page": page, "pageSize": size}

    async def product_page(self, page: int, size: int, keyword: str, low_stock=False):
        filters = ["productNum < 10"] if low_stock else []
        values = {}
        if keyword.strip():
            filters.append("productName LIKE :keyword")
            values["keyword"] = f"%{keyword.strip()}%"
        where = f" WHERE {' AND '.join(filters)}" if filters else ""
        return await self.list_page(PRODUCTS + where, "product" + where, page, size, **values)

    async def all_products(self):
        value = await self.cache_call("get", PRODUCT_CACHE)
        if value:
            try:
                items = json.loads(value)
                if isinstance(items, list):
                    return items
            except ValueError:
                logger.warning("Invalid JSON in product cache")
        async with self.db.connect() as conn:
            result = await conn.execute(text(PRODUCTS + " ORDER BY ID DESC"))
            items = [dict(row) for row in result.mappings()]
        await self.cache_call("set", PRODUCT_CACHE, json.dumps(items), ex=60)
        return items

    async def owned_order(self, user_id: int, order_id: int):
        row = await self.one(ORDERS + " WHERE ID=:id AND userID=:user", id=order_id, user=user_id)
        if row is None:
            raise APIError(404, "order not found")
        return dict(row)

    async def order_page(self, user_id: int, page: int, size: int):
        where = " WHERE userID=:user"
        return await self.list_page(ORDERS + where, "`order`" + where, page, size, user=user_id)

    async def create_order(self, user_id: int, product_id: int, quantity: int, key: str) -> int:
        lookup = text(ORDERS + " WHERE idempotencyKey=:key")

        def replay(row):
            if (row["userId"], row["productId"], row["quantity"]) != (user_id, product_id, quantity):
                raise APIError(409, "Idempotency-Key was already used with a different request")
            return row["id"]

        try:
            async with self.db.begin() as conn:
                original = (await conn.execute(lookup, {"key": key})).mappings().first()
                if original is not None:
                    return replay(original)
                user = await conn.scalar(text("SELECT ID FROM `User` WHERE ID=:id"), {"id": user_id})
                if user is None:
                    raise APIError(400, "user not found")
                stock = await conn.scalar(text("SELECT productNum FROM product WHERE ID=:id FOR UPDATE"),
                                          {"id": product_id})
                if stock is None:
                    raise APIError(400, "product not found")
                # A concurrent retry may have committed while waiting for the inventory lock.
                original = (await conn.execute(lookup, {"key": key})).mappings().first()
                if original is not None:
                    return replay(original)
                if stock < quantity:
                    raise APIError(409, "insufficient stock")
                result = await conn.execute(
                    text("INSERT INTO `order` (userID, productID, quantity, orderStatus, idempotencyKey) "
                         "VALUES (:user, :product, :quantity, 0, :key)"),
                    {"user": user_id, "product": product_id, "quantity": quantity, "key": key},
                )
                order_id = result.lastrowid
                await conn.execute(text("UPDATE product SET productNum=productNum-:quantity WHERE ID=:id"),
                                   {"quantity": quantity, "id": product_id})
        except IntegrityError as error:
            if mysql_error(error, 1062):
                async with self.db.connect() as conn:
                    original = (await conn.execute(lookup, {"key": key})).mappings().first()
                if original is not None:
                    return replay(original)
            raise
        await self.invalidate_inventory()
        return order_id

    async def update_order(self, user_id: int, order_id: int, status: int):
        if status not in (1, 2):
            raise APIError(409, "invalid order state transition")
        async with self.db.begin() as conn:
            order = (await conn.execute(
                text(ORDERS + " WHERE ID=:id AND userID=:user FOR UPDATE"),
                {"id": order_id, "user": user_id},
            )).mappings().first()
            if order is None:
                raise APIError(404, "order not found")
            if order["orderStatus"] != 0:
                raise APIError(409, "invalid order state")
            await conn.execute(text("UPDATE `order` SET orderStatus=:status WHERE ID=:id"),
                               {"status": status, "id": order_id})
            if status == 2:
                await conn.execute(text("UPDATE product SET productNum=productNum+:quantity WHERE ID=:id"),
                                   {"quantity": order["quantity"], "id": order["productId"]})
        if status == 2:
            await self.invalidate_inventory()
