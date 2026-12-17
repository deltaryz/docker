#!/bin/sh
# gluetun hook: ProtonVPN's NAT-PMP port was (re)established.
# $1 is the forwarded port gluetun resolved from {{PORT}}.
# Tell qBittorrent (WebUI on 8090, same netns) to listen on it, on tun0,
# with the things that would fight a forwarded port switched off.
# Needs qBittorrent's "Bypass authentication for clients on localhost".
set -u
PORT="$1"
wget -qO- --retry-connrefused --tries=3 --post-data \
  "json={\"listen_port\":${PORT},\"current_network_interface\":\"tun0\",\"random_port\":false,\"upnp\":false,\"natpmp\":false,\"lsd\":false}" \
  http://127.0.0.1:8090/api/v2/app/setPreferences >/dev/null 2>&1
echo "pf-up: qBittorrent listen_port=$PORT"
