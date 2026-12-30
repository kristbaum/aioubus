include $(TOPDIR)/rules.mk

PKG_NAME:=rpcd-acl-aioubus
PKG_VERSION:=0.3.0
PKG_RELEASE:=1

PKG_MAINTAINER:=kristbaum
PKG_LICENSE:=GPL-3.0-or-later

include $(INCLUDE_DIR)/package.mk

define Package/rpcd-acl-aioubus
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=Read-only rpcd ACL and login for aioubus (Home Assistant)
  URL:=https://github.com/kristbaum/aioubus
  DEPENDS:=+rpcd +rpcd-mod-file +rpcd-mod-iwinfo +rpcd-mod-luci +arp-scan
  USERID:=hass=10001:hass=10001
  PKGARCH:=all
endef

define Package/rpcd-acl-aioubus/description
  Installs the rpcd ACL group "aioubus", which grants read-only access to
  what aioubus and Home Assistant's OpenWrt (ubus) integration use for
  presence detection, and nothing else. Creates the system user "hass"
  (no shell, no password) and an rpcd login for it that checks the
  password in /etc/shadow. Set the password with "passwd hass".
  Pulls in rpcd-mod-luci (host hints, DHCP leases, LAN devices) and
  arp-scan, so that every client on the LAN is detected, wired ones and
  those on bridged access points included, not only this device's own
  Wi-Fi clients. The group runs arp-scan and ping6 only through wrappers
  that accept the arguments aioubus uses.
endef

define Build/Compile
endef

define Package/rpcd-acl-aioubus/install
	$(INSTALL_DIR) $(1)/usr/share/rpcd/acl.d
	$(INSTALL_DATA) ./files/aioubus.json $(1)/usr/share/rpcd/acl.d/aioubus.json
	$(INSTALL_DIR) $(1)/usr/libexec
	$(INSTALL_BIN) ./files/aioubus-arp-scan $(1)/usr/libexec/aioubus-arp-scan
	$(INSTALL_BIN) ./files/aioubus-ping6 $(1)/usr/libexec/aioubus-ping6
	$(INSTALL_DIR) $(1)/etc/uci-defaults
	$(INSTALL_BIN) ./files/rpcd-acl-aioubus.defaults $(1)/etc/uci-defaults/90-rpcd-acl-aioubus
endef

define Package/rpcd-acl-aioubus/postinst
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || /etc/init.d/rpcd reload
exit 0
endef

define Package/rpcd-acl-aioubus/postrm
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || /etc/init.d/rpcd reload
exit 0
endef

$(eval $(call BuildPackage,rpcd-acl-aioubus))
