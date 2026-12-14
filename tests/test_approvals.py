"""Tests for Tailscale SSH approval watching (approvals.py)."""

from ansiblecli import approvals

# The autouse conftest fixture stubs start_watch out for every test; keep the
# real implementation (captured here, before fixtures run) for the tests below.
_real_start_watch = approvals.start_watch

URL_A = "https://login.tailscale.com/a/l132d1212392ff4"
URL_B = "https://login.tailscale.com/a/l816d7d9398e96"


def _tail_line(url):
    return f"control: netmap: control says to open URL {url}; opening...\n"


class FakeCompleted:
    def __init__(self, stdout=""):
        self.stdout = stdout


class FakeFollowProcess:
    """Stands in for `journalctl -f`: a finite stream, then it exits."""

    def __init__(self, lines):
        self.stdout = iter(lines)
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class RecordingMonitor:
    """Stands in for ApprovalMonitor; records start/stop calls."""

    instances = []

    def __init__(self, cmd, on_approval=None):
        self.cmd = cmd
        self.on_approval = on_approval
        self.started = False
        self.stopped = False
        RecordingMonitor.instances.append(self)

    def start(self):
        self.started = True
        return True

    def stop(self):
        self.stopped = True


# --- approval URL parsing -------------------------------------------------


def test_approval_url_matches_tailscaled_line():
    match = approvals.APPROVAL_URL_RE.search(_tail_line(URL_A))
    assert match is not None
    assert match.group(1) == URL_A


def test_approval_url_ignores_unrelated_journal_noise():
    noise = [
        "magicsock: disco: node [Y6mXP] d:7c4c now using 192.168.1.234:41641 mtu=1360\n",
        "ssh-session(sess-20261214T034407-68b58a46a0): access granted to user\n",
        "ssh-conn-20261214T034457-77b99c7c7c: handling conn: 100.66.9.102:54162->dadisc01@100.96.4.44:22\n",
    ]
    for line in noise:
        assert approvals.APPROVAL_URL_RE.search(line) is None


# --- journal readability probing -------------------------------------------


def test_readable_journal_command_needs_journalctl(monkeypatch):
    monkeypatch.setattr(approvals.shutil, "which", lambda name: None)
    assert approvals.readable_journal_command() is None


def test_readable_journal_command_prefers_passwordless_sudo(monkeypatch):
    monkeypatch.setattr(approvals.shutil, "which", lambda name: "/usr/bin/journalctl")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return FakeCompleted("a tailscaled log line\n" if cmd[0] == "sudo" else "")

    monkeypatch.setattr(approvals.subprocess, "run", fake_run)

    cmd = approvals.readable_journal_command()

    assert cmd[:2] == ["sudo", "-n"]
    assert cmd[2:5] == ["journalctl", "-u", "tailscaled"]
    assert len(calls) == 1
    assert calls[0][-2:] == ["-n", "1"]


def test_readable_journal_command_falls_back_to_plain(monkeypatch):
    monkeypatch.setattr(approvals.shutil, "which", lambda name: "/usr/bin/journalctl")

    def fake_run(cmd, **kwargs):
        return FakeCompleted("" if cmd[0] == "sudo" else "a log line\n")

    monkeypatch.setattr(approvals.subprocess, "run", fake_run)

    assert approvals.readable_journal_command()[0] == "journalctl"


def test_readable_journal_command_none_when_nothing_is_readable(monkeypatch):
    monkeypatch.setattr(approvals.shutil, "which", lambda name: "/usr/bin/journalctl")
    monkeypatch.setattr(
        approvals.subprocess, "run", lambda cmd, **kwargs: FakeCompleted("")
    )
    assert approvals.readable_journal_command() is None


def test_readable_journal_command_survives_oserror(monkeypatch):
    monkeypatch.setattr(approvals.shutil, "which", lambda name: "/usr/bin/journalctl")

    def fake_run(cmd, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(approvals.subprocess, "run", fake_run)
    assert approvals.readable_journal_command() is None


# --- the monitor itself -----------------------------------------------------


def test_monitor_reports_each_url_once(monkeypatch):
    proc = FakeFollowProcess([
        _tail_line(URL_A),
        "magicsock: noise\n",
        _tail_line(URL_A),  # duplicate push — must not be reported twice
        _tail_line(URL_B),
    ])
    monkeypatch.setattr(approvals.subprocess, "Popen", lambda *args, **kwargs: proc)

    seen = []
    monitor = approvals.ApprovalMonitor(["journalctl"], on_approval=seen.append)
    assert monitor.start() is True
    monitor._thread.join(timeout=2)
    monitor.stop()

    assert seen == [URL_A, URL_B]
    assert proc.terminated


def test_monitor_start_false_when_journalctl_cannot_spawn(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no journal")

    monkeypatch.setattr(approvals.subprocess, "Popen", boom)
    assert approvals.ApprovalMonitor(["journalctl"]).start() is False


# --- start_watch integration -------------------------------------------------


def test_start_watch_returns_none_when_journal_unreadable(monkeypatch):
    monkeypatch.setattr(approvals, "readable_journal_command", lambda: None)
    assert _real_start_watch() is None


def test_start_watch_swallows_probe_errors(monkeypatch):
    def boom():
        raise RuntimeError("unexpected")

    monkeypatch.setattr(approvals, "readable_journal_command", boom)
    assert _real_start_watch() is None


def test_start_watch_starts_monitor_when_readable(monkeypatch):
    RecordingMonitor.instances.clear()
    monkeypatch.setattr(approvals, "readable_journal_command", lambda: ["journalctl"])
    monkeypatch.setattr(approvals, "ApprovalMonitor", RecordingMonitor)

    monitor = _real_start_watch()

    assert isinstance(monitor, RecordingMonitor)
    assert monitor.cmd == ["journalctl"]
    assert monitor.started is True
    assert monitor.stopped is False
