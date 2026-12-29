import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden

import anime_news_bot as bot


@pytest.mark.asyncio
async def test_rights_reports_actual_flags_and_handles_denial():
    api = NS(id=42, get_chat_member=AsyncMock(return_value=NS(
        status='administrator', can_delete_messages=True, can_restrict_members=False)))
    assert await bot._mod_rights(api, -100) == 'Удаление — да, ограничение участников — нет'
    api.get_chat_member.assert_awaited_once_with(-100, 42)
    api.get_chat_member.side_effect = Forbidden('private details')
    assert await bot._mod_rights(api, -100) == 'Права не проверены (Forbidden)'


@pytest.mark.asyncio
async def test_probe_only_enabled_no_content_or_chat_ids(monkeypatch, caplog):
    api = NS(id=42, get_chat_member=AsyncMock(return_value=NS(status='member')))
    monkeypatch.setattr(bot, 'feature_enabled', lambda _: True)
    monkeypatch.setattr(bot, 'chat_moderation', NS(enabled_chats=lambda: {-1002345678}, mode='active'))
    monkeypatch.setattr(bot, '_mod_traffic', bot.OrderedDict())
    with caplog.at_level(logging.INFO, logger=bot.logger.name):
        bot._mod_count(-1002345678, 'media')
        bot._mod_count(-1002345678, 'media')
        await bot._mod_probe_job(NS(bot=api))
    api.get_chat_member.assert_awaited_once_with(-1002345678, 42)
    assert 'Нет прав администратора' in caplog.text
    assert '1002345678' not in caplog.text
    assert bot._mod_traffic[-1002345678]['media'] == 2
    assert caplog.text.count('первое событие') == 1
