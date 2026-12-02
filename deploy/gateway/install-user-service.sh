#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATEWAY_DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ensure-shared-gateway"
GATEWAY_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/ensure-shared-gateway"
USER_SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
NGINX_BIN="/www/server/nginx/sbin/nginx"

if [[ ! -x "$NGINX_BIN" ]]; then
    echo "[gateway] nginx binary not found: $NGINX_BIN" >&2
    exit 1
fi

mkdir -p \
    "$GATEWAY_DATA_DIR"/{client_body_temp,proxy_temp,fastcgi_temp,uwsgi_temp,scgi_temp,logs} \
    "$GATEWAY_CONFIG_DIR" \
    "$USER_SYSTEMD_DIR"

install -m 0644 "$SCRIPT_DIR/shared-http.conf" "$GATEWAY_CONFIG_DIR/nginx.conf"
install -m 0644 "$SCRIPT_DIR/proxy-api.conf" "$GATEWAY_CONFIG_DIR/proxy-api.conf"

sed -e "s#/home/ouyangzhuo/project/trna-database/deploy/gateway/proxy-api.conf#$GATEWAY_CONFIG_DIR/proxy-api.conf#g" \
    -i "$GATEWAY_CONFIG_DIR/nginx.conf"

sed \
    -e "s#__GATEWAY_DATA_DIR__#$GATEWAY_DATA_DIR#g" \
    -e "s#__GATEWAY_CONFIG__#$GATEWAY_CONFIG_DIR/nginx.conf#g" \
    -e "s#__NGINX_BIN__#$NGINX_BIN#g" \
    "$SCRIPT_DIR/../systemd/shared-http-gateway.user.service.template" \
    > "$USER_SYSTEMD_DIR/ensure-shared-gateway.service"

"$NGINX_BIN" -p "$GATEWAY_DATA_DIR" -c "$GATEWAY_CONFIG_DIR/nginx.conf" -t
systemctl --user daemon-reload
systemctl --user enable ensure-shared-gateway.service
systemctl --user restart ensure-shared-gateway.service
