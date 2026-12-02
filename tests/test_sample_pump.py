import asyncio
import queue
import threading
import time

import pytest

from rtldavis.sample_pump import DropOldestBuffer, SampleStreamer, pump


def test_buffer_drops_oldest_when_full():
    buf = DropOldestBuffer(3)
    evicted = [buf.put(i) for i in range(5)]
    assert evicted == [False, False, False, True, True]
    assert buf.dropped == 2
    assert len(buf) == 3
    assert [buf.get(timeout=0) for _ in range(3)] == [2, 3, 4]


def test_buffer_get_times_out_and_close_wakes_waiter():
    buf = DropOldestBuffer(2)
    assert buf.get(timeout=0.01) is None

    got = []
    t = threading.Thread(target=lambda: got.append(buf.get(timeout=5)))
    t.start()
    time.sleep(0.05)
    buf.close()
    t.join(1)
    assert not t.is_alive()
    assert got == [None]
    assert buf.put("late") is False and len(buf) == 0


def test_buffer_rejects_nonpositive_size():
    with pytest.raises(ValueError):
        DropOldestBuffer(0)


def test_pump_drops_on_full_downstream_and_exits_on_close():
    buf = DropOldestBuffer(10)
    for i in range(3):
        buf.put(i)
    delivered = []

    def put(item):
        if item == 1:
            raise queue.Full
        delivered.append(item)

    t = threading.Thread(target=pump, args=(buf, put, 0.01))
    t.start()
    time.sleep(0.05)
    buf.close()
    t.join(1)
    assert not t.is_alive()
    assert delivered == [0, 2]  # drained before close
    assert buf.dropped == 1


class FakeSdr:
    """Mimics rtlsdr.RtlSdr's blocking read_samples_async/cancel_read_async."""

    def __init__(self, blocks=None, error=None):
        self.blocks = blocks
        self.error = error
        self.cancelled = threading.Event()
        self.produced = 0

    def read_samples_async(self, callback, num_samples):
        if self.error:
            raise self.error
        i = 0
        while not self.cancelled.is_set():
            if self.blocks is not None and i >= self.blocks:
                self.cancelled.wait(0.01)
                continue
            callback(i, self)
            i += 1
            self.produced = i

    def cancel_read_async(self):
        self.cancelled.set()


def test_streamer_backlog_bounded_when_worker_and_event_loop_stall():
    """Regression: a stalled consumer plus a blocked event loop must not grow memory.

    RtlSdrAio.stream() queued one event-loop callback per block, so blocking
    the loop let pending blocks accumulate without limit.
    """

    async def main():
        sdr = FakeSdr(blocks=5000)
        data_queue = queue.Queue(maxsize=2)  # never drained: worker is stuck
        streamer = SampleStreamer(sdr, data_queue, num_samples=8, buffer_blocks=16)
        streamer.start()
        loop = asyncio.get_running_loop()
        # Block the event loop synchronously while the SDR thread floods blocks.
        deadline = time.monotonic() + 5
        while sdr.produced < 5000 and time.monotonic() < deadline:
            time.sleep(0.01)
        ready = len(getattr(loop, "_ready", ()))
        streamer.stop()
        return sdr, data_queue, streamer, ready

    sdr, data_queue, streamer, ready = asyncio.run(main())
    assert sdr.produced == 5000
    assert len(streamer.buffer) <= 16
    assert data_queue.qsize() == 2
    # Nothing was scheduled on the event loop per block.
    assert ready < 10
    # The oldest data was the data dropped: what's left is the newest.
    remaining = []
    while (item := streamer.buffer.get(timeout=0)) is not None:
        remaining.append(item)
    assert remaining == list(range(5000 - len(remaining), 5000))
    in_flight = 1  # the pump thread may hold one item it failed to put
    assert streamer.buffer.dropped + len(remaining) + data_queue.qsize() + in_flight >= 5000


def test_streamer_delivers_in_order_to_fast_consumer():
    async def main():
        sdr = FakeSdr(blocks=200)
        data_queue = queue.Queue()
        streamer = SampleStreamer(sdr, data_queue, num_samples=8, buffer_blocks=1000)
        streamer.start()
        deadline = time.monotonic() + 5
        while data_queue.qsize() < 200 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        streamer.stop()
        await asyncio.wait_for(streamer.wait(), 1)
        return [data_queue.get_nowait() for _ in range(data_queue.qsize())], streamer

    items, streamer = asyncio.run(main())
    assert items == list(range(200))
    assert streamer.buffer.dropped == 0


def test_streamer_wait_raises_device_error():
    async def main():
        streamer = SampleStreamer(FakeSdr(error=IOError("usb gone")), queue.Queue(), 8)
        streamer.start()
        try:
            await asyncio.wait_for(streamer.wait(), 2)
        finally:
            streamer.stop()

    with pytest.raises(IOError, match="usb gone"):
        asyncio.run(main())
