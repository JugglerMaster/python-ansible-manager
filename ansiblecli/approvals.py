"""Surface Tailscale SSH approval requests during a run.

When a host's tailnet ACLs require approval, tailscaled accepts the TCP
connection but holds the SSH session until the user approves it in a
browser. On a headless control node the prompt is never shown anywhere —
the control plane pushes the approval URL into the *local* tailscaled
journal instead:

    control: netmap: control says to open URL https://login.tailscale.com/a/l...; opening...

The SSH connection then hangs silently (no output, no timeout) until that
URL is opened and approved. While a playbook or machine-setup run is in
flight, this module tails the journal and prints the URL the moment it
appears, so the run doesn't look stuck.
"""

import re
import shutil
import subprocess
import threading

from rich.console import Console

APPROVAL_URL_RE = re.compile(
    r"control says to open URL (https://login\.tailscale\.com/a/[0-9A-Za-z]+)"
)

JOURNAL_UNIT = "tailscaled"
_PROBE_TIMEOUT = 10  # seconds; `journalctl -n 1` answers instantly


def _journal_command(use_sudo):
    cmd = ["journalctl", "-u", JOURNAL_UNIT, "-q", "-o", "cat", "--no-pager"]
    return ["sudo", "-n", *cmd] if use_sudo else cmd


def readable_journal_command():
    """Return a journalctl command that can read the tailscaled journal.

    Tries passwordless sudo first (control nodes are often not members of
    systemd-journal/adm), then plain journalctl. Returns None when the
    journal is not readable, so approval watching can stay off.
    """
    if not shutil.which("journalctl"):
        return None
    for use_sudo in (True, False):
        cmd = _journal_command(use_sudo)
        try:
            result = subprocess.run(
                [*cmd, "-n", "1"],
                capture_output=True,
                text=True,
                timeout=_PROBE_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.stdout.strip():
            return cmd
    return None


def print_approval_alert(url):
    """Default callback: say what to open, right where run output streams."""
    console = Console()
    console.print()
    console.print("[bold yellow]⚠ Tailscale is waiting for SSH approval.[/bold yellow]")
    console.print("Open this URL in a browser to let the pending connection through:")
    console.print(f"[bold cyan]{url}[/bold cyan]")
    console.print()


class ApprovalMonitor:
    """Tails `journalctl -f` and reports approval URLs as they appear."""

    def __init__(self, cmd, on_approval=print_approval_alert):
        self._cmd = cmd
        self._on_approval = on_approval
        self._seen = set()
        self._stop = threading.Event()
        self._process = None
        self._thread = None

    def start(self):
        try:
            self._process = subprocess.Popen(
                [*self._cmd, "-f", "-n", "0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError:
            return False
        self._thread = threading.Thread(
            target=self._read_loop, name="tailscale-approval-watch", daemon=True
        )
        self._thread.start()
        return True

    def _read_loop(self):
        try:
            for line in self._process.stdout:
                if self._stop.is_set():
                    break
                match = APPROVAL_URL_RE.search(line)
                if match is None or match.group(1) in self._seen:
                    continue
                self._seen.add(match.group(1))
                self._on_approval(match.group(1))
        except (OSError, ValueError):
            pass  # journalctl died or the pipe closed — nothing left to watch

    def stop(self):
        self._stop.set()
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._process.kill()
        if self._thread is not None:
            self._thread.join(timeout=2)


def start_watch(on_approval=None):
    """Start watching for Tailscale SSH approvals during a run.

    Returns a running ApprovalMonitor, or None when the tailscaled journal
    can't be read (no journalctl, no logs, no read permission). Never
    raises: watching must not be able to break a run.
    """
    try:
        cmd = readable_journal_command()
        if cmd is None:
            return None
        monitor = ApprovalMonitor(cmd, on_approval=on_approval or print_approval_alert)
        return monitor if monitor.start() else None
    except Exception:  # noqa: BLE001 — a monitoring failure must not break the run
        return None
