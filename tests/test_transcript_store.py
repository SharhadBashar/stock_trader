from datetime import datetime, timezone
from uuid import uuid4

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from sqlalchemy import select

from db.models import Message, MessageGroup
from db.operations.messages import RunScope, action_id, load_history, promote_turn, save_messages
from tests.transcript_database import TranscriptDatabaseTest


class TranscriptStoreTest(TranscriptDatabaseTest):
    def test_checkpoint_retry_keeps_sequence_and_child_transcript_separate(self):
        turn = uuid4()
        root = RunScope(self.conversation_id, turn, uuid4(), 'root')
        request = ModelRequest(parts=[UserPromptPart('question')])
        call = ModelResponse(parts=[ToolCallPart('delegate_task', {'task': 'research'}, 'a')])
        save_messages(self.db, root, [request, call])
        query = select(Message.id, Message.sequence).where(Message.conversation_id == self.conversation_id)
        first = dict(self.db.execute(query).all())
        save_messages(self.db, root, [request, call])
        self.assertEqual(dict(self.db.execute(query).all()), first)

        child = RunScope(self.conversation_id, turn, uuid4(), 'worker', action_id(root, 1, 0))
        save_messages(self.db, child, [ModelRequest(parts=[UserPromptPart('research')]),
                                       ModelResponse(parts=[TextPart('internal answer')])])
        self.assertEqual(load_history(self.db, self.conversation_id), [])
        returned = ModelRequest(parts=[ToolReturnPart('delegate_task', 'child result', 'a')])
        final = ModelResponse(parts=[TextPart('final answer')])
        save_messages(self.db, root, [returned, final], start_index=2)
        promote_turn(self.db, self.conversation_id, turn)
        replay = load_history(self.db, self.conversation_id)
        self.assertEqual(len(replay), 4)
        self.assertEqual(replay[2].parts[0].content, 'child result')
        self.assertEqual(replay[3].parts[0].content, 'final answer')
        self.assertTrue(self.db.get(Message, turn).include_in_history)
        self.assertFalse(self.db.get(Message, action_id(child, 0, 0)).include_in_history)

    def test_archive_and_interruption_suppress_whole_turns(self):
        scopes = [RunScope(self.conversation_id, uuid4(), uuid4(), 'root') for _ in range(3)]
        for i, scope in enumerate(scopes):
            request = ModelRequest(parts=[UserPromptPart(f'question {i}')])
            response = ModelResponse(parts=[TextPart(f'answer {i}')])
            if i == 2:
                response = ModelResponse(parts=[], state='interrupted')
            save_messages(self.db, scope, [request, response])
            if i != 2:
                promote_turn(self.db, self.conversation_id, scope.user_message_id)
        history = load_history(self.db, self.conversation_id)
        self.assertEqual([m.parts[0].content for m in history],
                         ['question 0', 'answer 0', 'question 1', 'answer 1'])
        # Filtering just one part must never present a partial turn to the model.
        self.db.get(Message, action_id(scopes[0], 1, 0)).archived_at = datetime.now(timezone.utc)
        self.db.flush()
        self.assertEqual([m.parts[0].content for m in load_history(self.db, self.conversation_id)],
                         ['question 1', 'answer 1'])
        group = self.db.scalar(select(MessageGroup).where(
            MessageGroup.run_id == scopes[2].run_id, MessageGroup.message_index == 1))
        self.assertEqual(group.part_count, 0)
        self.assertEqual(group.envelope['state'], 'interrupted')
