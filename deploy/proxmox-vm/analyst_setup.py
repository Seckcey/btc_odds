#!/usr/bin/env python3
"""Save the analyst API keys for Apex Odds Practice from a private terminal.

Run it on the practice server with `python3 -I -B analyst_setup.py`. It takes no options.
It contacts nobody, runs no other program and never shows, logs or returns a key.
The first run also writes `settings.json`, always last. Later runs only add or replace keys.
"""
from contextlib import contextmanager, suppress
import fcntl
import json
import os
import re
import resource
import secrets
import signal
import stat
import sys
import termios
from typing import NamedTuple

HOST = "btc-bets"
OWNER = 1000
SETUP = "/srv/kalshi-btc-lab/analyst-setup"
SETTINGS_FILE = "settings.json"
DRAFT = ".setup-"
DRAFT_NAME = re.compile(r"\.setup-[0-9a-f]{16}")  # Exactly what `put` creates.
STOPS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
ECHO = termios.ECHO | termios.ECHONL
NO_TERMINAL = "Open this in a normal terminal window with ssh -t. Keys can only be entered where typing stays hidden."


class Provider(NamedTuple):
    name: str
    file: str
    analysts: str
    url: str
    shape: re.Pattern  # No key can fit two providers. Admin and subscription tokens fit none.


PROVIDERS = (
    Provider("OpenAI", "openai.key", "Astra 6.3 and Sol 6.2", "https://platform.openai.com/api-keys",
             re.compile(r"sk-(?!ant-|admin-)[\w-]{20,500}", re.ASCII)),
    Provider("Anthropic", "anthropic.key", "Opus 5.5 and Fable 5.2", "https://platform.claude.com/settings/keys",
             re.compile(r"sk-ant-(?!admin|oat|ort)[\w-]{20,500}", re.ASCII)),
    Provider("Google Gemini", "google.key", "Gemini Neon and Gemini Carbon", "https://aistudio.google.com/apikey",
             re.compile(r"(?:AIza|AQ)[\w.=-]{20,500}", re.ASCII)),
)

# Standard USD per million input, output and cached input tokens, checked on the date below.
VERIFIED_ON = "2026-12-21"
RATES = {
    "gpt-6.3-astra": ("8", "40", "0.40"),
    "gpt-6.2-sol": ("2", "10", "0.10"),
    "claude-opus-5-5": ("4", "20", "0.20"),
    "claude-fable-5-2": ("8", "40", "0.20"),
    "gemini-4-neon": ("3", "15", "0.15"),
    "gemini-4-carbon": ("4", "20", "0.20"),
}
LIMIT = "15.00"  # One allowance for all six. The equal ceiling per analyst adds nothing to it.
SETTINGS = {
    "version": 1, "shadow": False, "weekly_ideas": True, "first_on_connection": True,
    "hour_pacific": 7, "minute": 5, "max_output_tokens": 6000, "monthly_limit_usd": LIMIT,
    "models": {model: {
        "approved": True, "verified_on": VERIFIED_ON, "input_usd_per_million": fresh, "output_usd_per_million": output,
        "cached_input_usd_per_million": cached, "monthly_limit_usd": LIMIT, "reasoning": "low",
    } for model, (fresh, output, cached) in RATES.items()},
}

INTRO = """
Apex Odds Practice analyst keys

This saves API keys on this server, each in its own private file. Use dedicated API keys.
A chat subscription is not needed. Saving a key allows paid API calls for its analysts that
are switched on. They receive a short paper fact sheet with fixed instructions. They cannot
trade or see any account.

Typing and pasting stay hidden. Press Enter to skip a key or keep the saved one.
Ctrl-C cancels everything until you confirm at the end."""


class Stop(Exception):
    """A safe reason to end. The text never contains anything the owner typed."""


class Terminal:
    def __init__(self, fd):
        self.fd = fd

    def say(self, text="", end="\n"):
        os.write(self.fd, (text + end).encode())

    def in_front(self):
        return os.tcgetpgrp(self.fd) == os.getpgrp()

    def ask(self, prompt):
        """Read one line only while echo is confirmed off. There is no visible fallback."""
        if not self.in_front() or termios.tcgetattr(self.fd)[3] & ECHO:
            raise Stop(NO_TERMINAL)
        termios.tcflush(self.fd, termios.TCIFLUSH)  # Drop the rest of an earlier paste with several lines.
        self.say(prompt, end="")
        line = os.read(self.fd, 4096)
        self.say()
        if not line.endswith(b"\n"):
            raise KeyboardInterrupt  # The terminal closed or sent Ctrl-D.
        return line[:-1].decode("ascii", "replace")

    def hold(self):
        """From here on saving finishes. A half-made choice of keys would be worse than a late cancel."""
        for number in STOPS:
            signal.signal(number, signal.SIG_IGN)


@contextmanager
def private_terminal():
    """Keep echo off for the whole visit, so even a late paste is never shown."""
    if not all(os.isatty(n) for n in (0, 1, 2)):
        raise Stop(NO_TERMINAL)
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        terminal, saved = Terminal(fd), termios.tcgetattr(fd)
        if not terminal.in_front():
            raise Stop(NO_TERMINAL)
    except (OSError, termios.error):
        raise Stop(NO_TERMINAL) from None
    hidden = list(saved)
    hidden[3] = hidden[3] & ~ECHO | termios.ICANON | termios.ISIG
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, hidden)
        yield terminal
    finally:
        # Flushing also keeps leftover pasted text away from the shell.
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)
        os.close(fd)


class Folder:
    """The private setup folder. Every access goes through its open handle and never follows a link."""

    def __init__(self, fd):
        self.fd = fd

    def look(self, name):
        """Identify a saved file without opening it. Return None if there is none."""
        try:
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER or info.st_mode & 0o077:
            raise Stop(f"{name} is not a regular private file that you own. It needs mode 600. Nothing was changed.")
        return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def put(self, name, data, replace):
        """Publish a complete file in one step. Without `replace` an existing file always wins."""
        draft = DRAFT + secrets.token_hex(8)
        handle = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(handle, "wb") as stream:
                os.fchmod(handle, 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(handle)
            (os.replace if replace else os.link)(draft, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(draft, dir_fd=self.fd)
        os.fsync(self.fd)

    def clear_drafts(self):
        """Remove drafts that a power loss left during an earlier save. Return how many there were.

        Only a private regular file of the owner with the exact draft name qualifies. Links, folders
        and every other file stay, even when their names look similar.
        """
        count = 0
        for name in filter(DRAFT_NAME.fullmatch, os.listdir(self.fd)):
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and stat.S_IMODE(info.st_mode) == 0o600:
                os.unlink(name, dir_fd=self.fd)
                count += 1
        return count


@contextmanager
def open_folder():
    try:
        os.mkdir(SETUP, 0o700)
    except FileExistsError:
        pass  # Checked below, whatever it is.
    except OSError:
        raise Stop(f"{SETUP} does not exist and could not be created. Ask the operator to prepare it.") from None
    try:
        fd = os.open(SETUP, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Stop(f"{SETUP} is not a folder that you can open safely. Nothing was changed.") from None
    try:
        info = os.fstat(fd)
        if info.st_uid != OWNER or info.st_mode & 0o777 != 0o700:
            raise Stop(f"{SETUP} must belong to you with mode 700. Nothing was changed.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("Another setup window is open. Finish or close it first.") from None
        yield Folder(fd)
    finally:
        os.close(fd)


def mistake(provider, entry):
    """Explain why an entry cannot be this provider's key, without repeating any of it."""
    if re.search(r"\s", entry):
        return "That entry contains a space."
    for other in PROVIDERS:
        if other is not provider and other.shape.fullmatch(entry):
            return f"That looks like a key for {other.name}."
    return None if provider.shape.fullmatch(entry) else f"That does not look like a complete {provider.name} API key."


def collect(terminal, before):
    """Ask for each key in turn. Nothing is written here."""
    fresh = {}
    for provider in PROVIDERS:
        kept = before[provider.file] is not None
        terminal.say(f"\n{provider.name} runs {provider.analysts}.")
        terminal.say(f"Create a key at {provider.url}")
        terminal.say("A key is already saved." if kept else "No key is saved yet.")
        prompt = f"{provider.name} key, or Enter to {'keep the saved one' if kept else 'skip'} > "
        while entry := terminal.ask(prompt):
            if problem := mistake(provider, entry):
                terminal.say(problem + " It was not kept. Try again.")
                continue
            fresh[provider.file] = entry
            terminal.say("The format looks right. Access is not checked here.")
            break
    return fresh


def run(terminal, folder):
    names = [p.file for p in PROVIDERS] + [SETTINGS_FILE]
    before = {name: folder.look(name) for name in names}
    cold = before[SETTINGS_FILE] is None
    terminal.say(INTRO)
    if cold:
        terminal.say(f"\nAll six analysts will share one app limit of ${LIMIT} per month. It is the app's own estimate")
        terminal.say("and not a guarantee about an invoice, so also set a spending cap with each provider.")
    fresh = collect(terminal, before)

    if not fresh and not (cold and any(before[p.file] for p in PROVIDERS)):
        terminal.say("\nNo new key was entered. Nothing was changed.")
        return
    terminal.say("\nReady to save")
    for p in PROVIDERS:
        terminal.say(f"  {p.name}, " + ("new key" if p.file in fresh else "saved key kept" if before[p.file] else
                                         f"no key, so {p.analysts} cannot run"))
    if cold:
        terminal.say("The first run includes only analysts with a key by then. Others join a later morning.")
    while terminal.ask("Type yes and press Enter to save, or Ctrl-C to cancel > ") != "yes":
        pass

    terminal.hold()
    if {name: folder.look(name) for name in names} != before:
        raise Stop("The setup files changed while this window was open. Nothing was saved. Start again.")
    saved = []
    try:
        # Only a confirmed save removes anything, so leaving earlier really changes no file.
        if folder.clear_drafts():
            terminal.say("\nRemoved an unfinished draft from an earlier save that was interrupted.")
        for provider in PROVIDERS:
            if provider.file in fresh:
                folder.put(provider.file, fresh[provider.file].encode(), replace=before[provider.file] is not None)
                saved.append(provider.name)
        if cold:
            # The worker does nothing without this file, so it can never start on half of the keys.
            folder.put(SETTINGS_FILE, json.dumps(SETTINGS, indent=2).encode() + b"\n", replace=False)
    except OSError:
        done = f"New keys were saved for {' and '.join(saved)}." if saved else "No new key was confirmed as saved."
        raise Stop(f"Saving stopped early. {done} Start again to finish.") from None

    if cold:
        terminal.say("\nSaved. The first run starts about a minute after the analyst service is running and")
        terminal.say("at least one analyst with a key is on under Research, Analysts. It also needs a current")
        terminal.say("practice summary. After that, research runs each morning at 7:05 Pacific.")
    else:
        terminal.say("\nSaved. Your settings, limits and switches were not changed. New requests use the new keys.")
        terminal.say("A run that already happened is never repeated. You can revoke a key that you replaced.")
        terminal.say("Until the next reply, the page still shows the result of earlier ones.")
    terminal.say("\nOnly the format of a new key was checked. Its access is verified by the first actual reply")
    terminal.say("from the provider. Look for the result under Research, Analysts.")


def main():
    try:
        if len(sys.argv) > 1:
            raise Stop("This tool takes no options. If you typed a key on the command line, revoke it.")
        if os.uname().nodename.split(".")[0] != HOST or {os.getuid(), os.geteuid()} != {OWNER}:
            raise Stop(f"Run this on {HOST} as the practice owner account. Nothing was changed.")
        os.umask(0o077)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # A crash must not write memory to disk.
        signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        for number in STOPS:
            signal.signal(number, signal.default_int_handler)
        with private_terminal() as terminal, open_folder() as folder:
            run(terminal, folder)
        return 0
    except KeyboardInterrupt:
        message = "Cancelled. Nothing was saved."
    except Stop as exc:
        message = str(exc)
    except Exception as exc:  # noqa: BLE001 - A trace is never useful to the owner here.
        message = f"Setup stopped unexpectedly ({type(exc).__name__}). Start again to see which keys are saved."
    print("\n" + message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
