"""Safety helpers shared by every step of a fetch: error types with short
messages for the widget, atomic file writes, timed stdin reads, a single-run
lock, and the run wrapper that guarantees the status file always ends as
done / error / cancelled.

A trimmed copy of the Axis / SBI / HDFC / ICICI `guard.py`. Those four scrape
with Playwright, so their copy also carries page dumps, the browser-install
retry and popup handling, and imports `playwright` at the top. This fetcher
opens no browser — it talks to INDmoney's MCP server over HTTPS — so the
browser half is dropped rather than carried as a dead 40 MB dependency.

Everything kept is byte-identical to the shared file, so a fix there can be
pasted straight in: the error types, `first_line`, `mask_digits`,
`atomic_write_text`, `atomic_write_json`, `drain_stdin`, `read_line`,
`_on_signal`, and `run_main` minus its two Playwright `except` clauses.
"""
import fcntl
import getpass
import json
import os
import re
import select
import signal
import sys
import tempfile
import threading
import traceback
from contextlib import suppress
from pathlib import Path


# --- errors -----------------------------------------------------------------

class FetchError(Exception):
    """A failure with a one-line message that is safe to show in the widget."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ActionNeeded(FetchError):
    """The bank needs the user to do something (locked account, wrong
    password, forced password change). Never retried automatically, since
    retries can lock the account."""


class Cancelled(BaseException):
    """Cancel from the widget (SIGTERM), Ctrl+C, or OTP input closed.
    A BaseException so `except Exception` blocks never swallow it."""


def first_line(exc: BaseException, limit: int = 160) -> str:
    text = str(exc).strip().splitlines()
    return (text[0] if text else type(exc).__name__)[:limit]


def mask_digits(text: str) -> str:
    """Account numbers and amounts never go into status messages or logs."""
    return re.sub(r"\d", "•", text)

# --- files ------------------------------------------------------------------

def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Write via a temp file and rename, so a crash or Cancel mid-write never
    leaves a half-written file, and the widget never reads one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_write_json(path: Path, data, mode: int = 0o600) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode)

# --- stdin --------------------------------------------------------------------

def drain_stdin() -> None:
    """Drop lines the widget sent before this prompt (e.g. a short retry), so
    a stale code is never used for a new prompt."""
    if sys.stdin.isatty():
        return
    while select.select([sys.stdin], [], [], 0)[0]:
        if not sys.stdin.readline():
            return


def read_line(prompt: str, hidden: bool, timeout: float) -> str | None:
    """One line from the terminal (hidden if asked) or, from the widget, from
    stdin. None after `timeout` seconds. Closed input means cancelled."""
    if sys.stdin.isatty():
        result: list[str] = []
        reader = threading.Thread(
            target=lambda: result.append(getpass.getpass(prompt) if hidden else input(prompt)), daemon=True)
        reader.start()
        reader.join(timeout)
        return result[0].strip() if result else None
    print(prompt, flush=True)
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if not ready:
        return None
    line = sys.stdin.readline()
    if not line:
        raise Cancelled("Input closed")
    return line.strip()


# --- run lifecycle ------------------------------------------------------------

def _on_signal(signum, frame):
    # Second signal: stop at once, even if cleanup is stuck.
    signal.signal(signum, lambda *_: os._exit(143))
    raise Cancelled("Fetch cancelled.")


def run_main(run, write_status, bank: str, output_dir: Path) -> None:
    """Run `run()` (returns the done message) so that the status file always
    ends as done / error / cancelled, only one fetch runs at a time, and the
    pid file the widget uses for Cancel is removed when this run ends."""
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGHUP, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    output_dir.mkdir(exist_ok=True)
    lock = open(output_dir / ".fetch.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"Another {bank} fetch is already running.", file=sys.stderr)
        sys.exit(1)

    run_id = None
    with suppress(Exception):  # run history is nice to have, never a reason to fail
        from . import store
        run_id = store.ingest.start_run(store.conn(), bank.upper())

    final, code = ("error", f"{bank} fetch failed."), 1
    added = total = None
    try:
        # run() returns the done message, or (message, rows added, rows saved).
        result = run()
        message, added, total = result if isinstance(result, tuple) else (result, None, None)
        final, code = ("done", message), 0
        # Every statement prints a running balance beside each transaction.
        # Those have to agree with the amounts between them, and the newest
        # one with the account's current balance — if they don't, the scrape
        # read something wrong and the widget would show a wrong balance
        # without ever saying so. Checked here, while the run is still the
        # thing the user is looking at, and reported in its own done message.
        with suppress(Exception):
            from . import store
            mismatch = store.queries.reconcile_summary(store.conn(), bank.upper())
            if mismatch:
                final = ("done", f"{message}  \u00b7  {mismatch}")
                print(f"WARNING: {mismatch}", file=sys.stderr)
    except Cancelled:
        final, code = ("cancelled", "Fetch cancelled."), 143
    except FetchError as exc:
        final = ("error", f"{bank}: {exc.message}")
        code = 2 if isinstance(exc, ActionNeeded) else 1
        print(f"ERROR: {exc.message}", file=sys.stderr)
    except Exception as exc:
        traceback.print_exc()
        final = ("error", f"{bank} fetch failed: {type(exc).__name__}: {first_line(exc)}")
    finally:
        with suppress(Exception):
            write_status(*final)
        with suppress(Exception):
            from . import store
            if run_id is not None:
                store.ingest.finish_run(store.conn(), run_id, final[0], final[1], added, total)
            if final[0] == "done":
                print(f"Backup: {store.backup(store.conn())}", flush=True)
        with suppress(OSError):
            pid_file = output_dir / "fetch.pid"
            if pid_file.read_text().strip() == str(os.getpid()):
                pid_file.unlink()
    print(f"{final[0]}: {final[1]}", flush=True)
    sys.exit(code)
