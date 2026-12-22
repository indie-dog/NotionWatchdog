from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
from typing import Any
from urllib.parse import quote, urlencode

from pyodide.http import pyfetch
from workers import Response, WorkerEntrypoint

from logic import (
    comment_sentiment,
    find_active_sprint,
    escalation_due,
    is_done,
    is_human_comment,
    latest_valid_update,
    marker,
    marker_index,
    owner_users,
    parse_notion_date,
    parse_timestamp,
    property_title,
    rich_text_plain_text,
    short_human_comments,
    stable_key,
    valid_comment,
)


NOTION_API = "https://api.notion.com/v1"
RESEND_API = "https://api.resend.com/emails"
NOTION_VERSION = "2026-12-01"
INACTIVITY = timedelta(hours=48)


class WatchdogError(RuntimeError):
    pass


class JsonHttpClient:
    async def request(
        self,
        url: str,
        headers: dict[str, str],
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        request_headers = dict(headers)
        body = None
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
            body = json.dumps(payload)
        if idempotency_key:
            request_headers["Idempotency-Key"] = idempotency_key

        for attempt in range(4):
            response = await pyfetch(
                url, method=method, headers=request_headers, body=body
            )
            response_text = await response.text()
            status = response.status
            if status < 400:
                try:
                    return json.loads(response_text) if response_text else {}
                except json.JSONDecodeError as error:
                    raise WatchdogError(
                        f"Expected JSON from {url.split('/')[2]}."
                    ) from error

            if status not in (429, 529) or attempt == 3:
                raise WatchdogError(
                    f"HTTP {status} from {url.split('/')[2]}."
                )
            retry_after = response.headers.get("retry-after")
            try:
                delay = min(max(float(retry_after), 1.0), 30.0)
            except (TypeError, ValueError):
                delay = min(2**attempt, 8)
            await asyncio.sleep(delay)
        raise WatchdogError("HTTP request exhausted retries.")


class NotionClient:
    def __init__(self, token: str):
        self.http = JsonHttpClient()
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
        }

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        query: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        url = f"{NOTION_API}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        return await self.http.request(url, self.headers, method, payload)

    async def data_source_id(self, database_id: str) -> str:
        result = await self._request("GET", f"/databases/{quote(database_id, safe='')}")
        data_sources = result.get("data_sources", [])
        if len(data_sources) != 1 or not data_sources[0].get("id"):
            raise WatchdogError(
                "Each configured Notion database must contain exactly one readable data source."
            )
        return data_sources[0]["id"]

    async def query_pages(
        self,
        data_source_id: str,
        filter_properties: list[str],
        filter_value: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        pages: list[dict[str, Any]] = []
        cursor = None
        while True:
            payload: dict[str, Any] = {"page_size": 100, "result_type": "page"}
            if filter_value:
                payload["filter"] = filter_value
            if cursor:
                payload["start_cursor"] = cursor
            query = [
                ("filter_properties", property_name)
                for property_name in filter_properties
            ]
            result = await self._request(
                "POST",
                f"/data_sources/{quote(data_source_id, safe='')}/query",
                payload,
                query,
            )
            pages.extend(result.get("results", []))
            if result.get("request_status", {}).get("type") == "incomplete":
                raise WatchdogError(
                    "Notion capped a data-source query; refusing to process an incomplete result."
                )
            if not result.get("has_more"):
                return pages
            cursor = result.get("next_cursor")
            if not cursor:
                raise WatchdogError("Notion returned has_more without a cursor.")

    async def comments(self, page_id: str) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        cursor = None
        while True:
            query = [("block_id", page_id), ("page_size", "100")]
            if cursor:
                query.append(("start_cursor", cursor))
            result = await self._request("GET", "/comments", query=query)
            comments.extend(result.get("results", []))
            if not result.get("has_more"):
                return comments
            cursor = result.get("next_cursor")
            if not cursor:
                raise WatchdogError("Notion returned has_more without a cursor.")

    async def add_comment(
        self, page_id: str, rich_text: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/comments",
            {"parent": {"page_id": page_id}, "rich_text": rich_text},
        )

    async def user(self, user_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/users/{quote(user_id, safe='')}")


class Watchdog:
    def __init__(self, env: Any):
        self.env = env
        self.http = JsonHttpClient()
        self.notion = NotionClient(self._secret("NOTION_TOKEN"))
        self.resend_key = self._secret("RESEND_API_KEY")
        self.manager_id = self._secret("MY_NOTION_USER_ID")
        self.manager_email = self._secret("MY_EMAIL")
        self.from_email = self._secret("FROM_EMAIL")
        self.task_database_id = self._secret("NOTION_DATABASE_ID")
        self.sprint_database_id = self._secret("SPRINTS_DATABASE_ID")
        self.owner_property = self._var("OWNER_PROPERTY")
        self.status_property = self._var("STATUS_PROPERTY")
        self.sprint_relation_property = self._var("SPRINT_RELATION_PROPERTY")
        self.sprint_date_property = self._var("SPRINT_DATE_PROPERTY")
        self.done_statuses = {
            item.strip()
            for item in self._var("DONE_STATUSES", "Done,Completed,Archived").split(",")
            if item.strip()
        }
        try:
            self.min_comment_chars = int(self._var("MIN_COMMENT_CHARS", "30"))
        except ValueError as error:
            raise WatchdogError("MIN_COMMENT_CHARS must be an integer.") from error
        if self.min_comment_chars < 1:
            raise WatchdogError("MIN_COMMENT_CHARS must be at least 1.")
        try:
            self.sentiment_threshold = float(self._var("SENTIMENT_THRESHOLD", "-0.35"))
        except ValueError as error:
            raise WatchdogError("SENTIMENT_THRESHOLD must be a number.") from error
        if not -1.0 <= self.sentiment_threshold <= 1.0:
            raise WatchdogError("SENTIMENT_THRESHOLD must be between -1 and 1.")
        try:
            self.daily_digest_hour = int(self._var("DAILY_DIGEST_HOUR_UTC", "22"))
        except ValueError as error:
            raise WatchdogError("DAILY_DIGEST_HOUR_UTC must be an integer.") from error
        if not 0 <= self.daily_digest_hour <= 23:
            raise WatchdogError("DAILY_DIGEST_HOUR_UTC must be between 0 and 23.")
        self.user_cache: dict[str, dict[str, Any]] = {}

    def _secret(self, name: str) -> str:
        value = getattr(self.env, name, None)
        if not isinstance(value, str) or not value.strip():
            raise WatchdogError(f"Missing required Worker secret: {name}.")
        return value.strip()

    def _var(self, name: str, default: str | None = None) -> str:
        value = getattr(self.env, name, default)
        if not isinstance(value, str) or not value.strip():
            raise WatchdogError(f"Missing required Worker variable: {name}.")
        return value.strip()

    async def run(
        self,
        now: datetime | None = None,
        sentiment_since: datetime | None = None,
    ) -> dict[str, int | bool]:
        task_source = await self.notion.data_source_id(self.task_database_id)
        sprint_source = await self.notion.data_source_id(self.sprint_database_id)
        now = now or datetime.now(timezone.utc)
        now = now.astimezone(timezone.utc)
        sentiment_since = sentiment_since or now - timedelta(hours=1)
        sentiment_since = sentiment_since.astimezone(timezone.utc)

        sprints = await self.notion.query_pages(
            sprint_source, [self.sprint_date_property]
        )
        active_sprint = find_active_sprint(
            sprints, self.sprint_date_property, now.date()
        )
        counts: dict[str, int | bool] = {
            "active_sprints": 1 if active_sprint else 0,
            "tasks": 0,
            "sentiment_alerts": 0,
            "digest_sent": False,
        }
        failures: list[str] = []
        if active_sprint is None:
            return counts

        sprint_id = active_sprint["id"]
        sprint_title = property_title(active_sprint)
        sprint_dates = active_sprint.get("properties", {}).get(
            self.sprint_date_property, {}
        ).get("date", {})
        sprint_end = parse_notion_date(sprint_dates["end"])
        sprint_comments = await self.notion.comments(sprint_id)
        await self._process_sprint_end(
            active_sprint, sprint_comments, sprint_end, now, sprint_title
        )
        sprint_comments = await self.notion.comments(sprint_id)
        sentiment_markers = marker_index(sprint_comments)
        cursor_times = []
        for kind, key, state in sentiment_markers:
            if (
                kind == "sentiment-cursor"
                and state == "sent"
                and key.isdigit()
                and len(key) == 13
            ):
                cursor_time = datetime.fromtimestamp(
                    int(key) / 1000, tz=timezone.utc
                )
                if cursor_time <= now:
                    cursor_times.append(cursor_time)
        if cursor_times:
            sentiment_since = max(sentiment_since, max(cursor_times))

        task_filter = {
            "property": self.sprint_relation_property,
            "relation": {"contains": sprint_id},
        }
        tasks = await self.notion.query_pages(
            task_source,
            [
                self.owner_property,
                self.status_property,
                self.sprint_relation_property,
            ],
            task_filter,
        )
        task_records: list[tuple[dict[str, Any], list[dict[str, Any]], bool]] = []
        for task in tasks:
            if task.get("is_archived") or task.get("in_trash"):
                continue
            done = is_done(task, self.status_property, self.done_statuses)
            task_comments = await self.notion.comments(task["id"])
            if done:
                task_records.append((task, task_comments, done))
                continue
            try:
                alert_count = await self._process_task(
                    task,
                    now,
                    sentiment_since,
                    task_comments,
                    sprint_id,
                    sentiment_markers,
                )
                counts["tasks"] = int(counts["tasks"]) + 1
                counts["sentiment_alerts"] = (
                    int(counts["sentiment_alerts"]) + alert_count
                )
                task_comments = await self.notion.comments(task["id"])
            except Exception as error:
                task_name = property_title(task)
                failures.append(f"{task_name}: {error}")
                print(
                    json.dumps(
                        {
                            "event": "task_error",
                            "task": task_name,
                            "error": str(error),
                        }
                    )
                )
            task_records.append((task, task_comments, done))

        if failures:
            raise WatchdogError(
                f"{len(failures)} active-sprint task(s) failed: {'; '.join(failures)}"
            )
        cursor_key = str(int(now.timestamp() * 1000))
        await self.notion.add_comment(
            sprint_id,
            self._text(
                f"[{marker('sentiment-cursor', cursor_key, 'sent')}]"
            ),
        )
        if now.hour >= self.daily_digest_hour:
            counts["digest_sent"] = await self._send_daily_digest(
                active_sprint,
                sprint_end,
                sprint_comments,
                sentiment_markers,
                task_records,
                now,
                sprint_title,
            )
        return counts

    async def _process_task(
        self,
        task: dict[str, Any],
        now: datetime,
        sentiment_since: datetime,
        comments: list[dict[str, Any]],
        sprint_id: str,
        sprint_markers: dict[tuple[str, str, str], dict[str, Any]],
    ) -> int:
        page_id = task["id"]
        title = property_title(task)
        url = task.get("url", "")
        owners = owner_users(task, self.owner_property)
        sentiment_alerts = await self._process_sentiment_comments(
            comments,
            page_id,
            title,
            url,
            sprint_id,
            now,
            sentiment_since,
            sprint_markers,
        )
        markers = marker_index(comments)
        comments_by_id = {comment.get("id"): comment for comment in comments}

        for (kind, key, state), _comment in list(markers.items()):
            if state != "comment":
                continue
            if (kind, key, "sent") in markers:
                continue
            await self._deliver_pending_task_event(
                kind, key, page_id, title, url, owners, comments_by_id
            )
            markers = marker_index(await self.notion.comments(page_id))
        comments = await self.notion.comments(page_id)
        comments_by_id = {comment.get("id"): comment for comment in comments}

        for short_comment in short_human_comments(comments, self.min_comment_chars):
            comment_id = short_comment.get("id")
            if not comment_id:
                continue
            key = comment_id
            current_markers = marker_index(comments)
            if ("short", key, "comment") not in current_markers:
                await self._post_short_comment_event(page_id, title, url, short_comment)
                comments = await self.notion.comments(page_id)
                current_markers = marker_index(comments)
            if ("short", key, "sent") not in current_markers:
                await self._deliver_pending_task_event(
                    "short", key, page_id, title, url, owners, {comment_id: short_comment}
                )
                comments = await self.notion.comments(page_id)

        comments = await self.notion.comments(page_id)
        markers = marker_index(comments)
        last_update, update_id = latest_valid_update(
            comments, task["created_time"], self.min_comment_chars
        )
        cycle = stable_key(update_id)
        if now - last_update >= INACTIVITY:
            if ("stage1", cycle, "comment") not in markers:
                await self._post_stage_comment(
                    "stage1", cycle, page_id, title, url, owners
                )
                await self._deliver_pending_task_event(
                    "stage1", cycle, page_id, title, url, owners, {}
                )
                markers = marker_index(await self.notion.comments(page_id))

        stage1 = markers.get(("stage1", cycle, "comment"))
        if stage1 and ("stage1", cycle, "sent") not in markers:
            await self._deliver_pending_task_event(
                "stage1", cycle, page_id, title, url, owners, {}
            )
            comments = await self.notion.comments(page_id)
            markers = marker_index(comments)
            stage1 = markers.get(("stage1", cycle, "comment"))
        if escalation_due(
            stage1,
            ("stage1", cycle, "sent") in markers,
            ("stage2", cycle, "comment") in markers,
            now,
        ):
            await self._post_stage_comment(
                "stage2", cycle, page_id, title, url, owners
            )
            await self._deliver_pending_task_event(
                "stage2", cycle, page_id, title, url, owners, {}
            )
        return sentiment_alerts

    async def _process_sentiment_comments(
        self,
        comments: list[dict[str, Any]],
        page_id: str,
        title: str,
        url: str,
        sprint_id: str,
        now: datetime,
        since: datetime,
        sprint_markers: dict[tuple[str, str, str], dict[str, Any]],
    ) -> int:
        alert_count = 0
        for comment in comments:
            if not is_human_comment(comment) or not comment.get("id"):
                continue
            comment_time = parse_timestamp(comment["created_time"])
            if not since <= comment_time <= now:
                continue
            text = rich_text_plain_text(comment.get("rich_text", [])).strip()
            if not text:
                continue
            compound, hybrid, phrases = comment_sentiment(text)
            if hybrid >= self.sentiment_threshold:
                continue
            comment_key = stable_key(comment["id"])
            comment_marker_key = ("sentiment-comment", comment_key, "sent")
            if comment_marker_key in sprint_markers:
                marker_comment = sprint_markers[comment_marker_key]
                event_day = now.date()
                if isinstance(marker_comment.get("created_time"), str):
                    event_day = parse_timestamp(
                        marker_comment["created_time"]
                    ).date()
                await self._record_sentiment_day(
                    page_id, event_day, sprint_id, sprint_markers
                )
                continue

            author = await self._person(comment.get("created_by", {}))
            await self._send_email(
                [self.manager_email],
                f"Needs help: {title}",
                (
                    f"Teammate: {author['name']}\n"
                    f"Task: {title}\n"
                    f"VADER compound score: {compound:.3f}\n"
                    f"Hybrid score: {hybrid:.3f}\n"
                    f"Engineering phrases: {', '.join(phrases) or 'none'}\n\n"
                    f"Comment:\n{text}\n\nTask: {url}"
                ),
                f"sentiment:{comment['id']}",
            )
            event_day = now.date()
            result = await self.notion.add_comment(
                sprint_id,
                self._text(
                    f"[{marker('sentiment-comment', comment_key, 'sent')}]"
                ),
            )
            sprint_markers[comment_marker_key] = result
            if isinstance(result.get("created_time"), str):
                event_day = parse_timestamp(result["created_time"]).date()
            await self._record_sentiment_day(
                page_id, event_day, sprint_id, sprint_markers
            )
            alert_count += 1
        return alert_count

    async def _record_sentiment_day(
        self,
        task_id: str,
        event_day: date,
        sprint_id: str,
        sprint_markers: dict[tuple[str, str, str], dict[str, Any]],
    ) -> None:
        task_day_key = stable_key(f"{task_id}:{event_day.isoformat()}")
        marker_key = ("sentiment-day", task_day_key, "sent")
        if marker_key in sprint_markers:
            return
        result = await self.notion.add_comment(
            sprint_id,
            self._text(f"[{marker('sentiment-day', task_day_key, 'sent')}]"),
        )
        sprint_markers[marker_key] = result

    async def _send_daily_digest(
        self,
        sprint: dict[str, Any],
        sprint_end: date,
        sprint_comments: list[dict[str, Any]],
        sprint_markers: dict[tuple[str, str, str], dict[str, Any]],
        task_records: list[
            tuple[dict[str, Any], list[dict[str, Any]], bool]
        ],
        now: datetime,
        sprint_title: str,
    ) -> bool:
        today = now.date()
        day_key = today.isoformat()
        if ("digest", day_key, "sent") in marker_index(sprint_comments):
            return False

        completed: set[str] = set()
        updated: set[str] = set()
        attention: dict[str, set[str]] = {}
        active_count = 0
        done_count = 0
        for task, comments, done in task_records:
            task_id = task["id"]
            title = property_title(task)
            active_count += 1
            if done:
                done_count += 1
                edited = task.get("last_edited_time")
                if (
                    isinstance(edited, str)
                    and parse_timestamp(edited) >= now - timedelta(hours=24)
                ):
                    completed.add(title)
            else:
                last_update, _ = latest_valid_update(
                    comments, task["created_time"], self.min_comment_chars
                )
                if now - last_update >= INACTIVITY:
                    attention.setdefault(title, set()).add("currently stalled")

            for comment in comments:
                if valid_comment(comment, self.min_comment_chars):
                    if parse_timestamp(comment["created_time"]).date() == today:
                        updated.add(title)
                comment_markers = marker_index([comment])
                for (kind, _key, state), event in comment_markers.items():
                    if (
                        state == "comment"
                        and kind in {"stage1", "stage2", "short"}
                        and parse_timestamp(event["created_time"]).date() == today
                    ):
                        reason = {
                            "stage1": "48-hour reminder",
                            "stage2": "escalation",
                            "short": "short-comment nudge",
                        }[kind]
                        attention.setdefault(title, set()).add(reason)

            task_day_key = stable_key(f"{task_id}:{day_key}")
            if (
                "sentiment-day",
                task_day_key,
                "sent",
            ) in sprint_markers:
                attention.setdefault(title, set()).add("negative sentiment flag")

        progress = [
            "Completed in the last 24 hours: "
            + (", ".join(sorted(completed)) if completed else "None"),
            "Tasks with valid updates today: "
            + (", ".join(sorted(updated)) if updated else "None"),
        ]
        attention_lines = [
            f"- {title}: {', '.join(sorted(reasons))}"
            for title, reasons in sorted(attention.items())
        ]
        digest = "\n".join(
            [
                f"Today's Progress\n" + "\n".join(progress),
                "Attention Needed\n"
                + ("\n".join(attention_lines) if attention_lines else "None"),
                "Sprint Snapshot\n"
                f"Done: {done_count} | In Progress: {active_count - done_count}\n"
                f"Days remaining: {(sprint_end - today).days}",
            ]
        )
        await self._send_email(
            [self.manager_email],
            f"Daily sprint progress: {sprint_title} ({day_key})",
            digest,
            f"digest:{sprint['id']}:{day_key}",
        )
        await self.notion.add_comment(
            sprint["id"],
            self._text(
                f"Daily digest sent: {day_key} "
                f"[{marker('digest', day_key, 'sent')}]"
            ),
        )
        return True

    async def _post_short_comment_event(
        self,
        page_id: str,
        title: str,
        url: str,
        source_comment: dict[str, Any],
    ) -> None:
        author = source_comment.get("created_by", {})
        person = await self._person(author)
        message = (
            f"Please add at least {self.min_comment_chars} characters of detail "
            f"to your update on “{title}”. Short comments do not reset the "
            f"48-hour inactivity timer. {url}"
        )
        await self.notion.add_comment(
            page_id,
            [self._mention(person["id"])]
            + self._text(
                f" {message} [{marker('short', source_comment['id'], 'comment')}]"
            ),
        )

    async def _post_stage_comment(
        self,
        kind: str,
        key: str,
        page_id: str,
        title: str,
        url: str,
        owners: list[dict[str, Any]],
    ) -> None:
        owner_people = await self._people(owners)
        mentions = [self._mention(person["id"]) for person in owner_people]
        if kind == "stage2":
            mentions.append(self._mention(self.manager_id))
            message = (
                f"Escalation: “{title}” still has no detailed update 48 hours "
                f"after the reminder. Please post a progress update. {url}"
            )
        else:
            message = (
                f"Reminder: “{title}” has had no detailed update for 48 hours. "
                f"Please post a progress update. {url}"
            )
        await self.notion.add_comment(
            page_id,
            mentions + self._text(f" {message} [{marker(kind, key, 'comment')}]"),
        )

    async def _deliver_pending_task_event(
        self,
        kind: str,
        key: str,
        page_id: str,
        title: str,
        url: str,
        owners: list[dict[str, Any]],
        comments_by_id: dict[str, dict[str, Any]],
    ) -> None:
        recipients: list[dict[str, str]] = []
        if kind == "short":
            source_comment = comments_by_id.get(key)
            if source_comment is None:
                raise WatchdogError(
                    f"Cannot retry short-comment reminder for comment {key}."
                )
            recipients.append(await self._person(source_comment.get("created_by", {})))
            subject = f"Please add detail to your Notion update: {title}"
            message = (
                f"Your comment on “{title}” is shorter than "
                f"{self.min_comment_chars} characters. Please add more detail; "
                f"short comments do not reset the 48-hour inactivity timer.\n\n{url}"
            )
        else:
            recipients.extend(await self._people(owners))
            if kind == "stage2":
                recipients.append(
                    {
                        "id": self.manager_id,
                        "name": "Manager",
                        "email": self.manager_email,
                    }
                )
                subject = f"Escalation: no update on {title}"
                message = (
                    f"“{title}” still has no detailed update 48 hours after its "
                    f"first reminder. Please follow up in Notion.\n\n{url}"
                )
            else:
                subject = f"Action needed: no update on {title}"
                message = (
                    f"“{title}” has had no detailed update for 48 hours. "
                    f"Please post a progress update in Notion.\n\n{url}"
                )
        await self._send_email(
            [person["email"] for person in recipients],
            subject,
            message,
            f"{kind}:{page_id}:{key}",
        )
        await self.notion.add_comment(
            page_id,
            self._text(
                f"Watchdog email delivery recorded. [{marker(kind, key, 'sent')}]"
            ),
        )

    async def _process_sprint_end(
        self,
        sprint: dict[str, Any],
        comments: list[dict[str, Any]],
        sprint_end: date,
        now: datetime,
        title: str,
    ) -> None:
        page_id = sprint["id"]
        key = stable_key(page_id)
        markers = marker_index(comments)
        if (
            ("sprint-end", key, "comment") not in markers
            and sprint_end - now.date() == timedelta(days=1)
        ):
            message = (
                f"One day remains in “{title}”. Please create and assign tasks "
                "for the next sprint."
            )
            await self.notion.add_comment(
                page_id,
                self._text(f"{message} [{marker('sprint-end', key, 'comment')}]"),
            )
            comments = await self.notion.comments(page_id)
            markers = marker_index(comments)
        if (
            ("sprint-end", key, "comment") in markers
            and ("sprint-end", key, "sent") not in markers
        ):
            await self._send_email(
                [self.manager_email],
                f"Plan the next sprint: {title} ends tomorrow",
                f"One day remains in “{title}”. Create and assign tasks for the "
                f"next sprint.\n\n{sprint.get('url', '')}",
                f"sprint-end:{page_id}",
            )
            await self.notion.add_comment(
                page_id,
                self._text(
                    "Watchdog email delivery recorded. "
                    f"[{marker('sprint-end', key, 'sent')}]"
                ),
            )

    async def _send_email(
        self, recipients: list[str], subject: str, message: str, event_key: str
    ) -> None:
        unique_recipients = sorted(set(email.strip() for email in recipients if email.strip()))
        if not unique_recipients:
            raise WatchdogError("Email event has no valid recipients.")
        idempotency_key = "notion-watch-" + hashlib.sha256(
            event_key.encode("utf-8")
        ).hexdigest()
        await self.http.request(
            RESEND_API,
            {"Authorization": f"Bearer {self.resend_key}"},
            method="POST",
            payload={
                "from": self.from_email,
                "to": unique_recipients,
                "subject": subject,
                "text": message,
            },
            idempotency_key=idempotency_key,
        )

    async def _people(
        self, people: list[dict[str, Any]]
    ) -> list[dict[str, str]]:
        if not people:
            raise WatchdogError(
                f"No user is assigned in the {self.owner_property!r} property."
            )
        return [await self._person(person) for person in people]

    async def _person(self, user: dict[str, Any]) -> dict[str, str]:
        user_id = user.get("id")
        if not isinstance(user_id, str):
            raise WatchdogError("A Notion commenter or owner has no user ID.")
        if user_id not in self.user_cache:
            person = user
            details = user.get("person", {})
            email = details.get("email") if isinstance(details, dict) else None
            if not isinstance(email, str) or not email:
                person = await self.notion.user(user_id)
                details = person.get("person", {})
                email = details.get("email") if isinstance(details, dict) else None
            if not isinstance(email, str) or not email:
                raise WatchdogError(
                    f"Notion did not expose an email for user {user_id}; "
                    "cannot satisfy the email notification requirement."
                )
            self.user_cache[user_id] = {
                "id": user_id,
                "name": str(person.get("name") or user.get("name") or "there"),
                "email": email,
            }
        return self.user_cache[user_id]

    def _mention(self, user_id: str) -> dict[str, Any]:
        return {
            "type": "mention",
            "mention": {"type": "user", "user": {"id": user_id}},
        }

    def _text(self, content: str) -> list[dict[str, Any]]:
        return [
            {"type": "text", "text": {"content": content[index : index + 1800]}}
            for index in range(0, len(content), 1800)
        ]


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        path = request.url.split("?", 1)[0].rstrip("/")
        if path.endswith("/health"):
            return Response("ok", status=200)
        if path.endswith("/run") and request.method == "POST":
            token = getattr(self.env, "NOTION_TOKEN", "")
            authorization = request.headers.get("authorization") or ""
            supplied = authorization.removeprefix("Bearer ").encode("utf-8")
            expected = token.encode("utf-8")
            if not token or not hmac.compare_digest(supplied, expected):
                return Response("Unauthorized", status=401)
            try:
                result = await Watchdog(self.env).run()
                return Response(
                    json.dumps({"ok": True, **result}),
                    headers={"Content-Type": "application/json"},
                )
            except Exception as error:
                print(json.dumps({"event": "manual_run_error", "error": str(error)}))
                return Response(
                    json.dumps({"ok": False, "error": str(error)}),
                    status=500,
                    headers={"Content-Type": "application/json"},
                )
        return Response(
            "POST /run to start a manual check; GET /health for status.",
            status=404 if path.endswith("/run") else 405,
        )

    async def scheduled(self, controller, env, ctx):
        try:
            result = await Watchdog(env).run()
            print(json.dumps({"event": "watchdog_complete", **result}))
        except Exception as error:
            print(json.dumps({"event": "watchdog_error", "error": str(error)}))
            raise
