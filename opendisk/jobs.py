"""FIFO per resource. Waiting jobs do not occupy the worker pool."""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from threading import RLock
from pathlib import Path


def resources(disk, devices):
    if disk is None:
        return ()
    if disk.number is not None:
        return (("disk", disk.number),)
    if disk.path:
        mounts = [
            (Path(m), d.number)
            for d in devices
            if d.number is not None
            for p in d.parts
            if p.volume
            for m in p.volume.mounts
            if m and disk.path.is_relative_to(Path(m))
        ]
        if mounts:
            return (
                ("disk", max(mounts, key=lambda pair: len(pair[0].parts))[1]),
                ("image", disk.path),
            )
        return (("image", disk.path),)
    return ()


class Scheduler:
    def __init__(self, workers=4):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.limit = workers
        self.lock = RLock()
        self.pending = deque()
        self.active = set()
        self.running = 0
        self.closed = False

    def submit(self, fn, keys=()):
        result = Future()
        with self.lock:
            if self.closed:
                raise RuntimeError("调度器已关闭")
            self.pending.append((frozenset(keys), fn, result))
            result.add_done_callback(self._cancel_waiter)
            self._dispatch()
        return result

    def _cancel_waiter(self, result):
        if not result.cancelled():
            return
        # A cancelled dialog must not retain a reference to its image or
        # block a later job while another resource is still busy.
        with self.lock:
            for job in self.pending:
                if job[2] is result:
                    self.pending.remove(job)
                    self._dispatch()
                    break

    def _dispatch(self):
        blocked = self.active.copy()
        for job in tuple(self.pending):
            if self.running >= self.limit:
                break
            keys, fn, result = job
            if result.cancelled():
                self.pending.remove(job)
                continue
            if blocked & keys:
                blocked.update(keys)
                continue
            self.pending.remove(job)
            blocked.update(keys)
            self.active.update(keys)
            self.running += 1
            self.pool.submit(self._run, keys, fn, result)

    def _run(self, keys, fn, result):
        try:
            if result.set_running_or_notify_cancel():
                try:
                    value = fn()
                except BaseException as exc:
                    result.set_exception(exc)
                else:
                    result.set_result(value)
        finally:
            with self.lock:
                self.active.difference_update(keys)
                self.running -= 1
                self._dispatch()

    def shutdown(self, wait=True):
        with self.lock:
            self.closed = True
            waiting = list(self.pending)
            self.pending.clear()
        for _, _, result in waiting:
            result.cancel()
        self.pool.shutdown(wait=wait)
