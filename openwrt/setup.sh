# Copy-paste setup for a read-only "hass" login on OpenWrt 25.12 (ash/busybox).
# Paste into an SSH session as root, then run `passwd hass` on its own.
# Idempotent; extends a login from the old Home Assistant docs instead of
# adding a second one. Does not touch root.
apk update && apk add rpcd-mod-file rpcd-mod-iwinfo rpcd-mod-luci uhttpd-mod-ubus arp-scan
grep -q '^hass:' /etc/passwd || {
  echo 'hass:x:10001:10001:hass:/var/run/hass:/bin/false' >> /etc/passwd
  echo 'hass:x:0:0:99999:7:::' >> /etc/shadow
  echo 'hass:x:10001:' >> /etc/group
}
cat > /usr/share/rpcd/acl.d/aioubus.json <<'ACL'
{
	"aioubus": {
		"description": "Read-only access for aioubus / Home Assistant",
		"read": {
			"ubus": {
				"luci-rpc": [ "getHostHints", "getDHCPLeases", "getNetworkDevices", "getBoardJSON" ],
				"iwinfo": [ "assoclist" ],
				"hostapd.*": [ "get_clients" ],
				"dhcp": [ "ipv4leases" ],
				"system": [ "board" ],
				"uci": [ "get" ],
				"file": [ "read", "exec" ]
			},
			"uci": [ "dhcp", "firewall" ],
			"file": {
				"/tmp/dhcp.leases": [ "read" ],
				"/usr/libexec/aioubus-arp-scan": [ "exec" ],
				"/sbin/ip -4 neigh show": [ "exec" ],
				"/sbin/ip -6 neigh show": [ "exec" ]
			}
		}
	}
}
ACL
cat > /usr/libexec/aioubus-arp-scan <<'WRAPPER'
#!/bin/sh
# arp-scan for the rpcd ACL group "aioubus", which may run this script but
# not arp-scan itself: arp-scan options such as -W write files as root.
# Accepts only what aioubus sends: "--version", or
# "-I <interface> -q -x --retry=<0-10> <IPv4 address>...".

refuse() {
	echo "aioubus-arp-scan: $1" >&2
	exit 2
}

ipv4() {
	rest="$1."
	n=0
	while [ -n "$rest" ]; do
		case "${rest%%.*}" in
			[0-9] | [1-9][0-9] | 1[0-9][0-9] | 2[0-4][0-9] | 25[0-5]) ;;
			*) return 1 ;;
		esac
		rest="${rest#*.}"
		n=$((n + 1))
	done
	[ "$n" -eq 4 ]
}

[ -x /usr/bin/arp-scan ] || {
	echo "aioubus-arp-scan: /usr/bin/arp-scan is not installed" >&2
	exit 127
}

if [ "$#" -eq 1 ] && [ "$1" = --version ]; then
	exec /usr/bin/arp-scan --version
fi

[ "$#" -ge 6 ] && [ "$1" = -I ] && [ "$3" = -q ] && [ "$4" = -x ] ||
	refuse "unsupported arguments"
iface="$2"
case "$iface" in
	[A-Za-z0-9_]*) ;;
	*) refuse "invalid interface" ;;
esac
case "$iface" in
	*[!A-Za-z0-9_.:@-]*) refuse "invalid interface" ;;
esac
[ "${#iface}" -le 15 ] || refuse "invalid interface"
case "$5" in
	--retry=[0-9] | --retry=10) retry="${5#--retry=}" ;;
	*) refuse "invalid retry" ;;
esac
shift 5
for ip in "$@"; do
	ipv4 "$ip" || refuse "invalid address"
done

exec /usr/bin/arp-scan -I "$iface" -q -x "--retry=$retry" "$@"
WRAPPER
chmod 755 /usr/libexec/aioubus-arp-scan
for f in /usr/share/rpcd/acl.d/aioubus.json /usr/libexec/aioubus-arp-scan; do
  grep -qxF "$f" /etc/sysupgrade.conf || echo "$f" >> /etc/sysupgrade.conf
done
s=$(uci -q show rpcd | sed -n "s/^rpcd\.\([^.]*\)\.username='hass'$/\1/p" | head -n 1)
[ -n "$s" ] || { s=aioubus; uci set rpcd."$s"=login; uci set rpcd."$s".username=hass; uci set rpcd."$s".password='$p$hass'; }
uci -q get rpcd."$s".read | grep -qw aioubus || uci add_list rpcd."$s".read=aioubus
uci commit rpcd && /etc/init.d/rpcd reload
