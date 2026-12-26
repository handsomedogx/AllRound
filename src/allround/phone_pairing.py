"""One short-lived Android wireless debugging QR code per workstation."""

import secrets
from threading import Lock, Timer
from time import monotonic

import segno

from . import android

_LIFETIME = 120
_EXPIRED = "配对二维码已失效，请重新生成。"


def _discover(service: str) -> str | None:
    try:
        output = android._adb("mdns", "services", timeout=5)
    except android.AdbNotFound as exc:
        raise ValueError(str(exc)) from None
    except RuntimeError:
        raise ValueError("ADB 无法发现无线设备，请更新 Platform-Tools 或改用配对码。") from None
    addresses = set()
    for line in output.decode("utf-8", "replace").splitlines():
        fields = line.split()
        if (len(fields) == 3 and fields[0] == service
                and fields[1].removesuffix(".") == "_adb-tls-pairing._tcp"):
            addresses.add(fields[2])
    if len(addresses) > 1:
        raise ValueError("多台设备使用了同一二维码，请重新生成并只用一台手机扫码。")
    return next(iter(addresses), None)


class QrPairing:
    def __init__(self):
        self._lock = Lock()
        self._timer: Timer | None = None
        self._session = self._service = self._code = ""
        self._deadline = 0.0
        self._polling = False

    def _clear(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._session = self._service = self._code = ""
        self._polling = False

    def start(self) -> dict:
        # Android publishes S as the mDNS service name. Keep the client token independent.
        service = "studio-" + secrets.token_hex(5)
        code = secrets.token_urlsafe(16)
        session = secrets.token_urlsafe(24)
        try:
            qr = segno.make_qr(f"WIFI:T:ADB;S:{service};P:{code};;", error="m").png_data_uri(scale=6)
        except ValueError:
            raise ValueError("无法生成配对二维码，请重试。") from None
        with self._lock:
            self._clear()
            self._session, self._service, self._code = session, service, code
            self._deadline = monotonic() + _LIFETIME
            self._timer = Timer(_LIFETIME, self.cancel, args=(session,))
            self._timer.daemon = True
            self._timer.start()
        return {"qr": qr, "session": session, "expires_in": _LIFETIME}

    def cancel(self, session) -> bool:
        with self._lock:
            if not self._session or session != self._session:
                return False
            self._clear()
            return True

    def _check(self, session) -> None:
        if not self._session or session != self._session:
            raise ValueError(_EXPIRED)
        if monotonic() >= self._deadline:
            self._clear()
            raise ValueError(_EXPIRED)

    def poll(self, session) -> tuple[str, str] | None:
        with self._lock:
            self._check(session)
            if self._polling:
                return None
            self._polling = True
            service = self._service
        # A user may cancel or replace the code while ADB is looking up the service.
        try:
            address = _discover(service)
        except ValueError:
            self.cancel(session)
            raise
        with self._lock:
            self._check(session)
            if not address:
                self._polling = False
                return None
            code = self._code
            self._clear()  # Consume before adb pair, including on failed attempts.
            return address, code
