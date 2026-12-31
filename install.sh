#!/usr/bin/env bash
# Install telegraf + the strata scraper and wire them together.
#
#   sudo bash install.sh
#
# Env overrides:
#   INFLUX_URL          InfluxDB v1 URL   (default http://10.0.0.21:8086)
#   INFLUX_DB           database name     (default strata)
#   TELEGRAF_VERSION    telegraf release  (default 1.41.0)
set -euo pipefail

INFLUX_URL="${INFLUX_URL:-http://10.0.0.21:8086}"
INFLUX_DB="${INFLUX_DB:-strata}"
TELEGRAF_VERSION="${TELEGRAF_VERSION:-1.41.0}"

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_DST="/usr/local/bin/strata-scraper.py"
CONF_DST="/etc/telegraf/telegraf.conf"
UNIT_DST="/etc/systemd/system/telegraf.service"

echo "==> 1/5 telegraf"
if command -v telegraf >/dev/null 2>&1; then
    echo "    already installed: $(command -v telegraf)"
else
    case "$(uname -m)" in
        x86_64)  ARCH=amd64 ;;
        aarch64) ARCH=arm64 ;;
        *)       ARCH="$(uname -m)" ;;
    esac
    URL="https://dl.influxdata.com/telegraf/releases/telegraf-${TELEGRAF_VERSION}_linux_${ARCH}.tar.gz"
    echo "    downloading $URL"
    TMP="$(mktemp -d)"
    trap 'rm -rf "$TMP"' EXIT
    curl -fSL --retry 3 "$URL" | tar -xz -C "$TMP"
    install -Dm755 "$TMP"/telegraf-*/usr/bin/telegraf /usr/local/bin/telegraf
    rm -rf "$TMP"
    trap - EXIT
    # dedicated unprivileged user
    if ! id -u telegraf >/dev/null 2>&1; then
        useradd -r -s /usr/bin/nologin telegraf
    fi
    # systemd unit (only if the distro package did not ship one)
    if [ ! -f /usr/lib/systemd/system/telegraf.service ]; then
        cat > "$UNIT_DST" <<'EOF'
[Unit]
Description=Telegraf (strata metrics)
After=network-online.target
Wants=network-online.target

[Service]
User=telegraf
ExecStart=/usr/local/bin/telegraf --config /etc/telegraf/telegraf.conf
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
        systemctl daemon-reload
    fi
fi

echo "==> 2/5 scraper -> $SCRIPT_DST"
install -m 0755 "$SRC_DIR/strata-scraper.py" "$SCRIPT_DST"

echo "==> 3/5 config -> $CONF_DST"
mkdir -p /etc/telegraf
if [ -f "$CONF_DST" ] && ! cmp -s "$CONF_DST" "$SRC_DIR/telegraf.conf"; then
    cp -a "$CONF_DST" "$CONF_DST.bak.$(date +%Y%m%d%H%M%S)"
    echo "    previous config backed up"
fi
install -m 0644 "$SRC_DIR/telegraf.conf" "$CONF_DST"

echo "==> 4/5 InfluxDB database '$INFLUX_DB' @ $INFLUX_URL"
if curl -sS -m 5 -X POST "$INFLUX_URL/query" \
        --data-urlencode "q=CREATE DATABASE \"$INFLUX_DB\"" >/dev/null 2>&1; then
    echo "    ok (or already existed)"
else
    echo "    WARNING: could not reach $INFLUX_URL — create the database manually:"
    echo "    curl -X POST '$INFLUX_URL/query' --data-urlencode 'q=CREATE DATABASE \"$INFLUX_DB\"'"
fi

echo "==> 5/5 service"
systemctl enable --now telegraf
sleep 2
if systemctl is-active --quiet telegraf; then
    echo "    telegraf is running"
else
    echo "    telegraf failed to start — check: journalctl -u telegraf -n 20"
    exit 1
fi

echo
echo "==> smoke test: one scraper run"
"$SCRIPT_DST" | head -4 || true

echo
echo "Done. Watch data land with:"
echo "  curl -sG '$INFLUX_URL/query' --data-urlencode 'db=$INFLUX_DB' \\"
echo "       --data-urlencode 'q=SELECT last(gpu_util), last(tok_s) FROM strata'"