"""Wi-Fi: hostapd clients, radios and iwinfo stations."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Self

from aioubus._parse import (
    as_list,
    as_object,
    opt_bool,
    opt_int,
    opt_str,
    parse_mac,
)

from ._base import _EMPTY, _frozen, _payload


@dataclass(frozen=True, slots=True)
class HostapdClient:
    """One station from ``hostapd.<iface> get_clients``.

    Field set derived from hostapd's ``ubus.c`` in openwrt/openwrt; driver
    statistics (``signal``, byte/packet counters, rates) are only present
    when the driver reports them. For 802.1X wired objects only
    ``authorized`` is reported. Verified against hostapd on a virtual
    (``mac80211_hwsim``) 2.4 GHz radio; not against real Wi-Fi hardware.
    """

    mac: str
    authorized: bool
    authenticated: bool | None = None
    associated: bool | None = None
    preauth: bool | None = None
    wds: bool | None = None
    wmm: bool | None = None
    ht: bool | None = None
    vht: bool | None = None
    he: bool | None = None
    wps: bool | None = None
    mfp: bool | None = None
    aid: int | None = None
    signal: int | None = None
    """Signal strength in dBm."""
    rx_bytes: int | None = None
    tx_bytes: int | None = None
    rx_packets: int | None = None
    tx_packets: int | None = None
    rx_rate: int | None = None
    """Current receive rate in kbit/s."""
    tx_rate: int | None = None
    """Current transmit rate in kbit/s."""
    raw: Mapping[str, Any] = field(default=_EMPTY, repr=False, compare=False)

    @classmethod
    def from_json(cls, mac: str, data: object) -> Self:
        where = f"get_clients.clients[{mac}]"
        obj = as_object(data, where)

        def pair(key: str) -> tuple[int | None, int | None]:
            sub = obj.get(key)
            if sub is None:
                return None, None
            sub_obj = as_object(sub, f"{where}.{key}")
            return opt_int(sub_obj, "rx", where), opt_int(sub_obj, "tx", where)

        rx_bytes, tx_bytes = pair("bytes")
        rx_packets, tx_packets = pair("packets")
        rx_rate, tx_rate = pair("rate")
        return cls(
            mac=parse_mac(mac, where),
            authorized=opt_bool(obj, "authorized", where) or False,
            authenticated=opt_bool(obj, "auth", where),
            associated=opt_bool(obj, "assoc", where),
            preauth=opt_bool(obj, "preauth", where),
            wds=opt_bool(obj, "wds", where),
            wmm=opt_bool(obj, "wmm", where),
            ht=opt_bool(obj, "ht", where),
            vht=opt_bool(obj, "vht", where),
            he=opt_bool(obj, "he", where),
            wps=opt_bool(obj, "wps", where),
            mfp=opt_bool(obj, "mfp", where),
            aid=opt_int(obj, "aid", where),
            signal=opt_int(obj, "signal", where),
            rx_bytes=rx_bytes,
            tx_bytes=tx_bytes,
            rx_packets=rx_packets,
            tx_packets=tx_packets,
            rx_rate=rx_rate,
            tx_rate=tx_rate,
            raw=_frozen(obj),
        )


@dataclass(frozen=True, slots=True)
class HostapdClients:
    """Result of ``hostapd.<iface> get_clients``."""

    interface: str
    frequency: int | None
    """Operating frequency in MHz; absent for wired 802.1X objects."""
    clients: Mapping[str, HostapdClient]
    """Stations keyed by normalized MAC."""

    @classmethod
    def from_json(cls, interface: str, payload: object) -> Self:
        payload = _payload(payload, f"hostapd.{interface}")
        clients = as_object(payload.get("clients", {}), f"hostapd.{interface}.clients")
        parsed = (HostapdClient.from_json(mac, data) for mac, data in clients.items())
        return cls(
            interface=interface,
            frequency=opt_int(payload, "freq", f"hostapd.{interface}"),
            clients=MappingProxyType({client.mac: client for client in parsed}),
        )


@dataclass(frozen=True, slots=True)
class WirelessInterface:
    """An interface of a radio in ``luci-rpc getWirelessDevices``.

    Shape derived from netifd's ``network.wireless status`` plus the
    ``iwinfo`` table added by rpcd-mod-luci. Verified on virtual
    (``mac80211_hwsim``) radios with AP and station interfaces.
    """

    section: str | None
    ifname: str | None
    ssid: str | None
    mode: str | None
    raw: Mapping[str, Any] = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class WirelessRadio:
    """One radio of ``luci-rpc getWirelessDevices``."""

    name: str
    up: bool | None
    pending: bool | None
    disabled: bool | None
    interfaces: tuple[WirelessInterface, ...]
    raw: Mapping[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_json(cls, name: str, data: object) -> Self:
        where = f"getWirelessDevices[{name}]"
        obj = as_object(data, where)
        interfaces = []
        for i, item in enumerate(as_list(obj.get("interfaces", []), f"{where}.interfaces")):
            iwhere = f"{where}.interfaces[{i}]"
            iface = as_object(item, iwhere)
            config = as_object(iface.get("config", {}), f"{iwhere}.config")
            iwinfo = as_object(iface.get("iwinfo", {}), f"{iwhere}.iwinfo")
            interfaces.append(
                WirelessInterface(
                    section=opt_str(iface, "section", iwhere),
                    ifname=opt_str(iface, "ifname", iwhere),
                    ssid=opt_str(iwinfo, "ssid", iwhere) or opt_str(config, "ssid", iwhere),
                    mode=opt_str(iwinfo, "mode", iwhere) or opt_str(config, "mode", iwhere),
                    raw=_frozen(iface),
                )
            )
        return cls(
            name=name,
            up=opt_bool(obj, "up", where),
            pending=opt_bool(obj, "pending", where),
            disabled=opt_bool(obj, "disabled", where),
            interfaces=tuple(interfaces),
            raw=_frozen(obj),
        )


@dataclass(frozen=True, slots=True)
class WifiStation:
    """One station from rpcd's ``iwinfo assoclist``.

    Field set derived from ``iwinfo.c`` in openwrt/rpcd. Byte, packet and
    rate counters come from the driver and may be absent; rates are in
    kbit/s. Everything else (``thr``, MCS, ``mesh *``, …) is in ``raw``.
    """

    mac: str
    authorized: bool
    authenticated: bool | None = None
    inactive_ms: int | None = None
    """Milliseconds since the station was last active."""
    connected_time: int | None = None
    """Seconds since the station associated with this BSS."""
    signal: int | None = None
    """Signal strength in dBm."""
    signal_avg: int | None = None
    noise: int | None = None
    rx_bytes: int | None = None
    tx_bytes: int | None = None
    rx_packets: int | None = None
    tx_packets: int | None = None
    rx_rate: int | None = None
    """Receive rate in kbit/s."""
    tx_rate: int | None = None
    """Transmit rate in kbit/s."""
    raw: Mapping[str, Any] = field(default=_EMPTY, repr=False, compare=False)

    @classmethod
    def from_json(cls, data: object, where: str) -> Self:
        obj = as_object(data, where)

        def sub(key: str) -> tuple[int | None, int | None, int | None]:
            value = obj.get(key)
            if value is None:
                return None, None, None
            sub_obj = as_object(value, f"{where}.{key}")
            swhere = f"{where}.{key}"
            return (
                opt_int(sub_obj, "bytes", swhere),
                opt_int(sub_obj, "packets", swhere),
                opt_int(sub_obj, "rate", swhere),
            )

        rx_bytes, rx_packets, rx_rate = sub("rx")
        tx_bytes, tx_packets, tx_rate = sub("tx")
        return cls(
            mac=parse_mac(obj.get("mac"), where),
            authorized=opt_bool(obj, "authorized", where) or False,
            authenticated=opt_bool(obj, "authenticated", where),
            inactive_ms=opt_int(obj, "inactive", where),
            connected_time=opt_int(obj, "connected_time", where),
            signal=opt_int(obj, "signal", where),
            signal_avg=opt_int(obj, "signal_avg", where),
            noise=opt_int(obj, "noise", where),
            rx_bytes=rx_bytes,
            tx_bytes=tx_bytes,
            rx_packets=rx_packets,
            tx_packets=tx_packets,
            rx_rate=rx_rate,
            tx_rate=tx_rate,
            raw=_frozen(obj),
        )


def parse_iwinfo_assoclist(payload: object, device: str) -> tuple[WifiStation, ...]:
    """Parse ``iwinfo assoclist`` (``{"results": [station, ...]}``)."""
    where = f"iwinfo.assoclist({device})"
    results = as_list(_payload(payload, where).get("results", []), f"{where}.results")
    return tuple(
        WifiStation.from_json(item, f"{where}.results[{i}]") for i, item in enumerate(results)
    )
