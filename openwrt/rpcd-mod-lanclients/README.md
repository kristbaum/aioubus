# rpcd-mod-lanclients (experimental)

An rpcd plugin in ucode that answers "which clients are on the LAN right
now?" with one read-only ubus call. It is a possible replacement for
`rpcd-acl-aioubus`, as suggested in the review of
[openwrt/packages#32083](https://github.com/openwrt/packages/pull/32083).
aioubus doesn't use it yet, and the output format may change.

```console
# ubus call lanclients list
{ "clients": { "dc:a6:32:a1:00:03": {
    "ipv4": [ "192.168.77.140" ], "ipv6": [ "fe80::dea6:32ff:fea1:3" ],
    "device": "br-lan", "interface": "lan", "hostname": "raspberrypi" } } }
```

Clients of the router's own APs also have `wifi`, the AP interface.
`{"probe": false}` only reads what the router already knows, without probing.

Limits:

- A device that leaves stays `REACHABLE` in the kernel for up to about
  45 seconds, and is listed for that long.
- A call takes about 1.5 seconds (1.8 on a slow router) while a known device
  doesn't answer.
- Only devices with a neighbour entry, a DHCPv4 lease or a static lease are
  probed. A silent device the router has never heard from isn't found.

## Test in the lab

```bash
./real_test/lab.sh up
./real_test/lab.sh fakes up all
uv run python real_test/lanclients_test.py            # about 2 minutes, uses sudo
uv run python real_test/lanclients_test.py --no-sudo  # without devices that leave
```

It installs the plugin and a throwaway login on the lab router and removes
both at the end.

## Try it on a router

```bash
R=root@192.168.1.1
ssh $R 'apk update && apk add rpcd-mod-ucode ucode-mod-fs ucode-mod-rtnl ucode-mod-ubus ucode-mod-uci ucode-mod-uloop'
scp -O openwrt/rpcd-mod-lanclients/files/lanclients $R:/usr/share/rpcd/ucode/
scp -O openwrt/rpcd-mod-lanclients/files/lanclients.json $R:/usr/share/rpcd/acl.d/
ssh $R '/etc/init.d/rpcd reload; sleep 2; time ubus call lanclients list; logread | grep -i ucode'
```

Remove it again:

```bash
ssh $R 'rm /usr/share/rpcd/ucode/lanclients /usr/share/rpcd/acl.d/lanclients.json; /etc/init.d/rpcd reload'
```
