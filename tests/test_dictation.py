import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from allround import dictation


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    def denied(*args, **kwargs):
        pytest.fail("unexpected microphone, ASR or download")

    monkeypatch.setattr(dictation, "default_local_asr_dir", lambda: tmp_path)
    monkeypatch.setattr(dictation, "iter_microphone_pcm16", denied)
    monkeypatch.setattr(dictation, "LocalSenseVoiceASR", denied)
    monkeypatch.setattr(dictation, "ensure_sensevoice_model", denied)


def test_download_is_separate_and_never_starts_recording(tmp_path, monkeypatch):
    def download(directory):
        assert directory == tmp_path
        (directory / "tokens.txt").write_bytes(b"test")
        (directory / "model.int8.onnx").write_bytes(b"test")

    assert not dictation.cached()
    with pytest.raises(RuntimeError, match="请先下载"):
        asyncio.run(dictation.transcribe_once(Event()))
    monkeypatch.setattr(dictation, "ensure_sensevoice_model", download)
    dictation.download()
    assert dictation.cached()
    (tmp_path / "model.int8.onnx").write_bytes(b"")
    assert not dictation.cached()


@pytest.mark.parametrize("manual", [True, False])
def test_local_transcription_after_microphone_closes(monkeypatch, tmp_path, manual):
    stop = Event()
    closed = []
    chunk = b"\x01\x00" * 480

    async def mic(*, sample_rate):
        assert sample_rate == 16000
        try:
            yield chunk
            if manual:
                stop.set()
                await asyncio.Event().wait()  # No further callback from a stalled device.
            else:
                yield chunk * 700  # More than 20 seconds.
        finally:
            closed.append("mic")

    class Recognizer:
        def __init__(self, config, *, auto_download):
            assert config.local_model_dir == str(tmp_path)
            assert auto_download is False

        async def transcribe(self, pcm, rate):
            assert closed == ["mic"]
            assert rate == 16000
            assert len(pcm) == (len(chunk) if manual else rate * 2 * 20)
            return SimpleNamespace(text="  听写完成  ")

        async def aclose(self):
            closed.append("asr")

    monkeypatch.setattr(dictation, "cached", lambda: True)
    monkeypatch.setattr(dictation, "iter_microphone_pcm16", mic)
    monkeypatch.setattr(dictation, "LocalSenseVoiceASR", Recognizer)
    assert asyncio.run(asyncio.wait_for(dictation.transcribe_once(stop), 1)) == "听写完成"
    assert closed == ["mic", "asr"]


@pytest.mark.parametrize("failure", ["device", "timeout", "cancel"])
def test_capture_failure_always_releases_stream(monkeypatch, failure):
    started, closed = Event(), Event()

    async def mic(**kwargs):
        try:
            started.set()
            if failure == "device":
                raise OSError("device unavailable")
            await asyncio.Event().wait()
            yield b""
        finally:
            closed.set()

    async def check():
        task = asyncio.create_task(dictation.transcribe_once(Event()))
        if failure == "cancel":
            while not started.is_set():
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="麦克风"):
                await task
        assert closed.is_set()

    if failure == "timeout":
        monkeypatch.setattr(dictation, "_SECONDS", 0.05)
    monkeypatch.setattr(dictation, "cached", lambda: True)
    monkeypatch.setattr(dictation, "iter_microphone_pcm16", mic)
    asyncio.run(asyncio.wait_for(check(), 2))
