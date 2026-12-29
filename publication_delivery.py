"""Track the first Telegram publication call, excluding media preparation."""
import asyncio
import inspect


class PublicationBot:
    METHODS = frozenset({
        'send_message', 'send_photo', 'send_video', 'send_media_group',
        'send_document', 'send_animation', 'copy_message', 'forward_message',
    })

    def __init__(self, bot, before_send=None):
        self._bot = bot
        self._before_send = before_send
        self._lock = asyncio.Lock()
        self.started = False
        self.message_ids = []

    async def run_guarded(self, prepare, news, uncertain):
        """Only retry an unexpected exception if no Telegram call has started."""
        try:
            ok = await prepare(self, news)
        except uncertain:
            raise
        except Exception as exc:
            if self.started:
                raise uncertain('Ошибка после начала отправки') from exc
            raise
        if not ok and self.message_ids:
            raise uncertain('Telegram уже принял часть публикации')
        return ok

    def __getattr__(self, name):
        method = getattr(self._bot, name)
        if name not in self.METHODS:
            return method

        async def send(*args, **kwargs):
            async with self._lock:
                if not self.started:
                    if self._before_send is not None:
                        accepted = self._before_send()
                        if inspect.isawaitable(accepted):
                            accepted = await accepted
                        if not accepted:
                            raise RuntimeError('Publication reservation could not be persisted')
                    self.started = True
            result = await method(*args, **kwargs)
            for msg in result if isinstance(result, (list, tuple)) else (result,):
                mid = getattr(msg, 'message_id', None)
                if type(mid) is int:
                    self.message_ids.append(mid)
            return result

        return send


class SentRecorder:
    """Запоминает, что ответил Telegram на отправку: какие сообщения ушли.

    Нужен, чтобы бот знал номер и текст своего поста в канале и потом мог
    сравнить его с правкой админа (см. post_feedback). На отправку не влияет:
    ответ возвращается как есть.
    """

    def __init__(self, bot):
        self._bot = bot
        self.messages = []

    def __getattr__(self, name):
        method = getattr(self._bot, name)
        if name not in PublicationBot.METHODS:
            return method

        async def send(*args, **kwargs):
            result = await method(*args, **kwargs)
            if isinstance(result, (list, tuple)):
                self.messages.extend(result)
            elif result is not None:
                self.messages.append(result)
            return result

        return send
