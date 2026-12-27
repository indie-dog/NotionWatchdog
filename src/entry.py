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
    is_done,
    is_human_comment,
    latest_valid_update,
    marker_index,
    owner_users,
    parse_notion_date,
    parse_timestamp,
    parse_update_command,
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
                error_detail = ""
                try:
                    error_payload = json.loads(response_text)
                except json.JSONDecodeError:
                    error_payload = None
                if isinstance(error_payload, dict):
                    error_name = error_payload.get("name")
                    error_message = error_payload.get("message")
                    if isinstance(error_name, str):
                        error_detail += f" ({error_name[:80]})"
                    if isinstance(error_message, str):
                        safe_message = " ".join(error_message.split())[:400]
                        error_detail += f": {safe_message}"
                raise WatchdogError(
                    f"HTTP {status} from {url.split('/')[2]}{error_detail}."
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


class PersistentState:
    def __init__(self, namespace: Any, key: str, data: dict[str, Any]):
        self.namespace = namespace
        self.key = key
        self.data = data
        self.dirty = False

    @classmethod
    async def load(cls, namespace: Any, key: str) -> PersistentState:
        raw = await namespace.get(key)
        if raw is None:
            data: dict[str, Any] = {"version": 1, "cursor": None, "events": {}}
        elif isinstance(raw, str):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as error:
                raise WatchdogError("Stored watchdog KV state is not valid JSON.") from error
        else:
            raise WatchdogError("Stored watchdog KV state is not text.")
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or not isinstance(data.get("events"), dict)
            or (data.get("cursor") is not None and not isinstance(data.get("cursor"), str))
        ):
            raise WatchdogError("Stored watchdog KV state has an unsupported shape.")
        return cls(namespace, key, data)

    def _event_id(self, scope: str, kind: str, key: str) -> str:
        return f"{scope}/{kind}/{key}"

    def has(self, scope: str, kind: str, key: str, state: str) -> bool:
        event = self.data["events"].get(self._event_id(scope, kind, key), {})
        return isinstance(event, dict) and isinstance(event.get(state), str)

    def event_time(
        self, scope: str, kind: str, key: str, state: str
    ) -> datetime | None:
        event = self.data["events"].get(self._event_id(scope, kind, key), {})
        value = event.get(state) if isinstance(event, dict) else None
        return parse_timestamp(value) if isinstance(value, str) else None

    def mark(
        self,
        scope: str,
        kind: str,
        key: str,
        state: str,
        when: datetime,
    ) -> None:
        event_id = self._event_id(scope, kind, key)
        event = self.data["events"].setdefault(event_id, {})
        if not isinstance(event, dict):
            raise WatchdogError(f"Invalid event value in stored KV state: {event_id}.")
        event[state] = when.astimezone(timezone.utc).isoformat()
        self.dirty = True

    def events(self, scope: str, kind: str) -> list[tuple[str, dict[str, Any]]]:
        prefix = f"{scope}/{kind}/"
        matches = []
        for event_id, values in self.data["events"].items():
            if event_id.startswith(prefix) and isinstance(values, dict):
                matches.append((event_id[len(prefix) :], values))
        return matches

    def import_comments(self, scope: str, comments: list[dict[str, Any]]) -> None:
        for (kind, key, state), comment in marker_index(comments).items():
            if kind == "sentiment-cursor" and scope == "sprint" and state == "sent":
                if key.isdigit() and len(key) == 13:
                    cursor = datetime.fromtimestamp(
                        int(key) / 1000, tz=timezone.utc
                    ).isoformat()
                    current = self.data.get("cursor")
                    if current is None or parse_timestamp(cursor) > parse_timestamp(current):
                        self.data["cursor"] = cursor
                        self.dirty = True
                continue
            if self.has(scope, kind, key, state):
                continue
            self.mark(
                scope,
                kind,
                key,
                state,
                parse_timestamp(comment["created_time"]),
            )
        if scope == "sprint":
            prefix = "Daily digest sent: "
            for comment in comments:
                text = rich_text_plain_text(comment.get("rich_text", [])).strip()
                if not text.startswith(prefix):
                    continue
                day = text[len(prefix) :]
                try:
                    date.fromisoformat(day)
                except ValueError:
                    continue
                if not self.has("sprint", "digest", day, "sent"):
                    self.mark(
                        "sprint",
                        "digest",
                        day,
                        "sent",
                        parse_timestamp(comment["created_time"]),
                    )

    async def save(self) -> None:
        if not self.dirty:
            return
        await self.namespace.put(
            self.key,
            json.dumps(self.data, separators=(",", ":")),
            {"expirationTtl": 90 * 24 * 60 * 60},
        )
        self.dirty = False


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
        state = await PersistentState.load(
            self.env.WATCHDOG_STATE, f"notion-watchdog:v1:{sprint_id}"
        )
        state.import_comments("sprint", sprint_comments)
        try:
            await self._process_sprint_end(
                active_sprint, sprint_end, now, sprint_title, state
            )
        except Exception:
            await state.save()
            raise
        stored_cursor = state.data.get("cursor")
        if isinstance(stored_cursor, str):
            cursor_time = parse_timestamp(stored_cursor)
            if cursor_time <= now:
                sentiment_since = max(sentiment_since, cursor_time)

        task_filter = {
            "property": self.sprint_relation_property,
            "relation": {"contains": sprint_id},
        }
        try:
            tasks = await self.notion.query_pages(
                task_source,
                [
                    self.owner_property,
                    self.status_property,
                    self.sprint_relation_property,
                ],
                task_filter,
            )
        except Exception:
            await state.save()
            raise
        task_records: list[tuple[dict[str, Any], list[dict[str, Any]], bool]] = []
        for task in tasks:
            if task.get("is_archived") or task.get("in_trash"):
                continue
            done = is_done(task, self.status_property, self.done_statuses)
            try:
                task_comments = await self.notion.comments(task["id"])
                state.import_comments(f"task:{task['id']}", task_comments)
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
                continue
            try:
                update_required = await self._process_admin_update_commands(
                    task_comments,
                    task["id"],
                    property_title(task),
                    task.get("url", ""),
                    owner_users(task, self.owner_property),
                    now,
                    state,
                )
            except Exception as error:
                task_name = property_title(task)
                failures.append(f"{task_name}: {error}")
                print(
                    json.dumps(
                        {
                            "event": "admin_command_error",
                            "task": task_name,
                            "error": str(error),
                        }
                    )
                )
                continue
            if done:
                task_records.append((task, task_comments, done))
                continue
            try:
                alert_count = await self._process_task(
                    task,
                    now,
                    sentiment_since,
                    task_comments,
                    state,
                    update_required,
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
            await state.save()
            raise WatchdogError(
                f"{len(failures)} active-sprint task(s) failed: {'; '.join(failures)}"
            )
        state.data["cursor"] = now.isoformat()
        state.dirty = True
        if now.hour >= self.daily_digest_hour:
            try:
                counts["digest_sent"] = await self._send_daily_digest(
                    active_sprint,
                    sprint_end,
                    task_records,
                    now,
                    sprint_title,
                    state,
                )
            except Exception:
                await state.save()
                raise
        await state.save()
        return counts

    async def _process_task(
        self,
        task: dict[str, Any],
        now: datetime,
        sentiment_since: datetime,
        comments: list[dict[str, Any]],
        state: PersistentState,
        update_required: bool = False,
    ) -> int:
        page_id = task["id"]
        title = property_title(task)
        url = task.get("url", "")
        owners = owner_users(task, self.owner_property)
        scope = f"task:{page_id}"
        sentiment_alerts = await self._process_sentiment_comments(
            comments,
            page_id,
            title,
            url,
            now,
            sentiment_since,
            state,
        )
        comments_by_id = {comment.get("id"): comment for comment in comments}
        owner_ids = {owner["id"] for owner in owners}

        if update_required:
            return sentiment_alerts

        for kind in ("short", "stage1", "stage2"):
            for key, values in state.events(scope, kind):
                if "comment" not in values or "sent" in values:
                    continue
                if kind == "short":
                    source_comment = comments_by_id.get(key)
                    if source_comment is None:
                        raise WatchdogError(
                            f"Cannot retry short-comment reminder for comment {key}."
                        )
                    author = source_comment.get("created_by", {})
                    if not isinstance(author, dict) or author.get("id") not in owner_ids:
                        state.mark(scope, "short", key, "sent", now)
                        continue
                await self._deliver_pending_task_event(
                    kind, key, page_id, title, url, owners, comments_by_id
                )
                state.mark(scope, kind, key, "sent", now)

        for short_comment in short_human_comments(
            comments, self.min_comment_chars, owner_ids
        ):
            comment_id = short_comment.get("id")
            if not comment_id:
                continue
            if not state.has(scope, "short", comment_id, "comment"):
                result = await self._post_short_comment_event(
                    page_id, title, url, short_comment
                )
                state.mark(
                    scope,
                    "short",
                    comment_id,
                    "comment",
                    parse_timestamp(result["created_time"])
                    if isinstance(result.get("created_time"), str)
                    else now,
                )
            if not state.has(scope, "short", comment_id, "sent"):
                await self._deliver_pending_task_event(
                    "short",
                    comment_id,
                    page_id,
                    title,
                    url,
                    owners,
                    {comment_id: short_comment},
                )
                state.mark(scope, "short", comment_id, "sent", now)

        last_update, update_id = latest_valid_update(
            comments,
            task["created_time"],
            self.min_comment_chars,
            getattr(self, "manager_id", None),
        )
        cycle = stable_key(update_id)
        if now - last_update >= INACTIVITY:
            if not state.has(scope, "stage1", cycle, "comment"):
                result = await self._post_stage_comment(
                    "stage1", page_id, title, url, owners
                )
                state.mark(
                    scope,
                    "stage1",
                    cycle,
                    "comment",
                    parse_timestamp(result["created_time"])
                    if isinstance(result.get("created_time"), str)
                    else now,
                )
            if not state.has(scope, "stage1", cycle, "sent"):
                await self._deliver_pending_task_event(
                    "stage1", cycle, page_id, title, url, owners, {}
                )
                state.mark(scope, "stage1", cycle, "sent", now)

        stage1_time = state.event_time(scope, "stage1", cycle, "comment")
        if (
            stage1_time is not None
            and state.has(scope, "stage1", cycle, "sent")
            and not state.has(scope, "stage2", cycle, "comment")
            and now - stage1_time >= INACTIVITY
        ):
            result = await self._post_stage_comment(
                "stage2", page_id, title, url, owners
            )
            state.mark(
                scope,
                "stage2",
                cycle,
                "comment",
                parse_timestamp(result["created_time"])
                if isinstance(result.get("created_time"), str)
                else now,
            )
            await self._deliver_pending_task_event(
                "stage2", cycle, page_id, title, url, owners, {}
            )
            state.mark(scope, "stage2", cycle, "sent", now)
        return sentiment_alerts

    async def _process_admin_update_commands(
        self,
        comments: list[dict[str, Any]],
        page_id: str,
        title: str,
        url: str,
        owners: list[dict[str, Any]],
        now: datetime,
        state: PersistentState,
    ) -> bool:
        scope = f"task:{page_id}"
        commands: list[tuple[datetime, dict[str, Any], dict[str, Any]]] = []
        for comment in comments:
            text = rich_text_plain_text(comment.get("rich_text", [])).strip()
            command = parse_update_command(text)
            if command is None:
                continue
            comment_id = comment.get("id")
            created = comment.get("created_time")
            if not comment_id or not isinstance(created, str):
                continue
            commands.append((parse_timestamp(created), comment, command))

        update_required = False
        for _comment_time, comment, command in sorted(commands, key=lambda item: item[0]):
            comment_id = comment["id"]
            author = comment.get("created_by", {})
            if not isinstance(author, dict) or author.get("id") != self.manager_id:
                await self._confirm_admin_command(
                    scope,
                    f"rejected:{comment_id}",
                    page_id,
                    "Command not applied: only the configured admin can use /update commands.",
                    now,
                    state,
                )
                print(
                    json.dumps(
                        {
                            "event": "admin_command_rejected",
                            "task": page_id,
                            "comment": comment_id,
                        }
                    )
                )
                continue

            print(
                json.dumps(
                    {
                        "event": "admin_command_received",
                        "task": page_id,
                        "comment": comment_id,
                        "action": (
                            "done"
                            if command["done"]
                            else "notify"
                            if command["notify"]
                            else "required"
                        ),
                    }
                )
            )
            if command["done"]:
                update_required = False
                await self._confirm_admin_command(
                    scope,
                    comment_id,
                    page_id,
                    "Update clock reset.",
                    now,
                    state,
                )
            elif command["required"] or command["notify"]:
                update_required = True
                if command["required"] and not command["notify"]:
                    await self._confirm_admin_command(
                        scope,
                        comment_id,
                        page_id,
                        "Update required flag set.",
                        now,
                        state,
                    )

            if not command["notify"]:
                continue

            key = stable_key(comment_id)
            try:
                contents = command["contents"]
                if contents:
                    quoted_contents = "\n".join(
                        f"> {line}" if line else ">"
                        for line in contents.splitlines()
                    )
                    owner_message = f"Ari sent the message below:\n{quoted_contents}"
                    public_message = f"Ari sent the message below:\n{quoted_contents}"
                else:
                    owner_message = "Update required"
                    public_message = "Update required"

                if not state.has(scope, "admin-notify", key, "comment"):
                    owner_people = await self._people(owners)
                    rich_text = [
                        self._mention(person["id"]) for person in owner_people
                    ] + self._text(f" {public_message}")
                    if contents:
                        rich_text.extend(
                            self._text("\n")
                            + [
                                {
                                    "type": "text",
                                    "text": {
                                        "content": "Open task",
                                        "link": {"url": url},
                                    },
                                }
                            ]
                        )
                    else:
                        rich_text.extend(self._text(f"\n{url}"))
                    await self.notion.add_comment(page_id, rich_text)
                    state.mark(scope, "admin-notify", key, "comment", now)

                if not state.has(scope, "admin-notify", key, "sent"):
                    recipients = await self._people(owners)
                    await self._send_email(
                        [person["email"] for person in recipients],
                        f"Update required: {title}",
                        f"{owner_message}\n\nTask: {url}",
                        f"admin-notify:{page_id}:{key}",
                    )
                    state.mark(scope, "admin-notify", key, "sent", now)
                    email_addresses = ", ".join(
                        person["email"] for person in recipients
                    )
                    await self._confirm_admin_command(
                        scope,
                        comment_id,
                        page_id,
                        f"Notification sent to {email_addresses}.",
                        now,
                        state,
                    )
            except Exception as error:
                safe_error = " ".join(str(error).split())[:300]
                try:
                    await self._confirm_admin_command(
                        scope,
                        comment_id,
                        page_id,
                        f"Command failed: {safe_error}",
                        now,
                        state,
                    )
                except Exception:
                    print(
                        json.dumps(
                            {
                                "event": "admin_command_failure",
                                "task": page_id,
                                "error": safe_error,
                            }
                        )
                    )

        return update_required

    async def _confirm_admin_command(
        self,
        scope: str,
        comment_id: str,
        page_id: str,
        message: str,
        now: datetime,
        state: PersistentState,
    ) -> None:
        key = stable_key(comment_id)
        if state.has(scope, "admin-confirm", key, "sent"):
            return
        await self.notion.add_comment(
            page_id,
            self._text(message),
        )
        state.mark(scope, "admin-confirm", key, "sent", now)

    async def _process_sentiment_comments(
        self,
        comments: list[dict[str, Any]],
        page_id: str,
        title: str,
        url: str,
        now: datetime,
        since: datetime,
        state: PersistentState,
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
            if state.has("sprint", "sentiment-comment", comment_key, "sent"):
                recorded_time = state.event_time(
                    "sprint", "sentiment-comment", comment_key, "sent"
                )
                event_day = recorded_time.date() if recorded_time else now.date()
                self._record_sentiment_day(
                    page_id, event_day, state, recorded_time or now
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
            state.mark(
                "sprint", "sentiment-comment", comment_key, "sent", now
            )
            self._record_sentiment_day(page_id, now.date(), state, now)
            alert_count += 1
        return alert_count

    def _record_sentiment_day(
        self,
        task_id: str,
        event_day: date,
        state: PersistentState,
        when: datetime,
    ) -> None:
        task_day_key = stable_key(f"{task_id}:{event_day.isoformat()}")
        if not state.has("sprint", "sentiment-day", task_day_key, "sent"):
            state.mark("sprint", "sentiment-day", task_day_key, "sent", when)

    async def _send_daily_digest(
        self,
        sprint: dict[str, Any],
        sprint_end: date,
        task_records: list[
            tuple[dict[str, Any], list[dict[str, Any]], bool]
        ],
        now: datetime,
        sprint_title: str,
        state: PersistentState,
    ) -> bool:
        today = now.date()
        day_key = today.isoformat()
        if state.has("sprint", "digest", day_key, "sent"):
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
                    comments,
                    task["created_time"],
                    self.min_comment_chars,
                    getattr(self, "manager_id", None),
                )
                if now - last_update >= INACTIVITY:
                    attention.setdefault(title, set()).add("currently stalled")

            for comment in comments:
                if valid_comment(comment, self.min_comment_chars):
                    if parse_timestamp(comment["created_time"]).date() == today:
                        updated.add(title)

            task_scope = f"task:{task_id}"
            for kind, reason in (
                ("stage1", "48-hour reminder"),
                ("stage2", "escalation"),
                ("short", "short-comment nudge"),
            ):
                for _key, values in state.events(task_scope, kind):
                    timestamp = values.get("comment")
                    if (
                        isinstance(timestamp, str)
                        and parse_timestamp(timestamp).date() == today
                    ):
                        attention.setdefault(title, set()).add(reason)

            task_day_key = stable_key(f"{task_id}:{day_key}")
            if state.has("sprint", "sentiment-day", task_day_key, "sent"):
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
            sprint["id"], self._text(f"Daily digest sent: {day_key}")
        )
        state.mark("sprint", "digest", day_key, "sent", now)
        return True

    async def _post_short_comment_event(
        self,
        page_id: str,
        title: str,
        url: str,
        source_comment: dict[str, Any],
    ) -> dict[str, Any]:
        author = source_comment.get("created_by", {})
        person = await self._person(author)
        message = (
            f"Watchdog: Please add at least {self.min_comment_chars} characters of detail "
            f"to your update on “{title}”. Short comments do not reset the "
            f"48-hour inactivity timer. {url}"
        )
        return await self.notion.add_comment(
            page_id,
            [self._mention(person["id"])]
            + self._text(f" {message}"),
        )

    async def _post_stage_comment(
        self,
        kind: str,
        page_id: str,
        title: str,
        url: str,
        owners: list[dict[str, Any]],
    ) -> dict[str, Any]:
        owner_people = await self._people(owners)
        mentions = [self._mention(person["id"]) for person in owner_people]
        if kind == "stage2":
            mentions.append(self._mention(self.manager_id))
            message = (
                f"Watchdog escalation: “{title}” still has no detailed update 48 hours "
                f"after the reminder. Please post a progress update. {url}"
            )
        else:
            message = (
                f"Watchdog reminder: “{title}” has had no detailed update for 48 hours. "
                f"Please post a progress update. {url}"
            )
        return await self.notion.add_comment(
            page_id,
            mentions + self._text(f" {message}"),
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

    async def _process_sprint_end(
        self,
        sprint: dict[str, Any],
        sprint_end: date,
        now: datetime,
        title: str,
        state: PersistentState,
    ) -> None:
        page_id = sprint["id"]
        key = stable_key(page_id)
        if sprint_end - now.date() == timedelta(days=1) and not state.has(
            "sprint", "sprint-end", key, "comment"
        ):
            message = (
                f"One day remains in “{title}”. Please create and assign tasks "
                "for the next sprint."
            )
            result = await self.notion.add_comment(
                page_id,
                self._text(message),
            )
            state.mark(
                "sprint",
                "sprint-end",
                key,
                "comment",
                parse_timestamp(result["created_time"])
                if isinstance(result.get("created_time"), str)
                else now,
            )
        if state.has("sprint", "sprint-end", key, "comment") and not state.has(
            "sprint", "sprint-end", key, "sent"
        ):
            await self._send_email(
                [self.manager_email],
                f"Plan the next sprint: {title} ends tomorrow",
                f"One day remains in “{title}”. Create and assign tasks for the "
                f"next sprint.\n\n{sprint.get('url', '')}",
                f"sprint-end:{page_id}",
            )
            state.mark("sprint", "sprint-end", key, "sent", now)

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

    async def send_test_email(self) -> None:
        await self._send_email(
            [self.manager_email],
            "Test email from the Notion sprint watchdog",
            (
                "This is a test email from the Notion sprint watchdog. "
                "It confirms the configured Resend sender can deliver to "
                "MY_EMAIL. No Notion tasks or comments were accessed or changed."
            ),
            f"test-email:{datetime.now(timezone.utc).isoformat()}",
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
        if path.endswith("/webhook/verification-token"):
            if request.method != "GET":
                return Response("GET required.", status=405)
            configured_token = getattr(self.env, "NOTION_TOKEN", "")
            authorization = request.headers.get("authorization") or ""
            authorization_parts = authorization.split(None, 1)
            supplied = (
                authorization_parts[1].strip().encode("utf-8")
                if len(authorization_parts) == 2
                and authorization_parts[0].casefold() == "bearer"
                else b""
            )
            expected = (
                configured_token.encode("utf-8")
                if isinstance(configured_token, str)
                else b""
            )
            if not expected or not hmac.compare_digest(supplied, expected):
                return Response("Unauthorized", status=401)

            storage = getattr(self.env, "WATCHDOG_STATE", None)
            if storage is None:
                return Response(
                    json.dumps({"ok": False, "error": "Webhook token storage is unavailable."}),
                    status=503,
                    headers={"Content-Type": "application/json"},
                )
            storage_key = "notion-watchdog:webhook-verification-token"
            verification_token = await storage.get(storage_key)
            if not isinstance(verification_token, str):
                return Response(
                    json.dumps(
                        {
                            "ok": False,
                            "error": (
                                "No pending webhook verification token. "
                                "Resend the verification request from Notion, "
                                "wait briefly for KV replication, then retry."
                            ),
                        }
                    ),
                    status=404,
                    headers={"Content-Type": "application/json"},
                )
            await storage.delete(storage_key)
            return Response(
                json.dumps({"ok": True, "verification_token": verification_token}),
                headers={
                    "Content-Type": "application/json",
                    "Cache-Control": "no-store",
                },
            )
        if path.endswith("/webhook"):
            if request.method != "POST":
                return Response("POST required.", status=405)
            raw_body = await request.text()
            try:
                payload = json.loads(raw_body) if raw_body else {}
            except json.JSONDecodeError:
                return Response(
                    json.dumps({"ok": False, "error": "Invalid JSON."}),
                    status=400,
                    headers={"Content-Type": "application/json"},
                )

            verification_token = payload.get("verification_token")
            if isinstance(verification_token, str) and verification_token:
                if len(verification_token) > 1024:
                    return Response(
                        json.dumps({"ok": False, "error": "Invalid verification token."}),
                        status=400,
                        headers={"Content-Type": "application/json"},
                    )
                storage = getattr(self.env, "WATCHDOG_STATE", None)
                if storage is None:
                    return Response(
                        json.dumps({"ok": False, "error": "Webhook token storage is unavailable."}),
                        status=503,
                        headers={"Content-Type": "application/json"},
                    )
                storage_key = "notion-watchdog:webhook-verification-token"
                existing_token = await storage.get(storage_key)
                if existing_token is None:
                    await storage.put(
                        storage_key,
                        verification_token,
                        {"expirationTtl": 15 * 60},
                    )
                print(
                    json.dumps(
                        {
                            "event": "notion_webhook_verification_received",
                            "token_stored": existing_token is None,
                        }
                    )
                )
                return Response(
                    json.dumps({"ok": True}),
                    headers={
                        "Content-Type": "application/json",
                        "Cache-Control": "no-store",
                    },
                )

            token = getattr(
                self.env, "NOTION_WEBHOOK_VERIFICATION_TOKEN", ""
            )
            if not isinstance(token, str) or not token:
                return Response(
                    json.dumps({"ok": False, "error": "Webhook verification token is not configured."}),
                    status=503,
                    headers={"Content-Type": "application/json"},
                )

            signature = request.headers.get("x-notion-signature") or ""
            calculated = "sha256=" + hmac.new(
                token.encode("utf-8"),
                raw_body.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(signature, calculated):
                return Response(
                    json.dumps({"ok": False, "error": "Invalid webhook signature."}),
                    status=401,
                    headers={"Content-Type": "application/json"},
                )

            event_type = payload.get("type")
            if event_type not in (
                "comment.created",
                "page.discussion.comment.created",
            ):
                return Response(
                    json.dumps({"ok": True, "ignored": True}),
                    headers={"Content-Type": "application/json"},
                )

            authors = payload.get("authors")
            if isinstance(authors, list) and authors and all(
                isinstance(author, dict) and author.get("type") == "bot"
                for author in authors
            ):
                return Response(
                    json.dumps({"ok": True, "ignored": True}),
                    headers={"Content-Type": "application/json"},
                )

            try:
                watchdog = Watchdog(self.env)
                result = await watchdog.run(
                    sentiment_since=datetime.now(timezone.utc)
                    - timedelta(minutes=5)
                )
                print(
                    json.dumps(
                        {
                            "event": "notion_webhook_processed",
                            "type": event_type,
                            **result,
                        }
                    )
                )
                return Response(
                    json.dumps({"ok": True, **result}),
                    headers={"Content-Type": "application/json"},
                )
            except Exception as error:
                print(
                    json.dumps(
                        {
                            "event": "notion_webhook_error",
                            "type": event_type,
                            "error": str(error),
                        }
                    )
                )
                return Response(
                    json.dumps({"ok": False, "error": str(error)}),
                    status=500,
                    headers={"Content-Type": "application/json"},
                )
        if path.endswith(("/run", "/test-email")):
            if request.method != "POST":
                return Response("POST required.", status=405)
            token = getattr(self.env, "NOTION_TOKEN", "")
            authorization = request.headers.get("authorization") or ""
            authorization_parts = authorization.split(None, 1)
            supplied = (
                authorization_parts[1].strip().encode("utf-8")
                if len(authorization_parts) == 2
                and authorization_parts[0].casefold() == "bearer"
                else b""
            )
            expected = token.encode("utf-8") if isinstance(token, str) else b""
            if not expected or not hmac.compare_digest(supplied, expected):
                return Response("Unauthorized", status=401)
            try:
                watchdog = Watchdog(self.env)
                if path.endswith("/test-email"):
                    await watchdog.send_test_email()
                    result = {"ok": True, "test_email_sent": True}
                else:
                    result = {"ok": True, **await watchdog.run()}
                return Response(
                    json.dumps(result),
                    headers={"Content-Type": "application/json"},
                )
            except Exception as error:
                event = (
                    "test_email_error"
                    if path.endswith("/test-email")
                    else "manual_run_error"
                )
                print(json.dumps({"event": event, "error": str(error)}))
                return Response(
                    json.dumps({"ok": False, "error": str(error)}),
                    status=500,
                    headers={"Content-Type": "application/json"},
                )
        return Response(
            "POST /run to start a manual check, POST /test-email to send a test, "
            "or GET /health for status.",
            status=404,
        )

    async def scheduled(self, controller, env, ctx):
        try:
            result = await Watchdog(self.env).run()
            print(json.dumps({"event": "watchdog_complete", **result}))
        except Exception as error:
            print(json.dumps({"event": "watchdog_error", "error": str(error)}))
            raise
