"""Give Kiln a GitHub App: its ID and private key, stored in .env (mode 600).

    cd /opt/agent-hub/backend
    sudo -u agenthub ../.venv/bin/python -m app.set_github_app 1234567 < ~/kiln-agent.private-key.pem
    sudo systemctl restart agent-hub

The key is read from standard input, so your shell opens the .pem (wherever you downloaded it)
and Kiln's account never needs to read your files. Then delete the .pem: GitHub can make a new
one any time, and the copy in .env is the one Kiln uses.

    sudo -u agenthub ../.venv/bin/python -m app.set_github_app --check   # test the saved app
    sudo -u agenthub ../.venv/bin/python -m app.set_github_app --clear   # remove it

With an app set, Kiln uses it instead of GITHUB_TOKEN (which can then be cleared with
`python -m app.set_secret github --clear`).
"""

from __future__ import annotations

import base64
import dataclasses
import re
import sys
from pathlib import Path

from . import config, github_auth
from .set_password import DEFAULT_ENV, set_key, write_env

MAX_PEM = 16 * 1024


def env_path(args: list[str]) -> Path:
    for a in args:
        if a.endswith(".env") or "/" in a:
            return Path(a)
    return DEFAULT_ENV if DEFAULT_ENV.exists() else Path(".env")


def check(app_id: str, key_b64: str) -> str:
    """Ask GitHub who the app is, with these credentials. Returns a line to print."""
    config.settings = dataclasses.replace(config.settings, github_app_id=app_id, github_app_key=key_b64)
    info = github_auth.app_info()
    perms = info.get("permissions") or {}
    ok = {"read": ("read", "write"), "write": ("write",)}
    missing = [f"{name}: {want}" for name, want in github_auth.APP_PERMISSIONS.items()
               if perms.get(name) not in ok[want]]
    extra = sorted(p for p in perms if p not in (*github_auth.APP_PERMISSIONS, "metadata"))
    line = f"GitHub knows this app as {info.get('name')!r} (https://github.com/apps/{info.get('slug')})."
    if missing:
        line += (f"\nIt's missing permissions Kiln needs: {', '.join(missing)}. Clones, pushes and pull requests "
                 "need contents and pull requests; following pull requests needs checks, statuses and actions; "
                 "taking issues needs issues.")
    if extra:
        line += (f"\nIt also has permissions Kiln never uses: {', '.join(extra)}. Consider removing them in the "
                 "app's settings; fewer is safer.")
    return line


def main(argv: list[str]) -> int:
    flags = {a for a in argv if a.startswith("--")}
    args = [a for a in argv if not a.startswith("--")]
    path = env_path(args)
    if not path.exists():
        print(f"{path} not found. Pass the path to Kiln's .env.", file=sys.stderr)
        return 1
    text = path.read_text(encoding="utf-8")

    if "--clear" in flags:
        write_env(path, set_key(set_key(text, "GITHUB_APP_ID", ""), "GITHUB_APP_KEY", ""))
        print(f"Removed the GitHub App from {path}. Now run: sudo systemctl restart agent-hub")
        return 0
    if "--check" in flags:
        app_id = re.search(r"^GITHUB_APP_ID=(.*)$", text, re.M)
        key = re.search(r"^GITHUB_APP_KEY=(.*)$", text, re.M)
        if not (app_id and app_id.group(1).strip() and key and key.group(1).strip()):
            print("No GitHub App is saved.", file=sys.stderr)
            return 1
        try:
            print(check(app_id.group(1).strip(), key.group(1).strip()))
        except github_auth.GitHubAuthError as e:
            print(str(e), file=sys.stderr)
            return 1
        return 0

    ids = [a for a in args if re.fullmatch(r"[0-9]{1,12}", a)]
    if len(ids) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        print("Give the private key on standard input, e.g.  ... set_github_app 1234567 < key.pem", file=sys.stderr)
        return 2
    pem = sys.stdin.buffer.read(MAX_PEM + 1)
    if len(pem) > MAX_PEM:
        print("That's too large to be a GitHub App key.", file=sys.stderr)
        return 1
    try:
        github_auth.load_key(pem)
    except github_auth.GitHubAuthError as e:
        print(str(e), file=sys.stderr)
        return 1
    key_b64 = base64.b64encode(pem.strip() + b"\n").decode()
    try:
        print(check(ids[0], key_b64))
    except github_auth.GitHubAuthError as e:
        print(f"{e}\nNothing saved.", file=sys.stderr)
        return 1
    write_env(path, set_key(set_key(text, "GITHUB_APP_ID", ids[0]), "GITHUB_APP_KEY", key_b64))
    print(f"Saved the app in {path}. Now delete the .pem you downloaded, and run: sudo systemctl restart agent-hub")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
