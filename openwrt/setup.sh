# Copy-paste setup for a read-only "hass" login on OpenWrt 25.12 (ash/busybox).
# Paste into an SSH session as root, then run `passwd hass` on its own.
# Idempotent; extends a login from the old Home Assistant docs instead of
# adding a second one. Does not touch root. Tested in real_test/ on 25.12.7.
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
				"luci-rpc": [ "getHostHints", "getDHCPLeases", "getWirelessDevices", "getNetworkDevices", "getBoardJSON" ],
				"iwinfo": [ "assoclist" ],
				"hostapd.*": [ "get_clients" ],
				"dhcp": [ "ipv4leases" ],
				"system": [ "board" ],
				"uci": [ "get" ],
				"file": [ "read", "exec" ]
			},
			"uci": [ "dhcp", "wireless", "firewall" ],
			"file": {
				"/tmp/dhcp.leases": [ "read" ],
				"/usr/bin/arp-scan": [ "exec" ],
				"/sbin/ip -4 neigh show": [ "exec" ]
			}
		}
	}
}
ACL
grep -qxF /usr/share/rpcd/acl.d/aioubus.json /etc/sysupgrade.conf ||
  echo /usr/share/rpcd/acl.d/aioubus.json >> /etc/sysupgrade.conf
s=$(uci -q show rpcd | sed -n "s/^rpcd\.\([^.]*\)\.username='hass'$/\1/p" | head -n 1)
[ -n "$s" ] || { s=aioubus; uci set rpcd."$s"=login; uci set rpcd."$s".username=hass; uci set rpcd."$s".password='$p$hass'; }
uci -q get rpcd."$s".read | grep -qw aioubus || uci add_list rpcd."$s".read=aioubus
uci commit rpcd && /etc/init.d/rpcd reload
