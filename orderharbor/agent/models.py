from pydantic import BaseModel, ConfigDict


class ChatRequest(BaseModel):
    model_config = ConfigDict(strict=True)

    message: str = ""
    conversationId: str = ""


class ConversationRequest(BaseModel):
    model_config = ConfigDict(strict=True)

    conversationId: str = ""


class ConfirmRequest(ConversationRequest):
    token: str = ""
