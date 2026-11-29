from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from db.base_operations import BaseDBOperations
from db.models.agent_runs import AgentRun
from db.models.messages import Message


def tool_call_ids(payload: dict | None) -> list[str]:
    if not payload:
        return []
    ids: list[str] = []
    for part in payload.get('parts') or []:
        if part.get('part_kind') == 'tool-call' and part.get('tool_call_id'):
            ids.append(part['tool_call_id'])
    return ids


class AgentRunsDBOperations(BaseDBOperations[AgentRun]):
    def __init__(self):
        super().__init__(AgentRun)

    def start_run(
        self,
        db: Session,
        message_id: UUID,
        agent_name: str,
        parent_tool_call_id: str | None = None,
        run_id: UUID | None = None,
    ) -> AgentRun:
        run = self.model(
            id = run_id or uuid4(),
            message_id = message_id,
            agent_name = agent_name,
            parent_tool_call_id = parent_tool_call_id,
            status = 'running',
        )
        db.add(run)
        db.flush()
        trigger_exists = db.query(Message.id).filter(Message.id == message_id).first() is not None
        if trigger_exists:
            db.commit()
            db.refresh(run)
        return run

    def finish_run(self, db: Session, run_id: UUID, status: str) -> AgentRun:
        updated = self.update(db, run_id, {'status': status})
        if updated is None:
            raise ValueError('agent run does not exist')
        return updated

    def get_children(self, db: Session, message_id: UUID) -> list[AgentRun]:
        trigger = db.query(Message).filter(Message.id == message_id).first()
        children = db.query(self.model).filter(self.model.message_id == message_id).all()
        order = {
            tool_call_id: index
            for index, tool_call_id in enumerate(tool_call_ids(trigger.payload if trigger else None))
        }
        return sorted(
            children,
            key = lambda run: order.get(run.parent_tool_call_id, len(order)),
        )


agent_runs_ops = AgentRunsDBOperations()
