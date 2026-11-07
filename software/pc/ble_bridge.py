"""Local PC BLE provisioning: auto-discover bonded robots, never log credentials."""
from __future__ import annotations
import asyncio
import json
import logging
import re
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

SERVICE = "f819ad10-6a78-4cad-91cd-62b817a1b101"
RX = "f819ad11-6a78-4cad-91cd-62b817a1b101"
STATUS = "f819ad12-6a78-4cad-91cd-62b817a1b101"
TERMINAL = {"connected", "failed_restored", "save_failed", "invalid_config"}

async def windows_paired(device):
    from winrt.windows.devices.bluetooth import BluetoothLEDevice
    from winrt.windows.devices.enumeration import DeviceInformation
    selector = BluetoothLEDevice.get_device_selector_from_bluetooth_address(
        int(device.address.replace(":", "").replace("-", ""), 16))
    infos = await DeviceInformation.find_all_async(selector)
    return any(info.pairing.is_paired for info in infos)

class BleBridge:
    def __init__(self, link, *, scanner=None, client_factory=None, paired=None):
        self.link = link
        self._scanner, self._factory, self._paired = scanner, client_factory, paired
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = self._loop = self._main_task = None
        self._client = None
        self._io = None
        self._next_scan = 0.0
        self._candidate = None
        self._candidate_at = 0.0
        self._phase = "starting"
        self._name = ""
        self._connection_id = ""
        self._job = None

    def status(self):
        with self._lock:
            return {"ok": True, "automatic": True, "phase": self._phase,
                    "device_name": self._name, "connection_id": self._connection_id,
                    "job": dict(self._job) if self._job else None}

    def _set(self, phase, **values):
        with self._lock:
            self._phase = phase
            for key, value in values.items(): setattr(self, "_" + key, value)

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive(): return
            self._stop.clear()
            self._thread = threading.Thread(target=self._thread_main,
                                            name="ble-provision", daemon=True)
            self._thread.start()

    def close(self):
        self._stop.set()
        if self._loop and self._main_task:
            try: self._loop.call_soon_threadsafe(self._main_task.cancel)
            except RuntimeError: pass
        if self._thread: self._thread.join(timeout=8)

    def rescan(self):
        self._candidate = None
        self._next_scan = 0
        return self.status()

    @staticmethod
    def validate(payload):
        if not isinstance(payload, dict) or set(payload) - {"ssid", "password", "ws_url", "connection_id"}:
            raise ValueError("invalid_config")
        ssid, password = payload.get("ssid"), payload.get("password")
        if (not isinstance(ssid, str) or not 1 <= len(ssid.encode("utf-8")) <= 32
                or not isinstance(password, str) or len(password.encode("utf-8")) > 63
                or chr(0) in ssid or chr(0) in password):
            raise ValueError("invalid_config")
        config = {"ssid": ssid, "password": password}
        address = payload.get("ws_url", "")
        if not isinstance(address, str): raise ValueError("invalid_address")
        if address:
            try:
                url = urlsplit(address)
                _ = url.port
                if (url.scheme != "ws" or not url.hostname or url.username or url.password
                        or url.hostname.lower() in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
                        or len(address.encode("utf-8")) > 255 or chr(0) in address):
                    raise ValueError()
            except ValueError: raise ValueError("invalid_address") from None
            config["ws_url"] = address
        data = bytearray(json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        config.clear()
        if len(data) > 700: raise ValueError("config_too_long")
        return data

    def submit(self, payload):
        if (self.link.status().get("maintenance") or {}).get("active"):
            raise ValueError("maintenance")
        data = self.validate(payload)
        with self._lock:
            if self._job and self._job["state"] in {"sending", "connecting"}:
                data[:] = bytes(len(data));raise ValueError("busy")
            if (not self._connection_id or payload.get("connection_id") != self._connection_id
                    or not self._client or not self._client.is_connected or not self._loop):
                data[:] = bytes(len(data));raise ValueError("connection_changed")
            request = uuid.uuid4().hex
            self._job = {"id": request, "state": "sending", "error": None,
                         "deadline": time.monotonic() + 90}
            client = self._client
            asyncio.run_coroutine_threadsafe(self._send(client, data, request), self._loop)
            return {"ok": True, "job_id": request}

    def _thread_main(self):
        # Bleak DEBUG transport records can contain raw GATT writes. Keep
        # diagnostics in our fixed status codes instead, even under root DEBUG.
        for name in ("bleak", "bleak.backends.winrt.client", "bleak.backends.winrt.scanner"):
            logging.getLogger(name).disabled = True
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._io = asyncio.Lock()
        try:
            if self._scanner is None:
                if sys.platform != "win32": self._set("unsupported");return
                from bleak import BleakScanner, BleakClient
                self._scanner, self._factory, self._paired = BleakScanner.discover, BleakClient, windows_paired
            self._main_task = loop.create_task(self._run())
            try: loop.run_until_complete(self._main_task)
            except asyncio.CancelledError: pass
        except ImportError: self._set("dependency_missing")
        except Exception: self._set("unavailable")
        finally:
            tasks = asyncio.all_tasks(loop)
            for task in tasks: task.cancel()
            if tasks: loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.run_until_complete(self._disconnect())
            loop.close()
            self._loop = None

    async def _disconnect(self):
        client, self._client = self._client, None
        self._set(self._phase, connection_id="")
        if client:
            try: await asyncio.wait_for(client.disconnect(), timeout=3)
            except Exception: pass

    async def _run(self):
        try:
            while not self._stop.is_set():
                try: await self._tick()
                except asyncio.CancelledError: raise
                except Exception:
                    await self._disconnect()
                    self._set("connect_failed")
                    self._next_scan = time.monotonic() + 5
                await asyncio.sleep(.5)
        finally: await self._disconnect()

    async def _tick(self):
        link_state = self.link.status()
        if (link_state.get("maintenance") or {}).get("active"):
            await self._disconnect()
            with self._lock:
                if self._job and self._job["state"] in {"sending", "connecting"}:
                    self._job.update(state="uncertain", error="maintenance_interrupted")
            self._set("maintenance")
            return
        device = link_state.get("device") or {}
        with self._lock:
            job = dict(self._job) if self._job else None
        if job and job["state"] in {"sending", "connecting"}:
            telemetry = device.get("telemetry") or {}
            if (device.get("connected") and telemetry.get("provisioning_id") == job["id"]
                    and telemetry.get("provisioning_state") in TERMINAL):
                with self._lock:
                    self._job["state"] = telemetry["provisioning_state"]
            elif time.monotonic() >= job["deadline"]:
                with self._lock:
                    self._job.update(state="uncertain", error="confirmation_timeout")
            return
        if device.get("connected"):
            await self._disconnect()
            self._set("network_online")
            return
        if self._client and self._client.is_connected:
            self._set("connected")
            return
        if time.monotonic() < self._next_scan: return
        await self._disconnect()
        self._set("scanning", name="")
        self._next_scan = time.monotonic() + 5
        # Windows may keep a link open during system pairing, which stops BLE
        # advertisements. Retain the discovered identity for this short window.
        if self._candidate and time.monotonic()-self._candidate_at < 180:
            target, advertisement = self._candidate
        else:
            found = await asyncio.wait_for(self._scanner(timeout=3, return_adv=True,
                                                         service_uuids=[SERVICE]), timeout=6)
            matches = [(d, a) for d, a in found.values() if SERVICE in [u.lower() for u in a.service_uuids]]
            if not matches: self._set("waiting");return
            if len(matches) != 1: self._set("multiple_devices");return
            target, advertisement = matches[0]
            self._candidate = (target, advertisement)
            self._candidate_at = time.monotonic()
        self._set("checking_pairing", name=str(advertisement.local_name or target.name or "Spheribot")[:40])
        if not await asyncio.wait_for(self._paired(target), timeout=5):
            self._set("pairing_required");return
        self._set("connecting")
        client = self._factory(target, timeout=10, services=[SERVICE])
        self._client = client  # Failed connects must also be disconnected on shutdown.
        async with self._io:
            await asyncio.wait_for(client.connect(), timeout=12)
            raw = await asyncio.wait_for(client.read_gatt_char(STATUS), timeout=5)
        if len(raw) > 256: raise ValueError("invalid_protocol")
        result = json.loads(raw)
        if result.get("proto") != 2: raise ValueError("invalid_protocol")
        self._set("connected", connection_id=uuid.uuid4().hex)

    async def _send(self, client, data, request):
        try:
            async with self._io:
                if client is not self._client or not client.is_connected:
                    raise ValueError("connection_changed")
                packets = [bytes([1]) + bytes.fromhex(request)]
                packets += [bytes([2]) + bytes(data[i:i+19]) for i in range(0, len(data), 19)]
                packets.append(bytes([3]))
                for packet in packets:
                    await asyncio.wait_for(client.write_gatt_char(RX, packet, response=True), timeout=5)
            with self._lock:
                self._job["state"] = "connecting"
            self._set("switching")
        except asyncio.CancelledError:
            with self._lock: self._job.update(state="uncertain", error="service_stopped")
            raise
        except Exception:
            with self._lock: self._job.update(state="uncertain", error="transfer_failed")
        finally:
            data[:] = bytes(len(data))
            await self._disconnect()
