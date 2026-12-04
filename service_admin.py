"""Helper installé par root, à côté des copies des unités et de l'identité du service."""
import json
import os
from pathlib import Path
import subprocess
import sys


def main(action):
    base = Path(__file__).resolve().parent
    settings = json.loads((base / "instance.json").read_text())
    bot, site, maintenance = settings["units"]
    root = settings["root"]
    user = settings["user"]
    os.chdir("/")
    os.environ.clear()
    os.environ.update(PATH="/usr/sbin:/usr/bin:/sbin:/bin", LANG="C.UTF-8", SYSTEMD_PAGER="cat")

    def run(*args):
        subprocess.run(args, check=True)

    def as_user(*args):
        run("/usr/sbin/runuser", "-u", user, "--", "/usr/bin/env", "GIT_TERMINAL_PROMPT=0",
            "PLAYWRIGHT_BROWSERS_PATH=" + root + "/.navigateurs", *args)

    if action in ("update", "repair", "reinstall", "diagnostic", "once"):
        run("systemctl", "start", "--no-block", maintenance.replace("@", "-" + action + "@", 1))
        return
    if action.startswith("work-"):
        job = action[5:]
        if job == "update":
            as_user("/usr/bin/git", "-C", root, "pull", "--ff-only")
        elif job == "repair":
            run("apt-get", "update")
            run("apt-get", "install", "-y", "python3", "python3-venv", "xvfb", "xauth", "tesseract-ocr", "tesseract-ocr-eng")
            as_user("/usr/bin/python3", "-m", "venv", root + "/.venv")
            python = root + "/.venv/bin/python"
            as_user(python, "-m", "pip", "install", "playwright==1.65.2")
            as_user(python, "-m", "playwright", "install", "chromium", "--no-shell")
        elif job != "reinstall":
            raise SystemExit(2)
        as_user("/usr/bin/python3", "-B", root + "/veille.py", "--verifier-config")
        if job == "reinstall":
            for unit in (bot, site):
                run("install", "-m", "0644", str(base / unit), "/etc/systemd/system/" + unit)
            run("systemctl", "daemon-reload")
            run("systemctl", "enable", bot, site)
        run("systemctl", "restart", bot, site)
        return
    verb, target = action.split("-", 1)
    if target in ("update", "repair", "reinstall", "diagnostic", "once") and verb == "logs":
        unit = maintenance.replace("@", "-" + target + "@", 1)
    else:
        unit = {"bot": bot, "site": site}[target]
    if verb == "logs":
        run("journalctl", "--no-pager", "-o", "short-iso", "-n", "50", "-u", unit)
    elif verb == "status":
        run("systemctl", "show", unit, "-p", "ActiveState,SubState,UnitFileState,Result")
    elif verb in ("start", "stop", "restart", "enable", "disable"):
        run("systemctl", "--no-block", verb, unit)
    else:
        raise SystemExit(2)


if __name__ == "__main__":
    main(sys.argv[1])
