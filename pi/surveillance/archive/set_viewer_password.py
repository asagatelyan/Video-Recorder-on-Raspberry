#!/usr/bin/env python3
"""Set the login for the event viewer.

Run on the Pi with the webhook virtualenv (it provides Werkzeug):

    ~/surveillance/webhook/.venv/bin/python ~/surveillance/archive/set_viewer_password.py

Only a salted scrypt hash is stored, in .viewer_auth.json (mode 600).
The viewer picks up the change immediately; no restart needed.
"""

from getpass import getpass
from pathlib import Path
import json
import os
import sys

from werkzeug.security import generate_password_hash

AUTH_FILE = Path(__file__).with_name(".viewer_auth.json")


def main():
    user = input("Viewer user name [alik]: ").strip() or "alik"

    if sys.stdin.isatty():
        password = getpass("New password: ")

        if password != getpass("Repeat password: "):
            sys.exit("Passwords do not match; nothing changed.")
    else:
        password = sys.stdin.readline().rstrip("\n")

    if len(password) < 8:
        sys.exit("Password must be at least 8 characters; nothing changed.")

    tmp = AUTH_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)

    with os.fdopen(fd, "w") as handle:
        json.dump({"user": user, "hash": generate_password_hash(password)}, handle)

    os.replace(tmp, AUTH_FILE)
    print(f"Viewer login updated for user '{user}'.")


if __name__ == "__main__":
    main()
