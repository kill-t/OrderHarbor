import json
import logging

from fastapi import APIRouter, Request
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ..http import APIError, AuthenticatedUser, integer, operation_id, pagination, required, success
from ..infrastructure.database import Database, mysql_error

router = APIRouter(prefix="/product")
logger = logging.getLogger(__name__)

PRODUCTS = "SELECT ID AS id, productName, productNum, productImage, productUrl FROM product"
PRODUCT_CACHE = "product:all"


class ProductCatalog:
    def __init__(self, database: Database):
        self.database = database

    async def _cache_call(self, method, *args, **kwargs):
        try:
            return await getattr(self.database.redis, method)(*args, **kwargs)
        except RedisError:
            logger.warning("Redis cache %s failed", method)
            return None

    async def invalidate_inventory(self):
        await self._cache_call("delete", PRODUCT_CACHE)

    async def product_page(self, page: int, size: int, keyword: str, low_stock=False):
        filters = ["productNum < 10"] if low_stock else []
        values = {}
        if keyword.strip():
            filters.append("productName LIKE :keyword")
            values["keyword"] = f"%{keyword.strip()}%"
        where = f" WHERE {' AND '.join(filters)}" if filters else ""
        return await self.database.list_page(PRODUCTS + where, "product" + where, page, size, **values)

    async def all_products(self):
        value = await self._cache_call("get", PRODUCT_CACHE)
        if value:
            try:
                items = json.loads(value)
                if isinstance(items, list):
                    return items
            except ValueError:
                logger.warning("Invalid JSON in product cache")
        async with self.database.engine.connect() as conn:
            result = await conn.execute(text(PRODUCTS + " ORDER BY ID DESC"))
            items = [dict(row) for row in result.mappings()]
        await self._cache_call("set", PRODUCT_CACHE, json.dumps(items), ex=60)
        return items

    async def get(self, product_id: int):
        row = await self.database.one(PRODUCTS + " WHERE ID=:id", id=product_id)
        if row is None:
            raise APIError(404, "product not found")
        return dict(row)

    async def create(self, product):
        async with self.database.engine.begin() as conn:
            result = await conn.execute(
                text("INSERT INTO product (productName, productNum, productImage, productUrl) "
                     "VALUES (:productName, :productNum, :productImage, :productUrl)"), product,
            )
            product_id = result.lastrowid
        await self.invalidate_inventory()
        return {**product, "id": product_id}

    async def update(self, product):
        async with self.database.engine.begin() as conn:
            result = await conn.execute(
                text("UPDATE product SET productName=:productName, productNum=:productNum, "
                     "productImage=:productImage, productUrl=:productUrl WHERE ID=:id"), product,
            )
            if not result.rowcount:
                raise APIError(404, "product not found")
        await self.invalidate_inventory()

    async def delete(self, product_id: int):
        try:
            async with self.database.engine.begin() as conn:
                result = await conn.execute(text("DELETE FROM product WHERE ID=:id"), {"id": product_id})
                if not result.rowcount:
                    raise APIError(404, "product not found")
        except IntegrityError as error:
            if mysql_error(error, 1451):
                raise APIError(409, "product is referenced by an order") from error
            raise
        await self.invalidate_inventory()


def _product_form(form, update=False):
    product = {name: required(form, name, limit) for name, limit in
               (("productName", 160), ("productImage", 512), ("productUrl", 512))}
    if update:
        product["id"] = integer(required(form, "id"), "id", positive=True)
    stock = integer(required(form, "productNum"), "productNum")
    if stock < 0:
        raise APIError(400, "productNum must be non-negative")
    return {**product, "productNum": stock}


@router.get("/list")
async def product_list(request: Request, auth_user: AuthenticatedUser):
    page, size = pagination(request)
    keyword = request.query_params.get("keyword", "")
    return success("ok", await request.app.state.products.product_page(page, size, keyword))


@router.get("/{product_id:int}")
async def get_product(request: Request, product_id: int, auth_user: AuthenticatedUser):
    return success("ok", await request.app.state.products.get(product_id))


@router.post("/create")
async def create_product(request: Request, auth_user: AuthenticatedUser):
    product = _product_form(await request.form())
    return success("product created", await request.app.state.products.create(product))


@router.post("/update")
async def update_product(request: Request, auth_user: AuthenticatedUser):
    product = _product_form(await request.form(), update=True)
    await request.app.state.products.update(product)
    return success("商品修改成功", product)


@router.post("/delete")
async def delete_product(request: Request, auth_user: AuthenticatedUser):
    await request.app.state.products.delete(operation_id(await request.form()))
    return success("product deleted")
