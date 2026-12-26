"""Synthetic scrcpy 5.2 packets. Never send a real touch."""

import asyncio
import struct
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.websockets import WebSocketDisconnect

from allround.mirror import CONFIG, KEY, Mirror


def bridge():
    mirror = Mirror(Mock(), AsyncMock(), Mock(busy=False))
    mirror.size = (588, 1280)
    mirror.control = Mock(drain=AsyncMock())
    return mirror


def send(mirror, *events):
    mirror.ws.receive_json.side_effect = [*events, WebSocketDisconnect()]
    with pytest.raises(WebSocketDisconnect):
        asyncio.run(mirror.inputs())
    return [struct.unpack(">BBqiiHHHII", call.args[0]) for call in mirror.control.write.call_args_list]


def test_tap_and_drag():
    m = bridge()
    packets = send(m, [0, 10, 20, *m.size], [1, 10, 20, *m.size],
                   [0, 20, 40, *m.size], [2, 200, 600, *m.size], [1, 300, 700, *m.size])
    assert [p[1] for p in packets] == [0, 1, 0, 2, 1]
    assert packets[3] == (2, 2, -2, 200, 600, 588, 1280, 65535, 0, 0)
    assert packets[-1][7] == 0
    assert m.device._check.call_count == 2


def test_busy_stale_and_out_of_bounds():
    m = bridge()
    assert not send(m, [0, 588, 0, *m.size], [0, 2, 3, 1280, 588], [2, 1, 1, *m.size])
    m.worker.busy = True
    assert not send(m, [0, 10, 20, *m.size])
    m.device._check.assert_not_called()


def test_rotation_cancels_drag_and_prepends_config():
    async def run():
        m = bridge()
        m.point = (2, 4)
        m.reader = asyncio.StreamReader()
        m.reader.feed_data(struct.pack(">III", 0x80000000, 1280, 588))
        for flags, data in [(CONFIG, b"sps"), (KEY, b"idr"), (456, b"delta")]:
            m.reader.feed_data(struct.pack(">QI", flags, len(data)) + data)
        m.reader.feed_eof()
        with pytest.raises(asyncio.IncompleteReadError):
            await m.frames()
        assert m.control.write.call_args.args[0][1] == 3
        assert m.size == (1280, 588)
        assert [call.args[0] for call in m.ws.send_bytes.await_args_list] == [b"\x01spsidr", b"\x00delta"]
    asyncio.run(run())
