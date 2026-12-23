import unittest
from datetime import date, datetime

from src.logic import (
    escalation_due,
    comment_sentiment,
    find_active_sprint,
    is_human_comment,
    is_done,
    latest_valid_update,
    marker,
    marker_index,
    is_update_command_comment,
    parse_update_command,
    short_human_comments,
    valid_comment,
)


def sprint(start, end):
    return {
        "id": "sprint-id",
        "properties": {
            "Sprint dates": {
                "type": "date",
                "date": {"start": start, "end": end},
            }
        },
    }


class WatchdogLogicTests(unittest.TestCase):
    def test_sprint_bounds_are_inclusive(self):
        current = sprint("2026-12-01", "2026-12-22")
        self.assertIs(
            find_active_sprint([current], "Sprint dates", date(2026, 12, 22)),
            current,
        )
        self.assertIsNone(
            find_active_sprint([current], "Sprint dates", date(2026, 12, 23))
        )

    def test_overlapping_active_sprints_fail_clearly(self):
        with self.assertRaisesRegex(ValueError, "expected at most one"):
            find_active_sprint(
                [
                    sprint("2026-12-01", "2026-12-22"),
                    sprint("2026-12-20", "2026-12-30"),
                ],
                "Sprint dates",
                date(2026, 12, 21),
            )

    def test_short_comment_does_not_reset_inactivity(self):
        comments = [
            {
                "id": "short",
                "created_time": "2026-12-22T09:00:00Z",
                "rich_text": [{"plain_text": "Working on it"}],
                "created_by": {"type": "person", "id": "person-id"},
            },
            {
                "id": "valid",
                "created_time": "2026-12-22T10:00:00Z",
                "rich_text": [{"plain_text": "Investigated the issue and found the cause."}],
                "created_by": {"type": "person", "id": "person-id"},
            },
        ]
        latest, update_id = latest_valid_update(
            comments, "2026-12-20T00:00:00Z", 30
        )
        self.assertEqual(update_id, "valid")
        self.assertEqual(latest.isoformat(), "2026-12-22T10:00:00+00:00")
        self.assertEqual(
            short_human_comments(comments, 30, {"person-id"}), comments[:1]
        )

    def test_question_does_not_count_as_progress_update(self):
        update = {
            "id": "update",
            "created_time": "2026-12-22T09:00:00Z",
            "rich_text": [{"plain_text": "Investigated the issue and found the cause."}],
            "created_by": {"type": "person", "id": "person-id"},
        }
        question = {
            "id": "question",
            "created_time": "2026-12-22T10:00:00Z",
            "rich_text": [{"plain_text": "What should I try next"}],
            "created_by": {"type": "person", "id": "person-id"},
        }

        latest, update_id = latest_valid_update(
            [update, question], "2026-12-20T00:00:00Z", 30
        )

        self.assertEqual(update_id, "update")
        self.assertEqual(latest.isoformat(), "2026-12-22T09:00:00+00:00")
        self.assertFalse(valid_comment(question, 30))

    def test_punctuation_free_questions_do_not_count_or_get_short_comment_nudges(self):
        comment_texts = [
            "What should I try next",
            "What happened to the motor",
            "Can someone help me diagnose the motor issue",
            "Is the motor controller compatible",
            "Any suggestions",
            "I wonder whether the sensor is connected",
        ]
        questions = [
            {
                "id": f"question-{index}",
                "rich_text": [{"plain_text": text}],
                "created_by": {"type": "person", "id": "person-id"},
            }
            for index, text in enumerate(comment_texts)
        ]

        self.assertTrue(all(not valid_comment(comment, 10) for comment in questions))
        self.assertEqual(short_human_comments(questions, 30, {"person-id"}), [])

    def test_question_classifier_does_not_reject_progress_descriptions(self):
        progress = {
            "id": "progress",
            "rich_text": [
                {"plain_text": "I investigated how the motor works and fixed the issue."}
            ],
            "created_by": {"type": "person", "id": "person-id"},
        }

        self.assertTrue(valid_comment(progress, 30))
        self.assertEqual(short_human_comments([progress], 30, {"person-id"}), [])

    def test_watchdog_notifications_do_not_reset_inactivity(self):
        comment = {
            "id": "watchdog-reminder",
            "created_time": "2026-12-22T10:00:00Z",
            "created_by": {"type": "person", "id": "integration-id"},
            "rich_text": [
                {
                    "plain_text": (
                        "Watchdog reminder: this task has had no detailed update "
                        "for 48 hours. Please post a progress update."
                    )
                }
            ],
        }
        latest, update_id = latest_valid_update(
            [comment], "2026-12-20T00:00:00Z", 30
        )
        self.assertEqual(update_id, "created:2026-12-20T00:00:00Z")
        self.assertEqual(latest.isoformat(), "2026-12-20T00:00:00+00:00")

    def test_watchdog_markers_can_be_recovered_from_comments(self):
        comments = [
            {
                "id": "notification",
                "rich_text": [
                    {"plain_text": f"Reminder [{marker('stage1', 'cycle123', 'comment')}]"}
                ],
            },
            {
                "id": "ack",
                "rich_text": [
                    {"plain_text": f"[{marker('stage1', 'cycle123', 'sent')}]"}
                ],
            },
        ]
        indexed = marker_index(comments)
        self.assertIn(("stage1", "cycle123", "comment"), indexed)
        self.assertIn(("stage1", "cycle123", "sent"), indexed)

    def test_escalation_waits_48_hours_after_stage1_comment(self):
        reminder = {"created_time": "2026-12-20T00:00:00Z"}
        self.assertFalse(
            escalation_due(
                reminder,
                True,
                False,
                datetime.fromisoformat("2026-12-21T23:59:00+00:00"),
            )
        )
        self.assertTrue(
            escalation_due(
                reminder,
                True,
                False,
                datetime.fromisoformat("2026-12-22T00:00:00+00:00"),
            )
        )
        self.assertFalse(
            escalation_due(
                reminder,
                False,
                False,
                datetime.fromisoformat("2026-12-22T00:00:00+00:00"),
            )
        )

    def test_status_comparison_is_case_insensitive(self):
        page = {
            "properties": {
                "Status": {
                    "type": "status",
                    "status": {"name": "completed"},
                }
            }
        }
        self.assertTrue(is_done(page, "Status", {"Completed", "Archived"}))

    def test_sentiment_handles_negation_intensity_and_engineering_blockers(self):
        _, not_working, _ = comment_sentiment("The robot is NOT working!!! 😞")
        _, stuck_score, phrases = comment_sentiment("I'm stuck on this mechanism.")
        _, negated_stuck, _ = comment_sentiment("I'm not stuck anymore.")
        _, unsure_score, _ = comment_sentiment("I'm unsure how to fix this.")
        self.assertLess(not_working, -0.35)
        self.assertLess(stuck_score, -0.35)
        self.assertEqual(phrases, ["stuck"])
        self.assertGreater(negated_stuck, -0.35)
        self.assertLess(unsure_score, -0.35)

    def test_sentiment_ignores_machine_and_bot_comments(self):
        machine_comment = {
            "created_by": {"type": "bot", "id": "bot-id"},
            "rich_text": [{"plain_text": "This is terrible and stuck"}],
        }
        marker_comment = {
            "created_by": {"type": "person", "id": "person-id"},
            "rich_text": [{"plain_text": "[watchdog:stage1:cycle123:comment]"}],
        }
        self.assertFalse(is_human_comment(machine_comment))
        self.assertFalse(is_human_comment(marker_comment))

    def test_valid_comment_keeps_minimum_character_boundary(self):
        comment = {
            "created_by": {"type": "person", "id": "person-id"},
            "rich_text": [{"plain_text": "x" * 30}],
        }
        self.assertTrue(valid_comment(comment, 30))
        self.assertFalse(valid_comment({**comment, "rich_text": [{"plain_text": "x" * 29}]}, 30))
        self.assertFalse(
            valid_comment(
                {**comment, "rich_text": [{"plain_text": "x" * 29 + "?"}]}, 30
            )
        )

    def test_update_commands_are_not_progress_or_short_comment_nudges(self):
        comment = {
            "created_by": {"type": "person", "id": "manager-id"},
            "rich_text": [{"plain_text": "/update done"}],
        }
        self.assertFalse(valid_comment(comment, 30))
        self.assertEqual(short_human_comments([comment], 30, {"manager-id"}), [])

    def test_only_assigned_owners_receive_short_comment_nudges(self):
        owner_comment = {
            "id": "owner-comment",
            "created_by": {"type": "person", "id": "owner-id"},
            "rich_text": [{"plain_text": "Working on it"}],
        }
        non_owner_comment = {
            "id": "non-owner-comment",
            "created_by": {"type": "person", "id": "other-id"},
            "rich_text": [{"plain_text": "Working on it"}],
        }
        self.assertEqual(
            short_human_comments(
                [owner_comment, non_owner_comment], 30, {"owner-id"}
            ),
            [owner_comment],
        )

    def test_update_commands_parse_full_names_shorthands_and_combinations(self):
        self.assertEqual(
            parse_update_command("/update done"),
            {"done": True, "required": False, "notify": False, "contents": None},
        )
        self.assertEqual(
            parse_update_command("/update r"),
            {"done": False, "required": True, "notify": False, "contents": None},
        )
        self.assertEqual(
            parse_update_command("/update notify Please send an update."),
            {
                "done": False,
                "required": False,
                "notify": True,
                "contents": "Please send an update.",
            },
        )
        self.assertEqual(
            parse_update_command("/update n"),
            {"done": False, "required": False, "notify": True, "contents": None},
        )
        self.assertEqual(
            parse_update_command("/update rn"),
            {"done": False, "required": True, "notify": True, "contents": None},
        )
        self.assertIsNone(parse_update_command("[rn]"))

    def test_update_command_requires_manager_author(self):
        manager_comment = {
            "created_by": {"type": "person", "id": "manager-id"},
            "rich_text": [{"plain_text": "/update d"}],
        }
        owner_comment = {
            "created_by": {"type": "person", "id": "owner-id"},
            "rich_text": [{"plain_text": "/update done"}],
        }
        self.assertEqual(
            is_update_command_comment(manager_comment, "manager-id"),
            {"done": True, "required": False, "notify": False, "contents": None},
        )
        self.assertIsNone(is_update_command_comment(owner_comment, "manager-id"))

    def test_done_command_resets_inactivity_clock_only_for_manager(self):
        comments = [
            {
                "id": "owner-done",
                "created_time": "2026-12-22T09:00:00Z",
                "created_by": {"type": "person", "id": "owner-id"},
                "rich_text": [{"plain_text": "/update done"}],
            },
            {
                "id": "manager-done",
                "created_time": "2026-12-22T10:00:00Z",
                "created_by": {"type": "person", "id": "manager-id"},
                "rich_text": [{"plain_text": "/update d"}],
            },
        ]
        latest, update_id = latest_valid_update(
            comments,
            "2026-12-20T00:00:00Z",
            30,
            "manager-id",
        )
        self.assertEqual(update_id, "manager-done")
        self.assertEqual(latest.isoformat(), "2026-12-22T10:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
