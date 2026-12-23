import asyncio
from datetime import date, datetime, timezone
import json
import sys
import types
import unittest
import hashlib
import hmac
import io
from contextlib import redirect_stdout
from unittest.mock import patch


pyodide = types.ModuleType("pyodide")
pyodide_http = types.ModuleType("pyodide.http")


async def unused_pyfetch(*args, **kwargs):
    raise AssertionError("pyfetch is not used by these tests")


pyodide_http.pyfetch = unused_pyfetch
workers = types.ModuleType("workers")


class Response:
    def __init__(self, body, status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = headers or {}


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


class FakeKV:
    def __init__(self):
        self.data = {}
        self.options = {}

    async def get(self, key):
        return self.data.get(key)

    async def put(self, key, value, options=None):
        self.data[key] = value
        self.options[key] = options or {}

    async def delete(self, key):
        self.data.pop(key, None)


class EntryFeatureTests(unittest.TestCase):
    def test_watchdog_queries_date_and_task_properties_explicitly(self):
        class RecordingNotion:
            def __init__(self):
                self.queries = []

            async def data_source_id(self, database_id):
                return f"source-{database_id}"

            async def query_pages(self, source_id, filter_properties, filter_value=None):
                self.queries.append(
                    (source_id, filter_properties, filter_value)
                )
                if source_id == "source-sprints":
                    return [
                        {
                            "id": "sprint-id",
                            "url": "https://notion.so/sprint",
                            "properties": {
                                "Sprint": {
                                    "type": "title",
                                    "title": [{"plain_text": "Sprint 12"}],
                                },
                                "Dates": {
                                    "type": "date",
                                    "date": {
                                        "start": "2026-12-01",
                                        "end": "2026-12-31",
                                    },
                                },
                            },
                        }
                    ]
                return []

            async def comments(self, _page_id):
                return []

        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.notion = RecordingNotion()
        watchdog.env = types.SimpleNamespace(WATCHDOG_STATE=FakeKV())
        watchdog.task_database_id = "tasks"
        watchdog.sprint_database_id = "sprints"
        watchdog.sprint_date_property = "Dates"
        watchdog.owner_property = "Assignees"
        watchdog.status_property = "Status"
        watchdog.sprint_relation_property = "Sprint"
        watchdog.done_statuses = {"Done"}
        watchdog.daily_digest_hour = 23

        result = asyncio.run(
            watchdog.run(now=datetime(2026, 12, 23, 12, tzinfo=timezone.utc))
        )

        self.assertEqual(result["active_sprints"], 1)
        self.assertEqual(
            watchdog.notion.queries,
            [
                ("source-sprints", ["Dates"], None),
                (
                    "source-tasks",
                    ["Assignees", "Status", "Sprint"],
                    {"property": "Sprint", "relation": {"contains": "sprint-id"}},
                ),
            ],
        )

    def test_notion_webhook_verification_and_comment_event(self):
        worker = entry.Default()
        worker.env = types.SimpleNamespace(
            NOTION_TOKEN="notion-secret",
            NOTION_WEBHOOK_VERIFICATION_TOKEN="webhook-secret",
            WATCHDOG_STATE=FakeKV(),
        )

        class WebhookRequest:
            method = "POST"
            url = "https://example.test/webhook"
            headers = {}

            def __init__(self, body):
                self.body = body

            async def text(self):
                return self.body

        verification_log = io.StringIO()
        with redirect_stdout(verification_log):
            verification = asyncio.run(
                worker.fetch(
                    WebhookRequest(
                        json.dumps({"verification_token": "one-time-token"})
                    )
                )
            )
        self.assertEqual(verification.status, 200)
        self.assertNotIn("one-time-token", verification.body)
        self.assertIn("notion_webhook_verification_received", verification_log.getvalue())
        self.assertNotIn("one-time-token", verification_log.getvalue())
        self.assertEqual(
            worker.env.WATCHDOG_STATE.data["notion-watchdog:webhook-verification-token"],
            "one-time-token",
        )

        body = json.dumps(
            {"type": "comment.created", "entity": {"id": "comment-id"}}
        )
        signature = "sha256=" + hmac.new(
            b"webhook-secret",
            body.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        class SignedWebhookRequest(WebhookRequest):
            headers = {"x-notion-signature": signature}

        run_calls = []

        class FakeWatchdog:
            def __init__(self, env):
                self.env = env

            async def run(self, now=None, sentiment_since=None):
                run_calls.append(sentiment_since)
                self.seen_since = sentiment_since
                return {"tasks": 1}

        with patch.object(entry, "Watchdog", new=FakeWatchdog):
            event_response = asyncio.run(
                worker.fetch(SignedWebhookRequest(body))
            )

            bot_body = json.dumps(
                {
                    "type": "comment.created",
                    "entity": {"id": "bot-comment"},
                    "authors": [{"type": "bot", "id": "notion-update-notifier"}],
                }
            )

            class BotWebhookRequest(WebhookRequest):
                headers = {
                    "x-notion-signature": "sha256="
                    + hmac.new(
                        b"webhook-secret",
                        bot_body.encode("utf-8"),
                        hashlib.sha256,
                    ).hexdigest()
                }

                def __init__(self):
                    super().__init__(bot_body)

            ignored_response = asyncio.run(
                worker.fetch(BotWebhookRequest())
            )

        self.assertEqual(len(run_calls), 1)
        self.assertEqual(event_response.status, 200)
        self.assertEqual(
            json.loads(event_response.body),
            {"ok": True, "tasks": 1},
        )
        self.assertEqual(ignored_response.status, 200)
        self.assertEqual(
            json.loads(ignored_response.body),
            {"ok": True, "ignored": True},
        )

    def test_webhook_verification_token_requires_auth_and_is_deleted_after_read(self):
        worker = entry.Default()
        worker.env = types.SimpleNamespace(
            NOTION_TOKEN="notion-secret",
            WATCHDOG_STATE=FakeKV(),
        )
        key = "notion-watchdog:webhook-verification-token"
        worker.env.WATCHDOG_STATE.data[key] = "one-time-token"

        class RetrievalRequest:
            method = "GET"
            url = "https://example.test/webhook/verification-token"
            headers = {}

        unauthorized = asyncio.run(worker.fetch(RetrievalRequest()))
        self.assertEqual(unauthorized.status, 401)

        class AuthorizedRetrievalRequest(RetrievalRequest):
            headers = {"authorization": "Bearer notion-secret"}

        retrieved = asyncio.run(worker.fetch(AuthorizedRetrievalRequest()))
        self.assertEqual(retrieved.status, 200)
        self.assertEqual(
            json.loads(retrieved.body),
            {"ok": True, "verification_token": "one-time-token"},
        )
        self.assertNotIn(key, worker.env.WATCHDOG_STATE.data)

        missing = asyncio.run(worker.fetch(AuthorizedRetrievalRequest()))
        self.assertEqual(missing.status, 404)

    def test_http_errors_include_provider_validation_message(self):
        class FakeHttpResponse:
            status = 422
            headers = {}

            async def text(self):
                return json.dumps(
                    {
                        "name": "validation_error",
                        "message": "The sender address is not verified.",
                    }
                )

        async def fake_pyfetch(*args, **kwargs):
            return FakeHttpResponse()

        with patch.object(entry, "pyfetch", new=fake_pyfetch):
            with self.assertRaisesRegex(
                entry.WatchdogError,
                "HTTP 422 from api.resend.com \\(validation_error\\): "
                "The sender address is not verified",
            ):
                asyncio.run(
                    entry.JsonHttpClient().request(
                        "https://api.resend.com/emails",
                        {},
                        method="POST",
                        payload={},
                    )
                )

    def test_test_email_endpoint_requires_auth_and_sends_one_message(self):
        sent = []

        class FakeWatchdog:
            async def send_test_email(self):
                sent.append(True)

            async def run(self):
                raise AssertionError("test-email route must not run the watchdog")

        worker = entry.Default()
        worker.env = types.SimpleNamespace(NOTION_TOKEN="test-token")
        unauthorized = types.SimpleNamespace(
            url="https://example.test/test-email",
            method="POST",
            headers={"authorization": "Bearer wrong-token"},
        )
        authorized = types.SimpleNamespace(
            url="https://example.test/test-email?source=manual",
            method="POST",
            headers={"authorization": "bearer test-token"},
        )

        with patch.object(
            entry, "Watchdog", return_value=FakeWatchdog()
        ) as factory:
            denied_response = asyncio.run(worker.fetch(unauthorized))
            self.assertEqual(denied_response.status, 401)
            factory.assert_not_called()

            success_response = asyncio.run(worker.fetch(authorized))

        self.assertEqual(success_response.status, 200)
        self.assertEqual(
            json.loads(success_response.body),
            {"ok": True, "test_email_sent": True},
        )
        self.assertEqual(sent, [True])

    def test_test_email_uses_manager_recipient_without_accessing_notion(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_email = "manager@example.com"
        emails = []

        async def send_email(recipients, subject, message, event_key):
            emails.append((recipients, subject, message, event_key))

        watchdog._send_email = send_email
        asyncio.run(watchdog.send_test_email())

        self.assertEqual(emails[0][0], ["manager@example.com"])
        self.assertEqual(
            emails[0][1], "Test email from the Notion sprint watchdog"
        )
        self.assertIn("No Notion tasks or comments", emails[0][2])
        self.assertTrue(emails[0][3].startswith("test-email:"))

    def test_admin_notify_standard_and_custom_messages(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_id = "manager-id"
        watchdog.notion = FakeNotion()
        emails = []

        async def send_email(recipients, subject, message, event_key):
            emails.append((recipients, subject, message, event_key))

        async def people(_owners):
            return [{"id": "owner-id", "name": "Owner", "email": "owner@example.com"}]

        watchdog._send_email = send_email
        watchdog._people = people
        state = entry.PersistentState(
            FakeKV(), "task-key", {"version": 1, "cursor": None, "events": {}}
        )
        now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        owners = [{"id": "owner-id"}]

        standard = {
            "id": "standard-notify",
            "created_time": "2026-12-22T09:00:00Z",
            "created_by": {"type": "person", "id": "manager-id"},
            "rich_text": [{"plain_text": "/update notify"}],
        }
        custom = {
            "id": "custom-notify",
            "created_time": "2026-12-22T09:30:00Z",
            "created_by": {"type": "person", "id": "manager-id"},
            "rich_text": [{"plain_text": "/update notify Please add test results by Friday"}],
        }

        standard_required = asyncio.run(
            watchdog._process_admin_update_commands(
                [standard], "task-id", "Drive train", "https://notion.so/task",
                owners, now, state,
            )
        )
        custom_required = asyncio.run(
            watchdog._process_admin_update_commands(
                [custom], "task-id", "Drive train", "https://notion.so/task",
                owners, now, state,
            )
        )

        self.assertTrue(standard_required)
        self.assertTrue(custom_required)
        self.assertEqual(emails[0][0], ["owner@example.com"])
        self.assertEqual(emails[0][2], "Update required\n\nTask: https://notion.so/task")
        self.assertIn("Ari sent the message below:", emails[1][2])
        self.assertIn("> Please add test results by Friday", emails[1][2])
        self.assertIn("Update required", repr(watchdog.notion.added_comments[0][1]))
        self.assertIn(
            "> Please add test results by Friday",
            repr(watchdog.notion.added_comments[2][1]),
        )
        comment_rich_text = watchdog.notion.added_comments[2][1]
        links = [
            item["text"].get("link", {}).get("url")
            for item in comment_rich_text
            if item.get("type") == "text"
        ]
        self.assertIn("https://notion.so/task", links)
        all_confirmation_text = repr(watchdog.notion.added_comments)
        self.assertIn("Notification sent to owner@example.com.", all_confirmation_text)

    def test_admin_done_and_required_confirmations(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_id = "manager-id"
        watchdog.notion = FakeNotion()
        state = entry.PersistentState(
            FakeKV(), "task-key", {"version": 1, "cursor": None, "events": {}}
        )
        now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        comments = [
            {
                "id": "done-command",
                "created_time": "2026-12-22T09:00:00Z",
                "created_by": {"type": "person", "id": "manager-id"},
                "rich_text": [{"plain_text": "/update done"}],
            },
            {
                "id": "required-command",
                "created_time": "2026-12-22T09:30:00Z",
                "created_by": {"type": "person", "id": "manager-id"},
                "rich_text": [{"plain_text": "/update required"}],
            },
        ]

        update_required = asyncio.run(
            watchdog._process_admin_update_commands(
                comments,
                "task-id",
                "Drive train",
                "https://notion.so/task",
                [],
                now,
                state,
            )
        )

        self.assertTrue(update_required)
        confirmation_text = repr(watchdog.notion.added_comments)
        self.assertIn("Update clock reset.", confirmation_text)
        self.assertIn("Update required flag set.", confirmation_text)

    def test_admin_command_from_other_user_gets_rejection(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_id = "manager-id"
        watchdog.notion = FakeNotion()
        state = entry.PersistentState(
            FakeKV(), "task-key", {"version": 1, "cursor": None, "events": {}}
        )
        command = {
            "id": "unauthorized-command",
            "created_time": "2026-12-22T09:00:00Z",
            "created_by": {"type": "person", "id": "other-user-id"},
            "rich_text": [{"plain_text": "/update done"}],
        }

        update_required = asyncio.run(
            watchdog._process_admin_update_commands(
                [command],
                "task-id",
                "Drive train",
                "https://notion.so/task",
                [],
                datetime(2026, 12, 22, 10, tzinfo=timezone.utc),
                state,
            )
        )

        self.assertFalse(update_required)
        self.assertIn(
            "Command not applied: only the configured admin",
            repr(watchdog.notion.added_comments),
        )

    def test_admin_notify_failure_posts_failure_comment(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_id = "manager-id"
        watchdog.notion = FakeNotion()

        async def people(_owners):
            return [{"id": "owner-id", "name": "Owner", "email": "owner@example.com"}]

        async def fail_email(*_args):
            raise entry.WatchdogError("Resend unavailable")

        watchdog._people = people
        watchdog._send_email = fail_email
        state = entry.PersistentState(
            FakeKV(), "task-key", {"version": 1, "cursor": None, "events": {}}
        )
        command = {
            "id": "notify-command",
            "created_time": "2026-12-22T09:00:00Z",
            "created_by": {"type": "person", "id": "manager-id"},
            "rich_text": [{"plain_text": "/update notify"}],
        }

        update_required = asyncio.run(
            watchdog._process_admin_update_commands(
                [command],
                "task-id",
                "Drive train",
                "https://notion.so/task",
                [{"id": "owner-id"}],
                datetime(2026, 12, 22, 10, tzinfo=timezone.utc),
                state,
            )
        )

        self.assertTrue(update_required)
        confirmation_text = repr(watchdog.notion.added_comments)
        self.assertIn("Command failed: Resend unavailable", confirmation_text)

    def test_sprint_end_alert_is_deduplicated_in_kv(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_email = "manager@example.com"
        watchdog.notion = FakeNotion()
        emails = []

        async def send_email(recipients, subject, message, event_key):
            emails.append((recipients, subject, message, event_key))

        watchdog._send_email = send_email
        now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        state = entry.PersistentState(
            FakeKV(), "sprint-key", {"version": 1, "cursor": None, "events": {}}
        )
        sprint = {
            "id": "sprint-id",
            "url": "https://notion.so/sprint",
        }

        asyncio.run(
            watchdog._process_sprint_end(
                sprint, date(2026, 12, 23), now, "Sprint 12", state
            )
        )
        self.assertEqual(len(watchdog.notion.added_comments), 1)
        self.assertEqual(emails[0][0], ["manager@example.com"])
        self.assertIn("https://notion.so/sprint", emails[0][2])
        asyncio.run(
            watchdog._process_sprint_end(
                sprint, date(2026, 12, 23), now, "Sprint 12", state
            )
        )
        self.assertEqual(len(watchdog.notion.added_comments), 1)
        self.assertEqual(len(emails), 1)

    def test_inactivity_reminder_and_escalation_are_deduplicated_in_kv(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.owner_property = "Assignee"
        watchdog.min_comment_chars = 30
        watchdog.sentiment_threshold = -0.35
        watchdog.manager_id = "manager-id"
        watchdog.manager_email = "manager@example.com"
        watchdog.user_cache = {}
        watchdog.notion = FakeNotion()
        emails = []

        async def send_email(recipients, subject, message, event_key):
            emails.append((recipients, subject, message, event_key))

        watchdog._send_email = send_email
        now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        owner = {
            "id": "owner-id",
            "type": "person",
            "name": "Owner",
            "person": {"email": "owner@example.com"},
        }
        task = {
            "id": "task-id",
            "created_time": "2026-12-19T00:00:00Z",
            "url": "https://notion.so/task",
            "properties": {
                "Name": {"type": "title", "title": [{"plain_text": "Drive train"}]},
                "Assignee": {"type": "people", "people": [owner]},
            },
        }
        state = entry.PersistentState(
            FakeKV(), "sprint-key", {"version": 1, "cursor": None, "events": {}}
        )

        asyncio.run(
            watchdog._process_task(task, now, now, [], state)
        )
        self.assertEqual(len(watchdog.notion.added_comments), 1)
        self.assertEqual(emails[0][0], ["owner@example.com"])
        self.assertIn("owner-id", repr(watchdog.notion.added_comments[0][1]))

        escalation_time = now + entry.INACTIVITY
        asyncio.run(
            watchdog._process_task(
                task, escalation_time, now, [], state
            )
        )
        self.assertEqual(len(watchdog.notion.added_comments), 2)
        self.assertEqual(
            emails[1][0], ["owner@example.com", "manager@example.com"]
        )
        self.assertIn("manager-id", repr(watchdog.notion.added_comments[1][1]))
        asyncio.run(
            watchdog._process_task(
                task, escalation_time, now, [], state
            )
        )
        self.assertEqual(len(watchdog.notion.added_comments), 2)
        self.assertEqual(len(emails), 2)

    def test_sentiment_alert_emails_manager_without_task_mention(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.sentiment_threshold = -0.35
        watchdog.manager_email = "manager@example.com"
        watchdog.user_cache = {}
        watchdog.notion = FakeNotion()
        state = entry.PersistentState(
            FakeKV(), "sprint-key", {"version": 1, "cursor": None, "events": {}}
        )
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
        sent = asyncio.run(
            watchdog._process_sentiment_comments(
                [old_comment, comment],
                "task-id",
                "Drive train",
                "https://notion.so/task",
                now,
                datetime(2026, 12, 22, 9, tzinfo=timezone.utc),
                state,
            )
        )

        self.assertEqual(sent, 1)
        self.assertEqual(emails[0][0], ["manager@example.com"])
        self.assertIn("Alex", emails[0][2])
        self.assertIn("NOT working", emails[0][2])
        self.assertIn("https://notion.so/task", emails[0][2])
        self.assertEqual(watchdog.notion.added_comments, [])
        sent_again = asyncio.run(
            watchdog._process_sentiment_comments(
                [comment],
                "task-id",
                "Drive train",
                "https://notion.so/task",
                now,
                datetime(2026, 12, 9, 9, tzinfo=timezone.utc),
                state,
            )
        )
        self.assertEqual(sent_again, 0)
        self.assertEqual(len(emails), 1)

    def test_daily_digest_has_three_sections_and_logs_once(self):
        watchdog = entry.Watchdog.__new__(entry.Watchdog)
        watchdog.manager_email = "manager@example.com"
        watchdog.min_comment_chars = 30
        watchdog.notion = FakeNotion()
        kv = FakeKV()
        state = entry.PersistentState(
            kv, "sprint-key", {"version": 1, "cursor": None, "events": {}}
        )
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
        task_scope = f"task:{stalled['id']}"
        state.mark(task_scope, "short", "source-id", "comment", now)
        state.mark(
            "sprint",
            "sentiment-day",
            stable_key(f"{stalled['id']}:{now.date().isoformat()}"),
            "sent",
            now,
        )

        sent = asyncio.run(
            watchdog._send_daily_digest(
                {"id": "sprint-id"},
                date(2026, 12, 23),
                [
                    (completed, [valid_update], True),
                    (stalled, [short_nudge], False),
                ],
                now,
                "Sprint 12",
                state,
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
        sent_again = asyncio.run(
            watchdog._send_daily_digest(
                {"id": "sprint-id"},
                date(2026, 12, 23),
                [
                    (completed, [valid_update], True),
                    (stalled, [short_nudge], False),
                ],
                now,
                "Sprint 12",
                state,
            )
        )
        self.assertFalse(sent_again)
        self.assertEqual(len(emails), 1)

    def test_kv_state_persists_events_and_imports_legacy_markers_once(self):
        kv = FakeKV()
        state = entry.PersistentState(
            kv, "sprint-key", {"version": 1, "cursor": None, "events": {}}
        )
        legacy_comment = {
            "created_time": "2026-12-20T12:00:00Z",
            "rich_text": [
                {
                    "plain_text": (
                        f"[{marker('stage1', 'cycle123', 'comment')}] "
                        f"[{marker('stage1', 'cycle123', 'sent')}]"
                    )
                }
            ],
        }

        state.import_comments("task:task-id", [legacy_comment])
        state.import_comments("task:task-id", [legacy_comment])
        state.import_comments(
            "sprint",
            [
                {
                    "created_time": "2026-12-20T13:00:00Z",
                    "rich_text": [
                        {"plain_text": "Daily digest sent: 2026-12-20"}
                    ],
                }
            ],
        )
        asyncio.run(state.save())

        loaded = asyncio.run(entry.PersistentState.load(kv, "sprint-key"))
        self.assertTrue(loaded.has("task:task-id", "stage1", "cycle123", "comment"))
        self.assertTrue(loaded.has("task:task-id", "stage1", "cycle123", "sent"))
        self.assertTrue(loaded.has("sprint", "digest", "2026-12-20", "sent"))
        self.assertEqual(
            loaded.event_time("task:task-id", "stage1", "cycle123", "comment"),
            datetime(2026, 12, 20, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(kv.options["sprint-key"]["expirationTtl"], 90 * 24 * 60 * 60)

    def test_legacy_sentiment_cursor_migrates_to_kv(self):
        state = entry.PersistentState(
            FakeKV(), "sprint-key", {"version": 1, "cursor": None, "events": {}}
        )
        cursor_ms = str(int(datetime(2026, 12, 22, 9, tzinfo=timezone.utc).timestamp() * 1000))
        state.import_comments(
            "sprint",
            [
                {
                    "created_time": "2026-12-22T09:00:00Z",
                    "rich_text": [
                        {
                            "plain_text": (
                                f"[{marker('sentiment-cursor', cursor_ms, 'sent')}]"
                            )
                        }
                    ],
                }
            ],
        )
        self.assertEqual(
            state.data["cursor"], "2026-12-22T09:00:00+00:00"
        )


if __name__ == "__main__":
    unittest.main()
