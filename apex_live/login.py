"""Issue a single-use sign-in code through the owner's SSH connection."""

from hashlib import sha256
from pathlib import Path
import os
import secrets
import time

HOME = Path("/private")
PORT = 14516


def issue(home):
    code = secrets.token_urlsafe(18)
    path = home/"pairing.tmp"
    path.write_text(f"{int(time.time())} {sha256(code.encode()).hexdigest()}")
    path.replace(home/"pairing")
    return code


if __name__ == "__main__":
    os.umask(0o077)
    print(f"Open http://127.0.0.1:{PORT} in your browser.")
    print("Copy this one-time code into the sign-in box. It works for five minutes.")
    print(issue(HOME))
    input("Keep this window open while using the dashboard. Press Enter to close the tunnel.\n"
          "Closing the window does not stop trading. Use Stop in the app.\n")
