#!/bin/sh
# gluetun hook: the forwarded port is gone. Reset the client so the next
# pf-up is not ignored (qBittorrent does not re-open on its own after a drop).
set -u
wget -qO- --retry-connrefused --tries=3 --post-data \
  "json={\"listen_port\":0,\"random_port\":false}" \
  http://127.0.0.1:8090/api/v2/app/setPreferences >/dev/null 2>&1
echo "pf-down: qBittorrent listen_port cleared"
