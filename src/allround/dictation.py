"""One-shot, on-device dictation. Only download() may contact a model mirror."""

import asyncio
import threading
from contextlib import aclosing, suppress
from pathlib import Path

from skydive_agent.audio.asr import LocalSenseVoiceASR, default_local_asr_dir, ensure_sensevoice_model
from skydive_agent.audio.mic import iter_microphone_pcm16
from skydive_agent.config import ASRConfig

_RATE = 16_000
_SECONDS = 20


def _model_dir() -> Path:
    directory = default_local_asr_dir().resolve()
    project = Path(__file__).resolve().parents[2]
    if directory.is_relative_to(project) or directory.is_relative_to(project.parent / "MiniSkydive"):
        raise RuntimeError("请将用户语音缓存目录设在项目之外。")
    return directory


def cached() -> bool:
    try:
        directory = _model_dir()
        files = (directory / "model.int8.onnx", directory / "tokens.txt")
        return all(file.is_file() and file.stat().st_size > 0 for file in files)
    except (OSError, RuntimeError):
        return False


def download() -> None:
    """Call explicitly on a background thread after user confirmation."""
    try:
        ensure_sensevoice_model(_model_dir())
    except Exception as exc:
        raise RuntimeError("语音模型下载失败，请检查网络和用户缓存目录。") from exc
    if not cached():
        raise RuntimeError("语音模型文件不完整，请重新下载。")


async def _record(stop: threading.Event) -> bytes:
    pcm = bytearray()
    byte_limit = int(_RATE * _SECONDS) * 2

    async def listen():
        async with aclosing(iter_microphone_pcm16(sample_rate=_RATE)) as stream:
            async for chunk in stream:
                pcm.extend(chunk[: byte_limit - len(pcm)])
                if stop.is_set() or len(pcm) >= byte_limit:
                    return

    # Poll independently of incoming audio so that a silent or unplugged device can be stopped.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SECONDS
    listener = asyncio.create_task(listen())
    try:
        while not listener.done() and not stop.is_set():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.wait((listener,), timeout=min(remaining, 0.05))
    finally:
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener
    return bytes(pcm)


async def transcribe_once(stop: threading.Event) -> str:
    if not cached():
        raise RuntimeError("请先下载本地语音模型。")
    if stop.is_set():
        raise RuntimeError("听写已停止。")
    try:
        pcm = await _record(stop)
    except Exception as exc:
        raise RuntimeError("无法录音，请检查默认麦克风和 Windows 麦克风权限。") from exc
    if not pcm:
        raise RuntimeError("没有收到录音，请检查麦克风后重试。")
    try:
        config = ASRConfig(local_model_dir=str(_model_dir()))
        async with aclosing(LocalSenseVoiceASR(config, auto_download=False)) as recognizer:
            text = (await recognizer.transcribe(pcm, _RATE)).text.strip()
    except Exception as exc:
        raise RuntimeError("本地语音识别失败，请检查语音模型和运行环境。") from exc
    if not text:
        raise RuntimeError("没有识别到语音，请靠近麦克风再试。")
    return text
