"""Run integration tests against an explicitly configured, migrated scratch database."""
import os
import unittest
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from db.models import Conversation, Users


class TranscriptDatabaseTest(unittest.TestCase):
    def setUp(self):
        url = os.environ.get('TRANSCRIPT_TEST_DATABASE_URL')
        if not url:
            self.skipTest('Set TRANSCRIPT_TEST_DATABASE_URL to a migrated PostgreSQL test database')
        engine = create_engine(url)
        self.addCleanup(engine.dispose)
        connection = engine.connect()
        self.addCleanup(connection.close)
        transaction = connection.begin()
        self.addCleanup(transaction.rollback)
        self.db = Session(bind=connection)
        self.addCleanup(self.db.close)
        user = Users(firebase_id=str(uuid4()), email=f'{uuid4()}@example.org', name='Test')
        self.db.add(user)
        self.db.flush()
        conversation = Conversation(user_id=user.id, title='Transcript test')
        self.db.add(conversation)
        self.db.flush()
        self.conversation_id = conversation.id
