"""Bounded, drop-oldest transport for raw SDR sample blocks.

Why this exists: ``rtlsdr.RtlSdrAio.stream()`` hands every block from the
librtlsdr callback thread to the asyncio loop with
``asyncio.run_coroutine_threadsafe``. Each call puts a task in the event loop's
ready queue, which has no size limit, so if the loop ever falls behind the USB
sample rate (CPU starvation, a busy integration, a USB hub shared with heavy
traffic) those pending tasks, each holding a sample array, pile up without
limit. Its own ``asyncio.Queue(20)`` only bounds what has already reached the
loop.

This module keeps the sample path entirely off the event loop:

    librtlsdr callback thread --> DropOldestBuffer --> pump thread --> mp.Queue --> DSP worker

``DropOldestBuffer.put`` never blocks the USB callback; when full it discards
the oldest block (stale RF data is worthless for a hopping receiver). The pump
thread does a blocking ``put`` into the bounded multiprocessing queue, so
backpressure from a slow worker lands in the buffer, where it is bounded.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import queue
import threading
from typing import Any, Callable, Deque, Optional

logger = logging.getLogger("rtldavis.sample_pump")

# Blocks held in the drop-oldest buffer in front of the DSP worker queue.
DEFAULT_BUFFER_BLOCKS = 32


class DropOldestBuffer:
    """Thread-safe bounded FIFO that evicts the oldest item when full."""

    def __init__(self, maxlen: int) -> None:
        if maxlen < 1:
            raise ValueError("maxlen must be >= 1")
        self._items: Deque[Any] = collections.deque()
        self._maxlen = maxlen
        self._cond = threading.Condition()
        self._closed = False
        self.dropped = 0

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def __len__(self) -> int:
        with self._cond:
            return len(self._items)

    def put(self, item: Any) -> bool:
        """Append ``item``; returns True if an older item was evicted to make room.

        Never blocks. Items put after ``close()`` are discarded.
        """
        with self._cond:
            if self._closed:
                return False
            evicted = False
            if len(self._items) >= self._maxlen:
                self._items.popleft()
                self.dropped += 1
                evicted = True
            self._items.append(item)
            self._cond.notify()
            return evicted

    def get(self, timeout: Optional[float] = None) -> Any:
        """Pop the oldest item. Returns None on timeout or once closed and drained."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._items or self._closed, timeout):
                return None
            if self._items:
                return self._items.popleft()
            return None

    def note_dropped(self) -> None:
        """Count an item discarded downstream of the buffer."""
        with self._cond:
            self.dropped += 1

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed


def pump(buffer: DropOldestBuffer, put: Callable[[Any], None], poll: float = 0.5) -> None:
    """Move items from ``buffer`` into ``put`` (a blocking put) until the buffer closes.

    Items still buffered at close are discarded.

    ``put`` may raise ``queue.Full`` when called with a timeout; the item is
    then dropped (and counted) rather than retried, which keeps data fresh.
    """
    while True:
        if buffer.closed:
            # Shutting down: whatever is still buffered is stale; don't block
            # on a possibly-dead worker trying to deliver it.
            return
        item = buffer.get(timeout=poll)
        if item is None:
            continue
        try:
            put(item)
        except queue.Full:
            buffer.note_dropped()


class SampleStreamer:
    """Stream SDR samples into a bounded multiprocessing queue without touching asyncio.

    ``sdr`` must provide ``read_samples_async(callback, num_samples)`` (blocking
    until cancelled) and ``cancel_read_async()``, like ``rtlsdr.RtlSdr``.
    """

    def __init__(
        self,
        sdr: Any,
        data_queue: Any,
        num_samples: int,
        buffer_blocks: int = DEFAULT_BUFFER_BLOCKS,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self.sdr = sdr
        self.data_queue = data_queue
        self.num_samples = num_samples
        self.buffer = DropOldestBuffer(buffer_blocks)
        self.log = log or logger
        self._reader: Optional[threading.Thread] = None
        self._pump: Optional[threading.Thread] = None
        self._done: Optional[asyncio.Future] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stopping = False
        self._last_reported_drops = 0

    # Runs on the librtlsdr callback thread: must never block.
    def _on_samples(self, samples: Any, _context: Any = None) -> None:
        if self.buffer.put(samples):
            dropped = self.buffer.dropped
            if dropped - self._last_reported_drops >= 100 or self._last_reported_drops == 0:
                self._last_reported_drops = dropped
                self.log.warning(
                    f"DSP worker falling behind; dropped {dropped} oldest sample block(s) so far"
                )

    def _put_to_worker(self, item: Any) -> None:
        # Timeout so the pump thread can notice shutdown even if the worker died.
        self.data_queue.put(item, timeout=1.0)

    def _read_forever(self) -> None:
        exc: Optional[BaseException] = None
        try:
            self.sdr.read_samples_async(self._on_samples, self.num_samples)
        except BaseException as e:  # surfaced to the awaiting coroutine
            exc = e
        finally:
            self.buffer.close()
            loop, done = self._loop, self._done
            if loop is not None and done is not None and not loop.is_closed():
                def _finish() -> None:
                    if done.done():
                        return
                    if exc is not None and not self._stopping:
                        done.set_exception(exc)
                    else:
                        done.set_result(None)
                loop.call_soon_threadsafe(_finish)

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._done = self._loop.create_future()
        self._pump = threading.Thread(
            target=pump, args=(self.buffer, self._put_to_worker), name="sdr-pump", daemon=True
        )
        self._reader = threading.Thread(target=self._read_forever, name="sdr-reader", daemon=True)
        self._pump.start()
        self._reader.start()

    async def wait(self) -> None:
        """Wait until the SDR stream ends (cancelled or device error)."""
        assert self._done is not None, "start() first"
        await self._done

    def stop(self, timeout: float = 5.0) -> None:
        """Cancel the SDR read and join both threads."""
        self._stopping = True
        if self._reader is not None and self._reader.is_alive():
            try:
                self.sdr.cancel_read_async()
            except Exception as e:
                self.log.debug(f"cancel_read_async failed: {e}")
            self._reader.join(timeout)
        self.buffer.close()
        if self._pump is not None:
            self._pump.join(timeout)
