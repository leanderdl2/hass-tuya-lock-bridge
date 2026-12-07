"""Polls Tuya for every configured lock and holds the result.

One coordinator per config entry. Each refresh fetches, per lock, the temporary
codes, the recent unlock log and the members with their permanent methods. That
is roughly 3 + N calls per lock (N = members) against the Tuya project's
monthly allowance, so the interval is configurable and defaults to five
minutes.

The coordinator also owns the optional push listener: a message about a lock
triggers a refresh a few seconds later, so an unlock shows up almost at once
instead of at the next interval, and doorbell and alarm messages are handed to
the event entities directly.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    DP_TO_TYPE,
    LOG_METHODS,
    TuyaAuthError,
    TuyaDevice,
    TuyaLockApi,
    TuyaLockError,
    TuyaNotAuthorisedError,
    TuyaSubscriptionError,
    temporary_slot,
)
from .const import (
    BUS_EVENT_ACTION,
    BUS_EVENT_PUSH,
    CONF_ACCESS_ID,
    CONF_ACCESS_SECRET,
    CONF_ENDPOINT,
    CONF_LOCKS,
    CONF_PUSH,
    CONF_PUSH_ENV,
    CONF_REFRESH_MINUTES,
    CONF_SUBSCRIPTION_END,
    DATA_CODES,
    DATA_MEMBERS,
    DATA_UNLOCKS,
    DEFAULT_REFRESH_MINUTES,
    DOMAIN,
    ISSUE_API_NOT_AUTHORISED,
    ISSUE_PUSH_UNAVAILABLE,
    ISSUE_SUBSCRIPTION_EXPIRED,
    ISSUE_SUBSCRIPTION_EXPIRING,
    PULSAR_HOSTS,
    PUSH_ENV_PRODUCTION,
)
from .push import TuyaPushListener

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# Seconds between a push message about a lock and the refresh it triggers:
# Tuya writes the unlock log a moment after the status report.
PUSH_REFRESH_DELAY = 3
EXPIRY_WARNING_DAYS = 30
# Members (profiles with their PINs and cards) cost one call plus one or two
# per member, which is most of a refresh. They only change when someone
# changes them, so they are fetched on a slow clock of their own - and at
# once after a change made through Home Assistant, which calls
# force_members(). A change made in the Tuya app shows up within this window.
MEMBERS_INTERVAL = 6 * 3600

# An unlock reported by push and the same unlock read from the log later are
# one event. The keypad's clock drifts, so they are matched loosely.
PUSH_MATCH_WINDOW = 180
# Status codes that start with unlock_ but describe a change of settings, not
# a door being opened.
NOT_AN_UNLOCK = ("method", "request", "switch", "_set", "_ble_", "user")

SIGNAL_RING = f"{DOMAIN}_ring"
SIGNAL_ALARM = f"{DOMAIN}_alarm"


def code_status(code: dict[str, Any], now: int) -> str:
    """Same rules as everywhere else: revoked by phase, expired/scheduled by
    the times (phases flip once a code has expired).

    Phase 12 ("to be synced to the lock") is deliberately not a status of its
    own: on the WiFi keypad this was built against every code created through
    the API stays in phase 12 forever and works regardless - measured by a
    phase-12 code opening the door. `code_confirmed` exposes it separately.
    """
    if code.get("phase") == 17:
        return "revoked"
    if code.get("invalid_time", 0) < now:
        return "expired"
    if code.get("effective_time", 0) > now:
        return "scheduled"
    return "active"


def code_confirmed(code: dict[str, Any]) -> bool:
    """Whether the lock acknowledged the code (phase 2)."""
    return code.get("phase") == 2


def push_unlock_method(code: str) -> str | None:
    """The unlock method behind a pushed status code, or None when the code
    is not an opening (unlock_method_create and the like)."""
    if not code.startswith("unlock_") or any(part in code for part in NOT_AN_UNLOCK):
        return None
    if code in LOG_METHODS:
        return LOG_METHODS[code]
    if f"{code}_kit" in LOG_METHODS:
        return LOG_METHODS[f"{code}_kit"]
    if code in DP_TO_TYPE:
        return DP_TO_TYPE[code]
    name = code.removeprefix("unlock_").removesuffix("_kit")
    if name in ("app", "remote", "phone_remote"):
        return "app"
    if name in ("temporary", "dynamic", "offline_pd"):
        return "temporary"
    return name


def push_stamp(raw: Any) -> int:
    """Seconds since the epoch from a push 't' (milliseconds or seconds);
    now when it is missing or implausible."""
    now = int(time.time())
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return now
    if value > 10**12:
        value //= 1000
    return value if abs(now - value) < 600 else now


def summarise_unlock(log: dict[str, Any], codes_by_sn: dict[int, str]) -> dict[str, Any]:
    status = log.get("status") or {}
    method_code = status.get("code") or ""
    # Logs seen in the wild carry the plain DP code (unlock_fingerprint,
    # unlock_face, unlock_phone_remote) rather than the _kit names, so both
    # are reduced to the same short method the push path uses.
    method = LOG_METHODS.get(method_code) or push_unlock_method(method_code) or method_code
    who = (log.get("unlock_name") or "").strip() or (log.get("nick_name") or "").strip()
    if method == "temporary":
        sn = temporary_slot(status.get("value"))
        if sn in codes_by_sn:
            who = codes_by_sn[sn]
    stamp = int(log.get("update_time", 0)) // 1000
    return {
        "who": who or method or "?",
        "method": method,
        "key": status.get("value"),
        "time": datetime.fromtimestamp(stamp).isoformat(timespec="seconds"),
        "timestamp": stamp,
    }


class TuyaLockCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """data[device_id] = {"codes": [...], "unlocks": [...], "members": [...]}"""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: TuyaLockApi, devices: dict[str, TuyaDevice]) -> None:
        minutes = int(entry.options.get(CONF_REFRESH_MINUTES, DEFAULT_REFRESH_MINUTES))
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(minutes=max(1, minutes)))
        self.entry = entry
        self.api = api
        self.devices = devices  # device_id -> TuyaDevice, only the configured locks
        # Newest unlock timestamp seen per lock, so the event entity fires only
        # for unlocks that happened after the previous refresh - and never
        # replays the whole history after a restart.
        self.last_seen: dict[str, int] = {}
        # API calls this month, persisted so a restart does not reset the count.
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.calls_month = ""
        self.calls = 0
        self.push: TuyaPushListener | None = None
        self.push_connected = False
        self.push_status = "off"
        self._pending_refresh: dict[str, Any] = {}
        # Doors opened from Home Assistant: (device_id, unix time, user name).
        # Tuya logs such an opening as the app account, so the log is matched
        # against this list to say which HA user it really was.
        self.ha_opens: list[tuple[str, float, str]] = []
        # When the members of a lock were last fetched; 0 forces a fetch.
        self._members_at: dict[str, float] = {}
        # Unlocks already announced from push: device_id -> [(method, time)].
        self._pushed: dict[str, list[tuple[str, int]]] = {}

    def force_members(self, device_id: str | None = None) -> None:
        """Fetch the members again on the next refresh, after a change."""
        if device_id is None:
            self._members_at.clear()
        else:
            self._members_at.pop(device_id, None)

    # --------------------------------------------------------------- audit

    async def async_user_name(self, context: Context | None) -> str:
        """Who is behind a service call: the user's name, or 'automation'."""
        if context is not None and context.user_id:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is not None:
                return user.name or "user"
        return "automation"

    async def async_record(self, context: Context | None, action: str, device_id: str, **details: Any) -> str:
        """Fire the audit event for a change made through this integration."""
        user = await self.async_user_name(context)
        device = self.devices.get(device_id)
        if action == "unlock":
            self.ha_opens.append((device_id, time.time(), user))
            del self.ha_opens[:-50]
        self.hass.bus.async_fire(
            BUS_EVENT_ACTION,
            {"action": action, "user": user, "device_id": device_id, "lock": device.name if device else device_id, **details},
            context=context,
        )
        return user

    def _ha_user_for(self, device_id: str, log_time: float) -> str | None:
        """The HA user behind an 'app' unlock, if one was sent from here at
        about that time. The keypad's clock was measured 37 s slow, hence the
        wide window on the early side."""
        for dev, when, user in reversed(self.ha_opens):
            if dev == device_id and when - 120 <= log_time <= when + 60:
                return user
        return None

    @property
    def lock_ids(self) -> list[str]:
        return list(self.entry.options.get(CONF_LOCKS, []))

    # --------------------------------------------------------------- polling

    def _fetch_one(self, device_id: str) -> dict[str, Any]:
        codes = self.api.list_codes(device_id)
        codes_by_sn = {c.get("sn"): c.get("name") for c in codes if c.get("sn")}
        unlocks = sorted(
            (summarise_unlock(entry, codes_by_sn) for entry in self.api.unlock_log(device_id)),
            key=lambda u: u["timestamp"],
            reverse=True,
        )
        for u in unlocks:
            if u["method"] == "app" and (user := self._ha_user_for(device_id, u["timestamp"])):
                u["who"] = f"{user} (Home Assistant)"
        known = (self.data or {}).get(device_id, {}).get(DATA_MEMBERS)
        if known is not None and time.time() - self._members_at.get(device_id, 0) < MEMBERS_INTERVAL:
            members = known
        else:
            members = self.api.list_members(device_id)
            self._members_at[device_id] = time.time()
        return {DATA_CODES: codes, DATA_UNLOCKS: unlocks, DATA_MEMBERS: members}

    def _fetch_all(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for device_id in self.lock_ids:
            try:
                out[device_id] = self._fetch_one(device_id)
            except (TuyaSubscriptionError, TuyaNotAuthorisedError):
                raise
            except TuyaLockError as err:
                # One lock failing must not blank the others; keep the last
                # known data for it and log why.
                _LOGGER.warning("Refresh failed for %s: %s", device_id, err)
                if self.data and device_id in self.data:
                    out[device_id] = self.data[device_id]
        return out

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            data = await self.hass.async_add_executor_job(self._fetch_all)
        except TuyaSubscriptionError as err:
            self._issue(ISSUE_SUBSCRIPTION_EXPIRED, ir.IssueSeverity.ERROR, {"message": str(err)})
            raise UpdateFailed(f"Tuya's cloud development plan for this project has expired: {err}") from err
        except TuyaNotAuthorisedError as err:
            self._issue(ISSUE_API_NOT_AUTHORISED, ir.IssueSeverity.ERROR, {"message": str(err)})
            raise UpdateFailed(f"the project is not authorised for this API: {err}") from err
        except TuyaAuthError as err:
            raise UpdateFailed(f"Tuya refused the credentials: {err}") from err
        except TuyaLockError as err:
            raise UpdateFailed(str(err)) from err
        finally:
            await self._async_save_stats()
        # A successful round means the plan and the authorisation are fine.
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SUBSCRIPTION_EXPIRED)
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_API_NOT_AUTHORISED)
        self._check_expiry_warning()
        return data

    def new_unlocks(self, device_id: str) -> list[dict[str, Any]]:
        """Unlocks newer than the last ones handed out; advances the watermark.

        First call for a lock only sets the watermark and returns nothing.
        """
        unlocks = (self.data or {}).get(device_id, {}).get(DATA_UNLOCKS, [])
        newest = unlocks[0]["timestamp"] if unlocks else 0
        if device_id not in self.last_seen:
            self.last_seen[device_id] = newest
            return []
        fresh = [
            u
            for u in unlocks
            if u["timestamp"] > self.last_seen[device_id] and not self._already_pushed(device_id, u)
        ]
        self.last_seen[device_id] = max(self.last_seen[device_id], newest)
        return list(reversed(fresh))

    def _already_pushed(self, device_id: str, unlock: dict[str, Any]) -> bool:
        """Whether a log entry is an unlock that push already announced."""
        if unlock.get("source") == "push":
            return False
        return any(
            method == unlock["method"] and abs(stamp - unlock["timestamp"]) <= PUSH_MATCH_WINDOW
            for method, stamp in self._pushed.get(device_id, [])
        )

    def _who_from_push(self, device_id: str, method: str, value: Any) -> str:
        """Name the person behind a pushed unlock from the data already held:
        the member owning that fingerprint, PIN or card slot, the temporary
        code's name, or the Home Assistant user for an app unlock."""
        info = (self.data or {}).get(device_id, {})
        if method == "temporary":
            sn = None
            try:
                sn = int(value)
            except (TypeError, ValueError):
                sn = temporary_slot(value)
            for code in info.get(DATA_CODES, []):
                if sn is not None and code.get("sn") == sn:
                    return code.get("name") or method
            return method
        for member in info.get(DATA_MEMBERS) or []:
            for slot in member.get("methods", []):
                if slot.get("type") == method and str(slot.get("sn")) == str(value):
                    return member.get("name") or slot.get("name") or method
        return method

    @callback
    def _unlock_from_push(self, device_id: str, code: str, value: Any, raw_time: Any) -> bool:
        """Announce a pushed unlock at once instead of waiting for the log.

        Tuya pushes the method and the slot within a second of the door
        opening, while the log is written later and has been seen to come back
        without the newest entries. The log refresh that follows still runs,
        and the entry it brings is matched to this one rather than announced
        twice.
        """
        method = push_unlock_method(code)
        info = (self.data or {}).get(device_id)
        if method is None or info is None or value in (None, False, "", 0):
            return False
        stamp = push_stamp(raw_time)
        pushed = self._pushed.setdefault(device_id, [])
        if any(m == method and abs(s - stamp) <= 5 for m, s in pushed):
            return True  # the same report twice
        who = self._who_from_push(device_id, method, value)
        if method == "app" and (user := self._ha_user_for(device_id, stamp)):
            who = f"{user} (Home Assistant)"
        pushed.append((method, stamp))
        del pushed[:-20]
        unlock = {
            "who": who,
            "method": method,
            "key": value,
            "time": datetime.fromtimestamp(stamp).isoformat(timespec="seconds"),
            "timestamp": stamp,
            "source": "push",
        }
        info[DATA_UNLOCKS] = [unlock, *info.get(DATA_UNLOCKS, [])]
        self.async_update_listeners()
        return True

    # ------------------------------------------------------- call counting

    async def async_load_stats(self) -> None:
        stored = await self._store.async_load() or {}
        month = dt_util.now().strftime("%Y-%m")
        if stored.get("month") == month:
            self.calls_month = month
            self.calls = int(stored.get("calls", 0))
        else:
            self.calls_month = month
            self.calls = 0
        # The API counts from zero each time it is created; seed it with the
        # stored total so the sensor continues where it left off.
        self.api.calls = self.calls

    async def _async_save_stats(self) -> None:
        month = dt_util.now().strftime("%Y-%m")
        if month != self.calls_month:
            # New month: the allowance resets, and so does the counter.
            self.calls_month = month
            self.api.calls = 0
        self.calls = self.api.calls
        await self._store.async_save({"month": self.calls_month, "calls": self.calls})

    # -------------------------------------------------------------- repairs

    def _issue(self, issue_id: str, severity: ir.IssueSeverity, placeholders: dict[str, str]) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=severity,
            translation_key=issue_id,
            translation_placeholders=placeholders,
            learn_more_url="https://platform.tuya.com/cloud/",
        )

    def _check_expiry_warning(self) -> None:
        """The owner can note the plan's end date; warn a month ahead."""
        raw = self.entry.options.get(CONF_SUBSCRIPTION_END)
        if not raw:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SUBSCRIPTION_EXPIRING)
            return
        try:
            end = date.fromisoformat(str(raw))
        except ValueError:
            return
        days = (end - dt_util.now().date()).days
        if days <= EXPIRY_WARNING_DAYS:
            severity = ir.IssueSeverity.ERROR if days < 0 else ir.IssueSeverity.WARNING
            self._issue(ISSUE_SUBSCRIPTION_EXPIRING, severity, {"date": end.isoformat(), "days": str(max(days, 0))})
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SUBSCRIPTION_EXPIRING)

    # ----------------------------------------------------------------- push

    def start_push(self) -> None:
        if not self.entry.options.get(CONF_PUSH):
            self.push_status = "off"
            return
        host = PULSAR_HOSTS.get(self.entry.data[CONF_ENDPOINT])
        if host is None:
            _LOGGER.warning("No message queue host known for %s; push disabled", self.entry.data[CONF_ENDPOINT])
            self.push_status = "unsupported endpoint"
            return
        production = self.entry.options.get(CONF_PUSH_ENV, PUSH_ENV_PRODUCTION) == PUSH_ENV_PRODUCTION
        loop = self.hass.loop
        self.push = TuyaPushListener(
            host,
            self.entry.data[CONF_ACCESS_ID],
            self.entry.data[CONF_ACCESS_SECRET],
            production=production,
            on_message=lambda msg: loop.call_soon_threadsafe(self._handle_push, msg),
            on_status=lambda ok, why: loop.call_soon_threadsafe(self._handle_push_status, ok, why),
        )
        self.push_status = "connecting"
        self.push.start()

    def stop_push(self) -> None:
        if self.push is not None:
            self.push.stop()
            self.push = None
        self.push_connected = False
        self.push_status = "off"

    @callback
    def _handle_push_status(self, connected: bool, why: str) -> None:
        self.push_connected = connected
        self.push_status = "connected" if connected else (why or "disconnected")
        if connected:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_PUSH_UNAVAILABLE)
            _LOGGER.info("Push connection to Tuya's message service established")
        elif "500" in why:
            self._issue(ISSUE_PUSH_UNAVAILABLE, ir.IssueSeverity.WARNING, {"message": why})
        self.async_update_listeners()

    @callback
    def _handle_push(self, message: dict[str, Any]) -> None:
        device_id = message.get("devId") or message.get("bizData", {}).get("devId")
        # Everything goes on the bus, for anyone working out what their lock
        # sends. Only messages about configured locks do more than that.
        self.hass.bus.async_fire(BUS_EVENT_PUSH, {"device_id": device_id, "message": message})
        if device_id not in self.devices:
            return
        biz = message.get("bizCode")
        # "online"/"offline" in the older protocol, deviceOnline/deviceOffline
        # in the current one.
        if biz in ("online", "offline", "deviceOnline", "deviceOffline"):
            self.devices[device_id].online = biz in ("online", "deviceOnline")
            self.async_update_listeners()
            return
        refresh = False
        # Older messages carry a "status" list; devicePropertyMessage (what
        # current locks send) carries the same items under bizData.properties,
        # with "time" instead of "t".
        biz_data = message.get("bizData") or {}
        items = message.get("status") or biz_data.get("properties") or biz_data.get("status") or []
        for item in items:
            code = str(item.get("code") or "")
            value = item.get("value")
            if code == "doorbell":
                async_dispatcher_send(self.hass, f"{SIGNAL_RING}_{device_id}", value)
            elif code == "alarm_lock":
                async_dispatcher_send(self.hass, f"{SIGNAL_ALARM}_{device_id}", value)
            elif code.startswith("unlock_") or code in ("open_close", "door_opened", "lock_motor_state"):
                stamp = item.get("t") or item.get("time") or message.get("t") or message.get("ts")
                self._unlock_from_push(device_id, code, value, stamp)
                refresh = True
        if refresh:
            self._refresh_after_push(device_id)

    @callback
    def _refresh_after_push(self, device_id: str) -> None:
        """One refresh a few seconds after the last message about a lock.

        Not named _schedule_refresh: DataUpdateCoordinator has a method of that
        name for its own periodic refresh, and overriding it breaks polling.
        """
        if (cancel := self._pending_refresh.pop(device_id, None)) is not None:
            cancel()

        async def _go(_now: datetime) -> None:
            self._pending_refresh.pop(device_id, None)
            await self.async_refresh()

        self._pending_refresh[device_id] = async_call_later(self.hass, PUSH_REFRESH_DELAY, _go)
