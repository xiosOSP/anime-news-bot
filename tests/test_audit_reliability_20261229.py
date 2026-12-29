"""Reproducible, offline acceptance cases from the December audit."""

import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import anime_news_bot as b
import moderation_media as media
import news_parser
import tg_account

pytestmark = pytest.mark.asyncio


def gif(number=1):
    return NS(
        chat_id=-100,
        message_id=number,
        text=None,
        caption=None,
        sender_chat=None,
        reply_to_message=None,
        media_group_id=None,
        has_media_spoiler=False,
        from_user=NS(id=51, full_name="User", is_bot=False),
        animation=NS(file_unique_id=f"g{number}", file_id="f", mime_type="video/mp4"),
    )


@pytest.fixture
def chat(tmp_path, monkeypatch):
    b._init_globals()
    store = b.ChatModerationStore(tmp_path / "chat_moderation.json")
    store.set_chat(-100, True)
    store.set_mode("active")
    tg = NS(
        id=91,
        get_chat_member=AsyncMock(
            return_value=NS(status="member", can_restrict_members=True)
        ),
        delete_message=AsyncMock(return_value=True),
        restrict_chat_member=AsyncMock(return_value=True),
        send_message=AsyncMock(return_value=NS(message_id=500)),
    )
    check = AsyncMock(
        return_value=media.Scan("checked", "nsfw", "synthetic", 20, 0.97, hits=12)
    )
    for name in (
        "_moderation_latest",
        "_moderation_media_retries",
        "_moderation_pending_media",
        "_moderation_seen_updates",
        "_moderation_recent_media",
        "_moderation_windows",
        "_moderation_recent",
        "_moderation_report_recent",
        "_moderation_rate",
        "_moderation_report_bursts",
        "_MOD_LAST_ACTION",
        "_mod_retained_copies",
        "_media_outcomes",
    ):
        if hasattr(b, name):
            monkeypatch.setattr(b, name, OrderedDict())
    for name, value in dict(
        chat_moderation=store,
        feature_enabled=lambda k: True,
        _all_admin_ids=lambda: [7],
        MODERATION_LLM_ENABLED=False,
        MODERATION_MEDIA_ENABLED=True,
        _low_memory_mode=lambda: False,
        MODERATION_ACTION_COOLDOWN_SEC=0,
        _moderation_rate_tasks=set(),
        _mod_tell_user=AsyncMock(),
        _mod_send_report=AsyncMock(),
        is_admin=lambda _: True,
        _moderation_update_lock=asyncio.Lock(),
        _moderation_media_scanner=NS(check=check),
    ).items():
        monkeypatch.setattr(b, name, value)

    async def handle(msg):
        await b.moderation_message_handler(
            NS(
                effective_message=msg,
                effective_user=msg.from_user,
                effective_chat=NS(id=msg.chat_id),
                edited_message=None,
            ),
            NS(bot=tg),
        )

    return NS(store=store, tg=tg, check=check, handle=handle)


async def click(chat, value):
    q = NS(data=value, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
    await b.moderation_callback(NS(callback_query=q), NS(bot=chat.tg))
    return q


async def refuse(chat):
    chat.tg.restrict_chat_member.side_effect = [b.BadRequest("denied"), True]
    d = b._mod_decide("nsfw", 2, 0)
    await b._mod_apply(chat.tg, gif(), d, "nsfw", "synthetic")
    assert chat.store.warn_count(-100, 51) == 0
    return d


async def test_m1_explicit_refusal_only_one_manual_retry(chat):
    d = await refuse(chat)
    repeated = await b._mod_apply(
        chat.tg, gif(), b._mod_decide("nsfw", 2, 0), "nsfw", "test"
    )
    assert "уже учтена" not in repeated
    assert chat.tg.restrict_chat_member.await_count == 1
    await b._mod_report(chat.tg, gif(), "nsfw", d, "test", "failed", "test")
    buttons = b._mod_send_report.await_args.args[3].inline_keyboard
    data = next(
        btn.callback_data
        for row in buttons
        for btn in row
        if ":retry:" in btn.callback_data
    )
    await asyncio.gather(click(chat, data), click(chat, data))
    assert chat.tg.restrict_chat_member.await_count == 2
    assert chat.store.warn_count(-100, 51) == 1


async def test_m1_new_restriction_stops_retry(chat):
    d = await refuse(chat)
    chat.tg.get_chat_member.return_value = NS(
        status="restricted", can_restrict_members=True
    )
    await click(chat, "mod:retry:-100:51:" + d["incident_id"])
    assert chat.tg.restrict_chat_member.await_count == 1
    assert chat.store.warn_count(-100, 51) == 0


@pytest.mark.parametrize("deleted", [False, True])
async def test_m2_flood_and_explicit_gif_one_sanction(chat, monkeypatch, deleted):
    monkeypatch.setattr(b, "_mod_rate_charge", lambda *a, **k: "over")
    for _ in range(b.MODERATION_RATE_ESCALATE - 1):
        b._mod_rate_note_pause(-100, 51)
    chat.tg.delete_message.side_effect = [deleted, True]
    await chat.handle(gif())
    chat.check.assert_awaited_once()
    chat.tg.restrict_chat_member.assert_awaited_once()
    assert chat.store.warn_count(-100, 51) == 1
    assert chat.tg.delete_message.await_count == (1 if deleted else 2)
    assert [r["category"] for r in chat.store._data["incidents"].values()] == ["nsfw"]


async def test_m3_review_write_failure_no_dead_buttons(chat, monkeypatch):
    monkeypatch.setattr(chat.store, "_save", lambda: False)
    d = dict(decision_state="review", action="mute", media={"file_unique_id": "foo"})
    await b._mod_report(chat.tg, gif(), "nsfw", d, "test", "review", "test")
    assert not b._moderation_pending_media
    b._mod_send_report.assert_not_awaited()
    chat.tg.send_message.assert_awaited_once()


async def test_m4_wrong_keeps_specific_undo(chat):
    await chat.handle(gif())
    markup = b._mod_send_report.await_args.args[3]
    q = await click(chat, markup.inline_keyboard[0][1].callback_data)
    remaining = q.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert (
        remaining
        and remaining.inline_keyboard[0][0].callback_data
        == markup.inline_keyboard[-1][0].callback_data
    )
    assert chat.store.warn_count(-100, 51) == 1


async def test_m5_busy_retry_survives_other_group(chat):
    chat.check.side_effect = [
        media.Scan("unchecked", reason="busy", retry_after=90),
        media.Scan("checked"),
    ]
    try:
        await chat.handle(gif())
        for i in range(4000):
            b._mod_note_message(-200, 80, "test", "example", message_id=i)
        await b._mod_media_retry(chat.tg, gif(), 0)
        assert chat.check.await_count == 2
    finally:
        await b._cancel_moderation_tasks()


async def test_m6_copy_can_be_removed_after_301_attachments(chat):
    b._mod_note_pending("id", {"file_unique_id": "copy"}, -100)
    b._mod_remember_media(-100, gif(1), "copy", ())
    for i in range(2, 303):
        b._mod_remember_media(-100, gif(i), str(i), ())
    removed = await b._mod_media_sweep(
        chat.tg, dict(chat_id=-100, category="nsfw", file_ids=["copy"])
    )
    assert removed == 1
    chat.tg.delete_message.assert_awaited_once_with(-100, 1)


async def test_v1_long_clip_gap_and_bounds():
    indices = getattr(media, "video_indices", lambda n, fps: media.sample_indices(n))(
        5400, 30
    )
    assert (indices[0], indices[-1]) == (0, 5399)
    assert max(y - x for x, y in zip(indices, indices[1:])) <= 155
    assert len(indices) <= 36


async def test_v2_retry_counted_as_one_version(chat):
    chat.check.side_effect = [
        media.Scan("unchecked", reason="busy", retry_after=30),
        media.Scan("checked"),
    ]
    try:
        await chat.handle(gif())
        await b._mod_media_retry(chat.tg, gif(), 0)
        assert "оригинал 1" in b._moderation_stats_text()
        assert "ждут 0" in b._moderation_stats_text()
    finally:
        await b._cancel_moderation_tasks()


@pytest.mark.parametrize("size", [100, 500, 1000])
async def test_v3_bounded_retry_dispatcher(chat, size):
    try:
        accepted = sum(
            b._mod_schedule_media_retry(chat.tg, gif(i), 90) for i in range(size)
        )
        assert len(b._moderation_rate_tasks) == 1
        assert accepted == min(size, 500)
    finally:
        await b._cancel_moderation_tasks()


def post(key, p=5):
    return dict(title=key, link="https://example.org/" + key, _priority_score=p)


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    b._init_globals()
    store = b.ScheduledPosts(tmp_path / "scheduled.json")
    for name, value in dict(
        scheduled_posts=store,
        feature_enabled=lambda key: False,
        _mark_published_now=Mock(),
        _mark_published=Mock(),
        notify_admin=AsyncMock(),
        stats=None,
        story_history=None,
        PAUSE_BETWEEN_SENDS=0,
        _post_card=lambda *args: "card",
    ).items():
        monkeypatch.setattr(b, name, value)
    return NS(
        store=store,
        bot=NS(send_message=AsyncMock(return_value=NS(message_id=901))),
        now=datetime.now(timezone.utc),
    )


async def test_a1_reschedule_preserves_second_post(scheduler, monkeypatch):
    s = scheduler
    s.store.add(post("A"), s.now - timedelta(seconds=2))
    other = s.store.add(post("B"), s.now - timedelta(seconds=1))

    async def send(bot, news):
        await bot.send_message(1, news["title"])
        if news["title"] == "A":
            assert s.store.reschedule(other, s.now + timedelta(days=1))
        return True

    monkeypatch.setattr(b, "_prepare_and_send_channel_post", send)
    await b.publish_scheduled(s)
    s.bot.send_message.assert_awaited_once_with(1, "A")
    assert s.store.when(other) > s.now and s.store.meta(other)["tries"] == 0


@pytest.mark.parametrize("started", [False, True])
async def test_a2_exception_before_or_after_send(scheduler, monkeypatch, started):
    s = scheduler
    key = s.store.add(post("A"), s.now - timedelta(seconds=1))

    async def send(bot, news):
        if started:
            await bot.send_message(1, "A")
        raise RuntimeError("injected")

    monkeypatch.setattr(b, "_prepare_and_send_channel_post", send)
    await b.publish_scheduled(s)
    if started:
        assert not s.store.due()
        assert b.ScheduledPosts(s.store.path).meta(key)["confirmed_ids"] == [901]
    else:
        assert s.store.due() and s.store.meta(key)["tries"] == 1


async def test_a3_dropped_new_item_not_added(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "QUEUE_MAX_SIZE", 2)
    monkeypatch.setattr(b, "settings", NS(require_image=False))
    q = b.PostQueue(tmp_path / "queue.json")
    assert await q.push_many([post("A", 9), post("B", 8)]) == 2
    assert await q.push_many([post("C", 1)]) == 0
    assert await q.push_many([post("D", 10)]) == 1


async def test_n1_separate_thin_articles():
    a = dict(title="Новая премьера", summary="", link="https://example.org/a")
    assert b._llm_content_key(a) != b._llm_content_key(
        dict(a, link="https://example.org/b")
    )


@pytest.mark.parametrize("new_reserve", [0, 800])
async def test_n2_yesterday_does_not_adjust_today(tmp_path, monkeypatch, new_reserve):
    monkeypatch.setattr(b, "_llm_token_budget", lambda: 10000)
    monkeypatch.setattr(b, "feature_enabled", lambda k: True)
    x = b.LLMBudgetStore(tmp_path / "budget.json")
    x._today = lambda: "2026-12-28"
    charge = x.charge(1000)
    x._today = lambda: "2026-12-29"
    if new_reserve:
        x.charge(new_reserve)
    x.reconcile(charge, 1300)
    assert x.snapshot()["tokens"] == new_reserve


async def test_n3_listing_relative_image():
    html = '<article><h2><a href="/news/item/">Аниме про лунный поезд</a></h2><img src="covers/train.jpg"></article>'
    news = news_parser.parse_listing_html(
        html,
        source_name="X",
        base_url="https://example.org/list/",
        href_pattern="/news/",
        limit=1,
        normalize_image=b._normalize_image_url,
        normalize_url=b.normalize_url,
    )
    assert news[0]["image"] == "https://example.org/list/covers/train.jpg"


async def test_d1_missing_expected_store(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        b, "settings", NS(backup_receipt={"files": ["scheduled_posts.json"]})
    )
    (tmp_path / "bot_settings.json").write_text("{}")
    archive, _ = b._build_backup_archive()
    assert not b._backup_restore_selftest(archive)["ok"]


async def test_d2_retry_only_undelivered(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_EXTRA_ADMIN_IDS", "2,99")
    (tmp_path / "bot_settings.json").write_text("{}")
    for name, val in dict(
        DATA_DIR=tmp_path,
        ADMIN_ID=1,
        settings=NS(daily_backup=True, last_backup_date=""),
        BACKUP_HOUR=0,
        _all_admin_ids=lambda: [1, 2, 3],
        feature_enabled=lambda k: True,
        notify_admin=AsyncMock(),
    ).items():
        monkeypatch.setattr(b, name, val)
    tg = NS(send_document=AsyncMock(side_effect=[b.BadRequest("dummy"), True, True]))
    for _ in range(3):
        await b.daily_backup_job(NS(bot=tg))
    assert [c.kwargs["chat_id"] for c in tg.send_document.await_args_list] == [1, 2, 1]
    assert b.settings.last_backup_date


@pytest.mark.parametrize("size", [None, 32])
async def test_d3_limit_video_even_when_metadata_wrong(tmp_path, size):
    async def download(msg, file):
        Path(file).write_bytes(b"0" * 128)
        return file

    async def guarded(x):
        return await x

    client = NS(
        _message=AsyncMock(return_value=NS(video=True, file=NS(size=size))),
        _require=lambda: NS(download_media=download),
        _guarded=guarded,
    )
    path, _ = await tg_account.AccountReader.download_video(
        client, tg_account.media_ref("example", 11, "video"), tmp_path, 64
    )
    assert path is None and not list(tmp_path.iterdir())


async def test_o1_slow_group_does_not_hold_other_group(chat):
    chat.store.set_chat(-200, True)
    reached, release = asyncio.Event(), asyncio.Event()

    async def delete(cid, mid):
        if cid == -100:
            reached.set()
            await release.wait()
        return True

    chat.tg.delete_message.side_effect = delete
    first = asyncio.create_task(chat.handle(gif(1)))
    try:
        await asyncio.wait_for(reached.wait(), 2)
        other = gif(2)
        other.chat_id = -200
        await asyncio.wait_for(chat.handle(other), 1)
        assert chat.store.warn_count(-200, 51) == 1
    finally:
        release.set()
        await first


async def test_o2_single_write():
    st = object.__new__(b.BotSettings)
    st._data = {}
    st.save = Mock()
    st.last_channel_post_at = "x"
    st.save.assert_called_once()


async def test_worker_wakes_early_and_coalesces():
    from moderation_queue import RetryQueue

    queue = RetryQueue(limit=2)
    result = []

    async def record(value, delay):
        result.append(value)

    assert queue.put(1, "a", 60, record, 1)
    await asyncio.sleep(0.01)
    assert queue.put(2, "b", 0, record, 2)
    assert queue.put(2, "b", 0, record, 2)
    queue.discard(1)
    await asyncio.wait_for(queue.worker, 1)
    assert result == [2]


async def test_download_stops_early_and_closes_stream(tmp_path):
    class Download:
        closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closed = True

        async def __aiter__(self):
            yield b"0" * 50
            yield b"0" * 50
            raise AssertionError("continued after size limit")

    stream = Download()

    async def guarded(x):
        return await x

    reader = NS(
        _message=AsyncMock(return_value=NS(video=True, file=NS(size=None))),
        _require=lambda: NS(iter_download=lambda video: stream),
        _guarded=guarded,
    )
    path, _ = await tg_account.AccountReader.download_video(
        reader, tg_account.media_ref("example", 11, "video"), tmp_path, 64
    )
    assert path is None and stream.closed and not list(tmp_path.iterdir())


async def test_mute_timeout_never_enables_retry(chat):
    chat.tg.restrict_chat_member.side_effect = b._TelegramTimedOut()
    d = b._mod_decide("nsfw", 2, 0)
    await b._mod_apply(chat.tg, gif(), d, "nsfw", "synthetic")
    assert not d.get("retryable")
    assert chat.store.incident(d["incident_id"])["status"] == "unknown"
    await click(chat, "mod:retry:-100:51:" + d["incident_id"])
    chat.tg.restrict_chat_member.assert_awaited_once()


async def test_backup_recipients_default_owner_only(monkeypatch):
    monkeypatch.delenv("BACKUP_EXTRA_ADMIN_IDS", raising=False)
    monkeypatch.setattr(b, "ADMIN_ID", 7)
    monkeypatch.setattr(b, "_all_admin_ids", lambda: {7, 8})
    assert b._backup_recipients() == {7}


async def test_write_rollback_isolated(chat, monkeypatch):
    store = chat.store
    assert store.reserve_incident("x", -100, 51, "nsfw", "mute")
    before = store.incident("x")
    monkeypatch.setattr(store, "_save", lambda: False)
    assert not store.update_incident("x", status="confirmed", add_warning=True)
    assert store.incident("x") == before and not store.warn_count(-100, 51)
    assert not store.reserve_incident("y", -100, 51, "nsfw", "mute")
    assert not store.incident("y")


async def test_a1_reschedule_during_preparation(scheduler, monkeypatch):
    s = scheduler
    key = s.store.add(post("A"), s.now - timedelta(seconds=1))

    async def send(bot, news):
        assert s.store.reschedule(key, s.now + timedelta(days=1))
        await bot.send_message(1, "A")
        return True

    monkeypatch.setattr(b, "_prepare_and_send_channel_post", send)
    await b.publish_scheduled(s)
    s.bot.send_message.assert_not_awaited()
    assert s.store.meta(key)["tries"] == 0 and s.store.when(key) > s.now
