from uuid import UUID

from pydantic import BaseModel


class CreateConversationRequest(BaseModel):
    user_id: UUID
    query: str
    conversation_id: UUID | None = None


class UpdateConversationRequest(BaseModel):
    title: str
