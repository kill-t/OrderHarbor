from fastapi import APIRouter, Request
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ..http import APIError, AuthenticatedUser, integer, operation_id, pagination, required, success
from ..infrastructure.database import Database, mysql_error
from .products import ProductCatalog

router = APIRouter(prefix="/order")
ORDERS = "SELECT ID AS id, userID AS userId, productID AS productId, quantity, idempotencyKey, orderStatus FROM `order`"


class OrderBook:
    def __init__(self, database: Database, products: ProductCatalog):
        self.database = database
        self.products = products

    async def owned_order(self, user_id: int, order_id: int):
        row = await self.database.one(ORDERS + " WHERE ID=:id AND userID=:user", id=order_id, user=user_id)
        if row is None:
            raise APIError(404, "order not found")
        return dict(row)

    async def order_page(self, user_id: int, page: int, size: int):
        where = " WHERE userID=:user"
        return await self.database.list_page(ORDERS + where, "`order`" + where, page, size, user=user_id)

    async def create_order(self, user_id: int, product_id: int, quantity: int, key: str) -> int:
        lookup = text(ORDERS + " WHERE idempotencyKey=:key")

        def replay(row):
            if (row["userId"], row["productId"], row["quantity"]) != (user_id, product_id, quantity):
                raise APIError(409, "Idempotency-Key was already used with a different request")
            return row["id"]

        try:
            async with self.database.engine.begin() as conn:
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
                async with self.database.engine.connect() as conn:
                    original = (await conn.execute(lookup, {"key": key})).mappings().first()
                if original is not None:
                    return replay(original)
            raise
        await self.products.invalidate_inventory()
        return order_id

    async def update_order(self, user_id: int, order_id: int, status: int):
        if status not in (1, 2):
            raise APIError(409, "invalid order state transition")
        async with self.database.engine.begin() as conn:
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
            await self.products.invalidate_inventory()


@router.get("/list")
async def order_list(request: Request, auth_user: AuthenticatedUser):
    page, size = pagination(request)
    return success("ok", await request.app.state.orders.order_page(auth_user, page, size))


@router.get("/{order_id:int}")
async def get_order(request: Request, order_id: int, auth_user: AuthenticatedUser):
    return success("ok", await request.app.state.orders.owned_order(auth_user, order_id))


@router.post("/create")
async def create_order(request: Request, auth_user: AuthenticatedUser):
    form = await request.form()
    user_id = integer(required(form, "userID"), "userID", positive=True)
    product_id = integer(required(form, "productID"), "productID", positive=True)
    status = integer(required(form, "orderStatus"), "orderStatus")
    quantity = integer(form.get("quantity") or "1", "quantity")
    if quantity <= 0:
        raise APIError(400, "quantity must be positive")
    if status not in (0, 1, 2):
        raise APIError(400, "orderStatus must be 0, 1 or 2")
    if user_id != auth_user:
        raise APIError(403, "cannot create an order for another user")
    key = request.headers.get("Idempotency-Key", "")
    if not 8 <= len(key.encode()) <= 128:
        raise APIError(400, "Idempotency-Key header must be between 8 and 128 characters")
    if status != 0:
        raise APIError(400, "invalid order request")
    order_id = await request.app.state.orders.create_order(auth_user, product_id, quantity, key)
    return success("order created", {"orderID": order_id, "userID": auth_user,
                                     "productId": product_id, "quantity": quantity, "orderStatus": status})


@router.post("/update")
async def update_order(request: Request, auth_user: AuthenticatedUser):
    form = await request.form()
    order_id = operation_id(form)
    try:
        status = integer(form.get("orderStatus", ""), "orderStatus")
    except APIError as error:
        raise APIError(400, "orderStatus must be an integer") from error
    try:
        await request.app.state.orders.update_order(auth_user, order_id, status)
    except APIError as error:
        if error.status == 409:
            raise APIError(409, "invalid order state transition") from error
        raise
    return success("order status updated")


@router.post("/delete")
async def cancel_order(request: Request, auth_user: AuthenticatedUser):
    order_id = operation_id(await request.form())
    await request.app.state.orders.update_order(auth_user, order_id, 2)
    return success("order cancelled and stock restored")
