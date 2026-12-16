# Zeroconf registration implementation for Moonraker
#
# Copyright (C) 2021  Clifford Roche <clifford.roche@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations
import re
import socket
import asyncio
import logging
import ipaddress
import random
import uuid
from itertools import cycle
from email.utils import formatdate
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf
from ..common import RequestType, TransportType
import pathlib
from .machine import MACHINE_TYPE

from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple
)

if TYPE_CHECKING:
    from ..confighelper import ConfigHelper
    from ..common import WebRequest
    from .application import MoonrakerApp
    from .machine import Machine
    from .client_manager import ClientManager

ZC_SERVICE_TYPE = "_snapmaker._tcp.local."
LAN_MQTT_PORT = 1884
SN_WATCH_INTERVAL = 10.0
# An SN is only usable as a DNS label if it matches this pattern (legal
# label characters, no leading hyphen, at most 63 bytes). Anything else
# (empty, "--", control chars, ...) falls back to the instance UUID.
_SN_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")

class AsyncRunner:
    def __init__(self, ip_version: IPVersion) -> None:
        self.ip_version = ip_version
        self.aiozc: Optional[AsyncZeroconf] = None

    async def register_services(self, infos: List[AsyncServiceInfo]) -> None:
        self.aiozc = AsyncZeroconf(ip_version=self.ip_version)
        tasks = [
            self.aiozc.async_register_service(info, allow_name_change=True)
            for info in infos
        ]
        background_tasks = await asyncio.gather(*tasks)
        await asyncio.gather(*background_tasks)

    async def unregister_services(self, infos: List[AsyncServiceInfo]) -> None:
        assert self.aiozc is not None
        tasks = [self.aiozc.async_unregister_service(info) for info in infos]
        background_tasks = await asyncio.gather(*tasks)
        await asyncio.gather(*background_tasks)
        await self.aiozc.async_close()

    async def update_services(self, infos: List[AsyncServiceInfo]) -> None:
        assert self.aiozc is not None
        tasks = [self.aiozc.async_update_service(info) for info in infos]
        background_tasks = await asyncio.gather(*tasks)
        await asyncio.gather(*background_tasks)


class ZeroconfRegistrar:
    def __init__(self, config: ConfigHelper) -> None:
        self.server = config.get_server()
        hi = self.server.get_host_info()
        self.mdns_name = config.get("mdns_hostname", hi["hostname"])
        addr: str = hi["address"]
        self.ip_version = IPVersion.V4Only
        if addr.lower() == "all":
            addr = "0.0.0.0"
        else:
            addr_obj = ipaddress.ip_address(addr)
            self.ip_version = (
                IPVersion.V4Only if addr_obj.version == 4 else IPVersion.V6Only
            )
        self.runner = AsyncRunner(self.ip_version)
        self.cfg_addr = addr
        self.bound_all = addr in ["0.0.0.0", "::"]
        self.lock = asyncio.Lock()
        self._sn_path: Optional[pathlib.Path] = None
        self._sn_watcher_task: Optional[asyncio.Task] = None
        self._last_invalid_sn: Optional[str] = None
        if self.bound_all:
            self.server.register_event_handler(
                "machine:net_state_changed", self._update_service)
        self.ssdp_server: Optional[SSDPServer] = None
        if config.getboolean("enable_ssdp", False):
            self.ssdp_server = SSDPServer(config)
        self.server.register_endpoint("/server/discovery/disable",
                                        RequestType.POST,
                                        self._disable)
    async def component_init(self) -> None:
        logging.info("Starting Zeroconf services")
        app: MoonrakerApp = self.server.lookup_component("application")
        machine: Machine = self.server.lookup_component("machine")
        client_mgr: ClientManager = self.server.lookup_component("client_manager")
        app_args = self.server.get_app_args()
        instance_uuid: str = app_args["instance_uuid"]
        self._sn_path = pathlib.Path(app_args["data_path"]).joinpath(".lava.sn")
        # Unique service instance name: product SN when available, falling
        # back to the first 8 hex digits of the persisted instance UUID.
        # SN can be missing (first factory boot, .lava.sn not written yet)
        # or a placeholder (e.g. a literal "--" left in the devinfo
        # partition by a bad flash).
        sn = machine.get_product_sn()
        if not sn or not _SN_LABEL_RE.match(sn):
            # Fail loud: the device has no valid identity, but mDNS keeps
            # working (LAN is the only usable link for such devices).
            logging.error(
                f"zeroconf: invalid serial number '{sn}', "
                f"falling back to uuid instance name '{instance_uuid[:8]}'"
            )
            instance_name = instance_uuid[:8]
            self._last_invalid_sn = sn
        else:
            instance_name = sn
        hi = self.server.get_host_info()
        device_name = machine.get_device_name()
        host = self.mdns_name
        if client_mgr is None:
            logging.error("No access code found.  Please check your configuration.")
            link_mode = 0
            userid = ""
            region = ""
        else:
            link_mode = client_mgr.get_link_mode()
            userid = client_mgr.get_userid()
            region = client_mgr.get_region()

        if self.bound_all:
            if not host:
                host = machine.public_ip
            network = machine.get_system_info()["network"]
            self.addresses: List[bytes] = [x for x in self._extract_ip_addresses(network)]
        else:
            if not host:
                host = self.cfg_addr
            host_addr = ipaddress.ip_address(self.cfg_addr)
            self.addresses = [host_addr.packed]
        ip_addr = None
        for addr_bytes in self.addresses:
            try:
                ip_addr = ipaddress.ip_address(addr_bytes)
                if (
                    (self.ip_version == IPVersion.V4Only and ip_addr.version == 6) or
                    (self.ip_version == IPVersion.V6Only and ip_addr.version == 4)
                ):
                    raise ValueError("IP version mismatch")
            except ValueError:
                logging.error(f"Invalid IP address: {addr_bytes}")
                continue

        self.zc_service_props = {
            "version": app_args["software_version"],
            "machine_type": MACHINE_TYPE,
            "device_name": device_name,
            "sn": instance_name,
            "link_mode": "lan" if link_mode > 0 else "wan",
            "userid": userid,
            "ip": str(ip_addr) if ip_addr else "",
            "region": region
        }
        logging.info(f"Zeroconf props: {self.zc_service_props}")

        self.zc_service_name = f"{instance_name}.{ZC_SERVICE_TYPE}"
        # SRV target / A-record hostname follows the instance name so host
        # naming stays model-agnostic (no hardcoded "U1-" prefix). It is
        # fixed for the lifetime of the process and only changes on the
        # next restart, together with the instance name.
        self.server_name = f"{instance_name}.local."
        self.service_info = AsyncServiceInfo(
            ZC_SERVICE_TYPE,
            self.zc_service_name,
            addresses=self.addresses,
            port=LAN_MQTT_PORT,
            properties=self.zc_service_props,
            server=self.server_name,
        )
        await self.runner.register_services([self.service_info])
        if self.ssdp_server is not None:
            addr = self.cfg_addr if not self.bound_all else machine.public_ip
            if not addr:
                addr = f"{self.mdns_name}.local"
            name = f"{instance_name} ({host})"
            if len(name) > 64:
                name = instance_name
            await self.ssdp_server.start()
            self.ssdp_server.register_service(name, addr, hi["port"])
        self.server.register_event_handler("snapmaker:update_mdns_info", self._update_properties)
        self._sn_watcher_task = asyncio.create_task(self._sn_watcher_loop())

    async def _sn_watcher_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(SN_WATCH_INTERVAL)
                if self._sn_path is None or not self._sn_path.exists():
                    continue
                try:
                    new_sn = self._sn_path.read_text().strip()
                except OSError:
                    logging.exception(f"zeroconf: failed to read SN file {self._sn_path}")
                    continue
                # Keep the fallback name when the file holds a value that
                # is not a legal DNS label (empty, "--", ...), otherwise
                # the raw value would clobber the TXT sn/target with
                # garbage. Uppercase to match the product_info path used
                # at init.
                new_sn = new_sn.upper()
                if not _SN_LABEL_RE.match(new_sn):
                    # Fail loud, but only once per distinct invalid value
                    # to avoid spamming every 10s.
                    if new_sn != self._last_invalid_sn:
                        logging.error(
                            f"zeroconf: invalid SN '{new_sn}' in {self._sn_path}, "
                            "keeping fallback instance name"
                        )
                        self._last_invalid_sn = new_sn
                    continue
                self._last_invalid_sn = None
                if new_sn == self.zc_service_props.get("sn", ""):
                    continue
                logging.info(f"zeroconf: SN changed -> '{new_sn}', updating mDNS")
                await self._update_properties({"sn": new_sn})
            except asyncio.CancelledError:
                return
            except Exception:
                logging.exception("zeroconf: SN watcher loop error")

    async def _update_properties(self, properties: dict) -> None:
        need_update = False
        for k,v in properties.items():
            if k in self.zc_service_props:
                if self.zc_service_props[k] != v:
                    self.zc_service_props[k] = v
                    need_update = True
            else:
                self.zc_service_props[k] = v
                need_update = True

        if not need_update or not self.bound_all:
            return
        async with self.lock:
            logging.info('update zc service: {}'.format(self.zc_service_props))
            # Unregister the old service_info, then register a fresh one.
            # update_services alone doesn't reliably push new TXT records
            # (python-zeroconf caches the encoding), and skipping unregister
            # leaves phantom instances broadcasting stale properties.
            try:
                await self.runner.unregister_services([self.service_info])
            except Exception:
                logging.exception("zeroconf: failed to unregister old service")
            self.service_info = AsyncServiceInfo(
                ZC_SERVICE_TYPE,
                self.zc_service_name,
                addresses=self.addresses,
                port=LAN_MQTT_PORT,
                properties=self.zc_service_props,
                server=self.server_name,
            )
            try:
                await self.runner.register_services([self.service_info])
            except Exception:
                logging.exception("zeroconf: failed to register new service")

    async def close(self) -> None:
        if self._sn_watcher_task is not None:
            self._sn_watcher_task.cancel()
            try:
                await self._sn_watcher_task
            except asyncio.CancelledError:
                pass
            self._sn_watcher_task = None
        async with self.lock:
            await self.runner.unregister_services([self.service_info])
        if self.ssdp_server is not None:
            await self.ssdp_server.stop()

    async def _update_service(self, network: Dict[str, Any]) -> None:
        if not self.bound_all:
            return
        async with self.lock:
            addresses = [x for x in self._extract_ip_addresses(network)]
            if addresses == self.addresses:
                return
            logging.info("zeroconf: addresses changed, updating service")
            try:
                await self.runner.unregister_services([self.service_info])
            except Exception:
                logging.exception("zeroconf: failed to unregister old service")
            self.addresses = addresses
            for addr_bytes in addresses:
                try:
                    ip_addr = ipaddress.ip_address(addr_bytes)
                    self.zc_service_props["ip"] = str(ip_addr)
                except ValueError:
                    pass
            self.service_info = AsyncServiceInfo(
                ZC_SERVICE_TYPE,
                self.zc_service_name,
                addresses=addresses,
                port=LAN_MQTT_PORT,
                properties=self.zc_service_props,
                server=self.server_name,
            )
            try:
                await self.runner.register_services([self.service_info])
            except Exception:
                logging.exception("zeroconf: failed to register service with new addresses")

    def _extract_ip_addresses(self, network: Dict[str, Any]) -> Iterator[bytes]:
        for ifname, ifinfo in network.items():
            for addr_info in ifinfo["ip_addresses"]:
                if addr_info["is_link_local"]:
                    continue
                addr_obj = ipaddress.ip_address(addr_info["address"])
                ver = addr_obj.version
                if (
                    (self.ip_version == IPVersion.V4Only and ver == 6) or
                    (self.ip_version == IPVersion.V6Only and ver == 4)
                ):
                    continue
                yield addr_obj.packed

    async def _disable(
        self, web_request: WebRequest
    ) -> Dict[str, Any]:
        await self.close()
        return {"state": "success"}

SSDP_ADDR = ("239.255.255.250", 1900)
SSDP_SERVER_ID = "Moonraker SSDP/UPNP Server"
SSDP_MAX_AGE = 1800
SSDP_DEVICE_TYPE = "urn:arksine.github.io:device:Moonraker:1"
SSDP_DEVICE_XML = """
<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" configId="{config_id}">
    <specVersion>
        <major>2</major>
        <minor>0</minor>
    </specVersion>
    <device>
        <deviceType>{device_type}</deviceType>
        <friendlyName>{friendly_name}</friendlyName>
        <manufacturer>Arksine</manufacturer>
        <manufacturerURL>https://github.com/Arksine/moonraker</manufacturerURL>
        <modelDescription>API Server for Klipper</modelDescription>
        <modelName>Moonraker</modelName>
        <modelNumber>{model_number}</modelNumber>
        <modelURL>https://github.com/Arksine/moonraker</modelURL>
        <serialNumber>{serial_number}</serialNumber>
        <UDN>uuid:{device_uuid}</UDN>
        <presentationURL>{presentation_url}</presentationURL>
    </device>
</root>
""".strip()

class SSDPServer(asyncio.protocols.DatagramProtocol):
    def __init__(self, config: ConfigHelper) -> None:
        self.server = config.get_server()
        self.unique_id = uuid.UUID(self.server.get_app_args()["instance_uuid"])
        self.name: str = "Moonraker"
        self.base_url: str = ""
        self.response_headers: List[str] = []
        self.registered: bool = False
        self.running: bool = False
        self.close_fut: Optional[asyncio.Future] = None
        self.response_handle: Optional[asyncio.TimerHandle] = None
        eventloop = self.server.get_event_loop()
        self.boot_id = int(eventloop.get_loop_time())
        self.config_id = 1
        self.ad_timer = eventloop.register_timer(self._advertise_presence)
        self.server.register_endpoint(
            "/server/zeroconf/ssdp",
            RequestType.GET,
            self._handle_xml_request,
            transports=TransportType.HTTP,
            wrap_result=False,
            content_type="application/xml",
            auth_required=False
        )

    def _create_ssdp_socket(
        self,
        source_addr: Tuple[str, int] = ("0.0.0.0", 0),
        target_addr: Tuple[str, int] = SSDP_ADDR
    ) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except AttributeError:
            pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        source_ip = socket.inet_aton(source_addr[0])
        target_ip = socket.inet_aton(target_addr[0])
        ip_combo = target_ip + source_ip
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, source_ip)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, ip_combo)
        return sock

    async def start(self) -> None:
        if self.running:
            return
        try:
            sock = self._create_ssdp_socket()
            sock.settimeout(0)
            sock.setblocking(False)
            sock.bind(("", SSDP_ADDR[1]))
            _loop = asyncio.get_running_loop()
            ret = await _loop.create_datagram_endpoint(lambda: self, sock=sock)
            self.transport, _ = ret
        except (socket.error, OSError):
            return
        self.running = True

    async def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        self.ad_timer.stop()
        if self.response_handle is not None:
            self.response_handle.cancel()
            self.response_handle = None
        if self.transport.is_closing():
            logging.info("Transport already closing")
            return
        for notification in self._build_notifications("ssdp:byebye"):
            self.transport.sendto(notification, SSDP_ADDR)
        self.close_fut = self.server.get_event_loop().create_future()
        self.transport.close()
        try:
            await asyncio.wait_for(self.close_fut, 2.)
        except asyncio.TimeoutError:
            pass
        self.close_fut = None

    def register_service(
        self, name: str, host_name_or_ip: str, port: int
    ) -> None:
        if len(name) > 64:
            name = name[:64]
        self.name = name
        app: MoonrakerApp = self.server.lookup_component("application")
        self.base_url = f"http://{host_name_or_ip}:{port}{app.route_prefix}"
        self.response_headers = [
            f"USN: uuid:{self.unique_id}::upnp:rootdevice",
            f"LOCATION: {self.base_url}/server/zeroconf/ssdp",
            "ST: upnp:rootdevice",
            "EXT:",
            f"SERVER: {SSDP_SERVER_ID}",
            f"CACHE-CONTROL: max-age={SSDP_MAX_AGE}",
            f"BOOTID.UPNP.ORG: {self.boot_id}",
            f"CONFIGID.UPNP.ORG: {self.config_id}",
        ]
        self.registered = True
        advertisements = self._build_notifications("ssdp:alive")
        if self.running:
            for ad in advertisements:
                self.transport.sendto(ad, SSDP_ADDR)
        self.advertisements = cycle(advertisements)
        self.ad_timer.start()

    async def _handle_xml_request(self, web_request: WebRequest) -> str:
        if not self.registered:
            raise self.server.error("Moonraker SSDP Device not registered", 404)
        app_args = self.server.get_app_args()
        return SSDP_DEVICE_XML.format(
            device_type=SSDP_DEVICE_TYPE,
            config_id=str(self.config_id),
            friendly_name=self.name,
            model_number=app_args["software_version"],
            serial_number=self.unique_id.hex,
            device_uuid=str(self.unique_id),
            presentation_url=self.base_url
        )

    def _advertise_presence(self, eventtime: float) -> float:
        if self.running and self.registered:
            cur_ad = next(self.advertisements)
            self.transport.sendto(cur_ad, SSDP_ADDR)
        delay = random.uniform(SSDP_MAX_AGE / 6., SSDP_MAX_AGE / 3.)
        return eventtime + delay

    def connection_made(
        self, transport: asyncio.transports.BaseTransport
    ) -> None:
        logging.debug("SSDP Server Connected")

    def connection_lost(self, exc: Exception | None) -> None:
        logging.debug("SSDP Server Disconnected")
        if self.close_fut is not None:
            self.close_fut.set_result(None)

    def pause_writing(self) -> None:
        logging.debug("SSDP Pause Writing Requested")

    def resume_writing(self) -> None:
        logging.debug("SSDP Resume Writing Requested")

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        if not self.registered:
            return
        try:
            parts = data.decode().split("\r\n\r\n", maxsplit=1)
            header = parts[0]
        except ValueError:
            logging.exception("Data Decode Error")
            return
        hlines = header.splitlines()
        ssdp_command = hlines[0].strip()
        headers = {}
        for line in hlines[1:]:
            parts = line.strip().split(":", maxsplit=1)
            if len(parts) < 2:
                continue
            headers[parts[0].upper()] = parts[1].strip()
        if (
            ssdp_command != "M-SEARCH * HTTP/1.1" or
            headers.get("MAN") != '"ssdp:discover"'
        ):
            # Not a discovery request
            return
        if headers.get("ST") not in ["upnp:rootdevice", "ssdp:all"]:
            # Service Type doesn't apply
            return
        if self.response_handle is not None:
            # response in progress
            return
        if "MX" in headers:
            delay_time = random.uniform(0, float(headers["MX"]))
            eventloop = self.server.get_event_loop()
            self.response_handle = eventloop.delay_callback(
                delay_time, self._respond_to_discovery, addr
            )
        else:
            self._respond_to_discovery(addr)

    def _respond_to_discovery(self, addr: tuple[str | Any, int]) -> None:
        if not self.running:
            return
        self.response_handle = None
        response: List[str] = ["HTTP/1.1 200 OK"]
        response.extend(self.response_headers)
        response.append(f"DATE: {formatdate(usegmt=True)}")
        response.extend(["", ""])
        self.transport.sendto("\r\n".join(response).encode(), addr)

    def _build_notifications(self, nts: str) -> List[bytes]:
        notifications: List[bytes] = []
        notify_types = [
            ("upnp:rootdevice", f"uuid:{self.unique_id}::upnp:rootdevice"),
            (f"uuid:{self.unique_id}", f"uuid:{self.unique_id}"),
            (SSDP_DEVICE_TYPE, f"uuid:{self.unique_id}::{SSDP_DEVICE_TYPE}")
        ]
        for (nt, usn) in notify_types:
            notifications.append(
                "\r\n".join([
                    "NOTIFY * HTTP/1.1",
                    f"HOST: {SSDP_ADDR[0]}:{SSDP_ADDR[1]}",
                    f"NTS: {nts}",
                    f"NT: {nt}",
                    f"USN: {usn}",
                    f"LOCATION: {self.base_url}/server/zeroconf/ssdp",
                    "EXT:",
                    f"SERVER: {SSDP_SERVER_ID}",
                    f"CACHE-CONTROL: max-age={SSDP_MAX_AGE}",
                    f"BOOTID.UPNP.ORG: {self.boot_id}",
                    f"CONFIGID.UPNP.ORG: {self.config_id}",
                    "",
                    ""
                ]).encode()
            )
        return notifications

    def error_received(self, exc: Exception) -> None:
        logging.info(f"SSDP Server Error: {exc}")


def load_component(config: ConfigHelper) -> ZeroconfRegistrar:
    return ZeroconfRegistrar(config)
