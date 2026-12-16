"""Short-lived data owned by the user and Telegram message that created it."""
import json

from aiogram.fsm.context import FSMContext


def _key(state: FSMContext, kind: str, message_id: int) -> str:
    key = state.key
    return f"music-bot:{kind}:{key.bot_id}:{key.chat_id}:{key.user_id}:{message_id}"


async def load_message_context(state: FSMContext, kind: str, message_id: int) -> dict:
    payload = await state.storage.redis.get(_key(state, kind, message_id))
    return json.loads(payload) if payload else {}


async def save_message_context(
    state: FSMContext,
    kind: str,
    message_id: int,
    data: dict,
    *,
    ttl: int = 7 * 24 * 60 * 60,
) -> None:
    await state.storage.redis.set(
        _key(state, kind, message_id), json.dumps(data, ensure_ascii=False), ex=ttl,
    )
