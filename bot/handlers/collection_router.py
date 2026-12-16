"""Common actions for a playlist, album, or saved library."""
from html import escape

import aiofiles
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.keyboards import sc_resume_keyboard
from bot.message_context import load_message_context, save_message_context
from bot.states import CollectionFlow, SCBatchFlow
from bot.tracker import set_active_msg
from utils.event_log import log_event
from utils.export import build_csv_file, build_txt_file, cleanup
from .common import _filter_by_artist, _get_user_info, has_active_batch

router = Router()


async def show_collection(
    message: Message, state: FSMContext, title: str, tracks: list[dict], source: str,
    *, selected: list[dict] | None = None, artist: str = "",
) -> None:
    state_data = {"title": title, "tracks": tracks, "source": source}
    if selected is not None:
        state_data.update(selected=selected, artist=artist)
    await save_message_context(state, "collection", message.message_id, state_data)
    await message.edit_text(
        f'<b>«{escape(title)}»</b> · {escape(source)}\n'
        f'✅ Загружено: <b>{len(selected if selected is not None else tracks)}</b> треков.',
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Скачать треки", callback_data="collection:download",
                                  icon_custom_emoji_id="6039802767931871481")],
            [InlineKeyboardButton(text="Экспорт списка", callback_data="collection:export",
                                  icon_custom_emoji_id="5870801517140775623")],
        ]),
    )


async def _show_export(message: Message, collection: dict, *, message_id: int | None = None) -> None:
    tracks = collection.get("selected", collection["tracks"])
    rows = [[
        InlineKeyboardButton(text="Экспорт в .txt", callback_data="collection:txt"),
        InlineKeyboardButton(text="Экспорт в .csv", callback_data="collection:csv"),
    ], [InlineKeyboardButton(text="Фильтр по исполнителю", callback_data="collection:filter")]]
    if "selected" in collection:
        rows.append([InlineKeyboardButton(text="❌ " + collection["artist"], callback_data="collection:reset")])
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="collection:back")])
    text = f'<b>«{escape(collection["title"])}»</b>\n✅ Загружено: <b>{len(tracks)}</b> треков.'
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    if message_id is not None:
        await message.bot.edit_message_text(
            chat_id=message.chat.id, message_id=message_id, text=text, parse_mode="HTML", reply_markup=keyboard,
        )
    else:
        await message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)


async def _choose_download(call: CallbackQuery, state: FSMContext, collection: dict, *, from_file: bool) -> None:
    if has_active_batch(call.from_user.id):
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    tracks = collection.get("selected", collection["tracks"])
    text = f"📥 Готов скачать <b>{len(tracks)}</b> треков.\n\nС какого трека начать?"
    artists = [collection["artist"]] if "selected" in collection else []
    keyboard = sc_resume_keyboard(filter_artists=artists)
    if from_file:
        message = await call.message.answer(text, parse_mode="HTML", reply_markup=keyboard)
    else:
        message = await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    await state.update_data(
        sc_tracks=tracks, sc_resume_back_cb="collection", sc_filter_artists=artists,
        sc_original_tracks=collection["tracks"],
        sc_collection=collection, zip_mode=False,
    )
    await state.set_state(SCBatchFlow.sc_resume_choice)
    set_active_msg(call.from_user.id, message.message_id)
    await call.answer()


@router.callback_query(F.data.startswith("collection:"))
async def on_collection_action(call: CallbackQuery, state: FSMContext) -> None:
    action = call.data.split(":", 1)[1]
    collection = await load_message_context(state, "collection", call.message.message_id)
    if not collection:
        await call.answer("Эта кнопка устарела. Введи /start чтобы начать заново.", show_alert=True)
        return
    if action in {"download", "file"}:
        await _choose_download(call, state, collection, from_file=action == "file")
        return
    if action == "filter" and has_active_batch(call.from_user.id):
        await call.answer("⚠️ У тебя уже идёт скачивание.", show_alert=True)
        return
    await call.answer()
    if action == "reset":
        collection = {key: collection[key] for key in ("title", "tracks", "source")}
        await save_message_context(state, "collection", call.message.message_id, collection)
        await _show_export(call.message, collection)
    elif action == "back":
        if (
            await state.get_state() == CollectionFlow.export_filter.state
            and (await state.get_data()).get("collection_filter_message") == call.message.message_id
        ):
            await state.set_state(None)
        await show_collection(call.message, state, **collection)
    elif action == "export":
        await _show_export(call.message, collection)
    elif action == "filter":
        await state.update_data(collection_filter_message=call.message.message_id)
        await state.set_state(CollectionFlow.export_filter)
        await call.message.edit_text(
            "Введи имя исполнителя для фильтрации или нажми «Назад».",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="← Назад", callback_data="collection:back"),
            ]]),
        )
    elif action in {"txt", "csv"}:
        await _export_collection(call, state, collection, action)


@router.message(CollectionFlow.export_filter, F.text)
async def on_collection_filter(message: Message, state: FSMContext) -> None:
    message_id = (await state.get_data()).get("collection_filter_message")
    collection = await load_message_context(state, "collection", message_id)
    if not collection:
        await state.set_state(None)
        await message.answer("Эта кнопка устарела. Введи /start чтобы начать заново.")
        return
    query = message.text.strip()
    tracks = _filter_by_artist(collection["tracks"], query) if query else []
    if not tracks:
        await message.answer(f"😔 Исполнитель <b>{escape(query)}</b> не найден в плейлисте.\n\nПопробуй другое имя.",
                             parse_mode="HTML")
        return
    collection.update(selected=tracks, artist=query[:50])
    await save_message_context(state, "collection", message_id, collection)
    await state.set_state(None)
    await _show_export(message, collection, message_id=message_id)


async def _export_collection(call: CallbackQuery, state: FSMContext, collection: dict, fmt: str) -> None:
    tracks = collection.get("selected", collection["tracks"])
    title = "".join(char for char in collection["title"] if char.isalnum() or char in " _-").strip()
    filename = f"{title[:80] or 'tracks'}.{fmt}"
    path = await (build_csv_file if fmt == "csv" else build_txt_file)(tracks)
    try:
        async with aiofiles.open(path, "rb") as file:
            contents = await file.read()
        sent = await call.message.answer_document(
            BufferedInputFile(contents, filename=filename),
            caption=f"✅ Готово! Экспортировано треков: {len(tracks)}.",
        )
        await save_message_context(
            state, "collection", sent.message_id,
            {"tracks": tracks, "title": collection["title"], "source": collection["source"]},
            ttl=30 * 24 * 60 * 60,
        )
        await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Скачать эти треки", callback_data="collection:file",
                                 icon_custom_emoji_id="6039802767931871481"),
        ]]))
        user_id, username = _get_user_info(call)
        event = {
            "Spotify": "spotify_export", "Яндекс Музыка": "export_by_link",
        }.get(collection["source"], "export")
        await log_event(user_id, username, event, "success", track_count=len(tracks), detail=fmt)
    finally:
        await cleanup(path)
