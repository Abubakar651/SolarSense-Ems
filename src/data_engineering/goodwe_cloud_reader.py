"""
GoodWe SEMS+ Cloud Telemetry Reader (Station LHR-RES-01)
========================================================
Async HTTPS client for GoodWe's SEMS+ portal (`semsplus.goodwe.com` /
`hk-gateway.semsportal.com`), enabling out-of-the-house live telemetry
polling and automatic fallback when the local LAN inverter (UDP 8899)
is unreachable.

Features:
- Pure `httpx.AsyncClient` implementation (no browser cookies or `x-signature` needed).
- Single-session token caching with automatic one-shot re-login on `C0602` expiry.
- Short TTL cache (`cache_ttl_seconds`) to stay polite to GoodWe's cloud gateway.
- Physical invariant enforcement: zero nocturnal solar leakage and blackout isolation.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import time
from typing import Any, Optional
import zoneinfo

import httpx

from src.data_engineering.goodwe_live_reader import GoodWeLiveTelemetryDTO

_TZ = zoneinfo.ZoneInfo("Asia/Karachi")
_DEFAULT_LOGIN_URL = "https://semsplus.goodwe.com/web/sems/sems-user/api/v1/auth/cross-login"
_DEFAULT_API_BASE = "https://hk-gateway.semsportal.com/web/sems"
_UNAUTH_TOKEN_HEADER = json.dumps(
    {"uid": "", "timestamp": 0, "token": "", "client": "semsPlusWeb", "version": "", "language": "en"},
    separators=(",", ":"),
)
_EXPIRED_CODES = frozenset({"C0602", "C0601", "100001", "100002"})
_BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "content-type": "application/json",
    "origin": "https://semsplus.goodwe.com",
    "referer": "https://semsplus.goodwe.com/",
    "user-agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
    ),
}


def encode_sems_password(password: str) -> str:
    """Encodes a plaintext SEMS+ password as base64(hex(md5(password)))."""
    md5_hex = hashlib.md5(password.encode("utf-8")).hexdigest().encode("ascii")
    return base64.b64encode(md5_hex).decode("ascii")


@dataclass(frozen=True, slots=True)
class SEMSCloudConfig:
    """Configuration for connecting to a GoodWe SEMS+ cloud station."""

    account: str
    password_encoded: str
    station_id: str
    serial_number: str
    model_name: str = "GW10K-ES-C10"
    login_url: str = _DEFAULT_LOGIN_URL
    api_base: str = _DEFAULT_API_BASE
    timeout_seconds: float = 12.0
    cache_ttl_seconds: float = 30.0


_GRID_LOSS_CODES = frozenset({"E-G3-0-0"})
_GRID_LOSS_KEYWORDS = ("grid power outage", "grid loss", "utility loss", "vac failure")
_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_DURATION_UNITS_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_BATTERY_SN_TTL_SECONDS = 3600.0


def parse_equipment_telemetry_factors(groups: Any) -> dict[str, float]:
    """Flattens SEMS+ `/equipments/{sn}/telemetry` factor groups into `{code: float}`."""
    factors: dict[str, float] = {}
    if not isinstance(groups, list):
        return factors
    for group in groups:
        if not isinstance(group, dict):
            continue
        for factor in group.get("factors") or []:
            if not isinstance(factor, dict):
                continue
            code = str(factor.get("code") or "").strip()
            raw = factor.get("data")
            if not code or raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                continue
            factors[code] = val
    return factors


def extract_battery_sn(related_devices: Any) -> Optional[str]:
    """Extracts the first connected `BAT_SYS` virtual serial number from `/relatedDevices`."""
    candidates: list[Any] = []
    if isinstance(related_devices, list):
        candidates = related_devices
    elif isinstance(related_devices, dict):
        access = related_devices.get("batteryAccess")
        if isinstance(access, dict) and isinstance(access.get("batteries"), list):
            candidates = access["batteries"]

    fallback_sn: Optional[str] = None
    for item in candidates:
        if not isinstance(item, dict):
            continue
        dev_type = str(item.get("type") or item.get("deviceType") or "").strip().upper()
        sn = str(item.get("sn") or "").strip()
        if not sn or dev_type != "BAT_SYS":
            continue
        if item.get("isConnected", True):
            return sn
        if fallback_sn is None:
            fallback_sn = sn
    return fallback_sn


def _parse_inverter_hardware_metrics(
    inv_factors: dict[str, float],
    bat_factors: dict[str, float],
    *,
    bat_power_w: float,
    is_blackout: bool,
    is_night: bool,
) -> dict[str, float]:
    """Maps verified SEMS+ `INVERTER` + `BAT_SYS` factor codes into DTO units & invariants."""
    pv1_kw = inv_factors.get("MPPT-1:Ppv", inv_factors.get("PV-1:Pstr", 0.0))
    pv2_kw = inv_factors.get("MPPT-2:Ppv", inv_factors.get("PV-3:Pstr", 0.0))
    pv1_v = inv_factors.get("MPPT-1:Vpv", inv_factors.get("PV-1:Vstr", 0.0))
    pv2_v = inv_factors.get("MPPT-2:Vpv", inv_factors.get("PV-3:Vstr", 0.0))

    raw_bat_a = bat_factors.get("a", 0.0)
    if bat_power_w > 10.0:
        bat_current_a = abs(raw_bat_a)
    elif bat_power_w < -10.0:
        bat_current_a = -abs(raw_bat_a)
    else:
        bat_current_a = -raw_bat_a + 0.0

    soh_raw = bat_factors.get("soh")
    soh_pct = min(100.0, max(0.0, soh_raw)) if soh_raw is not None else 100.0

    return {
        "pv1_power_w": 0.0 if is_night else round(max(0.0, pv1_kw * 1000.0), 2),
        "pv2_power_w": 0.0 if is_night else round(max(0.0, pv2_kw * 1000.0), 2),
        "pv1_voltage_v": 0.0 if is_night else round(max(0.0, pv1_v), 1),
        "pv2_voltage_v": 0.0 if is_night else round(max(0.0, pv2_v), 1),
        "grid_voltage_v": 0.0 if is_blackout else round(max(0.0, inv_factors.get("Vac", 0.0)), 1),
        "grid_frequency_hz": 0.0 if is_blackout else round(max(0.0, inv_factors.get("Fac", 0.0)), 2),
        "backup_voltage_v": round(max(0.0, inv_factors.get("vBackupPhA", 0.0)), 1),
        "backup_power_w": round(max(0.0, inv_factors.get("pBackup", 0.0) * 1000.0), 2),
        "inverter_temp_air_c": round(inv_factors.get("Temperature", 0.0), 1),
        "inverter_temp_radiator_c": round(inv_factors.get("radiatorTemp", 0.0), 1),
        "battery_soh_pct": round(soh_pct, 1),
        "battery_voltage_v": round(max(0.0, bat_factors.get("voltage", 0.0)), 1),
        "battery_current_a": round(bat_current_a, 2) + 0.0,
        "battery_temp_c": round(bat_factors.get("batSysTemp", 0.0), 1),
    }


@dataclass(frozen=True, slots=True)
class SEMSAlarmEventDTO:
    """Normalized GoodWe SEMS+ alarm or protection fault event (`sems-alarm/api/alarm/page`)."""

    warning_id: str
    warning_code: str
    alarm_name: str
    severity: str
    status: str
    started_at: datetime
    ended_at: Optional[datetime]
    duration_minutes: float
    is_grid_loss: bool


def _parse_sems_timestamp_utc(text_val: Any, epoch_ms_val: Any) -> Optional[datetime]:
    """Parses a SEMS+ alarm timestamp (`Asia/Karachi` string or epoch-ms) into UTC-aware datetime."""
    if isinstance(text_val, str) and text_val.strip():
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(text_val.strip(), fmt).replace(tzinfo=_TZ).astimezone(timezone.utc)
            except ValueError:
                continue
    if epoch_ms_val is not None and str(epoch_ms_val).strip():
        try:
            ms = float(epoch_ms_val)
            if ms > 0:
                return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _parse_duration_minutes(raw: Any) -> Optional[float]:
    """Parses GoodWe duration labels such as '1h 1m 1s', '20m 6s', or '53s' into minutes."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    matches = _DURATION_TOKEN_RE.findall(raw)
    if not matches:
        return None
    total_seconds = sum(int(num) * _DURATION_UNITS_SECONDS[unit.lower()] for num, unit in matches)
    return total_seconds / 60.0


def _normalize_alarm_severity(raw_level: Any) -> str:
    text = str(raw_level or "").strip().lower()
    if "alarm" in text:
        return "Alarm"
    if "warn" in text:
        return "Warning"
    if "fault" in text:
        return "Fault"
    return "Warning"


def parse_sems_alarm_item(
    item: dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Optional[SEMSAlarmEventDTO]:
    """Converts one raw row from `/sems-alarm/api/alarm/page` into a `SEMSAlarmEventDTO`."""
    warning_id = str(item.get("warningid") or item.get("warningId") or "").strip()
    if not warning_id:
        return None

    started_at = _parse_sems_timestamp_utc(item.get("happentimes"), item.get("happentime"))
    if started_at is None:
        return None

    warning_code = str(item.get("warning_code") or item.get("warningCode") or "").strip()
    alarm_name = str(
        item.get("warningNameEn") or item.get("warningname") or item.get("warningName") or warning_code or "Unknown"
    ).strip()

    raw_status = item.get("status")
    is_active = str(raw_status).strip() == "0"
    status = "Active" if is_active else "Recovered"

    if is_active:
        # SEMS+ populates recoverytimes with happentimes + ~3s on active alarms; never treat as ended.
        ended_at: Optional[datetime] = None
        parsed_dur = _parse_duration_minutes(item.get("duration"))
        if parsed_dur is not None:
            duration_minutes = max(0.0, parsed_dur)
        else:
            ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            duration_minutes = max(0.0, (ref_now - started_at).total_seconds() / 60.0)
    else:
        ended_at = _parse_sems_timestamp_utc(item.get("recoverytimes"), item.get("recoverytime"))
        if ended_at is not None and ended_at >= started_at:
            duration_minutes = (ended_at - started_at).total_seconds() / 60.0
        else:
            duration_minutes = max(0.0, _parse_duration_minutes(item.get("duration")) or 0.0)

    name_lower = alarm_name.lower()
    is_grid_loss = (warning_code in _GRID_LOSS_CODES) or any(kw in name_lower for kw in _GRID_LOSS_KEYWORDS)

    return SEMSAlarmEventDTO(
        warning_id=warning_id,
        warning_code=warning_code,
        alarm_name=alarm_name,
        severity=_normalize_alarm_severity(item.get("alarmLevel") or item.get("warninglevel")),
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        duration_minutes=round(duration_minutes, 2),
        is_grid_loss=is_grid_loss,
    )


class GoodWeCloudError(RuntimeError):
    """Raised when GoodWe SEMS+ authentication or API retrieval fails."""


def _is_auth_expired(payload: dict[str, Any]) -> bool:
    code = str(payload.get("code") or "")
    translation = str(payload.get("translationCode") or "").lower()
    return code in _EXPIRED_CODES or "login" in translation


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _latest_power_points(curve_data: dict[str, Any]) -> tuple[dict[str, float], Optional[str]]:
    """Extracts the latest non-null value per series and its timestamp (`tp`) from statisticsAndPreV2."""
    values: dict[str, float] = {}
    latest_tp: Optional[str] = None
    for series in curve_data.get("dataList") or []:
        item = series.get("item")
        if not item:
            continue
        pts = series.get("powerData") or []
        for pt in reversed(pts):
            val = pt.get("power")
            if val is None:
                continue
            try:
                values[str(item)] = float(val)
            except (TypeError, ValueError):
                break
            tp = pt.get("tp")
            if isinstance(tp, str) and tp.strip():
                if latest_tp is None or tp > latest_tp:
                    latest_tp = tp.strip()
            break
    return values, latest_tp


def _parse_pkt_timestamp(tp: Optional[str]) -> datetime:
    """Parses a SEMS+ `YYYY-MM-DD HH:MM:SS` or ISO `YYYY-MM-DDTHH:MM:SS` string in Asia/Karachi."""
    if tp:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(tp.strip(), fmt).replace(tzinfo=_TZ)
            except ValueError:
                continue
    return datetime.now(_TZ)


def _extract_flow_points(flow_data: dict[str, Any]) -> tuple[dict[str, float], Optional[str], str]:
    """Extracts live power flows (kW), SoC (%), refresh timestamp, and status from `stations/flow`."""
    if not any(flow_data.get(k) is not None for k in ("pSystem", "pConsum", "soc")):
        return {}, None, ""
    values = {
        "pSystem": _to_float(flow_data.get("pSystem"), 0.0),
        "pConsum": _to_float(flow_data.get("pConsum"), 0.0),
        "pBat": _to_float(flow_data.get("pBat"), 0.0),
        "pGrid": _to_float(flow_data.get("pGrid"), 0.0),
        "soc": _to_float(flow_data.get("soc"), 0.0),
    }
    refresh_tp = flow_data.get("refreshTime")
    tp_str = refresh_tp.strip() if isinstance(refresh_tp, str) and refresh_tp.strip() else None
    status_str = str(flow_data.get("status") or "").strip()
    return values, tp_str, status_str


def _extract_statistics_totals(stats_data: dict[str, Any]) -> dict[str, float]:
    """Extracts daily kWh totals from `stations/statistics` `dataList` with top-level fallbacks."""
    totals: dict[str, float] = {}
    for entry in stats_data.get("dataList") or []:
        item = entry.get("item")
        s_list = entry.get("statisticsList") or []
        if not item or not s_list:
            continue
        val = s_list[-1].get("val")
        if val is not None:
            totals[str(item)] = _to_float(val, 0.0)
    return {
        "today_pv_kwh": totals.get("proSystemTotalStats", _to_float(stats_data.get("production"), 0.0)),
        "today_export_kwh": totals.get("proGridStats", _to_float(stats_data.get("proGrid"), 0.0)),
        "today_import_kwh": totals.get("proPurchaseStats", _to_float(stats_data.get("proPurchase"), 0.0)),
        "today_load_kwh": totals.get("proConsumStats", _to_float(stats_data.get("proConsum"), 0.0)),
        "today_battery_charge_kwh": totals.get("proCharStats", 0.0),
        "today_battery_discharge_kwh": totals.get("proDischarStats", 0.0),
    }


class GoodWeCloudReader:
    """Async client polling GoodWe SEMS+ HTTPS endpoints and normalizing into GoodWeLiveTelemetryDTO."""

    def __init__(self, config: SEMSCloudConfig, client: Optional[httpx.AsyncClient] = None) -> None:
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._api_base = config.api_base.rstrip("/")
        self._token_obj: Optional[dict[str, Any]] = None
        self._lock = asyncio.Lock()
        self._cached_dto: Optional[GoodWeLiveTelemetryDTO] = None
        self._cached_at: float = 0.0
        self._battery_sn: Optional[str] = None
        self._battery_sn_checked_at: float = 0.0

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.timeout_seconds)
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        """Closes the underlying HTTP client if created by this reader."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _login(self) -> None:
        """Authenticates via SEMS+ cross-login and caches the active session token object."""
        client = self._get_client()
        resp = await client.post(
            self.config.login_url,
            headers={**_BASE_HEADERS, "token": _UNAUTH_TOKEN_HEADER},
            json={
                "account": self.config.account,
                "pwd": self.config.password_encoded,
                "agreement": 1,
                "isLocal": False,
                "isChinese": False,
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != "00000" or not isinstance(payload.get("data"), dict):
            desc = payload.get("description") or payload.get("errorMsg") or "SEMS+ login failed"
            raise GoodWeCloudError(f"SEMS+ login error ({payload.get('code')}): {desc}")

        token_data = payload["data"]
        self._token_obj = token_data
        api_override = token_data.get("api")
        if isinstance(api_override, str) and api_override.startswith("http"):
            self._api_base = api_override.rstrip("/")

    async def _ensure_logged_in(self) -> None:
        if self._token_obj is not None:
            return
        async with self._lock:
            if self._token_obj is None:
                await self._login()

    async def _request_data(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Executes an authenticated SEMS+ JSON request and returns `payload['data']` (dict or list)."""
        await self._ensure_logged_in()
        client = self._get_client()

        for attempt in range(2):
            token_snapshot = self._token_obj
            headers = {
                **_BASE_HEADERS,
                "token": json.dumps(token_snapshot, separators=(",", ":")),
            }
            url = f"{self._api_base}/{path.lstrip('/')}"
            resp = await client.request(method, url, headers=headers, json=json_body, params=params)
            resp.raise_for_status()
            payload = resp.json()

            if payload.get("code") == "00000":
                return payload.get("data")

            if attempt == 0 and _is_auth_expired(payload):
                async with self._lock:
                    # Only re-login if another concurrent task has not already refreshed the token.
                    if self._token_obj == token_snapshot:
                        await self._login()
                continue

            desc = payload.get("description") or payload.get("errorMsg") or "SEMS+ API error"
            raise GoodWeCloudError(f"SEMS+ API error ({payload.get('code')}): {desc}")

        raise GoodWeCloudError("SEMS+ API request exhausted retries")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Executes an authenticated SEMS+ JSON request returning a dict payload."""
        data = await self._request_data(method, path, json_body=json_body, params=params)
        return data if isinstance(data, dict) else {}

    async def fetch_related_devices(self) -> list[dict[str, Any]]:
        """Fetches devices attached to the inverter (e.g. `BAT_SYS` virtual pack SN)."""
        sn = self.config.serial_number
        data = await self._request_data(
            "GET",
            f"/sems-plant/api/equipments/{sn}/relatedDevices",
            params={"sn": sn, "deviceType": "INVERTER", "pwId": self.config.station_id},
        )
        return data if isinstance(data, list) else []

    async def fetch_equipment_telemetry(
        self,
        *,
        device_sn: Optional[str] = None,
        device_type: str = "INVERTER",
    ) -> dict[str, float]:
        """Fetches flat numeric hardware factors from `/equipments/{sn}/telemetry`."""
        target_sn = device_sn or self.config.serial_number
        data = await self._request_data(
            "GET",
            f"/sems-plant/api/equipments/{target_sn}/telemetry",
            params={"deviceType": device_type, "pwId": self.config.station_id},
        )
        return parse_equipment_telemetry_factors(data)

    async def _resolve_battery_sn(self) -> Optional[str]:
        """Returns cached `BAT_SYS` serial number (1h TTL), discovering via `/relatedDevices`."""
        now_mono = time.monotonic()
        if self._battery_sn_checked_at > 0.0 and (now_mono - self._battery_sn_checked_at) < _BATTERY_SN_TTL_SECONDS:
            return self._battery_sn
        try:
            related = await self.fetch_related_devices()
            self._battery_sn = extract_battery_sn(related)
            self._battery_sn_checked_at = time.monotonic()
        except Exception:
            # Keep previous cached SN (if any); mark attempt timestamp so outages don't hammer cloud.
            self._battery_sn_checked_at = time.monotonic()
        return self._battery_sn

    async def _fetch_hardware_details(self) -> tuple[dict[str, float], dict[str, float]]:
        """Fetches optional `INVERTER` and `BAT_SYS` hardware factors with graceful fallback."""
        inv_res, bat_sn_res = await asyncio.gather(
            self.fetch_equipment_telemetry(device_sn=self.config.serial_number, device_type="INVERTER"),
            self._resolve_battery_sn(),
            return_exceptions=True,
        )
        inv_factors = inv_res if isinstance(inv_res, dict) else {}
        bat_sn = bat_sn_res if isinstance(bat_sn_res, str) and bat_sn_res else None
        bat_factors: dict[str, float] = {}
        if bat_sn is not None:
            try:
                bat_factors = await self.fetch_equipment_telemetry(device_sn=bat_sn, device_type="BAT_SYS")
            except Exception:
                bat_factors = {}
        return inv_factors, bat_factors

    async def fetch_station_flow(self) -> dict[str, Any]:
        """Fetches lightweight real-time power flow snapshot from `stations/flow`."""
        return await self._request_json(
            "GET",
            "/sems-plant/api/stations/flow",
            params={"stationId": self.config.station_id},
        )

    async def fetch_device_status(self) -> dict[str, Any]:
        """Fetches connected inverter, dongle, and smart-meter status from `stations/device/all-status`."""
        return await self._request_json(
            "GET",
            "/sems-plant/api/stations/device/all-status",
            params={"stationId": self.config.station_id},
        )

    async def fetch_work_mode(self) -> dict[str, Any]:
        """Fetches active inverter work mode (e.g. `self_use`) from `stations/getWorkModeInfo`."""
        return await self._request_json(
            "GET",
            "/sems-plant/api/stations/getWorkModeInfo",
            params={"stationId": self.config.station_id},
        )

    async def fetch_alarm_statistics(self) -> dict[str, Any]:
        """Fetches active & recovered alarm counts from `sems-alarm/api/alarm/statistics`."""
        return await self._request_json(
            "POST",
            "/sems-alarm/api/alarm/statistics",
            json_body={"status": 0, "stationId": self.config.station_id},
        )

    async def fetch_alarm_page(self, *, page_index: int = 1, page_size: int = 100) -> dict[str, Any]:
        """Fetches one page of historical & active alarms from `sems-alarm/api/alarm/page`."""
        if page_index < 1 or page_size < 1:
            raise ValueError("page_index and page_size must be positive integers")
        return await self._request_json(
            "POST",
            "/sems-alarm/api/alarm/page",
            json_body={
                "stationId": self.config.station_id,
                "pageIndex": page_index,
                "pageSize": page_size,
            },
        )

    async def fetch_alarm_history(
        self,
        *,
        since: Optional[datetime] = None,
        max_pages: int = 10,
        page_size: int = 100,
        now: Optional[datetime] = None,
    ) -> list[SEMSAlarmEventDTO]:
        """
        Paginates `/sems-alarm/api/alarm/page` (newest first), normalizes rows into
        `SEMSAlarmEventDTO`, deduplicates by `warning_id`, and stops early at `since`.
        """
        since_utc = since.astimezone(timezone.utc) if since is not None else None
        ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        seen: dict[str, SEMSAlarmEventDTO] = {}

        for page_index in range(1, max_pages + 1):
            payload = await self.fetch_alarm_page(page_index=page_index, page_size=page_size)
            raw_items = payload.get("dataList") or []
            if not raw_items:
                break

            oldest_on_page: Optional[datetime] = None
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                dto = parse_sems_alarm_item(raw, now=ref_now)
                if dto is None:
                    continue
                if oldest_on_page is None or dto.started_at < oldest_on_page:
                    oldest_on_page = dto.started_at
                if since_utc is not None and dto.started_at < since_utc:
                    continue
                seen[dto.warning_id] = dto

            total = payload.get("total")
            total_int = int(total) if isinstance(total, (int, float, str)) and str(total).isdigit() else None
            if len(raw_items) < page_size:
                break
            if total_int is not None and page_index * page_size >= total_int:
                break
            if since_utc is not None and oldest_on_page is not None and oldest_on_page < since_utc:
                break

        return sorted(seen.values(), key=lambda e: (e.started_at, e.warning_id))

    async def fetch_env_contribution(self) -> dict[str, Any]:
        """Fetches lifetime CO2, trees, and coal savings from `stations/env/contribution`."""
        return await self._request_json(
            "GET",
            "/sems-plant/api/stations/env/contribution",
            params={"stationId": self.config.station_id},
        )

    async def fetch_day_power_curve(self, date_str: Optional[str] = None) -> dict[str, Any]:
        """Fetches 1-min intraday power curve JSON from `statisticsAndPreV2`."""
        target_date = date_str or datetime.now(_TZ).strftime("%Y-%m-%d")
        return await self._request_json(
            "POST",
            "/sems-plant/api/v1/hems/power/statisticsAndPreV2",
            json_body={
                "stationId": self.config.station_id,
                "items": ["pSystem", "pConsum", "pBat", "pGrid", "soc", "workStatus", "gridConnStu"],
                "timeScale": 1,
                "timeZone": -5,
                "startTime": f"{target_date} 00:00:00",
                "endTime": f"{target_date} 23:59:59",
            },
        )

    async def _fetch_power_curve(self, date_str: str) -> tuple[dict[str, float], Optional[str]]:
        """Fetches today's 1-min (fallback 5-min) instantaneous power curve from statisticsAndPreV2."""
        for time_scale in (1, 5):
            data = await self._request_json(
                "POST",
                "/sems-plant/api/v1/hems/power/statisticsAndPreV2",
                json_body={
                    "stationId": self.config.station_id,
                    "items": ["pSystem", "pConsum", "pBat", "pGrid", "soc", "workStatus", "gridConnStu"],
                    "timeScale": time_scale,
                    "timeZone": -5,
                    "startTime": f"{date_str} 00:00:00",
                    "endTime": f"{date_str} 23:59:59",
                },
            )
            values, latest_tp = _latest_power_points(data)
            if values:
                return values, latest_tp
        return {}, None

    async def _fetch_daily_statistics(self, date_str: str) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            "/sems-plant/api/stations/statistics",
            json_body={
                "stationId": self.config.station_id,
                "isReport": False,
                "items": [
                    "proConsumStats",
                    "proGridStats",
                    "proPurchaseStats",
                    "proSelfConsumStats",
                    "proDischarStats",
                    "proCharStats",
                    "proSystemTotalStats",
                ],
                "dimension": "day",
                "startTime": f"{date_str} 00:00:00",
                "endTime": f"{date_str} 23:59:59",
            },
        )

    async def fetch_station_basic_info(self) -> dict[str, Any]:
        """Fetches static and status metadata from `portal/stations/basic/info`."""
        return await self._request_json(
            "POST",
            "/sems-plant/api/portal/stations/basic/info",
            params={"stationId": self.config.station_id},
            json_body={},
        )

    async def fetch_daily_production(self, date_str: Optional[str] = None) -> dict[str, Any]:
        """Fetches daily production & PKR profit summary from `stations/production`."""
        target_date = date_str or datetime.now(_TZ).strftime("%Y-%m-%d")
        return await self._request_json(
            "POST",
            "/sems-plant/api/stations/production",
            json_body={
                "stationId": self.config.station_id,
                "items": [
                    "proConsumStats",
                    "proGridStats",
                    "proPurchaseStats",
                    "proSelfConsumStats",
                    "profitGridStats",
                    "profitProStats",
                    "proSystemTotalStats",
                    "profitSelfConsumStats",
                ],
                "dimension": "day",
                "isReport": False,
                "startTime": f"{target_date} 00:00:00",
                "endTime": f"{target_date} 23:59:59",
            },
        )

    async def fetch_weather_info(self, latitude: float = 31.47, longitude: float = 74.26) -> dict[str, Any]:
        """Fetches current conditions and 7-day forecast from `stations/weather/info`."""
        return await self._request_json(
            "GET",
            "/sems-plant/api/stations/weather/info",
            params={
                "longitude": str(longitude),
                "latitude": str(latitude),
                "stationId": self.config.station_id,
            },
        )

    async def fetch_telemetry(self, *, force_refresh: bool = False) -> GoodWeLiveTelemetryDTO:
        """
        Fetches current power flows, battery SoC, grid status, and today's cumulative energy
        from GoodWe SEMS+ cloud and returns a `GoodWeLiveTelemetryDTO`.
        """
        now_mono = time.monotonic()
        if (
            not force_refresh
            and self._cached_dto is not None
            and (now_mono - self._cached_at) < self.config.cache_ttl_seconds
        ):
            return self._cached_dto

        await self._ensure_logged_in()
        today_str = datetime.now(_TZ).strftime("%Y-%m-%d")

        flow_task = self.fetch_station_flow()
        stats_task = self._fetch_daily_statistics(today_str)
        info_task = self.fetch_station_basic_info()
        hw_task = self._fetch_hardware_details()
        flow_res, stats_res, info_res, hw_res = await asyncio.gather(
            flow_task, stats_task, info_task, hw_task, return_exceptions=True
        )

        if isinstance(stats_res, BaseException):
            raise stats_res
        basic_info = {} if isinstance(info_res, BaseException) else info_res
        inv_factors, bat_factors = ({}, {}) if isinstance(hw_res, BaseException) else hw_res

        flow_status = ""
        if not isinstance(flow_res, BaseException):
            live_vals, latest_tp, flow_status = _extract_flow_points(flow_res)
        else:
            live_vals, latest_tp = {}, None

        if not live_vals:
            live_vals, latest_tp = await self._fetch_power_curve(today_str)
            if not live_vals:
                raise GoodWeCloudError("SEMS+ stations/flow and statisticsAndPreV2 returned no live power samples")

        reading_dt = _parse_pkt_timestamp(latest_tp)
        is_night = reading_dt.hour >= 20 or reading_dt.hour < 5
        pv_w = round(max(0.0, live_vals.get("pSystem", 0.0) * 1000.0), 2)
        if is_night:
            pv_w = 0.0

        load_w = round(max(0.0, live_vals.get("pConsum", 0.0) * 1000.0), 2)
        # SEMS+ pBat is negative when charging and positive when discharging; invert to match GoodWeLiveTelemetryDTO.
        bat_w = round(-live_vals.get("pBat", 0.0) * 1000.0, 2) + 0.0
        if bat_w > 10.0:
            battery_mode = "Charge"
        elif bat_w < -10.0:
            battery_mode = "Discharge"
        else:
            battery_mode = "Standby"

        grid_conn = live_vals.get("gridConnStu")
        basic_grid_status = str(basic_info.get("gridStatus") or "").strip()
        is_blackout = (
            (grid_conn is not None and grid_conn == 0.0)
            or (basic_grid_status == "0")
            or (flow_status == "0")
        )
        is_grid_connected = not is_blackout

        grid_w = 0.0 if is_blackout else round(live_vals.get("pGrid", 0.0) * 1000.0, 2) + 0.0
        soc_pct = round(max(0.0, min(100.0, live_vals.get("soc", 0.0))), 1)

        daily_totals = _extract_statistics_totals(stats_res)
        hw = _parse_inverter_hardware_metrics(
            inv_factors,
            bat_factors,
            bat_power_w=bat_w,
            is_blackout=is_blackout,
            is_night=is_night,
        )
        dto = GoodWeLiveTelemetryDTO(
            timestamp_iso=reading_dt.isoformat(),
            model_name=self.config.model_name,
            serial_number=self.config.serial_number,
            battery_soc_pct=soc_pct,
            battery_soh_pct=hw["battery_soh_pct"],
            battery_voltage_v=hw["battery_voltage_v"],
            battery_current_a=hw["battery_current_a"],
            battery_power_w=bat_w,
            battery_mode=battery_mode,
            battery_temp_c=hw["battery_temp_c"],
            pv1_voltage_v=hw["pv1_voltage_v"],
            pv1_power_w=hw["pv1_power_w"],
            pv2_voltage_v=hw["pv2_voltage_v"],
            pv2_power_w=hw["pv2_power_w"],
            total_pv_power_w=pv_w,
            grid_voltage_v=hw["grid_voltage_v"],
            grid_frequency_hz=hw["grid_frequency_hz"],
            grid_active_power_w=grid_w,
            grid_mode="Not connected to grid" if is_blackout else "Inverter On-Grid",
            is_grid_connected=is_grid_connected,
            is_blackout=is_blackout,
            house_consumption_w=load_w,
            backup_voltage_v=hw["backup_voltage_v"],
            backup_power_w=hw["backup_power_w"],
            work_mode="Normal (Off-Grid)" if is_blackout else "Normal (On-Grid)",
            today_pv_kwh=daily_totals["today_pv_kwh"],
            today_export_kwh=daily_totals["today_export_kwh"],
            today_import_kwh=daily_totals["today_import_kwh"],
            today_load_kwh=daily_totals["today_load_kwh"],
            today_battery_charge_kwh=daily_totals["today_battery_charge_kwh"],
            today_battery_discharge_kwh=daily_totals["today_battery_discharge_kwh"],
            inverter_temp_air_c=hw["inverter_temp_air_c"],
            inverter_temp_radiator_c=hw["inverter_temp_radiator_c"],
            meter_total_export_kwh=None,
            meter_total_import_kwh=None,
        )
        self._cached_dto = dto
        self._cached_at = time.monotonic()
        return dto
