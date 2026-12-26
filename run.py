"""Entry point for a local AllRound checkout and its sibling MiniSkydive tree."""

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UPSTREAM = ROOT.parent / "MiniSkydive" / "src"
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT / "src"), str(UPSTREAM), str(UPSTREAM.parent)]

from allround.config import BASE_URL, HOST, PORT, ModelNotConfigured, Settings  # noqa: E402
from allround.workstation import BarPreference  # noqa: E402


def serve(settings: Settings) -> None:
    import uvicorn

    from allround.api import create_app

    def shutdown():
        server.should_exit = True

    # Reserve the desktop before any startup recovery or queued work runs.
    with socket.socket() as listener:
        try:
            listener.bind((HOST, PORT))
        except OSError as exc:
            raise RuntimeError(f"无法绑定本机端口 {PORT}，请检查是否有其他服务正在使用。") from exc
        app = create_app(
            settings, shutdown=shutdown,
            show_bar=(lambda: show_companion(settings)) if os.name == "nt" else None,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=HOST,
                port=PORT,
                access_log=False,
                proxy_headers=False,
                ws="websockets-sansio",
                ws_max_size=1024,
                ws_per_message_deflate=False,
                lifespan="on",
                timeout_keep_alive=3,
                workers=1,
            )
        )
        server.run(sockets=[listener])


def call(path: str, mode: str = "", only_if_idle: bool = False) -> dict:
    conn = http.client.HTTPConnection(HOST, PORT, timeout=8 if path == "/api/shutdown" else 2)
    try:
        if mode:
            headers = {"Content-Type": "application/json", "X-AllRound": "1", "X-AllRound-Mode": mode}
            conn.request("POST", path, json.dumps({"only_if_idle": only_if_idle}), headers)
        else:
            conn.request("GET", path)
        res = conn.getresponse()
        payload = json.loads(res.read())
        if not isinstance(payload, dict) or res.status != 200:
            if res.status == 409:
                raise RuntimeError("旧版工作站仍有任务，请等待队列空闲后再启动。")
            raise RuntimeError(f"端口 {PORT} 没有返回有效的 AllRound 状态。")
        return payload
    finally:
        conn.close()


def status() -> dict | None:
    # On Windows a refused loopback connection can take several seconds. A
    # successful bind tells us immediately that nobody owns the endpoint.
    with socket.socket() as probe:
        try:
            probe.bind((HOST, PORT))
        except OSError:
            pass
        else:
            return None
    try:
        info = call("/api/status")
    except ConnectionRefusedError:
        return None
    except (ValueError, http.client.HTTPException, TimeoutError):
        raise RuntimeError(f"无法从端口 {PORT} 确认 AllRound 状态，请检查服务。") from None
    if info.get("app") != "AllRound" or info.get("mode") not in {"live", "local"}:
        raise RuntimeError(f"端口 {PORT} 被其他应用占用。")
    return info


def stop(mode: str, *, only_if_idle=False) -> None:
    call("/api/shutdown", mode, only_if_idle=only_if_idle)
    for _ in range(80):
        time.sleep(0.15)
        try:
            if not status():
                return
        except ConnectionResetError:
            continue
    raise RuntimeError("服务还在停止中，请稍后检查状态。")


def show_companion(settings: Settings) -> None:
    with (settings.data_root / "bar.log").open("ab") as log:
        child = subprocess.Popen(
            [sys.executable, "-B", "-u", "-X", "utf8", str(ROOT / "run.py"), "bar"],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    try:
        code = child.wait(timeout=1.8)
    except subprocess.TimeoutExpired:
        return
    if code:
        raise RuntimeError("无法打开悬浮条，请查看 data/bar.log。")


def run_bar() -> None:
    import msvcrt

    lock = ROOT / "data" / "bar.lock"
    with lock.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return  # One bar per checkout. Closing the process releases the lock.
        from allround.companion import FloatingBar

        state = status()
        if not state or "active_task" not in state:
            raise RuntimeError("请重启工作站以加载支持悬浮条的服务。")
        if state.get("bar_enabled") is False:
            return
        FloatingBar(state).run()


def startup_settings() -> Settings:
    try:
        return Settings.load(True)
    except ModelNotConfigured:
        pass
    except (OSError, ValueError):
        print("无法读取原模型配置，请在配置页检查并重新保存。", file=sys.stderr)
    # First launch still uses the same database. Saving the model starts the queue.
    return Settings()


def start(settings: Settings, current: dict | None, show_ui: bool, web: bool = False) -> dict:
    if current and current["mode"] != settings.mode:
        stop(current["mode"], only_if_idle=True)
        current = None
    if current is None:
        settings.data_root.mkdir(exist_ok=True)
        cmd = [sys.executable, "-B", "-u", str(ROOT / "run.py"), "serve"]
        with (settings.data_root / "server.log").open("ab") as log:
            child = subprocess.Popen(
                cmd,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                env={**os.environ, "PYTHONUTF8": "1"},
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            time.sleep(0.2)
            current = status()
            if current or child.poll() is not None:
                break
    if not current or current["mode"] != settings.mode or not (current.get("ready") or current.get("needs_setup")):
        raise RuntimeError("服务未能就绪，请查看 data/server.log。")
    needs_setup = current.get("needs_setup", False)
    url = BASE_URL + "/#model" if needs_setup else BASE_URL
    print(f"AllRound   {url}")
    if show_ui and os.name == "nt" and BarPreference.load(settings.data_root).bar_enabled:
        show_companion(settings)
    if show_ui and (needs_setup or web or os.name != "nt"):
        webbrowser.open(url)
    return current


def open_settings_page(section: str, *, show_ui: bool = True) -> None:
    current = status()
    if not current or current["mode"] != "live":
        current = start(startup_settings(), current, show_ui=False)
    if current.get("needs_setup"):
        section = "model"
    title = {"model": "模型配置", "settings": "工作站设置", "": "Web 控制台"}[section]
    url = BASE_URL + "/" + ("#" + section if section else "")
    print(f"{title}   {url}")
    if show_ui:
        webbrowser.open(url)


def main() -> None:
    parser = argparse.ArgumentParser(description="AllRound Windows 工作站，首次启动时请保存视觉模型配置。")
    parser.add_argument(
        "action", nargs="?", choices=["start", "serve", "stop", "status", "bar"], default="start"
    )
    parser.add_argument("--live", action="store_true", help=argparse.SUPPRESS)  # Legacy shortcuts.
    page = parser.add_mutually_exclusive_group()
    page.add_argument("--configure", action="store_true", help="打开本机模型配置窗口")
    page.add_argument("--settings", action="store_true", help="打开工作站设置和手机管理")
    page.add_argument("--console", action="store_true", help="打开当前工作站的 Web 控制台")
    parser.add_argument("--no-ui", "--no-browser", action="store_true", help="仅启动后台服务")
    parser.add_argument("--web", action="store_true", help="同时打开会话历史网页")
    args = parser.parse_args()
    if args.action == "bar":
        if not args.no_ui:
            run_bar()
        return
    if args.action == "status":
        print(json.dumps(status() or {"ready": False}, ensure_ascii=False, indent=2))
        return
    if args.action == "stop":
        current = status()
        if current:
            stop(current["mode"])
        print("AllRound 已停止。")
        return
    if not (UPSTREAM / "skydive_agent" / "agent" / "runtime.py").is_file():
        raise RuntimeError("请将 MiniSkydive 源码目录放在 AllRound 旁边。")
    if args.action == "start" and (args.configure or args.settings or args.console):
        section = "model" if args.configure else "settings" if args.settings else ""
        open_settings_page(section, show_ui=not args.no_ui)
        return
    settings = startup_settings()
    if args.action == "serve":
        serve(settings)
    else:
        start(settings, status(), not args.no_ui, args.web)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, ImportError, http.client.HTTPException) as error:
        print(f"AllRound 启动器错误：{error}", file=sys.stderr)
        sys.exit(1)
