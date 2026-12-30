"""A fake router that answers each ubus call by object and procedure.

Used through the ``router`` fixture in ``conftest.py``: concurrent requests
(``get_presence()`` runs its discovery calls in parallel) get the right
answer whatever order they arrive in.
"""

from typing import Any

from conftest import body, derived, login_body

HWSIM = "openwrt-25.12.5-hwsim"
WIFI_MAC = "02:5a:3c:b2:00:02"
ANNA = "02:42:c0:a8:4d:11"
NOHOST = "02:42:c0:a8:4d:12"
PI = "b8:27:eb:12:ab:cd"
ARP_SCAN = "/usr/libexec/aioubus-arp-scan"
"""The wrapper the default fake router has; ``/usr/bin/arp-scan`` is denied."""
ARP_SCAN_BINARY = "/usr/bin/arp-scan"
PING = "/usr/libexec/aioubus-ping6"

type Key = tuple[str, ...]


class Router:
    """Answers each request by object/procedure, so concurrent calls work."""

    def __init__(self) -> None:
        self.replies: dict[Key, str] = {
            ("session", "login"): login_body(),
            ("luci-rpc", "getWirelessDevices"): body("luci_getWirelessDevices", HWSIM),
            ("luci-rpc", "getNetworkDevices"): body("luci_getNetworkDevices"),
            ("luci-rpc", "getHostHints"): body("luci_getHostHints"),
            ("luci-rpc", "getDHCPLeases"): body("luci_getDHCPLeases_family4"),
            ("luci-rpc", "getBoardJSON"): body("luci_getBoardJSON"),
            ("uci", "get", "network"): derived("uci_get_network_interface"),
            ("uci", "get", "firewall"): derived("uci_get_firewall_zone"),
            ("iwinfo", "assoclist", "phy0-ap0"): derived("iwinfo_assoclist"),
            ("file", "exec", "/sbin/ip"): derived("file_exec_ip_neigh"),
            ("file", "exec", "/sbin/ip", "-6"): derived("file_exec_no_output"),
            ("file", "exec", PING): derived("file_exec_no_output"),
            ("file", "exec", ARP_SCAN): derived("file_exec_arp_scan"),
            ("file", "exec", ARP_SCAN_BINARY): derived("file_exec_denied"),
            ("list",): body("list_all", HWSIM),
            ("hostapd.phy0-ap0", "get_clients"): body("hostapd_get_clients_phy0-ap0", HWSIM),
        }
        self.calls: list[tuple[Key, dict[str, Any]]] = []

    def __call__(self, request: Any) -> str:
        if request["method"] == "list":
            return self.replies[("list",)]
        _sid, obj, proc, args = request["params"]
        key: Key = (obj, proc)
        if obj == "uci":
            key = (obj, proc, args["config"])
        elif obj == "iwinfo":
            key = (obj, proc, args["device"])
        elif obj == "file":
            key = (obj, proc, args.get("command") or args["path"])
            if args.get("params", [])[:1] == ["-6"]:
                key = (*key, "-6")
        self.calls.append((key, args))
        return self.replies[key]

    def no_arp_scan(self) -> None:
        """Neither the wrapper nor arp-scan is installed (status 4 for both)."""
        self.replies["file", "exec", ARP_SCAN] = derived("file_exec_not_installed")
        self.replies["file", "exec", ARP_SCAN_BINARY] = derived("file_exec_not_installed")

    def args_for(self, *key: str) -> list[dict[str, Any]]:
        return [args for k, args in self.calls if k == key]
