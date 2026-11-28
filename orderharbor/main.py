import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import agent, routes
from .evaluation import evaluation_details
from .http import APIError, RequestMiddleware, current_user, failure, success
from .jev import JevRouter
from .knowledge import Knowledge
from .migrations import migrate_mysql
from .provider import ModelGateway
from .storage import Store
from .vector_knowledge import VectorKnowledge

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
templates = Jinja2Templates(directory=PACKAGE / "templates")
logger = logging.getLogger(__name__)


def safe_external(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "#"
    return value if parsed.scheme.lower() in ("http", "https") and parsed.hostname else "#"


templates.env.filters["external_url"] = safe_external


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.getLogger("orderharbor").setLevel(logging.INFO)
    async with AsyncExitStack() as stack:
        store = Store()
        stack.push_async_callback(store.close)
        await migrate_mysql(store.db)
        gateway = ModelGateway.from_env()
        if gateway is not None:
            stack.push_async_callback(gateway.close)
        jev = JevRouter()
        stack.push_async_callback(jev.close)
        knowledge = Knowledge(PACKAGE / "data/policies_v2.json")
        vector = await VectorKnowledge.from_env(knowledge, ROOT / "db/rag_schema.sql")
        if vector is not None:
            stack.push_async_callback(vector.close)
        app.state.store = store
        app.state.agent = agent.AgentService(store, vector or knowledge, gateway, jev)
        yield


app = FastAPI(title="OrderHarbor API", lifespan=lifespan)
app.add_middleware(RequestMiddleware)
app.mount("/assets", StaticFiles(directory=PACKAGE / "static"), name="assets")
app.include_router(routes.router)
app.include_router(agent.router)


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
        await request.app.state.store.one("SELECT 1")
    except SQLAlchemyError:
        return failure(503, "database unavailable")
    return success("ready")


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/agent")


@app.get("/user")
async def user_page(request: Request):
    return templates.TemplateResponse(request, "user/view.html")


@app.get("/order")
async def order_page(request: Request):
    if "text/html" not in request.headers.get("Accept", ""):
        current_user(request)
    return templates.TemplateResponse(request, "order/view.html")


@app.get("/product/all")
async def product_page(request: Request):
    if "text/html" not in request.headers.get("Accept", ""):
        current_user(request)
    products = await request.app.state.store.all_products()
    return templates.TemplateResponse(request, "product/view.html", {"products": products})


@app.get("/agent")
async def agent_page(request: Request):
    if "text/html" not in request.headers.get("Accept", ""):
        current_user(request)
    return templates.TemplateResponse(request, "agent/view.html")
