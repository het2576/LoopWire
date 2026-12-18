"""Telegram handlers driven with minimal fake Update objects."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import ReactionTypeEmoji

from app import models, telegram_bot
from app.recall import GradeResult

_message_ids = iter(range(1000, 10_000))


def _update(chat_id: int, text: str):
    reply = SimpleNamespace(message_id=next(_message_ids))
    message = SimpleNamespace(text=text, caption=None, message_id=next(_message_ids),
                              reply_text=AsyncMock(return_value=reply))
    return SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=chat_id),
                           effective_user=SimpleNamespace(id=chat_id)), message


@pytest.fixture(autouse=True)
def _no_background_processing(monkeypatch):
    monkeypatch.setattr(telegram_bot, "_process_user_queue", AsyncMock())


async def test_unlinked_chat_is_prompted(db):
    update, message = _update(999, "https://example.com/a")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    assert "isn't connected" in message.reply_text.call_args.args[0]
    assert db.query(models.SavedItem).count() == 0


async def test_duplicate_link_is_not_saved_twice(db, make_user):
    make_user(chat_id=111)
    u1, _ = _update(111, "look https://example.com/post?utm_source=x")
    await telegram_bot.handle_message(u1, SimpleNamespace(args=[]))
    u2, m2 = _update(111, "again https://www.example.com/post/")
    await telegram_bot.handle_message(u2, SimpleNamespace(args=[]))
    assert db.query(models.SavedItem).count() == 1
    assert "Already saved" in m2.reply_text.call_args.args[0]


async def test_unsupported_link_saved_as_failed(db, make_user):
    make_user(chat_id=112)
    update, _ = _update(112, "https://x.com/someone/status/1")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    item = db.query(models.SavedItem).one()
    assert item.type == "unsupported" and item.status == models.STATUS_EXTRACTION_FAILED


async def test_quiz_then_answer_is_graded_and_scheduled(db, make_user, make_item, monkeypatch):
    user = make_user(chat_id=113)
    item = make_item(user, title="Deep Work")
    card = models.RecallCard(user_id=user.id, item_id=item.id, question="Why plateau?", answer="Comfort",
                             evidence_quote="q", state="active",
                             due_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))
    db.add(card)
    db.commit()

    update, message = _update(113, "/quiz")
    await telegram_bot.quiz(update, SimpleNamespace(args=[]))
    assert "Why plateau" in message.reply_text.call_args.args[0]

    monkeypatch.setattr(telegram_bot, "grade_answer",
                        lambda *a: GradeResult(verdict="correct", feedback="Nailed it."))
    update, message = _update(113, "because they stay comfortable")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    reply = message.reply_text.call_args.args[0]
    assert "Nailed it." in reply and "Answer: Comfort" in reply
    db.expire_all()
    card = db.get(models.RecallCard, card.id)
    assert card.box == 1 and card.reviews == 1
    assert db.get(models.User, user.id).pending_recall_card_id is None
    assert db.query(models.SavedItem).count() == 1  # the answer was not treated as a link


async def test_quiz_with_nothing_due(db, make_user):
    make_user(chat_id=114)
    update, message = _update(114, "/quiz")
    await telegram_bot.quiz(update, SimpleNamespace(args=[]))
    assert "No recall questions yet" in message.reply_text.call_args.args[0]


# ── Linking: QR deep link (/start <code>), bare code, onboarding ─────────────


def _issue(db, user, minutes_ago: int = 0):
    from app.telegram_link import issue_code

    row = issue_code(db, user)
    if minutes_ago:
        row.created_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes_ago)
        db.commit()
    return row.code


def _replies(message) -> list[str]:
    return [c.args[0] for c in message.reply_text.call_args_list]


async def test_qr_deep_link_links_chat_and_starts_onboarding(db, make_user):
    user = make_user(email="het@example.com")
    code = _issue(db, user)

    update, message = _update(201, f"/start {code}")
    await telegram_bot.start(update, SimpleNamespace(args=[code]))

    welcome, question = _replies(message)
    assert "You're connected" in welcome and "het@example\\.com" in welcome
    assert "what do you want to get better at" in question
    button = message.reply_text.call_args_list[0].kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.url == "https://app.test"
    db.expire_all()
    assert db.get(models.User, user.id).telegram_chat_id == 201

    # Telegram resends /start <code> whenever the link is reopened - harmless.
    update, message = _update(201, f"/start {code}")
    await telegram_bot.start(update, SimpleNamespace(args=[code]))
    assert "Already connected" in _replies(message)[0]

    # ...but the same code can't link anyone else's chat.
    update, message = _update(202, f"/start {code}")
    await telegram_bot.start(update, SimpleNamespace(args=[code]))
    assert "already used" in _replies(message)[0]
    assert db.query(models.User).filter(models.User.telegram_chat_id == 202).count() == 0


async def test_onboarding_reply_becomes_the_interest_profile(db, make_user):
    user = make_user()
    code = _issue(db, user)
    await telegram_bot.start(_update(203, "")[0], SimpleNamespace(args=[code]))

    update, message = _update(203, "rust")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    assert "Tell me a little more" in _replies(message)[0]

    update, message = _update(203, "Backend engineer learning LLM tooling and distributed systems")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    assert "Got it" in _replies(message)[0]
    db.expire_all()
    assert db.get(models.User, user.id).interest_profile_text.startswith("Backend engineer")

    # Profile set: chatter is no longer captured, and nothing was saved as a link.
    update, message = _update(203, "thanks a lot friend")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    assert "No link detected" in _replies(message)[0]
    assert db.query(models.SavedItem).count() == 0


async def test_onboarding_question_skipped_when_profile_exists(db, make_user):
    user = make_user(profile="Distributed systems")
    code = _issue(db, user)
    update, message = _update(204, "")
    await telegram_bot.start(update, SimpleNamespace(args=[code]))
    assert len(_replies(message)) == 1


async def test_plain_text_long_after_linking_is_not_a_profile(db, make_user):
    user = make_user(chat_id=205)
    db.add(models.ConnectionCode(code="ZZZZ2222", user_id=user.id,
                                 used_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)))
    db.commit()
    update, message = _update(205, "hello there my friend")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    assert "No link detected" in _replies(message)[0]
    db.expire_all()
    assert db.get(models.User, user.id).interest_profile_text is None


async def test_expired_and_unknown_codes(db, make_user):
    user = make_user()
    code = _issue(db, user, minutes_ago=16)
    update, message = _update(206, "")
    await telegram_bot.start(update, SimpleNamespace(args=[code]))
    assert "expired" in _replies(message)[0]

    update, message = _update(206, "")
    await telegram_bot.connect(update, SimpleNamespace(args=["NOPE2345"]))
    assert "don't recognise" in _replies(message)[0]
    db.expire_all()
    assert db.get(models.User, user.id).telegram_chat_id is None


async def test_pasting_the_bare_code_links_the_chat(db, make_user):
    user = make_user()
    code = _issue(db, user)
    update, message = _update(207, f"  {code.lower()} ")
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    assert "You're connected" in _replies(message)[0]
    db.expire_all()
    assert db.get(models.User, user.id).telegram_chat_id == 207


async def test_scanning_another_accounts_qr_moves_the_chat(db, make_user):
    old = make_user(chat_id=208)
    new = make_user()
    update, message = _update(208, "")
    await telegram_bot.start(update, SimpleNamespace(args=[_issue(db, new)]))
    assert "moved over" in _replies(message)[0]
    db.expire_all()
    assert db.get(models.User, old.id).telegram_chat_id is None
    assert db.get(models.User, new.id).telegram_chat_id == 208


async def test_start_without_code_points_unlinked_chats_to_sign_in(db):
    update, message = _update(209, "/start")
    await telegram_bot.start(update, SimpleNamespace(args=[]))
    assert "scan the QR" in _replies(message)[0]
    assert message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].url == "https://app.test"


# ── 👍 / 👎 reactions ──────────────────────────────────────────────────────


def _reaction(chat_id: int, message_id: int, old: list[str], new: list[str]):
    reaction = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id), message_id=message_id,
        old_reaction=tuple(ReactionTypeEmoji(e) for e in old),
        new_reaction=tuple(ReactionTypeEmoji(e) for e in new),
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    return SimpleNamespace(message_reaction=reaction), SimpleNamespace(bot=bot), bot


async def _save_link(chat_id: int, url: str = "https://example.com/react"):
    update, message = _update(chat_id, url)
    await telegram_bot.handle_message(update, SimpleNamespace(args=[]))
    return message.message_id, message.reply_text.return_value.message_id


def _votes(db) -> list[str]:
    db.expire_all()
    return sorted(e.event_type for e in db.query(models.EngagementEvent).all())


async def test_thumbs_reaction_rates_the_saved_link(db, make_user):
    make_user(chat_id=111)
    link_msg, saved_reply = await _save_link(111)
    item = db.query(models.SavedItem).one()
    assert {r.message_id for r in db.query(models.TelegramItemMessage).all()} == {link_msg, saved_reply}

    update, ctx, bot = _reaction(111, saved_reply, [], ["👍"])
    await telegram_bot.handle_reaction(update, ctx)
    assert _votes(db) == [models.EVENT_FEEDBACK_UP]
    assert "more like" in bot.send_message.call_args.args[1]

    # Switching to 👎 on the user's own link message replaces the vote.
    update, ctx, bot = _reaction(111, link_msg, [], ["👎"])
    await telegram_bot.handle_reaction(update, ctx)
    assert _votes(db) == [models.EVENT_FEEDBACK_DOWN]

    # Taking the reaction back clears the rating.
    update, ctx, bot = _reaction(111, link_msg, ["👎"], [])
    await telegram_bot.handle_reaction(update, ctx)
    assert _votes(db) == []
    assert "removed" in bot.send_message.call_args.args[1]
    assert db.get(models.SavedItem, item.id) is not None


async def test_duplicate_link_message_can_be_rated_too(db, make_user):
    make_user(chat_id=111)
    await _save_link(111, "https://example.com/dupe")
    dupe_msg, dupe_reply = await _save_link(111, "https://example.com/dupe")
    update, ctx, _ = _reaction(111, dupe_reply, [], ["🔥"])
    await telegram_bot.handle_reaction(update, ctx)
    assert _votes(db) == [models.EVENT_FEEDBACK_UP]


async def test_reaction_on_unknown_message_explains_instead_of_silence(db, make_user):
    make_user(chat_id=111)
    update, ctx, bot = _reaction(111, 42, [], ["👍"])
    await telegram_bot.handle_reaction(update, ctx)
    assert "can't tell which saved link" in bot.send_message.call_args.args[1]
    assert _votes(db) == []


async def test_non_rating_reactions_and_unlinked_chats_are_ignored(db, make_user):
    make_user(chat_id=111)
    _, saved_reply = await _save_link(111)
    update, ctx, bot = _reaction(111, saved_reply, [], ["🤔"])
    await telegram_bot.handle_reaction(update, ctx)
    bot.send_message.assert_not_called()

    update, ctx, bot = _reaction(222, saved_reply, [], ["👍"])  # a chat with no account
    await telegram_bot.handle_reaction(update, ctx)
    bot.send_message.assert_not_called()
    assert _votes(db) == []


async def test_another_users_message_cannot_be_rated(db, make_user):
    make_user(chat_id=111)
    _, saved_reply = await _save_link(111)
    make_user(chat_id=222)
    # Same message id, different chat: the (chat, message) key doesn't match.
    update, ctx, bot = _reaction(222, saved_reply, [], ["👍"])
    await telegram_bot.handle_reaction(update, ctx)
    assert _votes(db) == []
    assert "can't tell" in bot.send_message.call_args.args[1]


def test_reaction_vote_prefers_thumbs_down():
    assert telegram_bot.reaction_vote([ReactionTypeEmoji("❤"), ReactionTypeEmoji("👎")]) == "down"
    assert telegram_bot.reaction_vote([ReactionTypeEmoji("❤")]) == "up"
    assert telegram_bot.reaction_vote([ReactionTypeEmoji("🤔")]) is None
    assert telegram_bot.reaction_vote(()) is None
