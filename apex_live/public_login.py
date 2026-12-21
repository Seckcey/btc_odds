"""Single owner. Only the SSH operator can provision or rotate credentials."""
from collections import deque
from getpass import getpass
import json
import os
import secrets
import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

from .login import HOME

HOST = "aplive.8westit.com"
FILE = "public-login.json"


def provision(home, username, password):
    if not username.strip() or len(password) < 16 or len(password) > 256:
        raise ValueError("Enter a username and a password of 16 to 256 characters.")
    data = dict(user=username.strip(), digest=generate_password_hash(password))
    temp = home / (FILE + secrets.token_hex(8))
    with temp.open("x") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(data, stream)
    temp.replace(home / FILE)


class PublicLogin:
    def __init__(self, home):
        self.path = home / FILE
        self.lock = threading.Lock()
        self.attempts = deque()
        self.sessions = {}

    def authenticate(self, username, password):
        # Global bound for one account. No reliance on client-supplied proxy headers.
        if not self.lock.acquire(blocking=False):
            return None
        try:
            now = time.monotonic()
            while self.attempts and self.attempts[0] <= now - 60:
                self.attempts.popleft()
            if len(self.attempts) >= 6 or len(password) > 256:
                return None
            self.attempts.append(now)
            try:
                data = json.loads(self.path.read_text())
            except FileNotFoundError:
                return None
            if check_password_hash(data["digest"], password) and username == data["user"]:
                token = secrets.token_urlsafe(32)
                self.sessions = {k: v for k, v in self.sessions.items() if v[0] > now}
                self.sessions[token] = (now + 43200, data["digest"])
                return token
        finally:
            self.lock.release()

    def active(self, token):
        with self.lock:
            expiry, digest = self.sessions.get(token, (0, None))
            try:
                return expiry > time.monotonic() and json.loads(self.path.read_text())["digest"] == digest
            except FileNotFoundError:
                return False

    def revoke(self, token):
        with self.lock:
            self.sessions.pop(token, None)


if __name__ == "__main__":
    os.umask(0o077)
    user = input("Apex Live username: ")
    password = getpass("New password (16-256 characters): ")
    if password != getpass("Confirm password: "):
        raise SystemExit("Passwords did not match. No changes made.")
    provision(HOME, user, password)
    print("Apex Live password saved. Previous public sessions have expired.")
