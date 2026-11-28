import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from .agent.evaluation import evaluation_details
from .agent.knowledge.bm25 import Knowledge
from .agent.knowledge.vector import VectorKnowledge
from .agent.provider import ModelGateway
from .agent.routes import router as agent_router
from .agent.routing import JevRouter
from .agent.service import AgentService
from .agent.sessions import Sessions
from .agent.tools import AgentTools
from .business import orders, products, users
from .http import APIError, RequestMiddleware, failure, success
from .infrastructure.database import Database
from .infrastructure.migrations import migrate_mysql
from .web import router as pages_router, templates

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.getLogger("orderharbor").setLevel(logging.INFO)
    async with AsyncExitStack() as stack:
        database = Database()
        stack.push_async_callback(database.close)
        await migrate_mysql(database.engine)
        catalog = products.ProductCatalog(database)
        order_book = orders.OrderBook(database, catalog)
        gateway = ModelGateway.from_env()
        if gateway is not None:
            stack.push_async_callback(gateway.close)
        jev = JevRouter()
        stack.push_async_callback(jev.close)
        knowledge = Knowledge()
        vector = await VectorKnowledge.from_env(knowledge, ROOT / "db/rag_schema.sql")
        if vector is not None:
            stack.push_async_callback(vector.close)
        app.state.database = database
        app.state.users = users.UserAccounts(database)
        app.state.products = catalog
        app.state.orders = order_book
        tools = AgentTools(catalog, order_book, vector or knowledge)
        app.state.agent = AgentService(tools, Sessions(database.redis), gateway, jev)
        yield


app = FastAPI(title="OrderHarbor API", lifespan=lifespan)
app.add_middleware(RequestMiddleware)
app.mount("/assets", StaticFiles(directory=PACKAGE / "static"), name="assets")
app.include_router(users.router)
app.include_router(products.router)
app.include_router(orders.router)
app.include_router(agent_router)
app.include_router(pages_router)


@app.exception_handler(APIError)
async def mapped_error(request: Request, error: APIError):
    return failure(error.status, error.message, **evaluation_details(request))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, error: RequestValidationError):
    return failure(400, "invalid request")


@app.exception_handler(SQLAlchemyError)
async def database_error(request: Request, error: SQLAlchemyError):
    logger.error("Database operation failed: %s", type(error).__name__)
    if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
        return templates.TemplateResponse(request, "shared/error.html",
                                          {"message": "数据库暂时不可用。"}, status_code=500)
    return failure(500, "database operation failed", **evaluation_details(request))


@app.exception_handler(HTTPException)
async def page_error(request: Request, error: HTTPException):
    if error.status_code == 404 and request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
        return templates.TemplateResponse(request, "shared/error.html",
                                          {"message": "找不到这个页面。"}, status_code=404)
    return await http_exception_handler(request, error)


@app.get("/health")
async def health():
    return success("ok", {"service": "product-api"})


@app.get("/ready")
async def ready(request: Request):
    try:
        await request.app.state.database.one("SELECT 1")
    except SQLAlchemyError:
        return failure(503, "database unavailable")
    return success("ready")
