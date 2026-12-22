import asyncio
from datetime import date, datetime, timezone
import sys
import types
import unittest


pyodide = types.ModuleType("pyodide")
pyodide_http = types.ModuleType("pyodide.http")


async def unused_pyfetch(*args, **kwargs):
    raise AssertionError("pyfetch is not used by these tests")


pyodide_http.pyfetch = unused_pyfetch
workers = types.ModuleType("workers")


class Response:
    pass


class WorkerEntrypoint:
    pass


workers.Response = Response
workers.WorkerEntrypoint = WorkerEntrypoint
sys.modules.setdefault("pyodide", pyodide)
sys.modules.setdefault("pyodide.http", pyodide_http)
sys.modules.setdefault("workers", workers)
sys.path.insert(0, "src")

import entry
from logic import marker, stable_key


class FakeNotion:
    def __init__(self):
        self.added_comments = []

    async def add_comment(self, page_id, rich_text):
        self.added_comments.append((page_id, rich_text))
        return {"id": "marker-comment"}


class EntryFeatureTests(unittest.TestCase):
    def test_sentiment_alert_emails_manager_without_task_mention(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.sentiment_threshold = -0.35
        watchdog.manager_email = "manager@example.com"
        watchdog.user_cache = {}
        watchdog.notion = FakeNotion()
        emails = []

        async def send_email(recipients, subject, message, event_key):
            emails.append((recipients, subject, message, event_key))

        watchdog._send_email = send_email
        now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        comment = {
            "id": "comment-123",
            "created_time": "2026-12-22T09:30:00Z",
            "created_by": {
                "id": "teammate-id",
                "type": "person",
                "name": "Alex",
                "person": {"email": "alex@example.com"},
            },
            "rich_text": [{"plain_text": "The robot is NOT working!!! 😞"}],
        }
        old_comment = {
            **comment,
            "id": "old-comment",
            "created_time": "2026-12-22T08:30:00Z",
        }
        markers = {}

        sent = asyncio.run(
            watchdog._process_sentiment_comments(
                [old_comment, comment],
                "task-id",
                "Drive train",
                "https://notion.so/task",
                "sprint-id",
                now,
                datetime(2026, 12, 22, 9, tzinfo=timezone.utc),
                markers,
            )
        )

        self.assertEqual(sent, 1)
        self.assertEqual(emails[0][0], ["manager@example.com"])
        self.assertIn("Alex", emails[0][2])
        self.assertIn("NOT working", emails[0][2])
        self.assertIn("https://notion.so/task", emails[0][2])
        self.assertEqual(len(watchdog.notion.added_comments), 2)
        self.assertTrue(
            all(page_id == "sprint-id" for page_id, _ in watchdog.notion.added_comments)
        )
        self.assertFalse(any("mention" in repr(text) for _, text in watchdog.notion.added_comments))
        sent_again = asyncio.run(
            watchdog._process_sentiment_comments(
                [comment],
                "task-id",
                "Drive train",
                "https://notion.so/task",
                "sprint-id",
                now,
                datetime(2026, 12, 9, 9, tzinfo=timezone.utc),
                markers,
            )
        )
        self.assertEqual(sent_again, 0)
        self.assertEqual(len(emails), 1)

    def test_daily_digest_has_three_sections_and_logs_once(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_email = "manager@example.com"
        watchdog.min_comment_chars = 30
        watchdog.notion = FakeNotion()
        emails = []

        async def send_email(recipients, subject, message, event_key):
            emails.append((recipients, subject, message, event_key))

        watchdog._send_email = send_email
        now = datetime(2026, 12, 22, 22, tzinfo=timezone.utc)
        valid_update = {
            "id": "update-id",
            "created_time": "2026-12-22T12:00:00Z",
            "created_by": {"type": "person", "id": "person-id"},
            "rich_text": [{"plain_text": "Completed the wiring and tested the motor."}],
        }
        short_nudge = {
            "id": "nudge-id",
            "created_time": "2026-12-22T15:00:00Z",
            "created_by": {"type": "bot", "id": "bot-id"},
            "rich_text": [
                {"plain_text": f"[{marker('short', 'source-id', 'comment')}]"}
            ],
        }
        completed = {
            "id": "completed-id",
            "created_time": "2026-12-19T00:00:00Z",
            "last_edited_time": "2026-12-22T16:00:00Z",
            "properties": {"Name": {"type": "title", "title": [{"plain_text": "Motor test"}]}},
        }
        stalled = {
            "id": "stalled-id",
            "created_time": "2026-12-20T00:00:00Z",
            "last_edited_time": "2026-12-20T00:00:00Z",
            "properties": {"Name": {"type": "title", "title": [{"plain_text": "Drive train"}]}},
        }
        day_attention = (
            "sentiment-day",
            stable_key(f"{stalled['id']}:{now.date().isoformat()}"),
            "sent",
        )

        sent = asyncio.run(
            watchdog._send_daily_digest(
                {"id": "sprint-id"},
                date(2026, 12, 23),
                [],
                {day_attention: {"id": "sentiment-marker"}},
                [
                    (completed, [valid_update], True),
                    (stalled, [short_nudge], False),
                ],
                now,
                "Sprint 12",
            )
        )

        self.assertTrue(sent)
        message = emails[0][2]
        self.assertIn("Today's Progress", message)
        self.assertIn("Attention Needed", message)
        self.assertIn("Sprint Snapshot", message)
        self.assertIn("Motor test", message)
        self.assertIn("Drive train", message)
        self.assertIn("short-comment nudge", message)
        self.assertIn("negative sentiment flag", message)
        self.assertIn("Done: 1 | In Progress: 1", message)
        self.assertIn("Days remaining: 1", message)
        self.assertIn("Daily digest sent: 2026-12-22", watchdog.notion.added_comments[0][1][0]["text"]["content"])
        already_sent = {
            "created_time": now.isoformat(),
            "rich_text": [
                {
                    "plain_text": f"[{marker('digest', '2026-12-22', 'sent')}]"
                }
            ],
        }
        sent_again = asyncio.run(
            watchdog._send_daily_digest(
                {"id": "sprint-id"},
                date(2026, 12, 23),
                [already_sent],
                {day_attention: {"id": "sentiment-marker"}},
                [
                    (completed, [valid_update], True),
                    (stalled, [short_nudge], False),
                ],
                now,
                "Sprint 12",
            )
        )
        self.assertFalse(sent_again)
        self.assertEqual(len(emails), 1)


if __name__ == "__main__":
    unittest.main()
