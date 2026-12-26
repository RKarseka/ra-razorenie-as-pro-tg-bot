"""Manage the Android VM during bot operations."""

import json
import logging
import os
import ssl
import threading
import time
from contextlib import contextmanager
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)


class AndroidVM:
    def __init__(self):
        self.url = os.getenv("ANDROID_VM_API", "").rstrip("/")
        self.idle_seconds = int(os.getenv("ANDROID_VM_IDLE_SECONDS", "120"))
        self.lock = threading.RLock()
        self.users = 0
        self.timer = None
        self.generation = 0
        self.used = False
        self.pause_reason = None
        if self.url:
            self.tls = ssl.create_default_context(cafile=os.environ["ANDROID_VM_CA"])
            self.token = os.environ["ANDROID_VM_TOKEN"]

    def _request(self, path, method="GET"):
        req = Request(
            self.url + "/status/" + path,
            headers={"Authorization": "PVEAPIToken=" + self.token},
            method=method,
        )
        with urlopen(req, context=self.tls, timeout=8) as response:
            return json.load(response)["data"]

    @contextmanager
    def session(self):
        if not self.url:
            yield
            return
        with self.lock:
            self.users += 1
            self.generation += 1
            if self.timer:
                self.timer.cancel()
                self.timer = None
        try:
            yield
        finally:
            with self.lock:
                self.users -= 1
                if self.users == 0 and self.used:
                    delay = 0 if self.pause_reason else self.idle_seconds
                    self._schedule_pause(delay)

    def pause_after_session(self, reason="operation finished"):
        if self.url:
            with self.lock:
                if self.used and not self.pause_reason:
                    self.pause_reason = reason

    def _schedule_pause(self, delay):
        self.generation += 1
        self.timer = threading.Timer(
            delay, self._pause, (self.generation,)
        )
        self.timer.daemon = True
        self.timer.start()

    def _wait_state(self, expected, timeout=12):
        deadline = time.monotonic() + timeout
        while True:
            state = self._state()
            if state in expected:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"VM state is {state}; expected {' or '.join(expected)}")
            time.sleep(0.5)

    def wake(self):
        if not self.url:
            return False
        with self.lock:
            state = self._state()
            if state == "running":
                self.used = True
                return False
            if state == "stopped":
                self._request("start", "POST")
            elif state in {"paused", "suspended"}:
                self._request("resume", "POST")
            else:
                raise RuntimeError("VM unavailable: " + state)
            self.used = True
            self._wait_state({"running"})
            return True

    def _state(self):
        state = self._request("current")
        if state["status"] == "stopped":
            return "stopped"
        return state.get("qmpstatus") or state["status"]

    def status(self):
        if not self.url:
            return "disabled", False
        with self.lock:
            return self._state(), self.users > 0

    def manual_action(self, action):
        if not self.url:
            return "Управление Android не настроено."
        with self.lock:
            if self.users:
                return "Бот сейчас работает с Android. Попробуйте позже."
            state = self._state()
            if action == "pause" and state == "running":
                self._request("suspend", "POST")
                self._wait_state({"paused", "suspended", "stopped"})
                message = "v105 на паузе."
            elif action == "start" and state in {"paused", "suspended", "stopped"}:
                self._request("start" if state == "stopped" else "resume", "POST")
                self._wait_state({"running"})
                message = "v105 работает. Android может ещё загружаться."
            else:
                return "Состояние уже изменилось. Нажмите «Обновить»."

            self.generation += 1
            if self.timer:
                self.timer.cancel()
                self.timer = None
            self.used = False
            self.pause_reason = None
            return message

    def _pause(self, generation):
        with self.lock:
            if generation != self.generation or self.users:
                return
            self.timer = None
            try:
                if self._state() == "running":
                    self._request("suspend", "POST")
                    self._wait_state({"paused", "suspended", "stopped"})
                    log.info("Android VM paused (%s)", self.pause_reason or "idle timeout")
                self.used = False
                self.pause_reason = None
            except Exception:
                log.exception("Could not pause Android VM")
                self._schedule_pause(self.idle_seconds)

