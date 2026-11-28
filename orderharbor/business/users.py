import hmac
import re
from hashlib import sha256

import bcrypt
from fastapi import APIRouter, Request
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from ..http import APIError, AuthenticatedUser, current_user, integer, issue_token, required, success
from ..infrastructure.database import Database, mysql_error

router = APIRouter(prefix="/user")
USERS = "SELECT ID AS id, NickName AS nickName, Username AS userName, HashPassword FROM `User`"


def _require_owner(user_id: int, target: int):
    if user_id != target:
        raise APIError(403, "cannot access another user")


def _public_user(row):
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


async def _hash_password(raw: bytes) -> str:
    return (await run_in_threadpool(bcrypt.hashpw, raw, bcrypt.gensalt(rounds=10))).decode()


async def _user_fields(form, *, creating: bool):
    nickname = required(form, "nickName", 64)
    username = required(form, "userName", 64)
    password = required(form, "password")
    if creating and len(username.encode()) < 3:
        raise APIError(400, "userName length must be between 3 and 64")
    digest = await _hash_password(_password_bytes(password))
    return {"nickName": nickname, "userName": username, "digest": digest}


class UserAccounts:
    def __init__(self, database: Database):
        self.database = database

    async def authenticate(self, username: str, password: str):
        row = await self.database.one(USERS + " WHERE Username=:username", username=username)
        valid, upgrade = await run_in_threadpool(_check_password, password, row["HashPassword"]) if row else (False, False)
        if not valid:
            raise APIError(401, "用户名或者密码错误")
        if upgrade:
            digest = await _hash_password(password.encode())
            async with self.database.engine.begin() as conn:
                await conn.execute(text("UPDATE `User` SET HashPassword=:digest WHERE ID=:id AND HashPassword=:old"),
                                   {"digest": digest, "id": row["id"], "old": row["HashPassword"]})
        return _public_user(row)

    async def get(self, user_id: int):
        row = await self.database.one(USERS + " WHERE ID=:id", id=user_id)
        if row is None:
            raise APIError(404, "没有得到")
        return _public_user(row)

    async def create(self, values):
        try:
            async with self.database.engine.begin() as conn:
                result = await conn.execute(
                    text("INSERT INTO `User` (NickName, Username, HashPassword) VALUES (:nickName, :userName, :digest)"),
                    values,
                )
                user_id = result.lastrowid
        except IntegrityError as error:
            if mysql_error(error, 1062):
                raise APIError(409, "userName already exists") from error
            raise
        return _public_user({**values, "id": user_id})

    async def update(self, user_id: int, values):
        try:
            async with self.database.engine.begin() as conn:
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

    async def delete(self, user_id: int):
        try:
            async with self.database.engine.begin() as conn:
                result = await conn.execute(text("DELETE FROM `User` WHERE ID=:id"), {"id": user_id})
                if not result.rowcount:
                    raise APIError(404, "user not found")
        except IntegrityError as error:
            if mysql_error(error, 1451):
                raise APIError(409, "user has orders") from error
            raise


@router.post("/login")
async def login(request: Request):
    form = await request.form()
    username = required(form, "userName")
    password = required(form, "password")
    user = await request.app.state.users.authenticate(username, password)
    return success("登陆成功", {**user, "token": issue_token(user["id"])})


@router.post("/create")
async def create_user(request: Request):
    values = await _user_fields(await request.form(), creating=True)
    return success("用户创建成功", await request.app.state.users.create(values))


@router.get("/all")
async def list_users():
    raise APIError(403, "user enumeration is disabled")


@router.get("/{user_id:int}")
async def get_user(request: Request, user_id: int, auth_user: AuthenticatedUser):
    _require_owner(auth_user, user_id)
    return success("成功得到", await request.app.state.users.get(user_id))


@router.post("/update")
async def update_user(request: Request):
    form = await request.form()
    for field in ("nickName", "userName", "password"):
        required(form, field)
    user_id = integer(required(form, "id"), "id", positive=True)
    _require_owner(current_user(request), user_id)
    values = await _user_fields(form, creating=False)
    await request.app.state.users.update(user_id, values)
    return success("更新成功")


@router.post("/delete")
async def delete_user(request: Request):
    form = await request.form()
    try:
        user_id = integer(required(form, "id"), "id")
    except APIError as error:
        raise APIError(400, "用户输入不合法") from error
    _require_owner(current_user(request), user_id)
    await request.app.state.users.delete(user_id)
    return success("删除成功")
