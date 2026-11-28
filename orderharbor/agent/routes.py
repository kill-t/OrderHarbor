from fastapi import APIRouter, Request
from pydantic import BaseModel, ValidationError

from ..http import APIError, AuthenticatedUser, success
from .evaluation import capture_attempts, evaluation_details
from .models import ChatRequest, ConfirmRequest, ConversationRequest

router = APIRouter(prefix="/agent")


async def parse_json(request: Request, model: type[BaseModel], error="invalid JSON request"):
    try:
        return model.model_validate_json(await request.body())
    except ValidationError as exc:
        raise APIError(400, error) from exc


@router.get("/status")
async def status(request: Request, auth_user: AuthenticatedUser):
    return success("ok", request.app.state.agent.status)


@router.get("/metrics")
async def metrics(request: Request, auth_user: AuthenticatedUser):
    return success("ok", request.app.state.agent.counters)


@router.post("/chat")
async def chat(request: Request, auth_user: AuthenticatedUser):
    with capture_attempts(request):
        payload = await parse_json(request, ChatRequest)
        result = await request.app.state.agent.chat(auth_user, payload)
    return success("agent response", {**result, **evaluation_details(request)})


@router.post("/confirm")
async def confirm(request: Request, auth_user: AuthenticatedUser):
    payload = await parse_json(request, ConfirmRequest)
    return success("action confirmed", await request.app.state.agent.confirm(auth_user, payload))


@router.post("/reset")
async def reset(request: Request, auth_user: AuthenticatedUser):
    payload = await parse_json(request, ConversationRequest, "conversationId is required")
    if not payload.conversationId.strip():
        raise APIError(400, "conversationId is required")
    await request.app.state.agent.reset(auth_user, payload.conversationId)
    return success("conversation reset")
