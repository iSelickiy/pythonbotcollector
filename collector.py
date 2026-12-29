from collections import Counter
import html
import logging
import re
import unicodedata
from datetime import datetime
from typing import Optional, Set
from zoneinfo import ZoneInfo

from telegram import Message, User
from telegram.ext import ContextTypes

from telegram.helpers import mention_html

import phrases
from config import ORGANIZER_ID, ORGANIZER_USERNAME
from storage import (
    clear_collection,
    get_chat_members,
    replace_collection,
    find_user_id_by_username,
    get_active_collection,
    get_active_collections,
    get_all_collection_members,
    get_collection_member_by_user_id,
    get_collection_member_by_username,
    get_connection,
    get_setting,
    mark_paid,
    set_member_user_id,
    set_setting,
    upsert_chat_member,
)

logger = logging.getLogger(__name__)

_MSK = ZoneInfo("Europe/Moscow")

_ORGANIZER_ID_SETTING = "organizer_id"
_cached_organizer_id: Optional[int] = ORGANIZER_ID or None


async def get_organizer_id(db) -> Optional[int]:
    """Return a stable organizer ID, learning and persisting it when possible."""
    global _cached_organizer_id

    if ORGANIZER_ID:
        configured_id = str(ORGANIZER_ID)
        if await get_setting(db, _ORGANIZER_ID_SETTING) != configured_id:
            await set_setting(db, _ORGANIZER_ID_SETTING, configured_id)
            logger.info("Organizer ID synchronized from configuration: user_id=%d", ORGANIZER_ID)
        _cached_organizer_id = ORGANIZER_ID
        return ORGANIZER_ID
    if _cached_organizer_id:
        return _cached_organizer_id

    saved = await get_setting(db, _ORGANIZER_ID_SETTING)
    if saved:
        try:
            _cached_organizer_id = int(saved)
            return _cached_organizer_id
        except (TypeError, ValueError):
            logger.error("Stored organizer_id is invalid: %r", saved)

    # This also upgrades existing installations where the organizer changed
    # username after the bot had already seen the old configured username.
    if ORGANIZER_USERNAME:
        historical_id = await find_user_id_by_username(db, ORGANIZER_USERNAME)
        if historical_id:
            _cached_organizer_id = historical_id
            await set_setting(db, _ORGANIZER_ID_SETTING, str(historical_id))
            logger.info(
                "Organizer ID learned from chat history: user_id=%d (configured username @%s)",
                historical_id,
                ORGANIZER_USERNAME,
            )
            return historical_id

    return None


async def is_organizer(db, user: Optional[User]) -> bool:
    """Authenticate the organizer by stable ID and bootstrap that ID by username once."""
    global _cached_organizer_id

    if user is None:
        return False

    organizer_id = await get_organizer_id(db)
    if organizer_id:
        return user.id == organizer_id

    if ORGANIZER_USERNAME and user.username and user.username.lower() == ORGANIZER_USERNAME:
        _cached_organizer_id = user.id
        await set_setting(db, _ORGANIZER_ID_SETTING, str(user.id))
        logger.info("Organizer ID learned from message: user_id=%d username=@%s", user.id, user.username)
        return True

    return False


async def get_organizer_mention(db) -> str:
    """A tag/link for the organizer, to call them out by name in a message."""
    if ORGANIZER_USERNAME:
        return f"@{ORGANIZER_USERNAME}"
    organizer_id = await get_organizer_id(db)
    if organizer_id:
        return f'<a href="tg://user?id={organizer_id}">организатор</a>'
    return "организатор"


# T-Bank (ex-Tinkoff) payment links, subdomains included: tbank.ru/cf/…,
# the pre-rebrand tinkoff.ru/rm/…, short links like t.tb.ru/pm_short/….
_T_BANK_DOMAINS = ("tbank.ru", "tinkoff.ru", "tb.ru")
_HOSTNAME_RE = re.compile(r"(?<![\w.-])(?:[a-z0-9-]+\.)+[a-z]{2,}(?![\w-])", re.IGNORECASE)
# "С вас по 410 рублей … по номеру +7…": the part of the message that
# survives T-Bank changing its link format yet again.
_PHONE_RE = re.compile(r"(?<!\d)(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")
_RUBLES_RE = re.compile(r"\d\s*(?:₽|руб|р\b)", re.IGNORECASE)


def _is_t_bank_host(host: str) -> bool:
    host = host.lower()
    return any(host == domain or host.endswith("." + domain) for domain in _T_BANK_DOMAINS)


def has_payment_details(message: Message) -> bool:
    """Whether a message says where to pay: a T-Bank link, or a phone number plus an amount in rubles.

    Links hidden behind text (text_link entities) count too.
    """
    text = "\n".join(filter(None, (message.text, message.caption)))
    entities = (*(message.entities or ()), *(message.caption_entities or ()))
    hidden_links = [entity.url for entity in entities if entity.type == "text_link" and entity.url]

    for source in (text, *hidden_links):
        if any(_is_t_bank_host(host) for host in _HOSTNAME_RE.findall(source)):
            return True
    return bool(_PHONE_RE.search(text) and _RUBLES_RE.search(text))


def clean_name_token(token: str) -> str:
    result = []
    for ch in token.lstrip("@"):
        category = unicodedata.category(ch)
        if category.startswith(("L", "M", "Pc")):
            result.append(ch)
    return "".join(result).strip()


def _utf16_offset_to_python_index(text: str, offset: int) -> int:
    """Convert Telegram's UTF-16 code-unit offset to a Python string index."""
    encoded_prefix = text.encode("utf-16-le")[: offset * 2]
    return len(encoded_prefix.decode("utf-16-le"))


def _text_without_entity_ranges(text: str, ranges: list[tuple[int, int]]) -> str:
    if not ranges:
        return text

    result = []
    previous_end = 0
    for start, end in sorted(ranges):
        if start > previous_end:
            result.append(text[previous_end:start])
        previous_end = max(previous_end, end)
    result.append(text[previous_end:])
    return "".join(result)


async def extract_participants(
    db, message: Message, chat_id: int
) -> list[tuple[Optional[int], Optional[str], str]]:
    """Parse mentions and names with correct Telegram UTF-16 entity handling.

    Returns everyone the message names as (user_id, username, display_name).
    """
    tracked_user_ids: Set[int] = set()
    tracked_usernames: Set[str] = set()
    plain_text_parts = []

    sources = (
        (message.text or "", list(message.entities or []), message.parse_entity),
        (message.caption or "", list(message.caption_entities or []), message.parse_caption_entity),
    )

    for text, entities, parse_entity in sources:
        if not text:
            continue

        entity_ranges = []
        for entity in entities:
            if entity.type not in ("mention", "text_mention"):
                continue

            start = _utf16_offset_to_python_index(text, entity.offset)
            end = _utf16_offset_to_python_index(text, entity.offset + entity.length)
            entity_ranges.append((start, end))

            if entity.type == "text_mention" and entity.user:
                user = entity.user
                tracked_user_ids.add(user.id)
                await upsert_chat_member(
                    db, user.id, chat_id, user.username, user.first_name, user.last_name
                )
            elif entity.type == "mention":
                username = parse_entity(entity).lstrip("@").lower()
                if username:
                    tracked_usernames.add(username)

        plain_text_parts.append(_text_without_entity_ranges(text, entity_ranges))

    tokens = re.split(r"[\s,;]+", " ".join(plain_text_parts))
    names = {clean_name_token(token).lower() for token in tokens}
    participants = []
    members = await get_chat_members(db, chat_id)
    # Older databases may list multiple owners. Bind ambiguous tags on reaction.
    owners = Counter(m["username"].lower() for m in members if m["username"])
    for member in members:
        uid = member["user_id"]
        username = (member["username"] or "").lower() or None
        # Match full words in Python because SQLite LOWER misses Cyrillic.
        matched = any(
            value and len(value) >= 3 and value.lower() in names
            for value in (member["first_name"], member["last_name"], username)
        )
        if uid in tracked_user_ids or (username in tracked_usernames and owners[username] == 1) or matched:
            label = member["first_name"] or member["last_name"] or username or str(uid)
            participants.append((uid, username, label))
            tracked_usernames.discard(username)

    for username in sorted(tracked_usernames):
        participants.append((None, username, f"@{username}"))
    return participants


COLLECTION_CREATED = "created"
COLLECTION_UPDATED = "updated"


async def handle_collection_message(message: Message, chat_id: int) -> Optional[str]:
    """Create or refresh one chat's collection, preserving paid state on edits.

    Returns COLLECTION_CREATED for a brand-new collection, so callers can
    announce the start, or COLLECTION_UPDATED for a refresh of the active one.
    A message that names nobody (say, just the link, in reply to "where do I
    send it?") isn't a collection: returns None and leaves the active one be.
    """
    db = await get_connection()
    participants = await extract_participants(db, message, chat_id)
    if not participants:
        logger.info(
            "Payment details but no participants, not a collection: msg_id=%d chat_id=%d",
            message.message_id,
            chat_id,
        )
        return None

    existing = await get_active_collection(db, chat_id)
    same_message = bool(existing and existing["message_id"] == message.message_id)

    await replace_collection(db, chat_id, message.message_id, participants)
    outcome = COLLECTION_UPDATED if same_message else COLLECTION_CREATED
    logger.info(
        "Collection %s: msg_id=%d chat_id=%d members=%d",
        outcome,
        message.message_id,
        chat_id,
        len(participants),
    )

    return outcome


async def handle_reaction_update(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    user: Optional[User],
    new_reaction: list,
):
    """Track reaction changes on the active collection message in this chat."""
    if user is None:
        return

    db = await get_connection()
    collection = await get_active_collection(db, chat_id)
    if collection is None or collection["message_id"] != message_id:
        return

    member = await get_collection_member_by_user_id(db, chat_id, user.id)
    if member is None and user.username:
        member = await get_collection_member_by_username(db, chat_id, user.username)
        if member and member["user_id"] is None:
            # Keep the identity available when an @mention is parsed again on edit.
            await upsert_chat_member(db, user.id, chat_id, user.username, user.first_name, user.last_name)
            await set_member_user_id(db, member["id"], user.id)
            member = await get_collection_member_by_user_id(db, chat_id, user.id)

    if member is None or member["user_id"] != user.id:
        return

    paid = len(new_reaction) > 0
    await mark_paid(db, member["id"], paid)

    if paid:
        members = await get_all_collection_members(db, chat_id)
        if members and all(m["paid"] for m in members):
            await announce_collection_complete(context, collection, members, timed=True)


STAGE_GENTLE = "gentle"
STAGE_FIRM = "firm"
STAGE_FINAL = "final"


def build_message_link(chat_id: int, message_id: int) -> Optional[str]:
    """Build a t.me deep link to a message, for supergroups/channels (chat_id starts with -100)."""
    chat_part = str(chat_id)
    if not chat_part.startswith("-100"):
        return None
    return f"https://t.me/c/{chat_part[4:]}/{message_id}"


def build_reminder_text(members, chat_id: int, message_id: int, stage: str, organizer=None) -> str:
    unpaid = [m for m in members if not m["paid"]]

    lines = []
    for member in unpaid:
        if member["username"]:
            lines.append(f"@{member['username']}")
        elif member["user_id"]:
            lines.append(mention_html(member["user_id"], member["display_name"] or str(member["user_id"])))
        else:
            lines.append(html.escape(member.get("display_name") or "??", quote=False))

    intro = phrases.pick(chat_id, stage)
    if stage == STAGE_FINAL:
        intro = intro.format(organizer=organizer)

    bar = phrases.progress(len(members) - len(unpaid), len(members))
    text = f"{intro}\n\n{bar}\n{', '.join(lines)}"

    if stage != STAGE_FINAL:
        text += f"\n\n{phrases.REMINDER_HINT}"

    link = build_message_link(chat_id, message_id)
    if link:
        text += f'\n\n<a href="{link}">📌 Сообщение со сбором</a>'

    return text


def _age(collection, now):
    started = datetime.fromisoformat(collection["created_at"])
    return now - started.astimezone(_MSK)


async def announce_collection_complete(context, collection, members, timed=False):
    db = await get_connection()
    chat_id = collection["chat_id"]
    message_id = collection["message_id"]
    now = datetime.now(_MSK)
    elapsed = _age(collection, now) if timed else None
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=phrases.completed(chat_id, len(members), now, elapsed),
            reply_to_message_id=message_id,
        )
    except Exception:
        logger.exception("Failed to send all-paid message to chat %d", chat_id)
        return
    await clear_collection(db, chat_id, message_id, expected_members=members)


async def send_reminder(context: ContextTypes.DEFAULT_TYPE, stage: str, reset_after: bool = False):
    """Send reminders for every chat that currently has an active collection."""
    db = await get_connection()
    collections = await get_active_collections(db)

    for collection in collections:
        chat_id = collection["chat_id"]
        members = await get_all_collection_members(db, chat_id)
        if not members or await get_active_collection(db, chat_id) != collection:
            continue
        if all(m["paid"] for m in members):
            await announce_collection_complete(context, collection, members)
            continue

        organizer = await get_organizer_mention(db) if stage == STAGE_FINAL else None
        text = build_reminder_text(members, chat_id, collection["message_id"], stage, organizer)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_to_message_id=collection["message_id"],
            )
            logger.info("Reminder sent to chat %d", chat_id)
        except Exception:
            logger.exception("Failed to send reminder to chat %d", chat_id)
            continue

        if reset_after:
            await clear_collection(db, chat_id, collection["message_id"], expected_members=members)


def _member_label(member: dict) -> str:
    """Prefer a real @username tag over the stored display name."""
    if member.get("username"):
        return f"@{member['username']}"
    return member.get("display_name") or str(member.get("user_id", "?"))


async def get_status_text(db, chat_id: int) -> str:
    collection = await get_active_collection(db, chat_id)
    if collection is None:
        return "Нет активного сбора в этом чате."

    members = await get_all_collection_members(db, chat_id)
    paid = [member for member in members if member["paid"]]
    unpaid = [member for member in members if not member["paid"]]

    lines = [
        "⚽ Текущий сбор",
        phrases.progress(len(paid), len(members)),
        f"Сбор открыт {phrases.duration(_age(collection, datetime.now(_MSK)))}",
        f"\nОтметились ({len(paid)})",
    ]
    for member in paid:
        lines.append(f"  ✅ {_member_label(member)}")

    lines.append(f"\nЖдём ({len(unpaid)})")
    for member in unpaid:
        lines.append(f"  ⏳ {_member_label(member)}")

    link = build_message_link(chat_id, collection["message_id"])
    if link:
        lines.append(f"\n📌 {link}")
    return "\n".join(lines)
