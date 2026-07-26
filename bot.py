"""Telegram-бот: результат матча → ссылки на таймы → YouTube-таймкоды."""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.enums import ParseMode
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from dotenv import load_dotenv

from confirm import ConfirmSession
from generator import render_comment, seconds_to_timestamp
from image_parser import parse_tournament_image
from output import MatchOutput, build_comment_output
from parser import Goal, Half, MatchResult, extract_youtube_urls, parse_match_results
from video import VideoError, YouTubeVideo, youtube_preview_available

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

HELP_TEXT = """Привет! Я делаю <b>таймкоды YouTube</b> по картинке с результатом матча.

<b>Как пользоваться</b>
1. /new
2. Пришли <b>картинку</b> из группы турнира
   (лучше с <b>подписью</b> — список голов текстом)
3. Пришли <b>2 ссылки</b> на 1-й и 2-й тайм

<b>Ответ</b> — готовый текст для комментария YouTube: ссылки на оба тайма и таймкоды голов.

Таймы по 25 минут: гол 41' → <code>15:50</code> во 2-м видео.
/cancel — отмена
"""


class MatchForm(StatesGroup):
    waiting_image = State()
    waiting_video_urls = State()
    confirming_frames = State()


def _match_to_state(match: MatchResult) -> dict:
    return {
        "home_team": match.home_team,
        "away_team": match.away_team,
        "score_home": match.score_home,
        "score_away": match.score_away,
        "goals": [
            {
                "minute": g.minute,
                "scorer": g.scorer,
                "half": g.half.value,
                "side": g.side,
            }
            for g in match.goals
        ],
    }


def _match_from_state(data: dict) -> MatchResult:
    return MatchResult(
        home_team=data.get("home_team"),
        away_team=data.get("away_team"),
        score_home=data.get("score_home"),
        score_away=data.get("score_away"),
        goals=[
            Goal(
                minute=g["minute"],
                scorer=g["scorer"],
                half=Half(g["half"]),
                side=g.get("side"),
            )
            for g in data.get("goals", [])
        ],
    )


def _summary(match: MatchResult) -> str:
    teams = ""
    if match.home_team and match.away_team:
        sh = match.score_home if match.score_home is not None else "?"
        sa = match.score_away if match.score_away is not None else "?"
        teams = f"\n<b>{match.home_team}</b> {sh}:{sa} <b>{match.away_team}</b>"
    first = len([g for g in match.goals if g.half == Half.FIRST])
    second = len([g for g in match.goals if g.half == Half.SECOND])
    return f"Нашёл <b>{len(match.goals)}</b> голов ({first} в 1-м, {second} во 2-м тайме).{teams}"


async def _send_result(message: Message, result: MatchOutput) -> None:
    if result.image_png:
        photo = BufferedInputFile(result.image_png, filename="match_result.png")
        await message.answer_photo(photo=photo, caption=result.caption[:1024])
    else:
        await message.answer(result.caption)


def _confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="−5с", callback_data="tc:m5"),
                InlineKeyboardButton(text="−1с", callback_data="tc:m1"),
                InlineKeyboardButton(text="+1с", callback_data="tc:p1"),
                InlineKeyboardButton(text="+5с", callback_data="tc:p5"),
            ],
            [InlineKeyboardButton(text="✅ Подтвердить", callback_data="tc:ok")],
            [InlineKeyboardButton(text="⏭ Без проверки (текстом)", callback_data="tc:finish")],
        ]
    )


def _confirm_caption(session: ConfirmSession) -> str:
    cur = session.current()
    idx = session.index + 1
    return (
        f"Гол {idx}/{session.total()}: <b>{cur.goal.minute}'</b> — {cur.goal.scorer}\n"
        f"Таймкод: <b>{seconds_to_timestamp(cur.seconds)}</b>\n"
        "Тот ли момент? Подвинь кнопками или подтверди."
    )


async def _send_current_frame(target: Message, session: ConfirmSession) -> None:
    frame = await asyncio.to_thread(session.frame)
    photo = BufferedInputFile(frame, filename="frame.jpg")
    await target.answer_photo(
        photo=photo,
        caption=_confirm_caption(session),
        parse_mode=ParseMode.HTML,
        reply_markup=_confirm_keyboard(),
    )


async def _finish_with_text(message: Message, state: FSMContext) -> None:
    """Свести к обычному текстовому выводу (fallback / кнопка «без проверки»)."""
    data = await state.get_data()
    match = _match_from_state(data.get("match", {}))
    urls = data.get("urls", [])
    session: ConfirmSession | None = data.get("session")
    if session is not None:
        session.close()
    if len(urls) < 2:
        await state.clear()
        await message.answer("Не хватает ссылок на видео. /new — начать заново.")
        return
    try:
        result = build_comment_output(match, urls[0], urls[1])
    except ValueError as exc:
        await state.clear()
        await message.answer(f"Ошибка: {exc}")
        return
    await state.clear()
    await _send_result(message, result)


async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Привет! /new — начать. /help — инструкция.")


async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT, parse_mode=ParseMode.HTML)


async def _close_session(state: FSMContext) -> None:
    data = await state.get_data()
    session = data.get("session")
    if session is not None:
        session.close()


async def cmd_new(message: Message, state: FSMContext) -> None:
    await _close_session(state)
    await state.clear()
    await state.set_state(MatchForm.waiting_image)
    await message.answer(
        "Пришли <b>картинку с результатом</b> из группы турнира.\n\n"
        "Можно добавить <b>подпись</b> с голами — тогда разбор будет точнее.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await _close_session(state)
    await state.clear()
    await message.answer("Отменено. /new — начать заново.")


async def handle_image(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file_id = message.document.file_id
    else:
        await message.answer("Нужна картинка (фото). /help — инструкция.")
        return

    wait = await message.answer("Читаю картинку…")

    try:
        file = await bot.get_file(file_id)
        if not file.file_path:
            raise ValueError("Не удалось скачать файл.")
        downloaded = await bot.download_file(file.file_path)
        image_bytes = downloaded.read()
        caption = message.caption or ""
        match = await asyncio.to_thread(parse_tournament_image, image_bytes, caption or None)
    except Exception as exc:
        logger.exception("OCR failed")
        await wait.edit_text(f"Не смог разобрать картинку: {exc}\n\nПопробуй другое фото или /cancel.")
        return

    await state.update_data(match=_match_to_state(match))
    await state.set_state(MatchForm.waiting_video_urls)
    await wait.edit_text(
        f"{_summary(match)}\n\n"
        "Теперь пришли <b>2 ссылки</b> на YouTube (1-й и 2-й тайм) одним сообщением.",
        parse_mode=ParseMode.HTML,
    )


async def handle_video_urls(message: Message, state: FSMContext) -> None:
    text = message.text or ""
    urls = extract_youtube_urls(text)
    if len(urls) < 2:
        await message.answer(
            "Нужны 2 ссылки на YouTube.\nПример:\n"
            "https://youtu.be/VIDEO1\n"
            "https://youtu.be/VIDEO2",
        )
        return

    data = await state.get_data()
    match = _match_from_state(data.get("match", {}))
    await state.update_data(urls=[urls[0], urls[1]])

    if not match.goals:
        await state.clear()
        await message.answer("Голы не распознаны — пришли фото чётче или с подписью. /new")
        return

    # Полуавтомат: если можем достать кадры — даём подтвердить их по превью.
    if not youtube_preview_available():
        await message.answer(
            "🎞 Превью-кадры сейчас недоступны (нужен <code>yt-dlp</code> и cookies "
            "YouTube в <code>YT_COOKIES</code>). Выдаю таймкоды по минутам из таблицы.",
            parse_mode=ParseMode.HTML,
        )
        await _finish_with_text(message, state)
        return

    wait = await message.answer("🎞 Готовлю превью-кадры голов…")
    try:
        first_source = YouTubeVideo(urls[0])
        second_source = YouTubeVideo(urls[1])
        session = ConfirmSession(match.goals, first_source, second_source)
        await state.update_data(session=session)
        await state.set_state(MatchForm.confirming_frames)
        await _send_current_frame(message, session)
        await wait.delete()
    except VideoError as exc:
        logger.warning("Preview unavailable: %s", exc)
        await wait.edit_text(
            "Не смог получить кадры из видео — выдаю таймкоды по минутам из таблицы."
        )
        await _finish_with_text(message, state)


async def handle_confirm_callback(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    session: ConfirmSession | None = data.get("session")
    if session is None or not isinstance(callback.message, Message):
        await callback.answer("Сессия истекла. /new — начать заново.", show_alert=True)
        await state.clear()
        return

    action = (callback.data or "").split(":", 1)[-1]
    deltas = {"m5": -5, "m1": -1, "p1": 1, "p5": 5}

    if action == "finish":
        await callback.answer("Ок, без проверки.")
        await _finish_with_text(callback.message, state)
        return

    if action in deltas:
        await callback.answer(f"{deltas[action]:+d}с")
        session.nudge(deltas[action])
        try:
            frame = await asyncio.to_thread(session.frame)
        except VideoError as exc:
            await callback.message.answer(f"Кадр недоступен: {exc}")
            return
        media = InputMediaPhoto(
            media=BufferedInputFile(frame, filename="frame.jpg"),
            caption=_confirm_caption(session),
            parse_mode=ParseMode.HTML,
        )
        await callback.message.edit_media(media=media, reply_markup=_confirm_keyboard())
        return

    if action == "ok":
        finished = session.confirm()
        await callback.answer("✅")
        if finished:
            urls = data.get("urls", [])
            match = _match_from_state(data.get("match", {}))
            timecodes = [(t.goal, t.seconds) for t in session.results()]
            session.close()
            await state.clear()
            try:
                comment = render_comment(match, urls[0], urls[1], timecodes)
            except (ValueError, IndexError) as exc:
                await callback.message.answer(f"Ошибка: {exc}")
                return
            await callback.message.answer(comment)
            return
        try:
            frame = await asyncio.to_thread(session.frame)
        except VideoError as exc:
            await callback.message.answer(f"Кадр недоступен: {exc}")
            return
        media = InputMediaPhoto(
            media=BufferedInputFile(frame, filename="frame.jpg"),
            caption=_confirm_caption(session),
            parse_mode=ParseMode.HTML,
        )
        await callback.message.edit_media(media=media, reply_markup=_confirm_keyboard())
        return

    await callback.answer()


async def handle_outside_flow(message: Message, state: FSMContext) -> None:
    await message.answer("Отправь /new чтобы начать, или /help для инструкции.")


async def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.error("Укажи BOT_TOKEN в .env")
        sys.exit(1)

    bot = Bot(token=token)
    dp = Dispatcher(storage=MemoryStorage())

    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_new, Command("new"))
    dp.message.register(cmd_cancel, Command("cancel"))
    dp.message.register(
        handle_image,
        MatchForm.waiting_image,
        F.photo | F.document,
    )
    dp.message.register(
        lambda m, s: m.answer("Сначала пришли картинку с результатом матча."),
        MatchForm.waiting_image,
        F.text,
    )
    dp.message.register(
        handle_video_urls,
        MatchForm.waiting_video_urls,
        F.text,
    )
    dp.callback_query.register(
        handle_confirm_callback,
        MatchForm.confirming_frames,
        F.data.startswith("tc:"),
    )
    dp.message.register(handle_outside_flow, F.text)

    logger.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
