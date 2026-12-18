"""Telegram ingestion bot (Loopwire Phase 1; multi-tenant per prdv2.md Phase A).

Listens for any message containing a URL, classifies it, and stores a
`saved_items` row with status="pending" for the background worker to pick up.
Every command operates on the Telegram chat's *linked* Loopwire account -
chat_ids that aren't linked yet are prompted to sign up and connect.

Commands
--------
/start [code]   — welcome; with a code (sent automatically when the dashboard's
                  QR / t.me deep link is opened) it links this chat
/help           — full command reference
/connect <code> — manual fallback for linking (a bare pasted code works too)
/list [n]       — last n saved items (default 10, max 25)
/pending        — items still awaiting processing
/delete <id>    — remove a saved item by ID
/clear          — remove ALL pending items (requires confirmation)
/profile        — show interest profile
/setprofile     — update interest profile
/stats          — engagement stats by content type
/search <q>     — search saved items by title / URL keyword
/quiz           — active recall: answer a question about something you read

Reacting 👍 / 👎 to a link you sent (or to the bot's "Saved #N" reply) rates
that item, same as the dashboard buttons; taking the reaction back clears it.

Production runs this via webhook, embedded in the FastAPI app (app/main.py's
/telegram-webhook route calls build_application() from here and forwards
each update to it - no always-on process needed). For local dev without
ngrok, `main()` below still runs it in long-polling mode standalone:
    uv run python -m app.telegram_bot
"""

import asyncio
import datetime as dt
import logging
import re

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from telegram import (
    Bot,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReactionTypeEmoji,
    ReplyParameters,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    filters,
)

from app.config import get_settings
from app.db import SessionLocal
from app.engagement import clear_feedback, get_stats, log_event
from app.models import (
    EVENT_FEEDBACK_DOWN,
    EVENT_FEEDBACK_UP,
    ITEM_TYPE_ARTICLE,
    ITEM_TYPE_GITHUB,
    ITEM_TYPE_HN,
    ITEM_TYPE_PDF,
    ITEM_TYPE_REDDIT,
    ITEM_TYPE_UNSUPPORTED,
    ITEM_TYPE_YOUTUBE,
    MAX_SAVED_LINKS_PER_DAY,
    RECALL_ACTIVE,
    RECALL_RETIRED,
    STATUS_EXTRACTED,
    STATUS_EXTRACTION_FAILED,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_SUMMARIZATION_FAILED,
    STATUS_SUMMARIZED,
    VERDICT_CORRECT,
    VERDICT_PARTIAL,
    RecallCard,
    SavedItem,
    TelegramItemMessage,
    User,
)
from app.recall import apply_review, due_cards_query, grade_answer
from app.telegram_link import LinkOutcome, in_onboarding, looks_like_code, redeem_code
from app.timeutil import app_tz, local_day_start_utc
from app.url_utils import canonicalize_url, classify_url, find_first_url
from app.worker import run_process_pending_cycle

logger = logging.getLogger("loopwire.telegram_bot")

_processing_user_ids: set[int] = set()
# Strong refs: asyncio only keeps weak references to tasks, so a fire-and-forget
# create_task() can be garbage-collected mid-run.
_background_tasks: set[asyncio.Task] = set()


def spawn_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def _process_user_queue(user_id: int) -> None:
    """Start a best-effort pass after a link arrives; scheduled runs remain
    the durable fallback if Render restarts while a pass is underway."""
    if user_id in _processing_user_ids:
        return
    _processing_user_ids.add(user_id)
    try:
        await asyncio.to_thread(run_process_pending_cycle, user_id=user_id)
    except Exception:
        logger.exception("Automatic processing failed for user %s", user_id)
    finally:
        _processing_user_ids.discard(user_id)

# ── Status display ────────────────────────────────────────────────────────────

STATUS_EMOJI = {
    STATUS_PENDING: "⏳",
    STATUS_EXTRACTED: "📄",
    STATUS_EXTRACTION_FAILED: "⚠️",
    STATUS_SUMMARIZATION_FAILED: "⚠️",
    STATUS_SUMMARIZED: "✅",
    STATUS_SENT: "📬",
}

STATUS_LABEL = {
    STATUS_PENDING: "queued",
    STATUS_EXTRACTED: "extracted",
    STATUS_EXTRACTION_FAILED: "failed",
    STATUS_SUMMARIZATION_FAILED: "failed",
    STATUS_SUMMARIZED: "ready",
    STATUS_SENT: "sent",
}

TYPE_EMOJI = {
    ITEM_TYPE_ARTICLE: "📰",
    ITEM_TYPE_YOUTUBE: "🎥",
    ITEM_TYPE_REDDIT: "🟠",
    ITEM_TYPE_GITHUB: "🐙",
    ITEM_TYPE_HN: "🔶",
    ITEM_TYPE_PDF: "📄",
    ITEM_TYPE_UNSUPPORTED: "🔗",
}

TYPE_LABEL = {
    ITEM_TYPE_ARTICLE: "Article",
    ITEM_TYPE_YOUTUBE: "YouTube",
    ITEM_TYPE_REDDIT: "Reddit",
    ITEM_TYPE_GITHUB: "GitHub",
    ITEM_TYPE_HN: "Hacker News",
    ITEM_TYPE_PDF: "PDF",
    ITEM_TYPE_UNSUPPORTED: "Raw link",
}

NOT_LINKED_TEXT = (
    "🔒 This Telegram chat isn't connected to a Loopwire account yet\\.\n\n"
    "Sign in on the dashboard with Google and scan the QR code — or tap "
    "*Open in Telegram* if you're on your phone\\. You can also paste the "
    "8\\-character code here\\."
)

# Shown in the commands menu (the "/" button) - set once at startup.
BOT_COMMANDS = [
    BotCommand("list", "Your latest saved links"),
    BotCommand("pending", "Links still being read"),
    BotCommand("quiz", "A recall question on something you read"),
    BotCommand("search", "Search your saved links"),
    BotCommand("profile", "What Loopwire tunes your summaries to"),
    BotCommand("setprofile", "Change your interests"),
    BotCommand("stats", "What you engage with, by source"),
    BotCommand("help", "Everything I can do"),
]
# The empty-chat intro people see right after scanning the QR code, above
# Telegram's Start button.
BOT_DESCRIPTION = (
    "Loopwire turns the links you save into a short, personal reading dispatch.\n\n"
    "Send any article, YouTube video, GitHub repo, Reddit or HN thread. I read it, "
    "summarize it grounded in the source, rank it by what you actually engage with, "
    "and quiz you later so the key ideas stick.\n\n"
    "Connect from the dashboard by scanning its QR code."
)
BOT_SHORT_DESCRIPTION = "Save links here - get a ranked, summarized reading dispatch."

# ── Helpers ───────────────────────────────────────────────────────────────────


def _escape(text: str) -> str:
    """Escape MarkdownV2 special characters."""
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", text)


async def configure_bot(bot: Bot) -> None:
    """Commands menu and intro text. Idempotent; failures only cost polish."""
    for call in (
        lambda: bot.set_my_commands(BOT_COMMANDS),
        lambda: bot.set_my_description(BOT_DESCRIPTION),
        lambda: bot.set_my_short_description(BOT_SHORT_DESCRIPTION),
    ):
        try:
            await call()
        except Exception:
            logger.warning("Bot profile setup call failed", exc_info=True)


def _dashboard_button(label: str = "📬 Open my dashboard", path: str = "") -> InlineKeyboardMarkup | None:
    # Telegram rejects non-public button URLs (http://localhost), which would
    # fail the whole reply - so local dev simply gets no button.
    base = get_settings().dashboard_base_url.rstrip("/")
    if not base.startswith("https://"):
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, url=f"{base}{path}")]])


def _first_name(update: Update) -> str:
    return getattr(update.effective_user, "first_name", None) or "there"


def _resolve_user(db: Session, chat_id: int | None) -> User | None:
    if chat_id is None:
        return None
    return db.query(User).filter(User.telegram_chat_id == chat_id).first()


# Reactions that count as a rating. Anything else (🤔, 😁, custom emoji, paid
# stars) is ignored rather than guessed at.
POSITIVE_REACTIONS = frozenset(
    {"👍", "❤", "❤️", "❤‍🔥", "🔥", "🥰", "😍", "🤩", "👏", "💯", "⚡", "🏆", "👌", "🙏", "🎉", "🤯", "🆒", "🤝", "😎",
     "💘", "🫡", "🍾"}
)
NEGATIVE_REACTIONS = frozenset({"👎", "💩", "🤮", "🥱", "😴", "🤡", "💔"})


def reaction_vote(reactions) -> str | None:
    """'up', 'down' or None for a message's set of reactions. A thumbs-down
    wins over anything positive set alongside it."""
    emojis = {r.emoji for r in reactions or () if isinstance(r, ReactionTypeEmoji)}
    if emojis & NEGATIVE_REACTIONS:
        return "down"
    if emojis & POSITIVE_REACTIONS:
        return "up"
    return None


def _remember_messages(chat_id: int | None, item_id: int, *messages) -> None:
    """Records which messages are about this item, so a later reaction on any
    of them can find it. Never raises: the link is already saved and the user
    already has their reply, and an exception here would make on_error tell
    them it was NOT saved."""
    ids = {m.message_id for m in messages if isinstance(getattr(m, "message_id", None), int)}
    if chat_id is None or not ids:
        return
    try:
        with SessionLocal() as db:
            db.execute(
                pg_insert(TelegramItemMessage)
                .values([{"chat_id": chat_id, "message_id": mid, "item_id": item_id} for mid in sorted(ids)])
                .on_conflict_do_nothing()
            )
            db.commit()
    except Exception:
        logger.exception("Couldn't record message ids for item #%s", item_id)


def _format_item_line(item: SavedItem, show_summary: bool = False) -> str:
    """Return a single formatted line (or block) for an item."""
    # item.status tracks processing state (pending/extracted/summarized/
    # extraction_failed) and is never itself set to STATUS_SENT - whether an
    # item has actually gone out is tracked separately via loopwire_send_id.
    # Combine both here so "sent" displays correctly instead of showing
    # "ready" forever after delivery.
    display_status = STATUS_SENT if item.loopwire_send_id else item.status
    status_e = STATUS_EMOJI.get(display_status, "•")
    status_l = STATUS_LABEL.get(display_status, display_status)
    type_e = TYPE_EMOJI.get(item.type, "•")
    title = (item.title or item.url)[:60]
    if len(item.title or item.url) > 60:
        title += "…"

    read_time = f" · {item.estimated_read_time_minutes}m read" if item.estimated_read_time_minutes else ""
    line = f"{status_e} {type_e} *\\#{item.id}* {_escape(title)}{_escape(read_time)} — _{_escape(status_l)}_"

    if show_summary and item.summary:
        snippet = item.summary[:120]
        ellipsis = "…" if len(item.summary) > 120 else ""
        line += f"\n    _{_escape(snippet)}{ellipsis}_"

    return line


# ── Command handlers ──────────────────────────────────────────────────────────


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Opening the dashboard's QR / t.me?start=<code> link sends "/start <code>".
    if context.args:
        await _link_chat(update, context.args[0])
        return

    chat_id = update.effective_chat.id if update.effective_chat else None
    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        email = user.email if user else None

    if email is None:
        await update.effective_message.reply_text(
            f"👋 *Hi {_escape(_first_name(update))}, I'm Loopwire\\.*\n\n"
            "Send me the links you mean to read later and I'll turn them into a short, "
            "personal dispatch — summaries grounded in the source, ranked by what you "
            "actually engage with\\.\n\n"
            "*To get started:* sign in on the dashboard with Google and scan the QR "
            "code it shows you\\. That links this chat to your account in one tap\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_dashboard_button("🔐 Sign in to Loopwire"),
        )
        return

    await update.effective_message.reply_text(
        f"👋 *Welcome back\\!* This chat saves to `{_escape(email)}`\\.\n\n"
        "Send me any link to queue it for your next dispatch, or try:\n"
        "/list — your latest saves\n"
        "/quiz — a recall question on something you read\n"
        "/help — everything I can do",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=_dashboard_button(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "📡 *Loopwire Bot — Command Reference*\n\n"
        "*Account*\n"
        "Scan the QR code on the dashboard to link this chat — or "
        "/connect \\<code\\> if you'd rather type it\\.\n\n"
        "*Bookmarks*\n"
        "/list \\[n\\] — last n items \\(default 10, max 25\\)\n"
        "/pending — items waiting to be processed\n"
        "/delete \\<id\\> — remove an item by ID\n"
        "/clear — remove all pending items\n"
        "/search \\<query\\> — search by title or URL\n\n"
        "*Profile*\n"
        "/profile — show current interest profile\n"
        "/setprofile \\<text\\> — update your interests\n\n"
        "*Rating*\n"
        "React 👍 or 👎 to a link you sent me \\(or to my *Saved* reply\\) to rate it\\. "
        "Take the reaction back to clear it\\.\n\n"
        "*Recall*\n"
        "/quiz — get a question about something you read; just reply with your answer\n\n"
        "*Stats*\n"
        "/stats — engagement breakdown by content type\n\n"
        "*Ingestion*\n"
        "Once connected, just paste or forward any URL — I'll classify and "
        "queue it automatically \\(up to "
        f"{MAX_SAVED_LINKS_PER_DAY} per day\\)\\.\n"
        "You can add a note after the link and it'll be saved as context\\."
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2)


async def connect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.effective_message.reply_text(
            "Usage: `/connect <code>` — or just scan the QR code on the dashboard\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return
    await _link_chat(update, context.args[0])


_LINK_FAILURE_TEXT = {
    LinkOutcome.UNKNOWN: "❌ I don't recognise that code\\. Refresh the dashboard for a new QR code and scan it again\\.",
    LinkOutcome.USED: "❌ That code was already used\\. Refresh the dashboard for a new QR code\\.",
    LinkOutcome.EXPIRED: "⌛ That code expired \\(they last 15 minutes\\)\\. The dashboard shows a fresh one — scan it again\\.",
}


async def _link_chat(update: Update, code: str) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if chat_id is None:
        return
    with SessionLocal() as db:
        result = redeem_code(db, code, chat_id)

    message = update.effective_message
    if result.outcome in _LINK_FAILURE_TEXT:
        await message.reply_text(
            _LINK_FAILURE_TEXT[result.outcome],
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_dashboard_button("🔄 Get a new code", "/settings"),
        )
        return

    if result.outcome == LinkOutcome.ALREADY_LINKED:
        await message.reply_text(
            f"✅ Already connected to `{_escape(result.email)}` — send me a link anytime\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    moved = (
        "\\(It was linked to a different Loopwire account before — it's moved over\\.\\)\n\n"
        if result.outcome == LinkOutcome.RELINKED
        else ""
    )
    await message.reply_text(
        f"✅ *You're connected, {_escape(_first_name(update))}\\!*\n"
        f"This chat now saves to `{_escape(result.email)}`\\. {moved}\n"
        "*How it works*\n"
        "1\\. Send or forward any link — article, YouTube, GitHub, Reddit, HN or PDF\\. "
        "Add a note after it if you like\\.\n"
        "2\\. I read it and write a summary grounded in the source\\.\n"
        "3\\. Your dispatch ranks everything by what you actually open and 👍\\.\n"
        "4\\. /quiz brings the key ideas back so they stick\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=_dashboard_button(),
    )
    if not result.has_profile:
        await message.reply_text(
            "One question before your first link: *what do you want to get better at?*\n\n"
            "Reply in a sentence — e\\.g\\. _“backend engineer learning LLM tooling and "
            "distributed systems”_ — and I'll tune every summary to it\\. "
            "Or just send a link to skip\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )


async def _save_onboarding_profile(message, chat_id: int, text: str) -> None:
    if len(text.split()) < 3:
        await message.reply_text(
            "Tell me a little more — a sentence about what you're working on or curious "
            "about works best. Or send a link to skip."
        )
        return
    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            return
        user.interest_profile_text = text[:1000]
        user.interest_profile_embedding = None
        db.commit()
    await message.reply_text(
        f"📌 *Got it\\.* I'll tune your summaries and ranking to:\n_{_escape(text[:300])}_\n\n"
        "Change it anytime with /setprofile or on the dashboard\\. "
        "Now send me your first link 👇",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    text = message.text or message.caption or ""
    url = find_first_url(text)
    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            linking = not url and looks_like_code(text)
        else:
            linking = False
            onboarding = not url and not user.pending_recall_card_id and in_onboarding(db, user)
    if user is None:
        if linking:  # the code typed or pasted without /connect
            await _link_chat(update, text)
        else:
            await message.reply_text(
                NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=_dashboard_button("🔐 Sign in to Loopwire")
            )
        return
    if onboarding:
        await _save_onboarding_profile(message, chat_id, text.strip())
        return

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            return
        if not url and user.pending_recall_card_id:
            card_id = user.pending_recall_card_id
            user_id = user.id
        else:
            card_id = None
        if not url and card_id is None:
            await message.reply_text(
                "No link detected. Paste or forward a URL and I'll queue it for your next dispatch. "
                "Use /help to see available commands."
            )
            return

    if card_id is not None:
        await _grade_reply(message, user_id, card_id, text)
        return

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            return
        canonical = canonicalize_url(url)
        existing = (
            db.query(SavedItem).filter(SavedItem.user_id == user.id, SavedItem.canonical_url == canonical).first()
        )
        if existing is not None:
            existing_id = existing.id
            reply = await message.reply_text(
                f"🔁 Already saved as *\\#{existing.id}* — {_escape((existing.title or existing.url)[:60])}\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            _remember_messages(chat_id, existing_id, message, reply)
            return

        today_start = local_day_start_utc()
        saved_today = (
            db.query(SavedItem)
            .filter(SavedItem.user_id == user.id, SavedItem.added_at >= today_start)
            .count()
        )
        if saved_today >= MAX_SAVED_LINKS_PER_DAY:
            await message.reply_text(
                f"⚠️ You've hit today's limit of {MAX_SAVED_LINKS_PER_DAY} saved links\\. "
                "Try again tomorrow — this keeps shared API quota fair across everyone using Loopwire\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return

        item_type = classify_url(url)
        is_unsupported = item_type == ITEM_TYPE_UNSUPPORTED

        # Save any context text (the note/comment accompanying the link)
        raw = text.strip()

        item = SavedItem(
            user_id=user.id,
            url=url,
            canonical_url=canonical,
            type=item_type,
            status=STATUS_EXTRACTION_FAILED if is_unsupported else STATUS_PENDING,
            extraction_error=(
                "unsupported_source: no extractor available for this domain" if is_unsupported else None
            ),
            raw_message_text=raw,
            telegram_user_id=update.effective_user.id if update.effective_user else None,
            telegram_chat_id=chat_id,
        )
        db.add(item)
        db.commit()
        # Read ids while the session is open: commit() expires every instance,
        # and touching `user.id` after the session closed raised
        # DetachedInstanceError *after* the "Saved" reply - which fired
        # on_error and told the user their (saved) link was NOT saved.
        item_id, owner_id = item.id, user.id

    type_e = TYPE_EMOJI.get(item_type, "🔗")
    type_l = TYPE_LABEL.get(item_type, "Link")
    short_url = url[:50] + ("…" if len(url) > 50 else "")

    if is_unsupported:
        reply = await message.reply_text(
            f"{type_e} *Saved \\#{item_id}* — Raw link\n"
            f"`{_escape(short_url)}`\n\n"
            "⚠️ This source \\(e\\.g\\. social media\\) can't be extracted, "
            "but the link will appear in your next dispatch\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        _remember_messages(chat_id, item_id, message, reply)
    else:
        reply = await message.reply_text(
            f"{type_e} *Saved \\#{item_id}* — {_escape(type_l)}\n"
            f"`{_escape(short_url)}`\n\n"
            "✅ Queued for extraction and summarization\\. "
            "Use /list to check status\\.\n"
            "React 👍 or 👎 to this message any time to rate it\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        _remember_messages(chat_id, item_id, message, reply)
        spawn_background(_process_user_queue(owner_id))


async def list_items(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None

    # Optional count argument: /list 5
    limit = 10
    if context.args:
        try:
            limit = max(1, min(25, int(context.args[0])))
        except ValueError:
            pass

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return

        items = (
            db.query(SavedItem)
            .filter(SavedItem.user_id == user.id)
            .order_by(SavedItem.added_at.desc())
            .limit(limit)
            .all()
        )

    if not items:
        await update.effective_message.reply_text(
            "📭 No saved items yet\\. Paste or forward a URL to get started\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    lines = [f"📋 *Last {len(items)} saved item{'s' if len(items) != 1 else ''}:*\n"]
    for item in items:
        lines.append(_format_item_line(item, show_summary=True))

    lines.append("\n_/delete \\<id\\> to remove · /pending for queued items_")
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


async def pending_items(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return

        items = (
            db.query(SavedItem)
            .filter(SavedItem.user_id == user.id)
            .filter(SavedItem.status.in_([STATUS_PENDING, STATUS_EXTRACTED]))
            .order_by(SavedItem.added_at.desc())
            .limit(25)
            .all()
        )

    if not items:
        await update.effective_message.reply_text(
            "✨ No items pending — everything has been processed\\!",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    lines = [f"⏳ *{len(items)} item{'s' if len(items) != 1 else ''} in queue:*\n"]
    for item in items:
        lines.append(_format_item_line(item))

    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


async def delete_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.effective_message.reply_text(
            "Usage: /delete \\<id\\>  \\(get the ID from /list\\)",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    try:
        item_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("Please provide a numeric item ID\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return

    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return

        item = db.query(SavedItem).filter(SavedItem.id == item_id, SavedItem.user_id == user.id).first()

        if item is None:
            await update.effective_message.reply_text(
                f"Item \\#{item_id} not found\\.", parse_mode=ParseMode.MARKDOWN_V2
            )
            return

        title = item.title or item.url[:40]
        db.delete(item)
        db.commit()

    await update.effective_message.reply_text(
        f"🗑️ Deleted \\#{item_id} — {_escape(title)}",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def clear_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None

    # Require confirmation word: /clear confirm
    if not context.args or context.args[0].lower() != "confirm":
        await update.effective_message.reply_text(
            "⚠️ This will delete all your *pending* items\\.\n\n"
            "Type /clear confirm to proceed\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return

        query = db.query(SavedItem).filter(SavedItem.user_id == user.id, SavedItem.status == STATUS_PENDING)
        count = query.count()
        query.delete()
        db.commit()

    await update.effective_message.reply_text(
        f"🗑️ Cleared {count} pending item{'s' if count != 1 else ''}\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def search_items(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.effective_message.reply_text("Usage: /search \\<keyword\\>", parse_mode=ParseMode.MARKDOWN_V2)
        return

    query_str = "%" + " ".join(context.args).lower() + "%"
    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return

        items = (
            db.query(SavedItem)
            .filter(SavedItem.user_id == user.id)
            .filter(SavedItem.title.ilike(query_str) | SavedItem.url.ilike(query_str))
            .order_by(SavedItem.added_at.desc())
            .limit(10)
            .all()
        )

    if not items:
        await update.effective_message.reply_text(
            f"🔍 No items matched *{_escape(' '.join(context.args))}*\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    lines = [f"🔍 *{len(items)} result{'s' if len(items) != 1 else ''}:*\n"]
    for item in items:
        lines.append(_format_item_line(item, show_summary=True))

    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


async def show_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return
        profile_text = user.interest_profile_text

    if not profile_text:
        await update.effective_message.reply_text(
            "No interest profile set yet\\.\n\n"
            "Use /setprofile \\<text\\> to tell Loopwire what you care about — "
            "this shapes how content is summarized and scored\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    await update.effective_message.reply_text(
        f"📌 *Your interest profile:*\n\n{_escape(profile_text)}\n\n"
        "_Use /setprofile \\<text\\> to update it\\._",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def set_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    new_text = " ".join(context.args).strip()
    if not new_text:
        await update.effective_message.reply_text(
            "Usage: /setprofile \\<your interests as a short paragraph\\>\n\n"
            "Example: `/setprofile I'm a product designer interested in AI, typography, "
            "indie business models, and developer tools\\.`",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return

        user.interest_profile_text = new_text
        user.interest_profile_embedding = None
        db.commit()

    await update.effective_message.reply_text(
        "✅ *Interest profile updated\\!*\n\n"
        "New summaries will reflect your stated interests\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def show_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return
        stats = get_stats(db, user.id)

    if not stats:
        await update.effective_message.reply_text(
            "📊 No engagement data yet — stats appear once items have been sent\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    lines = ["📊 *Engagement by content type:*\n"]
    for content_type, bucket in stats.items():
        rate = bucket["engagement_rate"]
        bar = "█" * round(rate * 10) + "░" * (10 - round(rate * 10))
        lines.append(
            f"*{_escape(content_type.title())}*\n"
            f"  Sent: {bucket['total_sent']} · Clicked: {bucket['clicked_source']} · "
            f"👍 {bucket['feedback_up']} · 👎 {bucket['feedback_down']} · Skipped: {bucket['skipped']}\n"
            f"  `{bar}` {rate:.0%}"
        )

    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


# ── Active recall ─────────────────────────────────────────────────────────────

VERDICT_EMOJI = {VERDICT_CORRECT: "✅", VERDICT_PARTIAL: "🟡"}


async def quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            await update.effective_message.reply_text(NOT_LINKED_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
            return
        q = due_cards_query(db, user.id)
        card = q.first()
        if card is None:
            upcoming = (
                db.query(RecallCard)
                .filter(RecallCard.user_id == user.id, RecallCard.state == RECALL_ACTIVE)
                .order_by(RecallCard.due_at.asc())
                .first()
            )
            user.pending_recall_card_id = None
            db.commit()
            if upcoming and upcoming.due_at:
                when = upcoming.due_at.astimezone(app_tz()).strftime("%b %d")
                msg = f"🧠 Nothing due right now — next question on {when}."
            else:
                msg = (
                    "🧠 No recall questions yet. Questions unlock a day after you open "
                    "or 👍 an item from your dispatch."
                )
            await update.effective_message.reply_text(msg)
            return
        remaining = q.count()
        user.pending_recall_card_id = card.id
        source = (card.item.title or card.item.url)[:80]
        question = card.question
        db.commit()

    await update.effective_message.reply_text(
        f"🧠 *Recall* \\({remaining} due\\)\n\n{_escape(question)}\n\n"
        f"_from “{_escape(source)}” — reply with your answer, or “idk”_",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def _grade_reply(message, user_id: int, card_id: int, answer: str) -> None:
    with SessionLocal() as db:
        card = db.query(RecallCard).filter(RecallCard.id == card_id, RecallCard.user_id == user_id).first()
        if card is None:
            return
        question, reference, evidence = card.question, card.answer, card.evidence_quote

    # LLM call off the event loop - it takes seconds and would otherwise stall
    # every other webhook update being processed.
    try:
        result = await asyncio.to_thread(grade_answer, question, reference, evidence, answer)
    except Exception:
        logger.exception("Recall grading failed for card %s", card_id)
        await message.reply_text("⚠️ Couldn't grade that right now — try /quiz again in a bit.")
        return

    with SessionLocal() as db:
        card = db.get(RecallCard, card_id)
        user = db.get(User, user_id)
        if card is None or user is None:
            return
        apply_review(db, card, result.verdict, user_answer=answer, feedback=result.feedback, grader="llm")
        user.pending_recall_card_id = None
        remaining = due_cards_query(db, user_id).count()
        retired = card.state == RECALL_RETIRED
        next_due = card.due_at
        db.commit()

    emoji = VERDICT_EMOJI.get(result.verdict, "❌")
    lines = [f"{emoji} {result.feedback}", "", f"Answer: {reference}"]
    if retired:
        lines.append("\n🎓 You've got this one for good — retired.")
    elif next_due:
        lines.append(f"\nNext review in {max(1, (next_due - dt.datetime.now(dt.UTC)).days)} day(s).")
    if remaining:
        lines.append(f"/quiz for the next one ({remaining} due).")
    await message.reply_text("\n".join(lines))


# ── Application setup ─────────────────────────────────────────────────────────


REACTION_UNMATCHED_TEXT = (
    "I can't tell which saved link that message is about. React 👍 or 👎 to a link "
    "you sent me, or to my \"Saved #…\" reply, or rate it on the dashboard."
)


async def handle_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """👍 / 👎 reactions on a link message (or the bot's "Saved #N" reply)
    are the same feedback as the dashboard buttons; removing the reaction
    clears it. Each change gets a short confirmation, so a reaction never
    disappears into silence."""
    reaction = update.message_reaction
    if reaction is None:  # anonymous reaction counts (channels) carry no user
        return
    vote = reaction_vote(reaction.new_reaction)
    if vote == reaction_vote(reaction.old_reaction):
        return  # e.g. 🤔 → 😁: nothing rating-related changed
    chat_id = reaction.chat.id

    with SessionLocal() as db:
        user = _resolve_user(db, chat_id)
        if user is None:
            return
        ref = db.get(TelegramItemMessage, (chat_id, reaction.message_id))
        item = db.get(SavedItem, ref.item_id) if ref is not None else None
        if item is None or item.user_id != user.id:
            text = REACTION_UNMATCHED_TEXT if vote is not None else None
        else:
            title = (item.title or item.url)[:60]
            if vote is None:
                text = f"↩️ Rating removed for “{title}”." if clear_feedback(db, item.id) else None
            else:
                log_event(db, user.id, item.id, EVENT_FEEDBACK_UP if vote == "up" else EVENT_FEEDBACK_DOWN)
                text = (
                    f"👍 Got it, more like “{title}” in your dispatch."
                    if vote == "up"
                    else f"👎 Got it, less like “{title}”."
                )

    if text:
        await context.bot.send_message(
            chat_id,
            text,
            reply_parameters=ReplyParameters(message_id=reaction.message_id, allow_sending_without_reply=True),
            disable_notification=True,
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch-all so a broken dependency never leaves the user staring at silence.

    Every handler below opens a DB session as its first action (_resolve_user),
    so if Postgres is unreachable - a paused Supabase free-tier project is the
    usual cause - the handler raises before it ever calls reply_text. With no
    error handler registered, python-telegram-bot just logs the exception and
    the webhook still returns 200, so Telegram is satisfied and the person
    forwarding links sees nothing at all. That failure mode is indistinguishable
    from "the bot is dead", which makes it needlessly hard to diagnose.

    Replying here turns a silent outage into a visible one. The message stays
    deliberately vague - the real traceback goes to the logs, not to the chat.
    """
    logger.exception("Unhandled error while processing update: %s", update, exc_info=context.error)

    message = getattr(update, "effective_message", None)
    if message is None:
        return
    try:
        await message.reply_text(
            "⚠️ Something broke on my end and I couldn't handle that. "
            "Your link was NOT saved - please send it again in a few minutes. "
            "If this keeps happening the backend or its database is likely down."
        )
    except Exception:
        # The reply itself can fail (bot blocked, chat deleted, Telegram down).
        # Never let the error handler raise - that would mask the original error.
        logger.exception("Failed to deliver the error notice to the user")


def build_application() -> Application:
    settings = get_settings()
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set - see SETUP.md")

    # post_init only runs under run_polling (local dev, main() below); the
    # webhook app calls configure_bot itself from the FastAPI lifespan.
    application = (
        Application.builder().token(settings.telegram_bot_token).post_init(lambda app: configure_bot(app.bot)).build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("connect", connect))
    application.add_handler(CommandHandler("list", list_items))
    application.add_handler(CommandHandler("pending", pending_items))
    application.add_handler(CommandHandler("delete", delete_item))
    application.add_handler(CommandHandler("clear", clear_pending))
    application.add_handler(CommandHandler("search", search_items))
    application.add_handler(CommandHandler("profile", show_profile))
    application.add_handler(CommandHandler("setprofile", set_profile))
    application.add_handler(CommandHandler("stats", show_stats))
    application.add_handler(CommandHandler("quiz", quiz))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    application.add_handler(MessageReactionHandler(handle_reaction))
    application.add_error_handler(on_error)
    return application


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    """Standalone long-polling mode - local development only. Production runs
    the bot inside the FastAPI app via a webhook instead (see app/main.py's
    /telegram-webhook route and lifespan). Telegram rejects having both a
    webhook and getUpdates polling active on the same bot token at once, so
    make sure no webhook is registered before using this (call deleteWebhook,
    or just don't set BACKEND_BASE_URL to an https URL while this is running)."""
    application = build_application()
    logger.info("Starting Loopwire Telegram bot (polling, local dev only)...")
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,  # discard messages queued while bot was offline
        poll_interval=2.0,  # 2s between polls (default is 0s — too aggressive)
    )


if __name__ == "__main__":
    main()
