"""Tableau de bord en lecture seule de la veille Leboncoin."""
import argparse
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit


ROOT = Path(__file__).resolve().parent
PAGE_SIZE = 25
COMMANDS = {
    "help": "Aide des commandes",
    "statistiques": "Statistiques sur 7 jours",
    "expliquer": "Pourquoi ces annonces ont été écartées",
    "bons-plans": "Historique des bons plans sur 24 h",
    "verifier-config": "Vérifier la configuration",
}
command_slot = threading.Lock()
SERVICE_ACTIONS = {"status": "État détaillé", "start": "Démarrer", "stop": "Arrêter",
                   "restart": "Redémarrer", "enable": "Activer au démarrage", "disable": "Désactiver au démarrage",
                   "logs": "Journal", "live": "Journal en direct"}
JOBS = {"diagnostic": "Tester Leboncoin et ntfy", "update": "Mettre à jour depuis GitHub",
        "repair": "Réparer les dépendances", "reinstall": "Réinstaller les services"}
ADMIN = {f"{verb}-{target}" for verb in SERVICE_ACTIONS for target in ("bot", "site")}
ADMIN.update(JOBS)
ADMIN.update("logs-" + job for job in JOBS)
ADMIN.update(("scan", "import", "logs-once"))


def admin_command(action, payload):
    helper = os.environ.get("VEILLE_ADMIN_HELPER")
    if not helper:
        return 503, "Installe l’administration avec le lanceur Linux."
    prefix = ["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", helper]
    if action == "scan":
        unit = os.environ.get("VEILLE_UNIT")
        if not unit:
            return 503, "Service de veille non configuré."
        if subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=5).returncode:
            return admin_command("once", b"")
        (ROOT / ".veille.scan").touch()
        return 200, "Passage demandé à la veille. Les lectures en cours et les pauses Leboncoin sont respectées."
    if action == "import":
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ventes.json"
            path.write_bytes(payload)
            result = subprocess.run([sys.executable, "-B", str(ROOT / "veille.py"), "--importer-ventes", str(path)],
                                    capture_output=True, encoding="utf-8", timeout=60)
    else:
        result = subprocess.run(prefix + [action.replace("live-", "logs-")], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=30)
    output = (result.stdout + result.stderr).strip()
    if result.returncode:
        return 422, output or "Échec de la commande."
    if action in JOBS or action == "once":
        return 202, "Tâche transmise au service. Consulte son journal pour voir son résultat."
    return 200, output or "Demande prise en compte."


def admin_panel():
    def button(action, label):
        return f'<button type="button" value="{action}" data-admin>{label}</button>'
    groups = []
    for target, name in (("bot", "Service de veille"), ("site", "Service du tableau de bord")):
        groups.append(f"<h3>{name}</h3>" + " ".join(button(f"{v}-{target}", label) for v,label in SERVICE_ACTIONS.items()))
    jobs = " ".join(button(job, label) + " " + button("logs-"+job, "Journal · "+label) for job,label in JOBS.items())
    return ('<details><summary>Administration</summary><label>Clé Administration '
            '<input id="admin-key" type="password" autocomplete="off"></label>' + "".join(groups)
            + '<h3>Analyse et maintenance</h3>' + button("scan", "Analyser une fois") + " "
            + button("logs-once", "Journal de l’analyse ponctuelle") + " " + jobs
            + '<h3>Ventes conclues</h3><input id="sales" type="file" accept=".json,application/json">'
            + button("import", "Importer les ventes") + '</details>')


def snapshot(state, kind, page):
    rows, count, today, success = [], 0, 0, None
    if state.exists():
        with closing(sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "health" in tables:
                success = db.execute("SELECT max(success) FROM health").fetchone()[0]
            if "current_deals" in tables:
                since = int(time.time()) - 86400
                today = db.execute("SELECT count(*) FROM current_deals WHERE found>=? AND seen>=?", (since,since)).fetchone()[0]
                where = " WHERE seen>=?" + (" AND kind=?" if kind else "")
                params = (since, kind) if kind else (since,)
                count = db.execute("SELECT count(*) FROM current_deals" + where, params).fetchone()[0]
                page = min(page, max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE))
                rows = db.execute("SELECT kind,model,title,detail,price_cents,total,seen,link FROM current_deals" + where +
                                  " ORDER BY found DESC, rowid DESC LIMIT ? OFFSET ?",
                                  (*params, PAGE_SIZE, (page-1)*PAGE_SIZE)).fetchall()
    return rows, count, today, success, page


def date_label(stamp):
    return datetime.fromtimestamp(stamp).strftime("%d/%m à %H:%M")


def bot_status(state):
    unit = os.environ.get("VEILLE_UNIT")
    if not unit:
        return "État du service inconnu"
    try:
        result = subprocess.run(["systemctl", "show", unit, "--property=ActiveState,SubState,InvocationID"],
                                capture_output=True, text=True, timeout=2, check=True)
    except (OSError, subprocess.SubprocessError):
        return "État du service inconnu"
    info = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if info.get("SubState") == "auto-restart":
        return "Redémarrage automatique"
    active = info.get("ActiveState")
    if active != "active":
        return {"inactive": "Arrêté", "failed": "En échec", "activating": "Démarrage",
                "deactivating": "Arrêt en cours"}.get(active, "État du service inconnu")
    try:
        data = json.loads(state.with_suffix(".status.json").read_text(encoding="utf-8"))
        if data["invocation"] == info.get("InvocationID"):
            label = data["label"]
            if data["retry"]:
                if data["retry"] > time.time():
                    return f"{label} · nouvel essai le {date_label(data['retry'])}"
                return "Reprise en cours"
            return label
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return "Service actif · en attente de lecture"


def euros(cents):
    return f"{Decimal(cents)/100:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00") + " €"


def card(row):
    kind, model, title, detail, cents, total, seen, link = row
    target = urlsplit(link or "")
    action = ""
    if target.scheme == "https" and target.hostname in {"www.leboncoin.fr", "leboncoin.fr"}:
        action = f'<a href="{escape(link, quote=True)}" target="_blank" rel="noopener noreferrer">Voir l’annonce ↗</a>'
    return f"""<article><div><small>{escape(kind)}　·　{escape(model)}</small>
    <h3>{escape(title)}</h3><time>Revue le {date_label(seen)}</time></div>
    <div class="price"><small>Prix vendeur</small><strong>{euros(cents)}</strong><small>{euros(total)} avec frais connus</small></div>
    <details><summary>Détails de détection</summary><p>{escape(detail)}</p></details>{action}</article>"""


def render(state, query):
    kind = query.get("type", [""])[0]
    kind = kind if kind in {"GPU", "PC"} else ""
    raw = query.get("page", ["1"])[0]
    page = max(1, int(raw)) if raw.isascii() and raw.isdigit() and len(raw) < 10 else 1
    rows, count, today, success, page = snapshot(state, kind, page)
    tabs = " ".join(f'<a class="tab" aria-current="{str(k == kind).lower()}" href="/?type={k}">{name}</a>'
                    for k, name in [("", "Toutes"), ("GPU", "Cartes graphiques"), ("PC", "PC complets")])
    nav = []
    for number, name in [(page-1, "← Précédente"), (page+1, "Suivante →")]:
        if 1 <= number <= (count + PAGE_SIZE - 1) // PAGE_SIZE:
            nav.append(f'<a href="/?{escape(urlencode(dict(type=kind, page=number)))}">{name}</a>')
    cards = "".join(map(card, rows)) or "<p class='empty'>Aucune occasion retenue et revue depuis 24 h pour cette sélection.</p>"
    buttons = "".join(f'<button type="button" value="{key}">{label}</button>' for key, label in COMMANDS.items())
    return f"""<!doctype html><html lang="fr"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>Veille GPU</title>
    <style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f3f5f2;color:#182c27;font:16px/1.5 Inter,system-ui,sans-serif}}
    main{{max-width:980px;margin:auto;padding:40px 20px}}h1{{font-size:clamp(34px,6vw,58px);letter-spacing:-.05em;margin:0}}
    header{{background:#163b34;color:white;padding:28px;border-radius:16px}}.stats,nav,footer{{display:flex;gap:12px;flex-wrap:wrap}}
    .stats{{gap:36px;margin-top:18px}}small,time{{display:block;font-size:.83rem}}header small{{color:#c1d9cf}}
    h2{{margin:30px 0 12px}}nav{{margin-bottom:20px}}a{{color:#18594d;font-weight:650}}
    .tab{{padding:7px 15px;border:1px solid #aebfb7;border-radius:20px;text-decoration:none}}
    .tab[aria-current=true]{{background:#204b40;color:white}}article,.empty{{background:white;border:1px solid #d5dfd9;border-radius:12px;padding:20px;margin:10px 0}}
    article{{display:grid;grid-template-columns:1fr auto;gap:12px 20px}}article small,time{{color:#4d675d}}h3{{margin:4px 0;font-size:1.13rem;overflow-wrap:anywhere}}
    .price,article>a{{text-align:right}}.price strong{{font-size:1.35rem}}summary{{cursor:pointer}}details p{{overflow-wrap:anywhere}}footer{{margin-top:16px}}
    #commands{{margin-top:18px}}#commands button,#shortcuts button{{font:inherit;color:#204b40;border:1px solid #aebfb7;background:white;border-radius:8px;padding:7px 12px;cursor:pointer}}
    #commands pre{{white-space:pre-wrap;overflow-wrap:anywhere;max-height:24rem;overflow:auto}}
    @media(max-width:540px){{main{{padding:15px 10px}}article{{grid-template-columns:1fr}}.price,article>a{{text-align:left}}}}
    </style><main><header><h1>Veille GPU</h1><div class="stats"><div><small>État du bot</small>
    <strong>{escape(bot_status(state))}</strong></div><div><small>Dernière lecture réussie</small>
    <strong>{date_label(success) if success else "En attente"}</strong></div><div><small>Occasions en vue détectées sur 24 h</small>
    <strong>{today}</strong></div></div></header>
    <div id="shortcuts" class="stats"><button value="start-bot">Démarrer la veille</button>
    <button value="restart-bot">Redémarrer la veille</button><button value="scan">Analyser une fois</button>
    <button value="logs-bot">Voir les journaux</button></div>
    <details id="commands"><summary>Commandes du bot</summary><p class="stats">{buttons}</p>
    {admin_panel()}<pre aria-live="polite"></pre></details><h2>Occasions détectées</h2><nav aria-label="Type d’annonce">{tabs}</nav>
    {cards}<footer>{' '.join(nav)}</footer></main>
    <script>
    const panel = document.querySelector('#commands');
    document.querySelector('#shortcuts').addEventListener('click', event => {{
        if (event.target.tagName !== 'BUTTON') return;
        panel.open = true;
        panel.querySelector('details').open = true;
        panel.querySelector('button[value="' + event.target.value + '"]').click();
        if (!document.querySelector('#admin-key').value) document.querySelector('#admin-key').focus();
    }});
    let liveTimer;
    let generation = 0;
    panel.addEventListener('toggle', () => {{ if (!panel.open) {{ clearTimeout(liveTimer); generation++; }} }});
    panel.addEventListener('click', async event => {{
        if (event.target.tagName !== 'BUTTON') return;
        const output = panel.querySelector('pre');
        clearTimeout(liveTimer);
        const current = ++generation;
        const action = event.target.value;
        const headers = {{'X-Veille-Action':'1'}};
        let body;
        if (event.target.hasAttribute('data-admin')) {{
            const key = document.querySelector('#admin-key').value.trim();
            if (!key) {{ output.textContent = 'Saisis la clé Administration affichée dans ta VM.'; return; }}
            headers['X-Veille-Key'] = key;
            if (action === 'import') {{
                body = document.querySelector('#sales').files[0];
                if (!body || body.size > 1048576) {{ output.textContent = 'Sélectionne un JSON de 1 Mio maximum.'; return; }}
            }}
            if (action === 'stop-site' && !confirm('Arrêter le site ? Il faudra la console de la VM pour le rallumer.')) return;
        }}
        const buttons = panel.querySelectorAll('button');
        buttons.forEach(b => b.disabled = true);
        output.textContent = 'Commande en cours…';
        try {{
            async function refresh() {{
                try {{
                    const response = await fetch('/commande/' + action, {{method:'POST', headers, body}});
                    const text = await response.text();
                    if (current !== generation) return;
                    output.textContent = text;
                    if (response.ok && action === 'restart-site') setTimeout(() => location.reload(), 3000);
                    if (response.ok && action.startsWith('live-') && panel.open)
                        liveTimer = setTimeout(refresh, 4000);
                }} catch {{
                    if (current === generation) output.textContent = 'Connexion interrompue. Après un redémarrage du site, recharge la page.';
                    if (action === 'restart-site') setTimeout(() => location.reload(), 3000);
                }}
            }}
            await refresh();
        }} catch {{
            output.textContent = 'Connexion au tableau de bord interrompue.';
        }} finally {{
            buttons.forEach(b => b.disabled = false);
        }}
    }});
    setInterval(()=>{{if(!document.hidden && !document.querySelector('details[open]') && !window.getSelection().toString()) location.reload()}},60000)</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        prefix = "/commande/"
        command = self.path.removeprefix(prefix)
        if not self.path.startswith(prefix) or command not in COMMANDS and command not in ADMIN:
            self.send_error(404)
            return
        if self.headers.get("X-Veille-Action") != "1":
            self.send_error(403)
            return
        payload = b""
        if command in ADMIN:
            try:
                secret = Path(os.environ["VEILLE_ADMIN_KEY"]).read_bytes().strip()
            except (OSError, KeyError):
                secret = b""
            supplied = self.headers.get("X-Veille-Key", "").encode()
            if not secret or not hmac.compare_digest(secret, supplied):
                self.reply(403, "Clé Administration incorrecte ou administration non installée.")
                return
            length = self.headers.get("Content-Length", "0")
            if not length.isascii() or not length.isdigit() or len(length) > 7 or int(length) > (1048576 if command == "import" else 0):
                self.reply(413, "Taille de la requête invalide.")
                return
            payload = self.rfile.read(int(length))
        if not command_slot.acquire(blocking=False):
            status, message = 409, "Une commande est déjà en cours. Réessaie dans un instant."
        else:
            try:
                if command in ADMIN:
                    self.reply(*admin_command(command, payload))
                    return
                result = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", str(ROOT / "veille.py"), "--" + command],
                    cwd=ROOT, capture_output=True, encoding="utf-8", timeout=30)
                status = 200 if result.returncode == 0 else 422
                message = (result.stdout + result.stderr).strip()
                if len(message) > 120000:
                    message = message[:120000] + "\n… Résultat abrégé."
            except subprocess.TimeoutExpired:
                status, message = 503, "La commande a dépassé le délai de 30 secondes."
            except OSError:
                status, message = 503, "Impossible de lancer la commande."
            finally:
                command_slot.release()
        self.reply(status, message)

    def reply(self, status, message):
        body = message.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        target = urlsplit(self.path)
        if target.path != "/":
            self.send_error(404)
            return
        try:
            body = render(self.server.state, parse_qs(target.query)).encode()
        except sqlite3.Error:
            self.send_error(503, "Base temporairement indisponible")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.state = ROOT / ".veille.sqlite3"
        server.serve_forever()
