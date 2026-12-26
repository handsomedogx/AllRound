"""Local scrcpy 5.2 H.264 and single-touch bridge."""

import asyncio
import json
import secrets
import struct
import subprocess
from contextlib import suppress

from starlette.websockets import WebSocketDisconnect

from .android import AndroidDevice, _executable
from .scrcpy_install import REPAIR, SCRCPY, VERSION

SESSION, CONFIG, KEY = 1 << 63, 1 << 62, 1 << 61


class Mirror:
    def __init__(self, device, ws, worker):
        self.device, self.ws, self.worker = device, ws, worker
        self.size = None
        self.point = None
        self.control = None
        self.video = None
        self.process = None
        self.port = None
        self.scid = f"{secrets.randbits(31):08x}"
        self.jar = f"/data/local/tmp/allround-{self.scid}.jar"

    async def connect(self):
        server = SCRCPY.with_name("scrcpy-server")
        if not server.is_file():
            raise RuntimeError(REPAIR)
        d = self.device
        await asyncio.to_thread(d._check)
        await asyncio.to_thread(d._run, "push", str(server), self.jar)
        port = await asyncio.to_thread(d._run, "forward", "tcp:0", "localabstract:scrcpy_" + self.scid)
        self.port = int(port.strip())
        self.process = await asyncio.create_subprocess_exec(
            _executable(), "-t", d._transport, "shell", "CLASSPATH=" + self.jar, "app_process", "/",
            "com.genymobile.scrcpy.Server", VERSION, "scid=" + self.scid, "audio=false",
            "tunnel_forward=true", "send_device_meta=false", "power_on=false", "cleanup=false",
            "clipboard_autosync=false", "max_size=1280", "max_fps=30", "video_bit_rate=4000000",
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        async with asyncio.timeout(10):
            while self.process.returncode is None:
                reader, self.video = await asyncio.open_connection("127.0.0.1", self.port)
                try:
                    if await reader.read(1) == b"\0":
                        break
                except ConnectionResetError:
                    pass
                self.video.close()
                await asyncio.sleep(.1)
            else:
                raise RuntimeError("scrcpy 服务启动失败，请检查版本和调试权限。")
            self.messages, self.control = await asyncio.open_connection("127.0.0.1", self.port)
            if await reader.readexactly(4) != b"h264":
                raise RuntimeError("手机未提供 H.264 视频。")
            self.reader = reader

    def touch(self, action, x, y):
        w, h = self.size
        self.control.write(struct.pack(">BBqiiHHHII", 2, action, -2, x, y, w, h,
                                       65535 if action in (0, 2) else 0, 0, 0))
        self.point = (x, y) if action in (0, 2) else None

    def cancel(self):
        if self.point is not None:
            self.touch(3, *self.point)

    async def frames(self):
        config = b""
        while True:
            header = await self.reader.readexactly(12)
            flags, length = struct.unpack(">QI", header)
            if flags & SESSION:
                self.cancel()
                self.size = struct.unpack(">II", header[4:])
                if not all(0 < n <= 4096 for n in self.size):
                    raise RuntimeError("投屏尺寸无效。")
                config = b""
                await self.ws.send_json({"size": self.size})
                continue
            if not self.size or not 0 < length <= 8_000_000:
                raise RuntimeError("投屏数据无效。")
            payload = await self.reader.readexactly(length)
            if flags & CONFIG:
                config = payload
            else:
                key = bool(flags & KEY)
                await self.ws.send_bytes(bytes([key]) + (config if key else b"") + payload)

    async def inputs(self):
        while True:
            data = await self.ws.receive_json()
            if not isinstance(data, list) or len(data) != 5 or any(type(v) is not int for v in data):
                raise ValueError
            action, x, y, w, h = data
            if (w, h) != self.size or not (0 <= x < w and 0 <= y < h) or action not in range(4):
                self.cancel()
                continue
            if self.worker.busy:
                self.cancel()
                if action == 0:
                    await self.ws.send_json({"notice": "任务执行中，暂时只读"})
                continue
            if action == 0:
                self.cancel()
                await asyncio.to_thread(self.device._check)
                if self.worker.busy or self.size != (w, h):
                    continue
            elif self.point is None:
                continue
            self.touch(action, x, y)
            await self.control.drain()

    async def monitor(self):
        while True:
            await asyncio.sleep(1)
            await asyncio.to_thread(self.device._check)
            if self.worker.busy:
                self.cancel()

    async def run(self):
        await self.connect()
        tasks = [asyncio.create_task(fn()) for fn in (self.frames, self.inputs, self.monitor)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        if self.control:
            with suppress(OSError, RuntimeError):
                self.cancel()
            self.control.close()
        if self.video:
            self.video.close()
        if self.process and self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
            await self.process.wait()
        d = self.device
        with suppress(RuntimeError):
            await asyncio.to_thread(d._verify_transport)
            if self.port:
                with suppress(RuntimeError):
                    await asyncio.to_thread(d._run, "forward", "--remove", f"tcp:{self.port}")
            await asyncio.to_thread(d._shell, "rm", "-f", self.jar)


async def serve_mirror(ws, active):
    await ws.accept()
    mirror = None
    try:
        async with asyncio.timeout(6):
            serial = await ws.receive_json()
        if not isinstance(serial, str) or not 0 < len(serial) <= 256:
            raise ValueError
        if serial in active:
            raise RuntimeError("该手机已在其他窗口投屏，请先停止。")
        active.add(serial)
        try:
            device = await asyncio.to_thread(AndroidDevice, serial)
            mirror = Mirror(device, ws, ws.app.state.worker)
            await mirror.run()
        finally:
            active.discard(serial)
    except WebSocketDisconnect:
        return
    except (OSError, EOFError, ValueError, RuntimeError, KeyError, json.JSONDecodeError) as exc:
        with suppress(WebSocketDisconnect, RuntimeError):
            await ws.send_json({"error": str(exc) if isinstance(exc, RuntimeError) else "投屏中断，请重新连接。"})
            await ws.close()
    finally:
        if mirror:
            await mirror.close()
