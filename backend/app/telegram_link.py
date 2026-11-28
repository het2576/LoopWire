"""Linking a Telegram chat to a dashboard account.

The dashboard issues a short-lived, single-use code and shows it as a QR code
and an "Open in Telegram" button, both pointing at
https://t.me/<bot>?start=<code>. Opening that link makes Telegram send
`/start <code>` to the bot, which redeems it: scan, tap Start, done. The same
code still works typed as `/connect <code>` (or pasted bare) as a fallback.
"""

import datetime as dt
import enum
import re
import secrets
import string
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ConnectionCode, User

CODE_TTL = dt.timedelta(minutes=15)
CODE_LENGTH = 8
# Telegram start payloads allow [A-Za-z0-9_-]{1,64}. Ambiguous glyphs
# (0/O, 1/I) are left out because the code is also shown for typing by hand.
CODE_ALPHABET = "".join(c for c in string.ascii_uppercase + string.digits if c not in "01IO")
_CODE_SHAPE = re.compile(rf"^[{CODE_ALPHABET}]{{{CODE_LENGTH}}}$")

# How long after linking a plain (non-link) message is read as the answer to
# the bot's "what are you into?" onboarding question.
ONBOARDING_WINDOW = dt.timedelta(minutes=30)


class LinkOutcome(enum.StrEnum):
    LINKED = "linked"
    RELINKED = "relinked"  # this chat moved over from another Loopwire account
    ALREADY_LINKED = "already_linked"
    UNKNOWN = "unknown"
    USED = "used"
    EXPIRED = "expired"


@dataclass
class LinkResult:
    outcome: LinkOutcome
    email: str | None = None
    has_profile: bool = False


def bot_username() -> str:
    return get_settings().telegram_bot_username.lstrip("@")


def deep_link(code: str) -> str:
    return f"https://t.me/{bot_username()}?start={code}"


def looks_like_code(text: str) -> bool:
    return bool(_CODE_SHAPE.match(normalize_code(text)))


def normalize_code(text: str) -> str:
    return text.strip().upper().replace("-", "").replace(" ", "")


def issue_code(db: Session, user: User) -> ConnectionCode:
    """One live code per user: a fresh QR invalidates the previous one, so an
    old screenshot or a code left on screen stops working."""
    db.query(ConnectionCode).filter(ConnectionCode.user_id == user.id, ConnectionCode.used_at.is_(None)).delete()
    row = ConnectionCode(code="".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH)), user_id=user.id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def redeem_code(db: Session, raw_code: str, chat_id: int, now: dt.datetime | None = None) -> LinkResult:
    now = now or dt.datetime.now(dt.UTC)
    row = db.query(ConnectionCode).filter(ConnectionCode.code == normalize_code(raw_code)).first()
    if row is None:
        return LinkResult(LinkOutcome.UNKNOWN)

    user = row.user
    if row.used_at is not None:
        # Re-opening the same QR/link from the chat it already linked is
        # harmless - Telegram resends /start <code> whenever the link is tapped.
        if user.telegram_chat_id == chat_id:
            return LinkResult(LinkOutcome.ALREADY_LINKED, user.email, bool(user.interest_profile_text))
        return LinkResult(LinkOutcome.USED)
    if now - row.created_at > CODE_TTL:
        return LinkResult(LinkOutcome.EXPIRED)

    outcome = LinkOutcome.LINKED
    previous = db.query(User).filter(User.telegram_chat_id == chat_id, User.id != user.id).first()
    if previous is not None:
        # A private chat belongs to one Telegram user, and the code proves they
        # control this dashboard account too, so moving the chat is safe.
        previous.telegram_chat_id = None
        previous.pending_recall_card_id = None
        db.flush()  # telegram_chat_id is unique
        outcome = LinkOutcome.RELINKED

    if user.telegram_chat_id != chat_id:
        user.pending_recall_card_id = None
    user.telegram_chat_id = chat_id
    row.used_at = now
    db.commit()
    return LinkResult(outcome, user.email, bool(user.interest_profile_text))


def unlink(db: Session, user: User) -> None:
    user.telegram_chat_id = None
    user.pending_recall_card_id = None
    db.query(ConnectionCode).filter(ConnectionCode.user_id == user.id, ConnectionCode.used_at.is_(None)).delete()
    db.commit()


def in_onboarding(db: Session, user: User, now: dt.datetime | None = None) -> bool:
    """True right after linking while the user still has no interest profile -
    the window in which the bot asked them what they care about."""
    if user.interest_profile_text:
        return False
    now = now or dt.datetime.now(dt.UTC)
    return (
        db.query(ConnectionCode)
        .filter(ConnectionCode.user_id == user.id, ConnectionCode.used_at >= now - ONBOARDING_WINDOW)
        .first()
        is not None
    )
