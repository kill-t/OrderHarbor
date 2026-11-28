from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from starlette.responses import RedirectResponse
from starlette.templating import Jinja2Templates

from .http import current_user

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")


def safe_external(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "#"
    return value if parsed.scheme.lower() in ("http", "https") and parsed.hostname else "#"


templates.env.filters["external_url"] = safe_external


@router.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/agent")


@router.get("/user")
async def user_page(request: Request):
    return templates.TemplateResponse(request, "user/view.html")


@router.get("/order")
async def order_page(request: Request):
    if "text/html" not in request.headers.get("Accept", ""):
        current_user(request)
    return templates.TemplateResponse(request, "order/view.html")


@router.get("/product/all")
async def product_page(request: Request):
    if "text/html" not in request.headers.get("Accept", ""):
        current_user(request)
    products = await request.app.state.products.all_products()
    return templates.TemplateResponse(request, "product/view.html", {"products": products})


@router.get("/agent")
async def agent_page(request: Request):
    if "text/html" not in request.headers.get("Accept", ""):
        current_user(request)
    return templates.TemplateResponse(request, "agent/view.html")
