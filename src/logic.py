from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import re
from typing import Any

from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer


MARKER_PATTERN = re.compile(r"watchdog:([a-z0-9-]+):([A-Za-z0-9_-]+):(comment|sent)")
SENTIMENT_PHRASES = (
    "burned out",
    "can't figure out",
    "cant figure out",
    "cannot figure out",
    "keep failing",
    "not working",
    "stripped",
    "stuck",
    "unsure",
)
NEGATED_BLOCKER = re.compile(
    r"\b(?:not|isn't|isnt|never|no longer|wasn't|wasnt)\s+$", re.IGNORECASE
)
QUESTION_PATTERNS = (
    re.compile(
        r"^(?:who|what|when|where|why|how|which|whose|whom)\s+"
        r"(?:am|are|is|was|were|do|does|did|can|could|would|will|should|"
        r"shall|may|might|have|has|had)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:who|what|when|where|why|how|which|whose|whom)\s+"
        r"(?:happened|happens|works?|worked|caused|changed|failed|broke|"
        r"occurred|went|became|stopped|started|to)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:am|are|is|was|were|do|does|did|can|could|would|will|should|"
        r"shall|may|might|have|has|had)\s+"
        r"(?:i|we|you|they|he|she|it|someone|anyone|somebody|anybody|"
        r"there|this|that|a|an|the|my|your|our|its|these|those|some|any)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:any|anyone|anybody|someone|somebody)\s+"
        r"(?:ideas?|suggestions?|thoughts?|updates?|know|seen|tried|"
        r"help|available|able)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:i\s+)?(?:wonder|need to know|would like to know)\s+"
        r"(?:if|whether|what|when|where|why|how|who)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:(?:i'm|im|we're|we are)\s+)?(?:wondering|curious)\s+"
        r"(?:if|whether|what|when|where|why|how|who)\b",
        re.IGNORECASE,
    ),
)
_SENTIMENT_ANALYZER = SentimentIntensityAnalyzer()


def marker(kind: str, key: str, state: str) -> str:
    return f"watchdog:{kind}:{key}:{state}"


def marker_index(comments: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    indexed: dict[tuple[str, str, str], dict[str, Any]] = {}
    for comment in comments:
        text = rich_text_plain_text(comment.get("rich_text", []))
        for match in MARKER_PATTERN.finditer(text):
            indexed[(match.group(1), match.group(2), match.group(3))] = comment
    return indexed


def rich_text_plain_text(rich_text: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in rich_text:
        plain = item.get("plain_text")
        if isinstance(plain, str):
            parts.append(plain)
            continue
        text = item.get("text")
        if isinstance(text, dict) and isinstance(text.get("content"), str):
            parts.append(text["content"])
    return "".join(parts)


def property_title(page: dict[str, Any]) -> str:
    for value in page.get("properties", {}).values():
        if isinstance(value, dict) and value.get("type") == "title":
            return rich_text_plain_text(value.get("title", [])) or "Untitled"
    return "Untitled"


def status_name(page: dict[str, Any], property_name: str) -> str:
    value = page.get("properties", {}).get(property_name, {})
    if not isinstance(value, dict):
        return ""
    value_type = value.get("type")
    status = value.get(value_type, {})
    return status.get("name", "") if isinstance(status, dict) else ""


def is_done(page: dict[str, Any], property_name: str, done_statuses: set[str]) -> bool:
    return status_name(page, property_name).strip().casefold() in {
        status.strip().casefold() for status in done_statuses
    }


def parse_notion_date(value: str) -> date:
    if len(value) == 10:
        return date.fromisoformat(value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date()


def sprint_date_range(
    page: dict[str, Any], property_name: str
) -> tuple[date, date] | None:
    value = page.get("properties", {}).get(property_name, {})
    date_value = value.get("date") if isinstance(value, dict) else None
    if not isinstance(date_value, dict):
        return None
    start = date_value.get("start")
    end = date_value.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    return parse_notion_date(start), parse_notion_date(end)


def find_active_sprint(
    sprints: list[dict[str, Any]], property_name: str, today: date
) -> dict[str, Any] | None:
    active = []
    for sprint in sprints:
        date_range = sprint_date_range(sprint, property_name)
        if date_range is not None and date_range[0] <= today <= date_range[1]:
            active.append(sprint)
    if len(active) > 1:
        raise ValueError(
            f"Found {len(active)} active sprints; expected at most one."
        )
    return active[0] if active else None


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def latest_valid_update(
    comments: list[dict[str, Any]],
    created_time: str,
    min_chars: int,
    manager_id: str | None = None,
) -> tuple[datetime, str]:
    latest = parse_timestamp(created_time)
    update_id = f"created:{created_time}"
    for comment in comments:
        if manager_id:
            command = is_update_command_comment(comment, manager_id)
            if command:
                if command["done"]:
                    comment_time = parse_timestamp(comment["created_time"])
                    if comment_time > latest:
                        latest = comment_time
                        update_id = comment["id"]
                continue
        if not valid_comment(comment, min_chars):
            continue
        comment_time = parse_timestamp(comment["created_time"])
        if comment_time > latest:
            latest = comment_time
            update_id = comment["id"]
    return latest, update_id


def escalation_due(
    stage1_comment: dict[str, Any] | None,
    stage1_sent: bool,
    stage2_exists: bool,
    now: datetime,
) -> bool:
    if not stage1_comment or not stage1_sent or stage2_exists:
        return False
    reminder_time = parse_timestamp(stage1_comment["created_time"])
    return now - reminder_time >= timedelta(hours=48)


def is_human_comment(comment: dict[str, Any]) -> bool:
    text = rich_text_plain_text(comment.get("rich_text", [])).lstrip().casefold()
    if "watchdog:" in text or text.startswith("watchdog reminder:") or text.startswith(
        "watchdog escalation:"
    ):
        return False
    author = comment.get("created_by", {})
    return isinstance(author, dict) and author.get("type") != "bot"


UPDATE_TOKEN_ALIASES = {
    "done": "done",
    "d": "done",
    "required": "required",
    "r": "required",
    "notify": "notify",
    "n": "notify",
}


def parse_update_command(text: str) -> dict[str, Any] | None:
    """Parse an owner-only slash update command."""
    stripped = text.strip()
    slash_match = re.match(
        r"(?is)^/update(?:\s+(done|d|required|r|notify|n|rn|nr)"
        r"(?:\s+(.+))?)?\s*$",
        stripped,
    )
    if not slash_match:
        return None

    raw_tokens = slash_match.group(1) or ""
    contents = slash_match.group(2)
    if raw_tokens.casefold() in ("rn", "nr"):
        tokens = ["required", "notify"]
    else:
        tokens = [
            UPDATE_TOKEN_ALIASES.get(part.casefold(), part.casefold())
            for part in re.split(r"[\s,]+", raw_tokens)
            if part
        ]

    flags = {
        "done": "done" in tokens,
        "required": "required" in tokens,
        "notify": "notify" in tokens,
        "contents": contents.strip() if isinstance(contents, str) and contents.strip() else None,
    }
    return flags if flags["done"] or flags["required"] or flags["notify"] else None


def is_update_command_comment(comment: dict[str, Any], manager_id: str) -> dict[str, Any] | None:
    author = comment.get("created_by", {})
    if not isinstance(author, dict) or author.get("id") != manager_id:
        return None
    text = rich_text_plain_text(comment.get("rich_text", [])).strip()
    return parse_update_command(text)


def comment_sentiment(text: str) -> tuple[float, float, list[str]]:
    scores = _SENTIMENT_ANALYZER.polarity_scores(text)
    compound = float(scores["compound"])
    lowered = text.casefold().replace("’", "'")
    matched: list[str] = []
    for phrase in SENTIMENT_PHRASES:
        pattern = rf"(?<!\w){re.escape(phrase)}(?!\w)"
        match = re.search(pattern, lowered)
        if match is None:
            continue
        prefix = lowered[max(0, match.start() - 20) : match.start()]
        if phrase not in ("not working",) and NEGATED_BLOCKER.search(prefix):
            continue
        matched.append(phrase)
    boost = sum(1.0 if phrase == "not working" else 0.4 for phrase in matched)
    hybrid = max(-1.0, compound - min(boost, 2.0))
    return compound, hybrid, matched


def is_question(text: str) -> bool:
    stripped = text.strip()
    if stripped.endswith("?"):
        return True
    sentences = re.split(r"[\n.!?:]+", stripped)
    return any(
        pattern.match(sentence.strip())
        for sentence in sentences
        for pattern in QUESTION_PATTERNS
    )


def valid_comment(comment: dict[str, Any], min_chars: int) -> bool:
    text = rich_text_plain_text(comment.get("rich_text", [])).strip()
    return (
        is_human_comment(comment)
        and parse_update_command(text) is None
        and len(text) >= min_chars
        and not is_question(text)
    )


def short_human_comments(
    comments: list[dict[str, Any]],
    min_chars: int,
    owner_ids: set[str],
) -> list[dict[str, Any]]:
    return [
        comment
        for comment in comments
        if is_human_comment(comment)
        and isinstance(comment.get("created_by"), dict)
        and comment["created_by"].get("id") in owner_ids
        and parse_update_command(rich_text_plain_text(comment.get("rich_text", [])).strip())
        is None
        and len(rich_text_plain_text(comment.get("rich_text", [])).strip()) < min_chars
        and not is_question(rich_text_plain_text(comment.get("rich_text", [])))
    ]


def stable_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def owner_users(page: dict[str, Any], property_name: str) -> list[dict[str, Any]]:
    value = page.get("properties", {}).get(property_name, {})
    people = value.get("people", []) if isinstance(value, dict) else []
    return [person for person in people if isinstance(person, dict) and person.get("id")]
