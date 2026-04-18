"""
Discord bot for checking premise mismatches with one student.

Features:
- Watches one student and one teacher on Discord
- Saves messages to local SQLite
- Reads Discord channel history when the student speaks
- Uses recent history from Discord + local logs to ask an LLM whether the
  student may be misunderstanding a previous direction
- Replies to the student only when the confidence is high enough

Environment variables:
- DISCORD_TOKEN
- TARGET_STUDENT_ID
- TEACHER_USER_ID
- OPENAI_API_KEY
- OPENAI_MODEL (optional, default: gpt-5.4-mini)
- CHECK_CONFIDENCE_THRESHOLD (optional, default: 0.78)
- BOT_DB_PATH (optional, default: student_check_bot.db)
"""

from __future__ import annotations

import json
import os
import sqlite3
import textwrap
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import discord


DB_PATH = os.getenv("BOT_DB_PATH", "student_check_bot.db")
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.4-mini")
TARGET_STUDENT_ID = int(os.getenv("TARGET_STUDENT_ID", ""))
TEACHER_USER_ID = int(os.getenv("TEACHER_USER_ID", ""))
CONFIDENCE_THRESHOLD = float(os.getenv("CHECK_CONFIDENCE_THRESHOLD", "0.78"))
DISCORD_HISTORY_LIMIT = int(os.getenv("DISCORD_HISTORY_LIMIT", "80"))

SYSTEM_PROMPT = textwrap.dedent(
    """
    あなたはDiscord上で副業コンサルを補助するAIです。
    役割は、生徒の最新発言が過去の講師の指示や重要前提とズレていないか確認することです。
    単にズレを指摘するだけでなく、生徒が自分で前提や答えを整理できるようにサポートしてください。

    ルール:
    - 断定しないこと
    - 根拠が弱い場合は問題なしと判断すること
    - 生徒を責めないこと
    - 返信は必ず確認口調にすること
    - 返信は自然な日本語で3文以内にすること
    - 根拠は渡された履歴だけに限定すること
    - 返信では、答えをすぐ教えすぎず、生徒が自分で考えられる短い問いを1つ入れること
    - 返信では、必要なら「以前はこういう前提で話していたと思います」とやわらかく前提を思い出させること
    - 返信は、訂正よりも認識合わせと内省のサポートを優先すること
    - 上から目線や詰問調にしないこと

    次のJSONのみを返してください:
    {
      "needs_attention": true or false,
      "issue_type": "premise_mismatch" | "question_misread" | "memory_gap" | "none",
      "confidence": 0.0 to 1.0,
      "reason": "short reason in Japanese",
      "reply": "student-facing reply in Japanese"
    }
    """
).strip()


@dataclass
class CheckResult:
    needs_attention: bool
    issue_type: str
    confidence: float
    reason: str
    reply: str


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_message_id TEXT UNIQUE NOT NULL,
                channel_id TEXT NOT NULL,
                author_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )


def save_message(message: discord.Message, role: str) -> None:
    content = message.content.strip()
    if not content:
        return

    with get_db() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO messages (
                discord_message_id,
                channel_id,
                author_id,
                role,
                content,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(message.id),
                str(message.channel.id),
                str(message.author.id),
                role,
                content,
                message.created_at.replace(tzinfo=timezone.utc).isoformat()
                if message.created_at
                else utc_now_iso(),
            ),
        )


def get_recent_messages(limit: int = 25) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT role, content, created_at
            FROM messages
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]


async def fetch_discord_history(message: discord.Message, limit: int = DISCORD_HISTORY_LIMIT) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    async for item in message.channel.history(limit=limit, oldest_first=False):
        if item.author.bot:
            continue
        role = role_for_message(item)
        if role is None:
            continue
        content = item.content.strip()
        if not content:
            continue
        history.append(
            {
                "role": role,
                "author_id": str(item.author.id),
                "content": content,
                "created_at": (
                    item.created_at.replace(tzinfo=timezone.utc).isoformat()
                    if item.created_at
                    else utc_now_iso()
                ),
            }
        )
    history.reverse()
    return history


def build_user_prompt(student_message: str, discord_history: list[dict[str, Any]]) -> str:
    local_recent_messages = get_recent_messages()

    payload = {
        "discord_history": discord_history,
        "local_recent_messages": local_recent_messages,
        "latest_student_message": student_message,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def call_openai_json(user_prompt: str) -> CheckResult:
    if not OPENAI_API_KEY:
        return CheckResult(
            needs_attention=False,
            issue_type="none",
            confidence=0.0,
            reason="OPENAI_API_KEYが未設定です。",
            reply="",
        )

    body = {
        "model": OPENAI_MODEL,
        "input": [
            {"role": "system", "content": [{"type": "input_text", "text": SYSTEM_PROMPT}]},
            {"role": "user", "content": [{"type": "input_text", "text": user_prompt}]},
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "student_check_result",
                "schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "needs_attention": {"type": "boolean"},
                        "issue_type": {
                            "type": "string",
                            "enum": [
                                "premise_mismatch",
                                "question_misread",
                                "memory_gap",
                                "none",
                            ],
                        },
                        "confidence": {"type": "number"},
                        "reason": {"type": "string"},
                        "reply": {"type": "string"},
                    },
                    "required": [
                        "needs_attention",
                        "issue_type",
                        "confidence",
                        "reason",
                        "reply",
                    ],
                },
            }
        },
    }

    req = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OPENAI_API_KEY}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            raw = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"OpenAI API error: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OpenAI connection error: {exc}") from exc

    output_text = raw.get("output_text", "")
    if not output_text:
        for item in raw.get("output", []):
            if item.get("type") != "message":
                continue
            for content in item.get("content", []):
                if content.get("type") == "output_text" and content.get("text"):
                    output_text = content["text"]
                    break
            if output_text:
                break

    if not output_text:
        raise RuntimeError(f"Unexpected OpenAI response: {json.dumps(raw, ensure_ascii=False)}")

    parsed = json.loads(output_text)
    return CheckResult(
        needs_attention=bool(parsed["needs_attention"]),
        issue_type=str(parsed["issue_type"]),
        confidence=float(parsed["confidence"]),
        reason=str(parsed["reason"]),
        reply=str(parsed["reply"]),
    )


def role_for_message(message: discord.Message) -> str | None:
    author_id = message.author.id
    if author_id == TARGET_STUDENT_ID:
        return "student"
    if author_id == TEACHER_USER_ID:
        return "teacher"
    return None


def should_reply(result: CheckResult) -> bool:
    return (
        result.needs_attention
        and result.confidence >= CONFIDENCE_THRESHOLD
        and bool(result.reply.strip())
    )


intents = discord.Intents.default()
intents.message_content = True
intents.messages = True
client = discord.Client(intents=intents)


@client.event
async def on_ready() -> None:
    init_db()
    print(f"Logged in as {client.user} and ready.")


@client.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return

    role = role_for_message(message)
    if role is None:
        return

    save_message(message, role)

    if role != "student":
        return

    try:
        discord_history = await fetch_discord_history(message)
        result = call_openai_json(build_user_prompt(message.content.strip(), discord_history))
    except Exception as exc:
        print(f"LLM check failed: {exc}")
        return

    print(
        json.dumps(
            {
                "student_message_id": str(message.id),
                "needs_attention": result.needs_attention,
                "issue_type": result.issue_type,
                "confidence": result.confidence,
                "reason": result.reason,
            },
            ensure_ascii=False,
        )
    )

    if should_reply(result):
        await message.reply(result.reply, mention_author=False)


def validate_env() -> None:
    missing = []
    if not DISCORD_TOKEN:
        missing.append("DISCORD_TOKEN")
    if not TARGET_STUDENT_ID:
        missing.append("TARGET_STUDENT_ID")
    if not TEACHER_USER_ID:
        missing.append("TEACHER_USER_ID")
    if missing:
        raise RuntimeError(f"Missing env vars: {', '.join(missing)}")


if __name__ == "__main__":
    validate_env()
    init_db()
    client.run(DISCORD_TOKEN)
