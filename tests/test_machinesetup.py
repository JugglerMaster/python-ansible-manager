import json
import stat
import subprocess
from pathlib import Path

import pytest

from ansiblecli.machinesetup import (
    MACHINE_SETUP_SEQUENCE,
    TRADITIONAL_SUDO_CANDIDATES,
    detect_traditional_sudo,
    ensure_executable,
    run_machine_setup,
)


class FakeProcess:
    def __init__(self, output="", returncode=0):
        self.stdout = iter([output] if output else [])
        self.returncode = returncode

    def wait(self):
        return self.returncode


@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    """Keep ssh-keyscan from appending to the real ~/.ssh/known_hosts."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    return home


def _run_sequence(capture_popen, returncodes=None):
    """Drive run_machine_setup with per-command return codes."""
    returncodes = returncodes or {}

    def fake_popen(cmd, **kwargs):
        capture_popen.append((cmd, kwargs))
        return FakeProcess(returncode=returncodes.get(cmd[0], 0))

    return fake_popen


@pytest.fixture
def full_setup_dir(isolated_env):
    for name in ["sudo.yml", "openssh_config.yml", "set_hostname.yml", "basics.yml",
                 "unattendedInstall.yml", "reboot.yml"]:
        isolated_env.write_playbook(name)
    isolated_env.write_playbook("sshsetup.sh", "#!/bin/sh\n")
    return isolated_env


def test_setup_sequence_skips_set_hostname_without_hostname(
        monkeypatch, full_setup_dir, fake_home):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", _run_sequence(calls))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    invoked = [c[0] for c in calls]
    assert not any("set_hostname.yml" in c[1] for c in invoked)
    assert any("sudo.yml" in c[1] for c in invoked)


def test_setup_sequence_includes_set_hostname_when_given(
        monkeypatch, full_setup_dir, fake_home):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", _run_sequence(calls))

    run_machine_setup("10.0.0.9", "newhost", "pw", "pw")

    invoked = [c[0] for c in calls]
    sshsetup_cmd, sshsetup_kwargs = calls[1]
    assert sshsetup_cmd[:3] == ["sshpass", "-e", "ssh-copy-id"]  # password not in argv
    assert sshsetup_kwargs["env"]["SSHPASS"] == "pw"
    hostname_cmd = next(c for c in invoked if "set_hostname.yml" in c[1])
    assert "target_hostname=newhost" in hostname_cmd


def run_setup(calls, seen_secrets=None, returncodes=None, seen_inventory=None):
    """Drive run_machine_setup, capturing become-password file contents live."""
    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if seen_secrets is not None:
            for arg in cmd:
                if arg.startswith("@"):
                    seen_secrets[arg] = Path(arg[1:]).read_text()
        if seen_inventory is not None and "-i" in cmd:
            inv = cmd[cmd.index("-i") + 1]
            if Path(inv).exists():  # scoped temp inventory, not an inline list
                seen_inventory[inv] = Path(inv).read_text()
        return FakeProcess(returncode=(returncodes or {}).get(cmd[0], 0))

    return fake_popen


def become_arg(cmd):
    return next(a for a in cmd if a.startswith("@"))


def test_setup_sequence_uses_inline_inventory_and_become_file(
        monkeypatch, full_setup_dir, fake_home):
    calls, secrets = [], {}
    monkeypatch.setattr(subprocess, "Popen", run_setup(calls, secrets))

    run_machine_setup("10.0.0.9", "newhost", "pw", "pw")

    playbook_cmd = next(cmd for cmd, _kwargs in calls if "sudo.yml" in cmd[1])
    # Not yet in the inventory file -> inline host list
    assert playbook_cmd[playbook_cmd.index("-i") + 1] == "10.0.0.9,"
    # sudo password via a file, never inline (which would show up in `ps`)
    assert "-e" in playbook_cmd
    assert json.loads(secrets[become_arg(playbook_cmd)]) == {
        "ansible_become_password": "pw"}


def test_become_password_file_is_removed_after_the_run(
        monkeypatch, full_setup_dir, fake_home):
    calls, secrets = [], {}
    monkeypatch.setattr(subprocess, "Popen", run_setup(calls, secrets))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    assert secrets, "expected a become-password file during the run"
    for arg in secrets:
        assert not Path(arg[1:]).exists()  # temp secret cleaned up


def test_setup_sequence_scans_host_key_before_copying_id(
        monkeypatch, full_setup_dir, fake_home):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", _run_sequence(calls))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    assert [c[0][0] for c in calls[:2]] == ["ssh-keyscan", "sshpass"]


def test_setup_sequence_stops_on_first_failure(
        monkeypatch, full_setup_dir, fake_home):
    calls = []
    monkeypatch.setattr(
        subprocess, "Popen",
        _run_sequence(calls, returncodes={"sshpass": 2}))

    result = run_machine_setup("10.0.0.9", "newhost", "pw", "pw")

    assert result.returncode == 2
    assert [c[0][0] for c in calls] == ["ssh-keyscan", "sshpass"]


def test_setup_sequence_returns_none_when_playbook_missing(isolated_env):
    assert run_machine_setup("10.0.0.9", None, "pw", "pw") is None


def test_ensure_executable_adds_user_bit(isolated_env):
    script = isolated_env.write_playbook("x.sh", "#!/bin/sh\n")
    script.chmod(0o644)
    ensure_executable(script)
    assert script.stat().st_mode & stat.S_IXUSR


def test_machine_setup_sequence_defines_expected_steps():
    playbooks = [s["playbook"] for s in MACHINE_SETUP_SEQUENCE if "playbook" in s]
    assert playbooks[0] == "sudo.yml"
    assert "reboot.yml" in playbooks


# ------------------------------------------------- sudo-rs become-exe workaround

@pytest.fixture(autouse=True)
def no_sudo_probe(monkeypatch):
    """Neutralise detect_traditional_sudo's ssh probe — tests never touch the network.

    Default: probe "fails" (rc=255, no output) so no override is picked up.
    Tests set state["stdout"] to simulate a host with a traditional sudo binary.
    """
    state = {"calls": [], "stdout": "", "returncode": 255}

    def fake_run(cmd, **kwargs):
        state["calls"].append(cmd)
        return subprocess.CompletedProcess(cmd, returncode=state["returncode"],
                                           stdout=state["stdout"])

    monkeypatch.setattr(subprocess, "run", fake_run)
    return state


def test_detect_traditional_sudo_returns_path_when_present(no_sudo_probe):
    no_sudo_probe["stdout"] = "/usr/bin/sudo.ws\n"
    no_sudo_probe["returncode"] = 0
    assert detect_traditional_sudo("10.0.0.9") == "/usr/bin/sudo.ws"


def test_detect_traditional_sudo_ignores_other_paths(no_sudo_probe):
    no_sudo_probe["stdout"] = "/usr/bin/sudo\n/usr/local/bin/sudo-rs\n"
    assert detect_traditional_sudo("10.0.0.9") is None


def test_detect_traditional_sudo_none_when_missing(no_sudo_probe):
    no_sudo_probe["stdout"] = ""
    assert detect_traditional_sudo("10.0.0.9") is None


def test_detect_traditional_sudo_none_on_ssh_failure(no_sudo_probe):
    no_sudo_probe["returncode"] = 255
    assert detect_traditional_sudo("10.0.0.9") is None


def test_detect_traditional_sudo_none_on_timeout(monkeypatch, no_sudo_probe):
    def boom(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=15)

    monkeypatch.setattr(subprocess, "run", boom)
    assert detect_traditional_sudo("10.0.0.9") is None


def test_detect_probe_is_batch_mode_and_never_prompts(no_sudo_probe):
    detect_traditional_sudo("10.0.0.9")
    cmd = no_sudo_probe["calls"][0]
    assert cmd[0] == "ssh"
    assert "BatchMode=yes" in cmd  # no password/host-key prompts -> no hangs
    assert "10.0.0.9" in cmd


def test_run_uses_detected_traditional_sudo_for_become(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe):
    no_sudo_probe["stdout"] = "/usr/bin/sudo.ws\n"
    no_sudo_probe["returncode"] = 0
    calls, secrets, inventories = [], {}, {}
    monkeypatch.setattr(subprocess, "Popen",
                        run_setup(calls, secrets, seen_inventory=inventories))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    playbook_cmd = next(cmd for cmd, _ in calls if "sudo.yml" in cmd[1])
    # Password stays in the global become file...
    assert json.loads(secrets[become_arg(playbook_cmd)]) == {
        "ansible_become_password": "pw"}
    # ...while the sudo-binary override is scoped to the target host only
    inv_path = playbook_cmd[playbook_cmd.index("-i") + 1]
    assert json.loads(inventories[inv_path]) == {
        "all": {"hosts": {"10.0.0.9": {"ansible_become_exe": "/usr/bin/sudo.ws"}}}}


def test_run_probes_only_after_ssh_key_auth_is_in_place(
        monkeypatch, full_setup_dir, fake_home):
    """The probe needs key auth + known_hosts, so it must follow ssh-copy-id."""
    events = []

    def fake_popen(cmd, **kwargs):
        events.append(("popen", cmd[0]))
        return FakeProcess()

    def fake_run(cmd, **kwargs):
        events.append(("probe",))
        return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/sudo.ws\n")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(subprocess, "run", fake_run)

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    assert events.index(("probe",)) > events.index(("popen", "sshpass"))


def test_run_skips_detection_when_become_exe_configured(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe):
    from ansiblecli import config
    config.set_key("become_exe", "/usr/local/bin/sudo.ws")
    calls, inventories = [], {}
    monkeypatch.setattr(subprocess, "Popen",
                        run_setup(calls, seen_inventory=inventories))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    assert no_sudo_probe["calls"] == []  # no point probing when pinned
    playbook_cmd = next(cmd for cmd, _ in calls if "sudo.yml" in cmd[1])
    inv_path = playbook_cmd[playbook_cmd.index("-i") + 1]
    assert json.loads(inventories[inv_path]) == {
        "all": {"hosts": {"10.0.0.9": {"ansible_become_exe": "/usr/local/bin/sudo.ws"}}}}


def test_run_skips_detection_when_become_exe_passed(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe):
    calls, inventories = [], {}
    monkeypatch.setattr(subprocess, "Popen",
                        run_setup(calls, seen_inventory=inventories))

    run_machine_setup("10.0.0.9", None, "pw", "pw", become_exe="/opt/sudo")

    assert no_sudo_probe["calls"] == []
    playbook_cmd = next(cmd for cmd, _ in calls if "sudo.yml" in cmd[1])
    inv_path = playbook_cmd[playbook_cmd.index("-i") + 1]
    assert json.loads(inventories[inv_path]) == {
        "all": {"hosts": {"10.0.0.9": {"ansible_become_exe": "/opt/sudo"}}}}


def test_run_prints_sudo_rs_hint_on_become_timeout(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe, capsys):
    def fake_popen(cmd, **kwargs):
        if cmd[0] == "ansible-playbook":
            return FakeProcess(
                'fatal: [10.0.0.9]: FAILED! => {"msg": "Timeout (12s) waiting for '
                'privilege escalation prompt: "}',
                returncode=2)
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = run_machine_setup("10.0.0.9", None, "pw", "pw")

    assert result.returncode == 2
    out = capsys.readouterr().out
    assert "sudo-rs" in out
    assert "sudo.ws" in out


def test_traditional_sudo_candidates_are_absolute_paths():
    assert all(p.startswith("/") for p in TRADITIONAL_SUDO_CANDIDATES)


def test_become_exe_override_never_leaks_to_delegated_control_host(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe):
    """Regression: a global -e ansible_become_exe also applied to tasks
    delegated to the control host, where /usr/bin/sudo.ws doesn't exist
    ("privilege output closed while waiting for password prompt")."""
    no_sudo_probe["stdout"] = "/usr/bin/sudo.ws\n"
    no_sudo_probe["returncode"] = 0
    calls, secrets, inventories = [], {}, {}
    monkeypatch.setattr(subprocess, "Popen",
                        run_setup(calls, secrets, seen_inventory=inventories))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    playbook_cmds = [cmd for cmd, _ in calls if cmd[0] == "ansible-playbook"]
    assert playbook_cmds
    for cmd in playbook_cmds:
        # the become extra-vars file must not carry the override...
        assert "ansible_become_exe" not in secrets[become_arg(cmd)]
        # ...it only lives in the per-host inventory for the target
        inv = json.loads(inventories[cmd[cmd.index("-i") + 1]])
        assert set(inv["all"]["hosts"]) == {"10.0.0.9"}
        assert inv["all"]["hosts"]["10.0.0.9"]["ansible_become_exe"] == "/usr/bin/sudo.ws"


def test_scoped_inventory_file_removed_after_run(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe):
    no_sudo_probe["stdout"] = "/usr/bin/sudo.ws\n"
    no_sudo_probe["returncode"] = 0
    calls, inventories = [], {}
    monkeypatch.setattr(subprocess, "Popen",
                        run_setup(calls, seen_inventory=inventories))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    assert inventories, "expected a scoped inventory file during the run"
    for path in inventories:
        assert not Path(path).exists()  # temp inventory cleaned up


def test_inline_inventory_used_when_no_become_exe(
        monkeypatch, full_setup_dir, fake_home, no_sudo_probe):
    calls = []
    monkeypatch.setattr(subprocess, "Popen", run_setup(calls))

    run_machine_setup("10.0.0.9", None, "pw", "pw")

    playbook_cmd = next(cmd for cmd, _ in calls if "sudo.yml" in cmd[1])
    # no override -> plain inline host list, no temp inventory file needed
    assert playbook_cmd[playbook_cmd.index("-i") + 1] == "10.0.0.9,"
