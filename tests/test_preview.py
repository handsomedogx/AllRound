"""Exercise in-memory SSE delivery with synthetic samples only."""

import asyncio
import json

from allround.preview import ModelPreview


async def read(stream):
    chunk = await asyncio.wait_for(anext(stream), 0.5)
    assert chunk.startswith(b"data: ") and chunk.endswith(b"\n\n")
    return json.loads(chunk[6:])


def test_slow_reader_sees_only_current_snapshot_and_task_boundaries():
    async def check():
        hub = ModelPreview()
        stream = hub.stream()
        assert (await read(stream))["state"] == "clear"
        old = hub.start("A")
        assert (await read(stream))["call_id"] == 0
        old(1, "动作生成", "start", "")
        assert (await read(stream))["state"] == "start"
        for index in range(2000):
            old(1, "动作生成", "delta", "A" * 6000 + f"\n{index}")
        current = await read(stream)
        assert len(current["text"]) == 4096 and current["text"].endswith("\n1999")
        assert await read(hub.stream()) == current
        old(2, "结果复核", "start", "")
        old(1, "动作生成", "done", "STALE")
        assert (await read(stream))["call_id"] == 2
        hub.clear()
        new = hub.start("B")
        new(1, "动作生成", "done", "SYNTHETIC_B")
        old(3, "结果复核", "delta", "STALE")
        assert (await read(stream))["state"] == "clear"
        latest = await read(stream)
        assert latest["task_id"] == "B" and latest["text"] == "SYNTHETIC_B"
        hub.close()
        assert (await read(stream))["state"] == "clear"
        assert await anext(stream, None) is None

    asyncio.run(check())


def test_first_sample_wakes_waiting_readers_before_next_sampling_interval(monkeypatch):
    monkeypatch.setattr("allround.preview._INTERVAL", 5.0)

    async def check():
        hub = ModelPreview()
        publish = hub.start("A")
        readers = [hub.stream(), hub.stream()]
        for stream in readers:
            assert (await read(stream))["state"] == "start"
        pending = [asyncio.create_task(anext(stream)) for stream in readers]
        await asyncio.sleep(0)
        publish(1, "动作生成", "delta", "SYNTHETIC_1")
        chunks = await asyncio.wait_for(asyncio.gather(*pending), 0.5)
        assert all(b"SYNTHETIC_1" in frame for frame in chunks)
        hub.close()

    asyncio.run(check())
