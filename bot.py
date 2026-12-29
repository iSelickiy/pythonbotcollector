import logging
import asyncio
import signal
from datetime import time
from zoneinfo import ZoneInfo

from telegram.ext import (
    Application,
    MessageHandler,
    MessageReactionHandler,
    CommandHandler,
    filters,
    ContextTypes,
    Defaults,
)

import phrases
from config import BOT_TOKEN, DB_PATH, WEBHOOK_URL, WEBHOOK_SECRET
from storage import (
    clear_collection,
    close_connection,
    get_active_collection,
    get_connection,
    init_db,
    upsert_chat_member,
)
from collector import (
    COLLECTION_CREATED,
    has_payment_details,
    handle_collection_message,
    handle_reaction_update,
    get_organizer_id,
    is_organizer,
    send_reminder,
    get_status_text,
    STAGE_GENTLE,
    STAGE_FIRM,
    STAGE_FINAL,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

_MSK = ZoneInfo("Europe/Moscow")


# ── message handler: track all senders, detect collection messages ──

async def on_message(update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message or update.edited_message
    if message is None:
        return

    chat_id = message.chat_id
    user = message.from_user
    if user is None:
        return

    db = await get_connection()
    await upsert_chat_member(db, user.id, chat_id, user.username, user.first_name, user.last_name)
    if not await is_organizer(db, user):
        return

    is_edit = update.edited_message is not None
    if is_edit:
        collection = await get_active_collection(db, chat_id)
        if not collection or collection["message_id"] != message.message_id:
            return

    outcome = None
    if has_payment_details(message):
        outcome = await handle_collection_message(message, chat_id)

    if outcome == COLLECTION_CREATED:
        await message.reply_text(phrases.started(chat_id))
    elif outcome is None and is_edit:
        await clear_collection(db, chat_id, message.message_id)
        logger.info("Collection cleared after organizer edit in chat %d", chat_id)


# ── reaction handler ──

async def on_reaction(update, context: ContextTypes.DEFAULT_TYPE):
    reaction = update.message_reaction
    if reaction is None:
        return

    await handle_reaction_update(
        context=context,
        chat_id=reaction.chat.id,
        message_id=reaction.message_id,
        user=reaction.user,
        new_reaction=reaction.new_reaction,
    )


# ── commands ──


async def cmd_start(update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(phrases.HELP)


async def cmd_status(update, context: ContextTypes.DEFAULT_TYPE):
    db = await get_connection()
    if not await is_organizer(db, update.effective_user):
        await update.message.reply_text("Статус сбора доступен только организатору.")
        return
    text = await get_status_text(db, update.effective_chat.id)
    await update.message.reply_text(text)


async def cmd_reset(update, context: ContextTypes.DEFAULT_TYPE):
    db = await get_connection()
    if not await is_organizer(db, update.effective_user):
        await update.message.reply_text("Сбросить сбор может только организатор.")
        return
    cleared = await clear_collection(db, update.effective_chat.id)
    await update.message.reply_text("Сбор сброшен." if cleared else "Сбрасывать нечего, активного сбора нет.")


# ── scheduled reminders ──

async def remind_thursday(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Thursday 22:00 MSK reminder triggered")
    await send_reminder(context, stage=STAGE_GENTLE, reset_after=False)


async def remind_friday_morning(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Friday 09:00 MSK reminder triggered")
    await send_reminder(context, stage=STAGE_FIRM, reset_after=False)


async def remind_friday_afternoon(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Friday 15:00 MSK reminder triggered")
    await send_reminder(context, stage=STAGE_FINAL, reset_after=True)


def setup_jobs(application: Application):
    jq = application.job_queue

    jq.run_daily(
        remind_thursday,
        time=time(hour=22, minute=0, tzinfo=_MSK),
        days=(4,),
        name="remind_thursday",
    )
    jq.run_daily(
        remind_friday_morning,
        time=time(hour=9, minute=0, tzinfo=_MSK),
        days=(5,),
        name="remind_friday_morning",
    )
    jq.run_daily(
        remind_friday_afternoon,
        time=time(hour=15, minute=0, tzinfo=_MSK),
        days=(5,),
        name="remind_friday_afternoon",
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error
    update_id = getattr(update, "update_id", None)
    if isinstance(error, BaseException):
        logger.error(
            "Unhandled error while processing update_id=%s",
            update_id,
            exc_info=(type(error), error, error.__traceback__),
        )
    else:
        logger.error("Unhandled non-exception error while processing update_id=%s: %r", update_id, error)


# ── main ──

async def main():
    await init_db(DB_PATH)
    logger.info("Database initialized at %s", DB_PATH)
    db = await get_connection()
    organizer_id = await get_organizer_id(db)
    if organizer_id:
        logger.info("Organizer identity ready: user_id=%d", organizer_id)

    app = Application.builder().token(BOT_TOKEN).defaults(Defaults(tzinfo=_MSK)).build()

    for name, handler in (("start", cmd_start), ("status", cmd_status), ("reset", cmd_reset)):
        app.add_handler(CommandHandler(name, handler, filters=~filters.UpdateType.EDITED_MESSAGE))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_message))
    app.add_handler(MessageReactionHandler(on_reaction))
    app.add_error_handler(on_error)

    setup_jobs(app)

    logger.info("Bot starting...")
    await app.initialize()
    await app.start()

    try:
        await app.updater.start_webhook(
            listen="0.0.0.0",
            port=8080,
            url_path="webhook",
            webhook_url=WEBHOOK_URL,
            secret_token=WEBHOOK_SECRET,
            allowed_updates=["message", "edited_message", "message_reaction"],
        )
    except Exception as e:
        logger.critical("Webhook setup failed: %s", e)
        raise

    webhook_info = await app.bot.get_webhook_info()
    logger.info(
        "Webhook info: url=%s pending=%d last_error=%s",
        webhook_info.url,
        webhook_info.pending_update_count,
        webhook_info.last_error_message,
    )
    logger.info("Webhook server listening on :8080/webhook")

    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    main_task = loop.create_task(main())

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, main_task.cancel)
        except NotImplementedError:
            pass

    try:
        loop.run_until_complete(main_task)
    except asyncio.CancelledError:
        pass
    finally:
        loop.run_until_complete(close_connection())
        loop.close()
