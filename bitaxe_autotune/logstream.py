"""WebSocket log stream: feeds CoreWatcher with per-core hits.

Connects to ws://<ip>/api/ws (the same log feed the AxeOS web UI shows) and
parses `asic_result` lines such as (one log line in ESP-Miner v2.15.4):

  I (590528459) asic_result: ID: 15, ASIC nr: 0, Core: 97/14, ver: 2003C000 Nonce 295CA3C3 diff 838.5 of 2048.

In `Core: 97/14`, 97 is the core ID and 14 is the small-core ID. The second
number is NOT a core total (ESP-Miner v2.15.4 asic_result_task.c).

Requires `websocket-client` (the only non-stdlib dependency). The import is
lazy and failure is non-fatal: without the library, core watching is simply
disabled while tuning keeps running.
"""

import base64
import logging
import re
import threading
import time

logger = logging.getLogger(__name__)

RESULT_RE = re.compile(
    r"asic_result.*?ASIC\s*nr:?\s*(\d+).*?[Cc]ore:?\s*(\d+)\s*/\s*(\d+)",
    re.IGNORECASE)


class LogStream(threading.Thread):
    """Streams /api/ws log lines and reports per-core hits."""

    def __init__(self, ip, password=None, on_result=None,
                 reconnect_s=5.0, name="logstream", ws_path="/api/ws"):
        super().__init__(name=name, daemon=True)
        self.ip = ip
        self.password = password
        self.on_result = on_result
        self.reconnect_s = reconnect_s
        self.ws_path = ws_path  # v2.4: configurable from global.api.ws_path
        self.connected_at = None
        self._halt = threading.Event()

    def stop(self):
        self._halt.set()

    def run(self):
        try:
            import websocket  # websocket-client
        except ImportError:
            logger.warning(
                "websocket-client is not installed; core watching disabled "
                "for %s (pip install websocket-client)", self.ip)
            return

        headers = []
        if self.password:
            # same Basic auth as the HTTP API: empty user, password as-is
            token = base64.b64encode(f":{self.password}".encode()).decode()
            headers.append(f"Authorization: Basic {token}")

        while not self._halt.is_set():
            try:
                url = f"ws://{self.ip}{self.ws_path}"
                ws = websocket.WebSocketApp(
                    url,
                    header=headers,
                    on_open=lambda w: self._on_open(),
                    on_message=self._on_message,
                    on_error=lambda w, err: logger.debug(
                        "ws %s error: %s", self.ip, err),
                    on_close=lambda w, code, msg: logger.debug(
                        "ws %s closed: %s %s", self.ip, code, msg))
                ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as err:  # noqa: BLE001 - defensive on sockets
                logger.debug("ws %s crashed: %s", self.ip, err)
            self.connected_at = None
            if not self._halt.is_set():
                self._halt.wait(self.reconnect_s)

    def _on_open(self):
        self.connected_at = time.monotonic()
        logger.info("log stream connected: %s", self.ip)

    def _on_message(self, _ws, message):
        if not self.on_result:
            return
        if isinstance(message, bytes):  # binary frame: decode defensively
            message = message.decode("utf-8", "replace")
        if not isinstance(message, str):
            return
        for match in RESULT_RE.finditer(message):
            try:
                # group 1 = ASIC index, group 2 = core_id. Group 3 is
                # small_core_id and must never be used as a core count.
                self.on_result(int(match.group(1)), int(match.group(2)),
                               message)
            except (ValueError, TypeError):
                continue
