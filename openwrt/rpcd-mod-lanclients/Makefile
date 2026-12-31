include $(TOPDIR)/rules.mk

PKG_NAME:=rpcd-mod-lanclients
PKG_VERSION:=0.1.0
PKG_RELEASE:=1

PKG_MAINTAINER:=Max Kristen <max@kristenonline.de>
PKG_LICENSE:=GPL-3.0-or-later
PKG_LICENSE_FILES:=

include $(INCLUDE_DIR)/package.mk

define Package/rpcd-mod-lanclients
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=rpcd plugin that lists the clients on the LAN
  URL:=https://github.com/kristbaum/aioubus
  DEPENDS:=+rpcd +rpcd-mod-ucode +ucode-mod-fs +ucode-mod-rtnl \
	+ucode-mod-ubus +ucode-mod-uci +ucode-mod-uloop
  PKGARCH:=all
endef

define Package/rpcd-mod-lanclients/description
  Adds the ubus method "lanclients list", which returns the clients that are
  on the LAN right now with their addresses, names and AP interface, and the
  rpcd ACL group "lanclients", which allows only that call.
endef

define Build/Compile
endef

define Package/rpcd-mod-lanclients/install
	$(INSTALL_DIR) $(1)/usr/share/rpcd/ucode
	$(INSTALL_DATA) ./files/lanclients $(1)/usr/share/rpcd/ucode/lanclients
	$(INSTALL_DIR) $(1)/usr/share/rpcd/acl.d
	$(INSTALL_DATA) ./files/lanclients.json $(1)/usr/share/rpcd/acl.d/lanclients.json
endef

define Package/rpcd-mod-lanclients/postinst
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || /etc/init.d/rpcd reload
exit 0
endef

define Package/rpcd-mod-lanclients/postrm
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || /etc/init.d/rpcd reload
exit 0
endef

$(eval $(call BuildPackage,rpcd-mod-lanclients))
