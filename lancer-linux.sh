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
    instance=$(printf '%s' "$PWD" | sha256sum | cut -c1-16)
    helper="/usr/local/lib/veille-lbc-$instance"
    maintenance=$(systemd-escape --path --template=veille-admin@.service "$PWD")
    key_file="$HOME/.local/state/veille-lbc/$instance.key"
    if (( EUID != 0 )); then
        mkdir -p "$(dirname "$key_file")"
        if [[ ! -s "$key_file" ]]; then
            (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > "$key_file")
        fi
    fi
    "${admin[@]}" tee "/etc/systemd/system/$dashboard_unit" >/dev/null <<UNIT
[Unit]
Description=Tableau de bord des occasions GPU
After=network.target

[Service]
User=$(id -u)
WorkingDirectory=%f
ExecStart=/usr/bin/python3 -B dashboard.py --host 0.0.0.0
Environment=VEILLE_UNIT=veille-lbc@%i.service
Environment="VEILLE_ADMIN_HELPER=$helper/service_admin.py"
Environment="VEILLE_ADMIN_KEY=$key_file"
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
    if (( EUID != 0 )); then
        sudo install -d -m 0755 "$helper"
        sudo install -m 0644 service_admin.py "$helper/service_admin.py"
        sudo install -m 0644 "/etc/systemd/system/$unit" "/etc/systemd/system/$dashboard_unit" "$helper/"
        python3 -c 'import json,sys; print(json.dumps(dict(root=sys.argv[1],user=sys.argv[2],units=sys.argv[3:])))' \
            "$PWD" "$(id -un)" "$unit" "$dashboard_unit" "$maintenance" | sudo tee "$helper/instance.json" >/dev/null
        allowed=()
        for target in bot site; do
            for verb in start stop restart enable disable logs status; do allowed+=("$verb-$target"); done
        done
        for job in update repair reinstall diagnostic once; do
            allowed+=("$job" "logs-$job")
            job_unit=${maintenance/@/-$job@}
            if [[ "$job" == diagnostic || "$job" == once ]]; then
                job_dir=%f
                flag=--diagnostic
                if [[ "$job" == once ]]; then flag=--une-fois; fi
                service_lines=$(printf 'User=%s\nEnvironmentFile=-%%f/.veille.env\nExecStart=/bin/bash lancer-linux.sh %s' "$(id -u)" "$flag")
            else
                job_dir=/
                service_lines="ExecStart=/usr/bin/flock -w 1 /run/veille-$instance.lock /usr/bin/python3 -I $helper/service_admin.py work-$job"
            fi
            sudo tee "/etc/systemd/system/$job_unit" >/dev/null <<UNIT
[Unit]
Description=Veille GPU - $job
[Service]
Type=oneshot
WorkingDirectory=$job_dir
$service_lines
UNIT
        done
        rules=$(mktemp)
        for action in "${allowed[@]}"; do
            printf '%s ALL=(root) NOPASSWD: /usr/bin/python3 -I %s/service_admin.py %s\n' "$(id -un)" "$helper" "$action"
        done > "$rules"
        sudo visudo -cf "$rules"
        sudo install -m 0440 "$rules" "/etc/sudoers.d/veille-$instance"
        rm -f "$rules"
        printf 'Clé Administration (à saisir sur le site) : %s\n' "$(cat "$key_file")"
    fi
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

if (( $# == 0 )); then
    exec flock --close .veille-worker.lock xvfb-run -a .venv/bin/python -B veille.py
elif [[ "$1" == "--une-fois" ]]; then
    exec flock --nonblock --close .veille-worker.lock xvfb-run -a .venv/bin/python -B veille.py "$@"
fi
exec xvfb-run -a .venv/bin/python -B veille.py "$@"
