"""One bounded retry dispatcher per event loop, with version-aware admission."""
import asyncio


class RetryQueue:
    def __init__(self, limit=500):
        self.limit = limit
        self.pending = {}
        self.changed = asyncio.Event()
        self.worker = None
        self.running = None

    def put(self, identity, version, delay, callback, *args):
        loop = asyncio.get_running_loop()
        old = self.pending.get(identity)
        if old is not None and old[1] == version:
            return True
        if not old and len(self.pending) >= self.limit:
            return False
        self.pending[identity] = (loop.time() + delay, version, callback, args)
        self.changed.set()
        if self.worker is None or self.worker.done():
            self.worker = loop.create_task(self._run())
            self.worker.add_done_callback(self._finish)
        return True

    def _finish(self, task):
        if self.worker is task and task.cancelled():
            self.pending.clear()

    def discard(self, identity):
        if self.pending.pop(identity, None):
            self.changed.set()

    async def _run(self):
        loop = asyncio.get_running_loop()
        while self.pending:
            key = min(self.pending, key=lambda k: self.pending[k][0])
            due, _, callback, args = self.pending[key]
            delay = due - loop.time()
            if delay > 0:
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), delay)
                except asyncio.TimeoutError:
                    pass
                continue
            self.pending.pop(key)
            self.running = key
            try:
                await callback(*args, 0)
            finally:
                self.running = None
            await asyncio.sleep(0)
