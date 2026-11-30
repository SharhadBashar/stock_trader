from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes = True)

    id: UUID
    user_id: UUID
    title: str
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None


class ConversationMessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes = True)

    id: UUID
    conversation_id: UUID
    run_id: UUID
    position: int
    kind: str
    payload: Any
    created_at: datetime


class ConversationRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes = True)

    id: UUID
    message_id: UUID
    agent_name: str
    parent_tool_call_id: str | None
    status: str
    created_at: datetime
    messages: list[ConversationMessageResponse]
    children: list['ConversationRunResponse']


ConversationRunResponse.model_rebuild()
