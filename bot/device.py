"""Device control over network ADB: Lexa Fake GPS intents + UI automation in Allsports.

Verified against com.lexa.fakegps 2.1.2 (decompiled):
  FakeGPSService handles intents com.lexa.fakegps.START / com.lexa.fakegps.STOP.
  START extras: "lat" and "long" as string extras, optional bool "no_history".
"""

from __future__ import annotations

import io
import logging
import math
import random
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

log = logging.getLogger(__name__)

ADB = "adb"
FAKEGPS_START = "com.lexa.fakegps.START"
FAKEGPS_STOP = "com.lexa.fakegps.STOP"
FAKEGPS_SERVICE = "com.lexa.fakegps/.FakeGPSService"
EARTH_RADIUS_M = 6_371_000
LOCATION_JITTER_MIN_M = 10
LOCATION_JITTER_MAX_M = 30


class DeviceError(RuntimeError):
    pass


class CheckinCancelled(DeviceError):
    """Raised inside the check-in flow when a newer request supersedes it."""


class AlreadyVisited(DeviceError):
    """The app shows 'Вы уже совершили визит сегодня' — a confirmed
    visit from earlier today; the geo list is replaced by that screen."""

    def __init__(self):
        super().__init__(
            "визит сегодня уже был — список объектов откроется завтра")


_VISITED_RE = "(?is).*уже\s*совершили\s*визит.*"


def _visited_screen(d) -> bool:
    """True when the 'already visited today' screen is showing instead
    of the geo list — it replaces the 'Новый визит' tab content."""
    return (d(descriptionMatches=_VISITED_RE).exists
            or d(textMatches=_VISITED_RE).exists)


@dataclass
class Step:
    name: str
    screenshot: bytes | None = None


def jitter_location(lat: float, lon: float) -> tuple[float, float, float]:
    distance_m = random.uniform(LOCATION_JITTER_MIN_M, LOCATION_JITTER_MAX_M)
    bearing = random.uniform(0, 2 * math.pi)
    angular_distance = distance_m / EARTH_RADIUS_M
    lat_rad = math.radians(lat)
    lon_rad = math.radians(lon)

    jittered_lat = math.asin(
        math.sin(lat_rad) * math.cos(angular_distance)
        + math.cos(lat_rad) * math.sin(angular_distance) * math.cos(bearing)
    )
    jittered_lon = lon_rad + math.atan2(
        math.sin(bearing) * math.sin(angular_distance) * math.cos(lat_rad),
        math.cos(angular_distance) - math.sin(lat_rad) * math.sin(jittered_lat),
    )

    return math.degrees(jittered_lat), math.degrees(jittered_lon), distance_m


class Device:
    def __init__(self, serial: str, allsports_pkg: str = "by.allsports.holder",
                 pin: str = "", profile: str = "phone"):
        self.serial = serial
        self.allsports_pkg = allsports_pkg
        self.pin = pin
        self.profile = profile
        self.real_location = False
        # (req_lat, req_lon, act_lat, act_lon, offset_m) of the last spoof
        self.last_spoof: tuple | None = None
        self._cancel = threading.Event()

    def cancel(self) -> None:
        """Abort the in-flight check-in at its next wait point."""
        self._cancel.set()

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise CheckinCancelled("superseded by a newer request")

    # ---------- raw adb ----------

    def _adb(self, *args: str, timeout: int = 30) -> str:
        cmd = [ADB, "-s", self.serial, *args]
        log.info("adb %s", " ".join(args))
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise DeviceError(f"adb {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
        return r.stdout

    def connect(self) -> str:
        out = self._try_connect()
        if not self._connected():
            # Possibly a stale adb-server session — drop and retry once.
            subprocess.run(
                [ADB, "disconnect", self.serial],
                capture_output=True, text=True, timeout=15,
            )
            out = self._try_connect()
        if not self._connected():
            raise DeviceError(f"adb connect: {out}")
        return out

    def _connected(self) -> bool:
        result = subprocess.run(
            [ADB, "-s", self.serial, "get-state"],
            capture_output=True, text=True, timeout=8,
        )
        return result.returncode == 0 and result.stdout.strip() == "device"

    def boot_completed(self) -> bool:
        return self._adb("shell", "getprop", "sys.boot_completed", timeout=5).strip() == "1"

    def package_installed(self, package: str) -> bool:
        result = subprocess.run(
            [ADB, "-s", self.serial, "shell", "pm", "path", package],
            capture_output=True, text=True, timeout=8,
        )
        return result.returncode == 0 and result.stdout.startswith("package:")

    def _try_connect(self) -> str:
        r = subprocess.run(
            [ADB, "connect", self.serial], capture_output=True, text=True, timeout=15
        )
        return (r.stdout + r.stderr).strip()

    # ---------- fake gps ----------

    def _fakegps_user(self, action: str) -> tuple[str, ...]:
        if self.profile != "redroid":
            return ()
        for attempt in range(5):
            out = self._adb(
                "shell", "cmd", "package", "query-services", "--brief",
                "--user", "0", "-a", action, "-n", FAKEGPS_SERVICE, timeout=5,
            )
            if FAKEGPS_SERVICE in out:
                return ("--user", "0")
            if attempt < 4:
                time.sleep(1)
        raise DeviceError("FakeGPS service unavailable for Android user 0")

    def set_location(self, lat: float, lon: float, jitter: bool = True) -> None:
        if self.real_location:
            raise DeviceError("FakeGPS отключён в настройках.")
        if jitter:
            actual_lat, actual_lon, offset_m = jitter_location(lat, lon)
            log.info(
                "location jitter: %.1fm; requested=%.7f,%.7f actual=%.7f,%.7f",
                offset_m,
                lat,
                lon,
                actual_lat,
                actual_lon,
            )
        else:
            actual_lat, actual_lon, offset_m = lat, lon, 0.0
            log.info("location set exact: %.7f,%.7f", lat, lon)
        self.last_spoof = (lat, lon, actual_lat, actual_lon, offset_m)
        self._adb(
            "shell", "am", "start-foreground-service", *self._fakegps_user(FAKEGPS_START),
            "-a", FAKEGPS_START,
            "-n", FAKEGPS_SERVICE,
            "--es", "lat", str(actual_lat),
            "--es", "long", str(actual_lon),
        )

    def stop_fakegps(self):
        self.last_spoof = None
        self._adb("shell", "am", "force-stop", "com.lexa.fakegps", timeout=10)

    @staticmethod
    def has_fresh_location(report, uptime):
        # Android 13 reports elapsedRealtime as a duration since boot.
        providers = report.split("Location Provider Managers:", 1)[-1]
        if re.search(r"(?m)^\s*\w+ provider \[mock\]:", providers):
            return False
        fresh = False
        for line in providers.splitlines():
            if "last location=Location[" not in line:
                continue
            if re.search(r"\bmock\b", line, re.I):
                return False
            if not re.search(r"Location\[(gps|network) ", line):
                continue
            stamp = re.search(r"\bet=\+([0-9dhms]+)(?=\s|\])", line)
            if not stamp:
                continue
            parts = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?(?:(\d+)ms)?", stamp[1])
            if not parts:
                continue
            seconds = sum(int(n or 0) * scale for n, scale in
                          zip(parts.groups(), (86400, 3600, 60, 1, 0.001)))
            if 0 <= uptime - seconds <= 60:
                fresh = True
        return fresh

    def verify_real_location(self, wait=0):
        enabled = self._adb("shell", "cmd", "location", "is-location-enabled", timeout=5)
        if enabled.strip() != "true":
            raise DeviceError("Геолокация Android выключена или недоступна. Запрос не отправлен.")
        deadline = time.monotonic() + wait
        while True:
            report = self._adb("shell", "dumpsys", "location", timeout=10)
            uptime = float(self._adb("shell", "cat", "/proc/uptime", timeout=5).split()[0])
            if self.has_fresh_location(report, uptime):
                return
            if time.monotonic() >= deadline:
                raise DeviceError("Android не подтвердил свежую позицию GPS или сети без имитации. "
                                  "Проверьте источник геолокации устройства. Запрос не отправлен.")
            time.sleep(2)

    def clear_location(self) -> None:
        if self.real_location:
            return
        self._adb(
            "shell", "am", "start-foreground-service", *self._fakegps_user(FAKEGPS_STOP),
            "-a", FAKEGPS_STOP,
            "-n", FAKEGPS_SERVICE,
        )

    # ---------- apps ----------

    def wake_and_unlock(self) -> None:
        if self.profile == "redroid":
            return
        cmds = ["input keyevent KEYCODE_WAKEUP", "sleep 1"]
        if self.pin:
            # Swipe up to reveal the PIN field, type it, confirm.
            cmds += ["input swipe 540 1800 540 600", "sleep 1",
                     f"input text '{self.pin}'", "input keyevent 66",
                     "sleep 1"]
        cmds.append("wm dismiss-keyguard")
        self._adb("shell", "; ".join(cmds))

    def open_allsports(self) -> None:
        if self.profile == "redroid":
            main = "android.intent.action.MAIN"
            launcher = "android.intent.category.LAUNCHER"
            resolved = self._adb(
                "shell", "cmd", "package", "resolve-activity", "--brief",
                "--user", "0", "-a", main, "-c", launcher, self.allsports_pkg,
                timeout=8,
            )
            component = next(
                (line.strip() for line in resolved.splitlines()
                 if line.startswith(self.allsports_pkg + "/")),
                None,
            )
            if component is None:
                raise DeviceError("All Sports launcher activity unavailable for Android user 0")
            for attempt in range(2):
                try:
                    out = self._adb(
                        "shell", "am", "start", "-W", "--user", "0",
                        "-a", main, "-c", launcher, "-n", component, timeout=20,
                    )
                except subprocess.TimeoutExpired:
                    out = "Status: timeout (ADB)"
                except DeviceError as error:
                    if "status: timeout" not in str(error).casefold():
                        if attempt:
                            raise DeviceError(f"Повторный запуск All Sports не удался: {error}") from error
                        raise
                    out = str(error)

                if "status: ok" in out.casefold():
                    return
                if "status: timeout" not in out.casefold():
                    prefix = "Повторный запуск All Sports" if attempt else "Запуск All Sports"
                    raise DeviceError(f"{prefix} не удался: {out.strip()}")
                log.warning("All Sports launch timed out (attempt %s); checking the actual screen", attempt + 1)
                if self._wait_discovery(self._allsports_visit_screen_visible, timeout=7):
                    log.info("All Sports UI is ready despite the launch timeout")
                    return
                if not attempt:
                    log.info("All Sports UI is still missing; restarting the app once")
                    self.close_allsports()
            raise DeviceError("Android не показал готовый экран All Sports после двух попыток запуска.")

        self._adb(
            "shell", "monkey", "-p", self.allsports_pkg,
            "-c", "android.intent.category.LAUNCHER", "1",
        )

    def _allsports_visit_screen_visible(self, xml):
        markers = ("новый визит", "вход по локац", "уже совершили визит",
                   "new visit", "new check-in", "enter by location")
        return any(marker in label.casefold()
                   for node in self._discovery_nodes(xml)
                   for label in self._node_labels(node)
                   for marker in markers)

    def close_allsports(self) -> None:
        self._adb("shell", "am", "force-stop", self.allsports_pkg)

    def lock_screen(self) -> None:
        """Screen off + lock — keyguard comes up next wake."""
        if self.profile == "redroid":
            return
        try:
            self._adb("shell", "input keyevent KEYCODE_SLEEP", timeout=10)
        except Exception:
            log.exception("lock_screen failed")

    def stop_visit(self) -> None:
        """Cancel the spoof and close Allsports."""
        if self.profile == "redroid":
            self.close_allsports()
            time.sleep(3)
            self.clear_location()
        else:
            self.clear_location()
            self.close_allsports()

    def cleanup(self) -> None:
        """End-of-flow teardown: drop the spoof, close the app and lock
        the screen. Never raises — runs at every exit path."""
        try:
            self.stop_visit()
        except Exception:
            log.exception("cleanup failed")
        self.lock_screen()

    def screenshot(self) -> bytes:
        r = subprocess.run(
            [ADB, "-s", self.serial, "exec-out", "screencap", "-p"],
            capture_output=True, timeout=30,
        )
        if r.returncode != 0 or not r.stdout:
            raise DeviceError(f"screencap failed: {r.stderr.decode(errors='replace')}")
        return r.stdout

    def current_app(self) -> str:
        return self._adb(
            "shell", "dumpsys", "window"
        ).split("mCurrentFocus=")[-1].splitlines()[0]

    # ---------- check-in flow ----------

    def prepare_checkin(self, place_name: str, lat: float, lon: float,
                        on_step=None, service: str | None = None,
                        jitter: bool = True):
        # Open the venue and verify the service without submitting a request.
        import uiautomator2 as u2

        steps: list[Step] = []

        def step(name: str):
            log.info("step: %s", name)
            self._check_cancel()
            if on_step:
                on_step(name)

        step("wake_and_unlock")
        self.wake_and_unlock()
        time.sleep(1)

        step("set_location")
        if self.real_location:
            self.stop_fakegps()
        else:
            self.set_location(lat, lon, jitter=jitter)
            time.sleep(8)

        step("open_allsports")
        self.open_allsports()
        time.sleep(6)

        d = u2.connect(self.serial)
        steps.append(Step("allsports_home", self.screenshot()))

        step("new_checkin_tab")

        # Venue desc is "Название\nАдрес". Strict match only: the row's
        # normalized title must equal the saved name — no fuzzy fallback,
        # so a near-miss can never tap the wrong venue.
        norm = self._norm
        want = norm(place_name)
        seen: set[str] = set()

        def find_venue():
            def match(title: str) -> bool:
                n = norm(title)
                if n:
                    seen.add(n)
                return n == want
            return self._xml_find(d, match)

        # An empty nearby list can also mean no venue is in range.
        empty_re = "(?i).*объектов поблизости не найдено.*"

        def list_empty() -> bool:
            return (d(descriptionMatches=empty_re).exists
                    or d(textMatches=empty_re).exists)

        # «Вы уже совершили визит сегодня» — a confirmed visit from earlier
        # today replaces the geo list entirely, so there is nothing to
        # search: count it as the confirmed outcome and stop.
        def already_visited() -> bool:
            return _visited_screen(d)

        target = None
        for app_try in range(3):
            if app_try:
                step(f"restart_app_{app_try + 1}")  # reports progress too
                self.close_allsports()
                time.sleep(2)
                if not self.real_location:
                    self.set_location(lat, lon, jitter=jitter)
                    time.sleep(3)
                self.open_allsports()
                time.sleep(6)
            if self.real_location:
                self.verify_real_location(wait=12)
            try:
                self._open_geo_list(d)
            except AlreadyVisited:
                break
            except DeviceError:
                if app_try < 2:
                    continue
                raise
            time.sleep(3)
            steps.append(Step("venue_list", self.screenshot()))

            step("select_venue")
            # The list loads asynchronously after the location changes —
            # poll for a while, then scroll to the bottom.
            deadline = time.time() + 20
            while (target is None and time.time() < deadline
                   and not list_empty() and not already_visited()):
                self._check_cancel()
                target = find_venue()
                if target is None:
                    time.sleep(1)
            for _ in range(6):
                if (target is not None or list_empty() or already_visited()
                        or not d(scrollable=True).exists):
                    break
                before = d.dump_hierarchy()
                d(scrollable=True).scroll.forward()
                time.sleep(1)
                self._check_cancel()
                target = find_venue()
                if d.dump_hierarchy() == before:
                    break
            if target is not None:
                break
            # Miss or an empty list — restart the app on the next pass.
        if target is not None:
            d.click(*target)
        steps.append(Step("venue_selected", self.screenshot()))
        if target is None:
            if already_visited():
                raise AlreadyVisited()
            listed = "\n".join(f"  - {t}" for t in sorted(seen)) or "  (пусто)"
            raise DeviceError(
                f"venue '{place_name}' not found in geo list. Saw:\n{listed}")

        if self.real_location:
            self.verify_real_location()
        step("verify_ready")
        if d.app_current().get("package") != self.allsports_pkg:
            raise DeviceError("All Sports не на переднем плане.")
        if service is not None:
            self._find_visit_service(d, service)
        else:
            self._verify_visit_button(d)
        self._check_cancel()
        log.info("Visit preparation verified on the live All Sports screen")
        return d, steps

    def _verify_visit_button(self, d):
        service_headers = ("выбор активности", "выберите активность", "выбор услуги", "choose activity")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self._check_cancel()
            xml = d.dump_hierarchy()
            if any(label in xml.casefold() for label in service_headers):
                raise DeviceError("All Sports просит выбрать услугу. Обновите услуги объекта.")
            if self._discovery_target(xml, lambda labels: self._norm(labels[0]) in {
                "check in", "отметиться", "отметить", "чек ин", "записаться", "забронировать", "посетить",
            }):
                return
            time.sleep(0.5)
        raise DeviceError("После открытия заведения на экране не появилось кнопки посещения.")

    def begin_checkin(self) -> None:
        self.last_spoof = None
        self._cancel.clear()

    def ensure_checkin_active(self) -> None:
        self._check_cancel()

    @staticmethod
    def _service_type(labels):
        for label in labels[1:]:
            if re.fullmatch(r"(?:плюс|plus)(?:\s*\(.*\))?", label.strip(), re.IGNORECASE):
                return "plus"
        return "standard"

    def _ordinary_service_target(self, xml, service):
        wanted = self._norm(service)

        def matches(labels):
            if self._norm(labels[0]) != wanted:
                return False
            if not self.real_location and self._service_type(labels) == "plus":
                raise DeviceError("Для автоматического визита «Плюс» выключите FakeGPS в настройках.")
            return True

        return self._discovery_target(xml, matches)

    def _find_visit_service(self, d, service: str):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            self._check_cancel()
            point = self._ordinary_service_target(d.dump_hierarchy(), service)
            if point is not None:
                return point
            time.sleep(0.5)
        raise DeviceError(f"Услуга «{service}» не найдена на экране All Sports.")

    def submit_checkin(self, prepared, on_step=None, service: str | None = None) -> list[Step]:
        d, steps = prepared
        self._check_cancel()
        if d is None:
            return steps
        if d.app_current().get("package") != self.allsports_pkg:
            raise DeviceError("All Sports is no longer in the foreground. Start the request again.")

        def step(name: str):
            log.info("step: %s", name)
            self._check_cancel()
            if on_step:
                on_step(name)

        # Flutter exposes labels via content-desc (often multi-line, e.g.
        # "Новый визит\nВкладка 2 из 3"); `text` stays empty. UiSelector
        # regexes must match the WHOLE string, so (?s) is needed to let
        # `.*` cross the \n.
        def tap(pattern: str, timeout: float) -> bool:
            return (
                d(descriptionMatches=pattern).click_exists(timeout=timeout)
                or d(textMatches=pattern).click_exists(timeout=3)
            )

        if service is not None:
            step("select_service")
            point = self._find_visit_service(d, service)
            if self.real_location:
                self.verify_real_location()
            self._check_cancel()
            d.click(*point)
            steps.append(Step("service_selected", self.screenshot()))

        step("wait_for_confirmation")
        # The service tap often submits the request directly — the app
        # then shows «Запрос на создание визита отправлен… ожидайте
        # подтверждения администратора» and no check-in button at all.
        # Poll for that waiting state first; only tap check-in if it
        # never appears.
        waiting_re = ("(?is).*(запрос.*отправлен|ожидайте\\s*подтверждени|"
                      "истечени.*времени\\s*ожидания|подтверждени.*администратор).*")
        sent = False
        deadline = time.time() + 10
        while time.time() < deadline:
            self._check_cancel()
            if (d(descriptionMatches=waiting_re).exists
                    or d(textMatches=waiting_re).exists):
                sent = True
                break
            time.sleep(1)
        steps.append(Step("checkin_state", self.screenshot()))

        if not sent:
            step("tap_checkin")
            time.sleep(2)
            if self.real_location:
                self.verify_real_location()
            # Supplier bottom sheet -> Check in button
            checkin_btn_re = "(?is).*(check.?in|отметиться|отметить|чек.?ин|записаться|забронировать|посетить).*"
            if not tap(checkin_btn_re, timeout=8):
                raise DeviceError("'Check in' button not found")
            time.sleep(4)

            step("confirm")
            # Possible extra dialog ("Choose a check-in method" / confirm).
            if d(descriptionMatches="(?is).*(choose a check-in method|способ).*").exists \
                    or d(textMatches="(?is).*(choose a check-in method|способ).*").exists:
                tap("(?is).*(location|geo|near me|гео|локац).*", timeout=5)
                time.sleep(3)
            confirm_re = "(?is).*(confirm|yes|ok|подтвердить|да\b|ок\b).*"
            if self.real_location:
                self.verify_real_location()
            tap(confirm_re, timeout=3)
            time.sleep(3)

        # After the request is sent, watch the admin-confirmation outcome:
        # «Время ожидания истекло» (~2.5 min window) or a confirmed visit.
        step("await_outcome")
        expired_re = "(?is).*время\s*ожидани.*истек.*"
        confirm_re = "(?i).*хорошей\s*тренировки.*"
        outcome = "sent"
        deadline = time.time() + 200
        while time.time() < deadline:
            self._check_cancel()
            if (d(descriptionMatches=expired_re).exists
                    or d(textMatches=expired_re).exists):
                outcome = "expired"
                break
            if (d(descriptionMatches=confirm_re).exists
                    or d(textMatches=confirm_re).exists):
                outcome = "confirmed"
                break
            time.sleep(5)
        steps.append(Step(f"outcome_{outcome}", self.screenshot()))

        step("result")
        steps.append(Step("result", self.screenshot()))
        step("close_app")
        self.cleanup()
        return steps

    @staticmethod
    def _xml_find(d, matcher):
        """Dump the hierarchy ONCE and return (x, y) of the first clickable
        node whose content-desc/text first line passes matcher(title).

        Way faster than iterating d(clickable=True) — every el.info is an
        HTTP round trip to the phone, while this is a single dump."""
        import xml.etree.ElementTree as ET

        try:
            root = ET.fromstring(d.dump_hierarchy())
        except ET.ParseError:
            return None
        for node in root.iter("node"):
            if node.get("clickable") != "true":
                continue
            desc = node.get("content-desc") or node.get("text") or ""
            title = desc.splitlines()[0].strip() if desc else ""
            if not title or not matcher(title):
                continue
            b = re.findall(r"\d+", node.get("bounds") or "")
            if len(b) != 4:
                continue
            l, t, r, bo = (int(v) for v in b)
            return (l + r) // 2, (t + bo) // 2
        return None

    # ---------- venue discovery ----------

    @staticmethod
    def _norm(s: str) -> str:
        return re.sub(
            r"\s+", " ",
            re.sub(r"[^\w\s]", " ", s).lower().replace("ё", "е"),
        ).strip()

    @staticmethod
    def _tap(d, pattern: str, timeout: float) -> bool:
        return (
            d(descriptionMatches=pattern).click_exists(timeout=timeout)
            or d(textMatches=pattern).click_exists(timeout=3)
        )

    def _open_geo_list(self, d) -> None:
        """Bottom-nav 'Новый визит' -> 'Вход по локации' venue list."""
        # 'новый визит' can't collide with body copy like 'Осталось 4 визита'.
        self._tap(d, "(?is).*(new (visit|check.?in)|новый визит).*", timeout=5)
        time.sleep(3)
        if _visited_screen(d):
            raise AlreadyVisited()
        loc_re = "(?is).*(вход по локац|by location|enter by location).*"
        if not self._tap(d, loc_re, timeout=8):
            if _visited_screen(d):
                raise AlreadyVisited()
            raise DeviceError("'Enter by location' option not found")
        if _visited_screen(d):
            raise AlreadyVisited()
        time.sleep(3)

    @staticmethod
    def _clickable_labels(hierarchy):
        import xml.etree.ElementTree as ET

        try:
            root = ET.fromstring(hierarchy)
        except ET.ParseError:
            return []
        return [
            (node.get("content-desc") or node.get("text") or "").splitlines()
            for node in root.iter("node") if node.get("clickable") == "true"
        ]

    @classmethod
    def _venue_rows(cls, hierarchy):
        rows = []
        for lines in cls._clickable_labels(hierarchy):
            if len(lines) < 2:
                continue
            title, detail = lines[0].strip(), lines[1].strip()
            if title and re.search(r"^(г\.|ул\.|пр[. -]|мкр\.)|\b(?:км|м)\s+от вас",
                                   detail, re.IGNORECASE):
                rows.append((title, detail))
        return rows

    def _discovery_snapshot(self):
        path = "/data/local/tmp/asbot-discovery.xml"
        self._adb("shell", "rm", "-f", path, timeout=5)
        self._adb("shell", "uiautomator", "dump", path, timeout=12)
        return self._adb("shell", "cat", path, timeout=5)

    def _discovery_nodes(self, xml):
        import xml.etree.ElementTree as ET

        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            return []
        return [node for node in root.iter("node") if node.get("package") == self.allsports_pkg]

    def _wait_discovery(self, matches, timeout):
        deadline = time.monotonic() + timeout
        while True:
            try:
                xml = self._discovery_snapshot()
                if self._discovery_nodes(xml) and matches(xml):
                    return xml
            except (DeviceError, subprocess.TimeoutExpired):
                log.info("Could not read the current All Sports screen yet")
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)

    @staticmethod
    def _node_labels(node):
        return (node.get("content-desc") or node.get("text") or "").splitlines()

    @staticmethod
    def _node_bounds(node):
        coords = re.findall(r"\d+", node.get("bounds", ""))
        if len(coords) != 4:
            return None
        left, top, right, bottom = map(int, coords)
        if right > left and bottom > top:
            return left, top, right, bottom
        return None

    def _discovery_target(self, xml, matches):
        for node in self._discovery_nodes(xml):
            labels = self._node_labels(node)
            if node.get("clickable") == "true" and labels and matches(labels):
                bounds = self._node_bounds(node)
                if bounds:
                    left, top, right, bottom = bounds
                    return (left + right) // 2, (top + bottom) // 2
        return None

    def _discovery_tap(self, point):
        self._adb("shell", "input", "tap", *map(str, point), timeout=5)

    @staticmethod
    def _no_nearby_venues(xml):
        return "объектов поблизости не найдено" in xml.casefold()

    def open_catalog_venue(self, name: str) -> bool:
        """Navigate only the public directory, stopping at the venue card."""
        def exact(text):
            return " ".join(text.casefold().split())

        wanted = exact(name)
        xml = self._discovery_snapshot()
        tab = self._discovery_target(xml, lambda labels: exact(labels[0]) in {"объекты", "venues"})
        if not tab:
            return False
        self._discovery_tap(tab)
        first = self._wait_discovery(self._venue_rows, 6)
        if not first:
            return False
        for page in self._discovery_pages(first):
            rows = [(title, address) for title, address in self._venue_rows(page)
                    if exact(title) == wanted]
            if not rows:
                continue
            if len(rows) != 1:
                return False
            point = self._discovery_target(page, lambda labels: len(labels) >= 2
                                           and exact(labels[0]) == wanted
                                           and labels[1].strip() == rows[0][1])
            if not point:
                return False
            self._discovery_tap(point)

            def on_card(screen):
                return not self._venue_rows(screen) and any(
                    exact(line) == wanted for node in self._discovery_nodes(screen)
                    for line in self._node_labels(node)
                )

            return self._wait_discovery(on_card, 6) is not None
        return False

    def _open_discovery_list(self):
        visit = lambda labels: self._norm(labels[0]) in {"новый визит", "new visit", "new check in"}
        location = lambda labels: self._norm(labels[0]).startswith(
            ("вход по локац", "by location", "enter by location")
        )
        visited = lambda xml: "уже совершили визит" in xml.casefold()
        xml = self._wait_discovery(
            lambda screen: visited(screen) or self._discovery_target(screen, location)
            or self._discovery_target(screen, visit), 12,
        )
        if xml is None:
            raise DeviceError("All Sports не показал вкладку «Новый визит».")
        if visited(xml):
            raise AlreadyVisited()
        point = self._discovery_target(xml, location)
        if point is None:
            self._discovery_tap(self._discovery_target(xml, visit))
            xml = self._wait_discovery(
                lambda screen: visited(screen) or self._discovery_target(screen, location), 12
            )
            if xml is None:
                raise DeviceError("Не появился «Вход по локации».")
            if visited(xml):
                raise AlreadyVisited()
            point = self._discovery_target(xml, location)
        self._discovery_tap(point)
        xml = self._wait_discovery(
            lambda screen: self._venue_rows(screen) or self._no_nearby_venues(screen)
            or visited(screen), 14,
        )
        if xml is None:
            raise DeviceError("После входа по локации не открылся список заведений.")
        if visited(xml):
            raise AlreadyVisited()
        return xml

    @contextmanager
    def venue_discovery(self, lat, lon, jitter=False):
        location_started = False
        try:
            self.wake_and_unlock()
            self.close_allsports()
            if self.real_location:
                self.stop_fakegps()
            else:
                self.set_location(lat, lon, jitter=jitter)
                location_started = True
                time.sleep(3)
            self.open_allsports()
            if self.real_location:
                self.verify_real_location(wait=15)
            yield self._open_discovery_list()
        finally:
            try:
                self.close_allsports()
                if location_started:
                    # Let FusedLocationProvider release All Sports' listeners before STOP.
                    time.sleep(3)
                    self.clear_location()
            except Exception:
                log.exception("Venue discovery cleanup failed")
            self.lock_screen()

    def _discovery_pages(self, xml, reverse=False):
        yield xml
        for _ in range(6):
            bounds = [self._node_bounds(n) for n in self._discovery_nodes(xml)
                      if n.get("scrollable") == "true"]
            bounds = [item for item in bounds if item is not None]
            if not bounds:
                return
            left, top, right, bottom = max(bounds, key=lambda b: (b[2]-b[0])*(b[3]-b[1]))
            x = (left + right) // 2
            start = top + (bottom - top) * 4 // 5
            end = top + (bottom - top) // 5
            if reverse:
                start, end = end, start
            self._adb("shell", "input", "swipe", str(x), str(start), str(x), str(end), "400", timeout=5)
            next_xml = self._discovery_snapshot()
            if next_xml == xml:
                return
            xml = next_xml
            yield xml

    def read_nearby_venues(self, first_xml):
        rows = {}
        for page in self._discovery_pages(first_xml):
            for name, detail in self._venue_rows(page):
                rows.setdefault((name, detail), None)
        return list(rows)

    def read_venue_services(self, name, detail="", *, reverse=False):
        wanted = self._norm(name)

        def matches(labels):
            if self._norm(labels[0]) != wanted:
                return False
            return not detail or (len(labels) > 1 and self._norm(labels[1]) == self._norm(detail))

        point = None
        for xml in self._discovery_pages(self._discovery_snapshot(), reverse=reverse):
            point = self._discovery_target(xml, matches)
            if point:
                break
        if not point:
            raise DeviceError(f"В текущем списке не найдено «{name}».")
        self._discovery_tap(point)

        header = ("выбор активности", "выберите активность", "выбор услуги", "choose activity")
        xml = self._wait_discovery(lambda s: any(x in s.casefold() for x in header), 12)
        if xml is None:
            raise DeviceError("После выбора заведения не открылся экран выбора услуги.")
        skip = {"объекты", "новый визит", "профиль", "назад", "вход по локации", *header}
        services = {}
        for page in self._discovery_pages(xml):
            for node in self._discovery_nodes(page):
                labels = self._node_labels(node)
                if node.get("clickable") != "true" or not labels:
                    continue
                title = labels[0].strip()
                body = self._norm(" ".join(labels))
                if title and "вкладка" not in body and self._norm(title) not in skip:
                    kind = self._service_type(labels)
                    if kind == "plus" or title not in services:
                        services[title] = kind
        return services

    def services_of_venue(self, place_name, lat, lon, jitter=False):
        with self.venue_discovery(lat, lon, jitter):
            return self.read_venue_services(place_name)

    def dump_ui(self) -> str:
        """Current window hierarchy for selector calibration."""
        import uiautomator2 as u2

        d = u2.connect(self.serial)
        return d.dump_hierarchy()
