"""Медиа, которое не удалось проверить сразу, проверяется заново.

Очередь детектора короткая, а после трёх таймаутов он берёт паузу на 10 минут:
всё, что пришло в это время, раньше оставалось непроверенным навсегда — ровно
тогда, когда медиа много (налёт).
"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import anime_news_bot as bot
import moderation_media as media
from conftest import with_media_senders


@pytest.fixture
def chat(tmp_path, monkeypatch):
    bot._init_globals()
    store = bot.ChatModerationStore(tmp_path / 'mod.json')
    store.set_chat(-100, True)
    store.set_mode('active')
    monkeypatch.setattr(bot, 'chat_moderation', store)
    monkeypatch.setattr(bot, 'feature_enabled', lambda key: True)
    monkeypatch.setattr(bot, '_all_admin_ids', lambda: [7])
    monkeypatch.setattr(bot, 'MODERATION_LLM_ENABLED', False)
    monkeypatch.setattr(bot, 'MODERATION_MEDIA_ENABLED', True)
    monkeypatch.setattr(bot, 'MODERATION_ACTION_COOLDOWN_SEC', 0)
    for name in ('_moderation_action_lock', '_moderation_update_lock'):
        monkeypatch.setattr(bot, name, asyncio.Lock())
    for name in ('_MOD_LAST_ACTION', '_moderation_seen_updates', '_moderation_recent',
                 '_moderation_windows', '_moderation_user_notices', '_moderation_report_recent',
                 '_moderation_media_reports', '_moderation_rate'):
        monkeypatch.setattr(bot, name, {})
    monkeypatch.setattr(bot, '_moderation_media_retries', bot.OrderedDict())
    tg = with_media_senders(NS(
        get_chat_member=AsyncMock(return_value=NS(status='member')),
        delete_message=AsyncMock(return_value=True), restrict_chat_member=AsyncMock(),
        ban_chat_member=AsyncMock(), promote_chat_member=AsyncMock(),
        send_message=AsyncMock(return_value=NS(message_id=900)),
        edit_message_text=AsyncMock()))
    return NS(store=store, tg=tg)


def gif(number=1):
    return NS(chat_id=-100, message_id=number, text=None, caption=None, sender_chat=None,
              reply_to_message=None, media_group_id=None, has_media_spoiler=False,
              from_user=NS(id=50 + number, full_name='Участник', is_bot=False),
              animation=NS(file_unique_id=f'g{number}', file_id='f', mime_type='video/mp4'))


async def handle(chat, message):
    await bot.moderation_message_handler(
        NS(effective_message=message, effective_user=message.from_user,
           effective_chat=NS(id=-100), edited_message=None), NS(bot=chat.tg))


BUSY = media.Scan('unchecked', '', 'Детектор занят', retry_after=30)
FOUND = media.Scan('checked', 'nsfw', 'Обнажённое тело: FEMALE_BREAST_EXPOSED', 20, .97, hits=12)


def scanner(monkeypatch, *scans):
    check = AsyncMock(side_effect=list(scans))
    monkeypatch.setattr(bot, '_moderation_media_scanner', NS(check=check))
    return check


def admin_texts(chat):
    return [str(c.args[1]) for c in chat.tg.send_message.await_args_list if c.args[0] == 7]


# ------------------------------------------------------- планирование

@pytest.mark.asyncio
async def test_retry_is_capped_and_delay_is_clamped(chat, monkeypatch):
    message = gif()
    now = asyncio.get_running_loop().time()
    for _ in range(5):
        assert bot._mod_schedule_media_retry(chat.tg, message, 30)
    queue = bot._mod_retry_queue
    assert len(queue.pending) == 1
    assert list(bot._moderation_media_retries.values()) == [1]
    for _ in range(bot.MODERATION_MEDIA_RETRY_MAX - 1):
        queue.discard((-100, 1))
        assert bot._mod_schedule_media_retry(chat.tg, message, 30)
    queue.discard((-100, 1))
    assert not bot._mod_schedule_media_retry(chat.tg, message, 30)
    assert bot._mod_schedule_media_retry(chat.tg, gif(2), 100000)
    assert bot._mod_schedule_media_retry(chat.tg, gif(3), 1)
    assert queue.pending[-100, 2][0] - now == pytest.approx(900, abs=1)
    assert queue.pending[-100, 3][0] - now == pytest.approx(5, abs=1)
    await bot._cancel_moderation_tasks()


@pytest.mark.asyncio
async def test_retry_needs_the_media_check_and_a_delay(chat, monkeypatch):
    assert bot._mod_schedule_media_retry(chat.tg, gif(), 0) is False
    monkeypatch.setattr(bot, 'MODERATION_MEDIA_ENABLED', False)
    assert bot._mod_schedule_media_retry(chat.tg, gif(), 30) is False


# ------------------------------------------------------- обработчик

@pytest.mark.asyncio
async def test_busy_detector_schedules_a_retry_and_stays_quiet(chat, monkeypatch):
    scheduled = []
    monkeypatch.setattr(bot, '_mod_schedule_media_retry',
                        lambda _b, message, delay: scheduled.append((message.message_id, delay)) or True)
    scanner(monkeypatch, BUSY)
    await handle(chat, gif())
    assert scheduled == [(1, 30)]
    chat.tg.delete_message.assert_not_awaited()
    assert admin_texts(chat) == []          # письмо не нужно: проверка будет повторена


@pytest.mark.asyncio
async def test_no_retry_left_means_the_owner_is_told(chat, monkeypatch):
    monkeypatch.setattr(bot, '_mod_schedule_media_retry', lambda *_a: False)
    scanner(monkeypatch, BUSY)
    await handle(chat, gif())
    assert len(admin_texts(chat)) == 1


@pytest.mark.asyncio
async def test_scan_without_retry_hint_is_not_repeated(chat, monkeypatch):
    scheduled = []
    monkeypatch.setattr(bot, '_mod_schedule_media_retry',
                        lambda *a: scheduled.append(a) or True)
    scanner(monkeypatch, media.Scan('unchecked', '', 'Формат не поддерживается'))
    await handle(chat, gif())
    assert scheduled == []


# ------------------------------------------------------- сама повторная проверка

@pytest.mark.asyncio
async def test_second_look_finds_and_removes_the_media(chat, monkeypatch):
    check = scanner(monkeypatch, BUSY, FOUND)
    message = gif()
    await handle(chat, message)
    chat.tg.delete_message.assert_not_awaited()
    await bot._mod_media_retry(chat.tg, message, 0)
    assert check.await_count == 2
    chat.tg.delete_message.assert_awaited_once_with(-100, 1)
    chat.tg.ban_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_handled_media_is_not_scanned_again(chat, monkeypatch):
    check = scanner(monkeypatch, BUSY, FOUND)
    message = gif()
    await handle(chat, message)
    bot._mod_recent_media_row(-100, 1)['handled'] = True     # админ уже решил
    await bot._mod_media_retry(chat.tg, message, 0)
    assert check.await_count == 1
    chat.tg.delete_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_does_not_spend_the_flood_pace(chat, monkeypatch):
    scanner(monkeypatch, BUSY, media.Scan('checked'))
    message = gif()
    await handle(chat, message)
    before = {k: dict(v) for k, v in bot._moderation_rate.items()}
    await bot._mod_media_retry(chat.tg, message, 0)
    assert {k: v['tokens'] for k, v in bot._moderation_rate.items()} == {
        k: v['tokens'] for k, v in before.items()}
    chat.tg.restrict_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_is_not_counted_as_another_message(chat, monkeypatch):
    # Иначе «повтор того же гифа» набирал бы счётчики флуда и повторов.
    scanner(monkeypatch, BUSY, media.Scan('checked'))
    message = gif()
    await handle(chat, message)
    await bot._mod_media_retry(chat.tg, message, 0)
    rows = [r for r in bot._moderation_windows.get(-100, ()) if r.get('message_id') == 1]
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_old_retry_does_not_replace_an_edit(chat, monkeypatch):
    monkeypatch.setattr(bot, '_mod_schedule_media_retry', lambda *a: True)
    check = scanner(monkeypatch, BUSY, media.Scan('checked'), FOUND)
    old, new = gif(), gif()
    new.animation.file_unique_id = 'safe'
    await handle(chat, old)
    await handle(chat, new)
    await bot._mod_media_retry(chat.tg, old, 0)
    assert check.await_count == 2
    assert bot._mod_recent_media_row(-100, 1)['file_unique_id'] == 'safe'
    assert await bot._mod_media_sweep(chat.tg, {'file_ids': ['g1'], 'category': 'nsfw'}) == 0
    chat.tg.delete_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_album_review_does_not_hide_later_explicit_file(chat, monkeypatch):
    check = scanner(monkeypatch, media.Scan('checked', 'nsfw', score=.81), FOUND)
    first, second = gif(), gif(2)
    first.media_group_id = second.media_group_id = 'weak-then-strong'
    second.from_user = first.from_user
    await handle(chat, first)
    chat.tg.delete_message.assert_not_awaited()
    await handle(chat, second)
    assert check.await_count == 2
    assert {call.args[1] for call in chat.tg.delete_message.await_args_list} == {1, 2}
    assert chat.store.warn_count(-100, 51) == 1


@pytest.mark.asyncio
async def test_third_flood_pause_rechecks_when_delete_failed(chat, monkeypatch):
    monkeypatch.setattr(bot, '_mod_rate_charge', lambda *args, **kwargs: 'over')
    for _ in range(bot.MODERATION_RATE_ESCALATE - 1):
        bot._mod_rate_note_pause(-100, 51)
    chat.tg.delete_message.side_effect = [False, True]
    check = scanner(monkeypatch, FOUND)
    await handle(chat, gif())
    check.assert_awaited_once()
    assert chat.tg.delete_message.await_count == 2
    assert chat.store.warn_count(-100, 51) == 1


@pytest.mark.asyncio
async def test_short_limit_retries_both_mutations_once(chat, monkeypatch):
    scanner(monkeypatch, FOUND)
    chat.tg.delete_message.side_effect = [bot.RetryAfter(0), True]
    chat.tg.restrict_chat_member.side_effect = [bot.RetryAfter(0), True]
    await handle(chat, gif())
    assert chat.tg.delete_message.await_count == 2
    assert chat.tg.restrict_chat_member.await_count == 2
    assert chat.store.warn_count(-100, 51) == 1


@pytest.mark.asyncio
async def test_long_limit_is_not_retried_early(chat):
    chat.tg.delete_message.side_effect = bot.RetryAfter(40)
    with pytest.raises(bot.RetryAfter):
        await bot._mod_delete(chat.tg, -100, 1)
    chat.tg.delete_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_respects_new_admin_restriction(chat):
    chat.tg.restrict_chat_member.side_effect = bot.RetryAfter(0)
    chat.tg.get_chat_member.return_value = NS(status='restricted', until_date=123)
    assert not await bot._mod_restrict(chat.tg, -100, 51, NS(status='member'), bot._tg_until(3600))
    chat.tg.restrict_chat_member.assert_awaited_once()


@pytest.mark.asyncio
async def test_timeout_checks_actual_mute_before_counting(chat, monkeypatch):
    scanner(monkeypatch, FOUND)

    async def lost_reply(*args, **kwargs):
        chat.tg.get_chat_member.return_value = NS(status='restricted', until_date=kwargs['until_date'])
        raise bot._TelegramTimedOut()

    chat.tg.restrict_chat_member.side_effect = lost_reply
    await handle(chat, gif())
    chat.tg.restrict_chat_member.assert_awaited_once()
    assert chat.store.warn_count(-100, 51) == 1


@pytest.mark.asyncio
async def test_positive_preview_only_requests_review(chat, monkeypatch):
    preview = NS(file_id='cover')
    message = gif()
    message.has_media_spoiler = True
    message.animation.file_size = media.MAX_BYTES + 1
    message.animation.thumbnail = preview
    detector = media.MediaScanner()
    monkeypatch.setattr(detector, '_check_downloadable', AsyncMock(return_value=media.Scan(
        'checked', 'nsfw', score=.99, hashes=('1' * 64,))))
    monkeypatch.setattr(bot, '_moderation_media_scanner', detector)
    await handle(chat, message)
    assert not bot._mod_recent_media_row(-100, 1)['hashes']
    assert any('ручная оценка' in text for text in admin_texts(chat))
    chat.tg.delete_message.assert_not_awaited()
    chat.tg.restrict_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_coalesces_duplicates_and_invalidates_after_model_load(monkeypatch):
    detector = media.MediaScanner()
    tg = NS(get_file=AsyncMock(return_value=NS(file_size=20, download_to_drive=AsyncMock())))
    monkeypatch.setattr(media, 'run_worker', lambda *args: media.Scan('checked'))
    await asyncio.gather(detector.check(tg, gif()), detector.check(tg, gif()))
    tg.get_file.assert_awaited_once()
    detector.rating_paths = ('big', 'small')
    await detector.check(tg, gif())
    assert tg.get_file.await_count == 2


@pytest.mark.asyncio
async def test_failed_delete_not_counted_or_forgotten(chat):
    message = gif()
    bot._mod_remember_media(-100, message, 'g1', [])
    chat.tg.delete_message.side_effect = [False, True]
    entry = {'file_ids': ['g1'], 'category': 'nsfw'}
    assert await bot._mod_media_sweep(chat.tg, entry) == 0
    assert not bot._mod_recent_media_row(-100, 1)['handled']
    assert await bot._mod_media_sweep(chat.tg, entry) == 1
    assert chat.store.warn_count(-100, 51) == 1


def test_stats_explain_disabled_detector(chat, monkeypatch):
    monkeypatch.setattr(bot, '_low_memory_mode', lambda: True)
    assert 'отключена из-за экономии памяти' in bot._moderation_stats_text()
