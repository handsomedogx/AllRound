"""Provision the matching Windows scrcpy client, server and bundled ADB."""

import hashlib
import io
import sys
import tempfile
import urllib.request
import zipfile
from http.client import HTTPException
from pathlib import Path
from uuid import uuid4

VERSION = "5.2"
FOLDER = f"scrcpy-win64-v{VERSION}"
TOOLS = Path(__file__).resolve().parents[2] / "data" / "tools"
SCRCPY = TOOLS / FOLDER / "scrcpy.exe"
URL = f"https://github.com/Genymobile/scrcpy/releases/download/v{VERSION}/{FOLDER}.zip"
SHA256 = "f5f70ed1f7fa09577f1b6d79743623bfd52f325c5e4d3c37eec6771d8234e0fa"
REQUIRED = (
    "scrcpy.exe", "scrcpy-server", "adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll",
    "avcodec-63.dll", "avformat-63.dll", "avutil-61.dll", "swresample-7.dll", "SDL3.dll", "libusb-1.0.dll",
)
REPAIR = f"请运行 install-scrcpy.bat 补装 scrcpy {VERSION}，完成后重试。"


def ready(directory):
    return all((directory / name).is_file() and (directory / name).stat().st_size for name in REQUIRED)


def install(tools=TOOLS):
    target = tools / FOLDER
    if ready(target):
        return
    tools.mkdir(parents=True, exist_ok=True)
    local = tools / (FOLDER + ".zip")
    print(f"正在安装 scrcpy {VERSION}，来源为 {local if local.is_file() else URL}", flush=True)
    with local.open("rb") if local.is_file() else urllib.request.urlopen(URL, timeout=20) as source:
        data = source.read(16 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("安装包 SHA-256 校验失败，未解压。")
    with tempfile.TemporaryDirectory(dir=tools) as temp:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(temp)
        staged = Path(temp) / FOLDER
        if not ready(staged):
            raise ValueError("安装包缺少必要文件。")
        if ready(target):
            return
        backup = tools / f"{FOLDER}.previous-{uuid4().hex}"
        if target.exists():
            target.rename(backup)
            print(f"原目录已保留在 {backup}")
        try:
            staged.rename(target)
        except OSError:
            if backup.exists() and not target.exists():
                backup.rename(target)
            raise
    print(f"scrcpy 已安装到 {target}")


if __name__ == "__main__":
    try:
        install()
    except (OSError, ValueError, HTTPException, zipfile.BadZipFile) as exc:
        print(f"scrcpy 安装失败，投屏和关屏值守暂不可用。{exc}", file=sys.stderr)
        print(f"离线安装请将 {URL} 保存到 data/tools/ 后运行 install-scrcpy.bat。", file=sys.stderr)
        sys.exit(1)
