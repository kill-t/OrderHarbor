import hmac
import re
from hashlib import sha256

import bcrypt
from fastapi import APIRouter, Request
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from .http import APIError, AuthenticatedUser, current_user, integer, issue_token, pagination, required, success
from .storage import PRODUCTS, USERS, mysql_error

router = APIRouter()


def _self(user_id: int, target: int):
    if user_id != target:
        raise APIError(403, "cannot access another user")


def _user_data(row):
    return {name: row[name] for name in ("id", "nickName", "userName")}


def _password_bytes(value: str) -> bytes:
    raw = value.encode()
    if len(raw) < 6:
        raise APIError(400, "password must be at least 6 characters")
    if len(raw) > 72:
        raise APIError(400, "password must be at most 72 bytes")
    return raw


def _check_password(value: str, digest: str) -> tuple[bool, bool]:
    raw = value.encode()
    if len(raw) > 72:
        return False, False
    if re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        verified = hmac.compare_digest(sha256(raw).hexdigest(), digest.lower())
        return verified, verified
    try:
        return bcrypt.checkpw(raw, digest.encode()), False
    except ValueError:
        return False, False


@router.post("/user/login")
async def login(request: Request):
    form = await request.form()
    username = required(form, "userName")
    password = required(form, "password")
    store = request.app.state.store
    row = await store.one(USERS + " WHERE Username=:username", username=username)
    valid, upgrade = await run_in_threadpool(_check_password, password, row["HashPassword"]) if row else (False, False)
    if not valid:
        raise APIError(401, "用户名或者密码错误")
    if upgrade:
        encoded = await run_in_threadpool(bcrypt.hashpw, password.encode(), bcrypt.gensalt(rounds=10))
        async with store.db.begin() as conn:
            await conn.execute(text("UPDATE `User` SET HashPassword=:digest WHERE ID=:id AND HashPassword=:old"),
                               {"digest": encoded.decode(), "id": row["id"], "old": row["HashPassword"]})
    return success("登陆成功", {**_user_data(row), "token": issue_token(row["id"])})


async def _user_form(form, user_id: int | None = None):
    nickname = required(form, "nickName", 64)
    username = required(form, "userName", 64)
    password = required(form, "password")
    if user_id is None and len(username.encode()) < 3:
        raise APIError(400, "userName length must be between 3 and 64")
    raw = _password_bytes(password)
    digest = await run_in_threadpool(bcrypt.hashpw, raw, bcrypt.gensalt(rounds=10))
    return {"nickName": nickname, "userName": username, "digest": digest.decode()}


@router.post("/user/create")
async def create_user(request: Request):
    values = await _user_form(await request.form())
    try:
        async with request.app.state.store.db.begin() as conn:
            result = await conn.execute(
                text("INSERT INTO `User` (NickName, Username, HashPassword) VALUES (:nickName, :userName, :digest)"), values
            )
            user_id = result.lastrowid
    except IntegrityError as error:
        if mysql_error(error, 1062):
            raise APIError(409, "userName already exists") from error
        raise
    return success("用户创建成功", _user_data({**values, "id": user_id}))


@router.get("/user/all")
async def list_users():
    raise APIError(403, "user enumeration is disabled")


@router.get("/user/{user_id:int}")
async def get_user(request: Request, user_id: int, auth_user: AuthenticatedUser):
    _self(auth_user, user_id)
    row = await request.app.state.store.one(USERS + " WHERE ID=:id", id=user_id)
    if row is None:
        raise APIError(404, "没有得到")
    return success("成功得到", _user_data(row))


@router.post("/user/update")
async def update_user(request: Request):
    form = await request.form()
    for field in ("nickName", "userName", "password"):
        required(form, field)
    user_id = integer(required(form, "id"), "id", positive=True)
    _self(current_user(request), user_id)
    values = await _user_form(form, user_id)
    try:
        async with request.app.state.store.db.begin() as conn:
            result = await conn.execute(
                text("UPDATE `User` SET NickName=:nickName, Username=:userName, HashPassword=:digest WHERE ID=:id"),
                {**values, "id": user_id},
            )
            if not result.rowcount:
                raise APIError(404, "user not found")
    except IntegrityError as error:
        if mysql_error(error, 1062):
            raise APIError(409, "userName already exists") from error
        raise
    return success("更新成功")


@router.post("/user/delete")
async def delete_user(request: Request):
    form = await request.form()
    try:
        user_id = integer(required(form, "id"), "id")
    except APIError as error:
        raise APIError(400, "用户输入不合法") from error
    _self(current_user(request), user_id)
    try:
        async with request.app.state.store.db.begin() as conn:
            result = await conn.execute(text("DELETE FROM `User` WHERE ID=:id"), {"id": user_id})
            if not result.rowcount:
                raise APIError(404, "user not found")
    except IntegrityError as error:
        if mysql_error(error, 1451):
            raise APIError(409, "user has orders") from error
        raise
    return success("删除成功")


def _product_form(form, update=False):
    product = {name: required(form, name, limit) for name, limit in
               (("productName", 160), ("productImage", 512), ("productUrl", 512))}
    if update:
        product["id"] = integer(required(form, "id"), "id", positive=True)
    stock = integer(required(form, "productNum"), "productNum")
    if stock < 0:
        raise APIError(400, "productNum must be non-negative")
    return {**product, "productNum": stock}


@router.get("/product/list")
async def product_list(request: Request, auth_user: AuthenticatedUser):
    page, size = pagination(request)
    return success("ok", await request.app.state.store.product_page(page, size, request.query_params.get("keyword", "")))


@router.get("/product/{product_id:int}")
async def get_product(request: Request, product_id: int, auth_user: AuthenticatedUser):
    row = await request.app.state.store.one(PRODUCTS + " WHERE ID=:id", id=product_id)
    if row is None:
        raise APIError(404, "product not found")
    return success("ok", dict(row))


@router.post("/product/create")
async def create_product(request: Request, auth_user: AuthenticatedUser):
    product = _product_form(await request.form())
    store = request.app.state.store
    async with store.db.begin() as conn:
        result = await conn.execute(
            text("INSERT INTO product (productName, productNum, productImage, productUrl) "
                 "VALUES (:productName, :productNum, :productImage, :productUrl)"), product
        )
        product["id"] = result.lastrowid
    await store.invalidate_inventory()
    return success("product created", product)


@router.post("/product/update")
async def update_product(request: Request, auth_user: AuthenticatedUser):
    product = _product_form(await request.form(), update=True)
    store = request.app.state.store
    async with store.db.begin() as conn:
        result = await conn.execute(
            text("UPDATE product SET productName=:productName, productNum=:productNum, "
                 "productImage=:productImage, productUrl=:productUrl WHERE ID=:id"), product
        )
        if not result.rowcount:
            raise APIError(404, "product not found")
    await store.invalidate_inventory()
    return success("商品修改成功", product)


@router.post("/product/delete")
async def delete_product(request: Request, auth_user: AuthenticatedUser):
    form = await request.form()
    product_id = _operation_id(form)
    store = request.app.state.store
    try:
        async with store.db.begin() as conn:
            result = await conn.execute(text("DELETE FROM product WHERE ID=:id"), {"id": product_id})
            if not result.rowcount:
                raise APIError(404, "product not found")
    except IntegrityError as error:
        if mysql_error(error, 1451):
            raise APIError(409, "product is referenced by an order") from error
        raise
    await store.invalidate_inventory()
    return success("product deleted")


def _operation_id(form):
    try:
        return integer(required(form, "id"), "id", positive=True)
    except APIError as error:
        raise APIError(400, "id must be a positive integer") from error


@router.get("/order/list")
async def order_list(request: Request, auth_user: AuthenticatedUser):
    page, size = pagination(request)
    return success("ok", await request.app.state.store.order_page(auth_user, page, size))


@router.get("/order/{order_id:int}")
async def get_order(request: Request, order_id: int, auth_user: AuthenticatedUser):
    return success("ok", await request.app.state.store.owned_order(auth_user, order_id))


@router.post("/order/create")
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
    order_id = await request.app.state.store.create_order(auth_user, product_id, quantity, key)
    return success("order created", {"orderID": order_id, "userID": auth_user,
                                     "productId": product_id, "quantity": quantity, "orderStatus": status})


@router.post("/order/update")
async def update_order(request: Request, auth_user: AuthenticatedUser):
    form = await request.form()
    order_id = _operation_id(form)
    try:
        status = integer(form.get("orderStatus", ""), "orderStatus")
    except APIError as error:
        raise APIError(400, "orderStatus must be an integer") from error
    try:
        await request.app.state.store.update_order(auth_user, order_id, status)
    except APIError as error:
        if error.status == 409:
            raise APIError(409, "invalid order state transition") from error
        raise
    return success("order status updated")


@router.post("/order/delete")
async def cancel_order(request: Request, auth_user: AuthenticatedUser):
    order_id = _operation_id(await request.form())
    await request.app.state.store.update_order(auth_user, order_id, 2)
    return success("order cancelled and stock restored")
