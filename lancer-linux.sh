#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.navigateurs"
admin=()
if (( EUID != 0 )); then
    admin=(sudo)
fi

if [[ "${1:-}" == "--installer" ]]; then
    shift
    "${admin[@]}" apt-get update
    "${admin[@]}" apt-get install -y python3 python3-venv xvfb xauth tesseract-ocr tesseract-ocr-eng
    python3 -m venv .venv
    .venv/bin/python -m pip install playwright==1.65.2
    "${admin[@]}" .venv/bin/python -m playwright install-deps chromium
    .venv/bin/python -m playwright install chromium --no-shell
fi

if [[ ! -x .venv/bin/python ]]; then
    printf '%s\n' 'Pour le premier lancement : bash lancer-linux.sh --installer' >&2
    exit 1
fi

if [[ "${1:-}" == "--service" ]]; then
    unit=$(systemd-escape --path --template=veille-lbc@.service "$PWD")
    # Le service effectuera lui-même le premier passage sur les recherches.
    .venv/bin/python -B veille.py --verifier-config
    "${admin[@]}" tee "/etc/systemd/system/$unit" >/dev/null <<UNIT
[Unit]
Description=Veille cartes graphiques Leboncoin
After=network-online.target
Wants=network-online.target

[Service]
User=$(id -u)
WorkingDirectory=%f
ExecStart=/bin/bash lancer-linux.sh
EnvironmentFile=-%f/.veille.env
Restart=on-failure
RestartPreventExitStatus=2
RestartSec=60

[Install]
WantedBy=multi-user.target
UNIT
    dashboard_unit=$(systemd-escape --path --template=veille-dashboard@.service "$PWD")
    "${admin[@]}" tee "/etc/systemd/system/$dashboard_unit" >/dev/null <<UNIT
[Unit]
Description=Tableau de bord des occasions GPU
After=network.target

[Service]
User=$(id -u)
WorkingDirectory=%f
ExecStart=/usr/bin/python3 -B dashboard.py --host 0.0.0.0
Environment=VEILLE_UNIT=veille-lbc@%i.service
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
    "${admin[@]}" systemctl daemon-reload
    "${admin[@]}" systemctl enable "$unit"
    "${admin[@]}" systemctl restart "$unit"
    "${admin[@]}" systemctl enable "$dashboard_unit"
    "${admin[@]}" systemctl restart "$dashboard_unit"
    for address in $(hostname -I); do
        if [[ "$address" != *:* ]]; then
            printf 'Tableau de bord : http://%s:8765\n' "$address"
        fi
    done
    printf 'Veille activée. Pour lire les alertes : journalctl -u "%s" -f\n' "$unit"
    exit 0
fi

exec xvfb-run -a .venv/bin/python -B veille.py "$@"
