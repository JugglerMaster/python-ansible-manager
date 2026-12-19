import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from ansiblecli.config import get as get_config
from ansiblecli.runner import (
    SubprocessResult,
    become_password_args,
    become_timeout_hint,
    run_subprocess,
)


def ensure_executable(path):
    st = path.stat()
    if not st.st_mode & stat.S_IXUSR:
        path.chmod(st.st_mode | stat.S_IXUSR)


# Ubuntu 26.04+ ships sudo-rs as /usr/bin/sudo, whose wrapped password prompt
# breaks ansible-core's become prompt detection (see runner.SUDO_RS_HINT).
# The traditional sudo package installs alongside it; prefer that binary for
# become when it exists on the target.
TRADITIONAL_SUDO_CANDIDATES = ("/usr/bin/sudo.ws", "/usr/local/bin/sudo.ws")


def detect_traditional_sudo(host, timeout=15):
    """Return the path to a traditional sudo binary on *host*, or None.

    Probes via BatchMode ssh, so it never prompts and fails fast when the host
    is unreachable — call it only after SSH key auth is in place. Any failure
    (timeout, missing binary, no traditional sudo) means "no override"; the
    run then proceeds with the target's default sudo.
    """
    probe = ("for p in " + " ".join(TRADITIONAL_SUDO_CANDIDATES) +
             '; do test -x "$p" && echo "$p"; done; true')
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, probe]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in (result.stdout or "").splitlines():
        path = line.strip()
        if path in TRADITIONAL_SUDO_CANDIDATES:
            return path
    return None


@contextlib.contextmanager
def setup_inventory(host, become_exe):
    """Yield the `-i` argument for a machine-setup ansible invocation.

    The become-exe override must be scoped to the target host only: tasks
    delegated to the control host (e.g. openssh_config.yml's localhost task)
    must not see it, because the override binary usually doesn't exist there
    ("/usr/bin/sudo.ws: not found"). So with an override we use a throwaway
    YAML inventory (JSON is valid YAML) carrying the host var; without one we
    keep the inline host list (trailing comma = host list), which also works
    before the host exists in the inventory file.
    """
    if not become_exe:
        yield f"{host},"
        return

    fd, path = tempfile.mkstemp(prefix="ansiblecli-inventory-", suffix=".yml")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"all": {"hosts": {host: {"ansible_become_exe": become_exe}}}}, f)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


# Machine setup playbook sequence (app-driven, not shell script)
MACHINE_SETUP_SEQUENCE = [
    {"type": "ssh_key_setup", "script": "sshsetup.sh"},
    {"playbook": "sudo.yml",         "extra_vars": []},
    {"playbook": "openssh_config.yml", "extra_vars": []},
    {"playbook": "set_hostname.yml",  "extra_vars": ["target_hostname"]},
    {"playbook": "basics.yml",        "extra_vars": []},
    {"playbook": "unattendedInstall.yml", "extra_vars": []},
    {"playbook": "reboot.yml",        "extra_vars": ["reboot_timeout"]},
]


def run_machine_setup(host, hostname, ssh_pass, become_pass, become_exe=None):
    """Run the machine setup playbook sequence directly (not via shell script).

    Args:
        host: Target host (hostname or IP)
        hostname: Machine hostname for set_hostname.yml
        ssh_pass: SSH password for the remote user (used by ssh-copy-id)
        become_pass: Sudo/become password for ansible
        become_exe: Sudo binary for ansible become (e.g. /usr/bin/sudo.ws on
            sudo-rs targets). Defaults to the 'become_exe' config value, then
            to auto-detection on the target once SSH key auth is in place.

    Returns a SubprocessResult with cumulative output.
    """
    playbooks_dir = Path(get_config("playbooks_dir"))
    all_output_lines = []

    # Explicit argument wins; then the stored config value; then auto-detect
    # on the target once SSH key auth is in place (see detect_traditional_sudo).
    if not become_exe:
        become_exe = get_config("become_exe") or None
    sudo_probed = False

    # Skip set_hostname step if no hostname provided
    steps = MACHINE_SETUP_SEQUENCE
    if not hostname:
        steps = [s for s in steps if s.get("playbook") != "set_hostname.yml"]

    for step in steps:
        # Handle SSH key setup step (runs sshsetup.sh before any playbooks)
        if step.get("type") == "ssh_key_setup":
            script_path = playbooks_dir / step["script"]
            if not script_path.exists():
                print(f"Error: {step['script']} not found in playbooks/", file=sys.stderr)
                return None
            ensure_executable(script_path)
            print(f"\n[MACHINE_SETUP] Running {step['script']}...")
            # Pre-populate known_hosts so the first SSH connection doesn't
            # hang on an interactive host-key verification prompt. sshpass
            # cannot handle that prompt, so this is required.
            print("[MACHINE_SETUP] Scanning remote host key...")
            scan_result = run_subprocess(["ssh-keyscan", "-T", "10", host])
            if scan_result and scan_result.stdout:
                known_hosts = Path.home() / ".ssh" / "known_hosts"
                known_hosts.parent.mkdir(parents=True, exist_ok=True)
                existing = set()
                if known_hosts.exists():
                    existing = {ln for ln in known_hosts.read_text().splitlines() if ln.strip()}
                new_lines = [
                    ln for ln in scan_result.stdout.splitlines()
                    if ln.strip() and not ln.startswith("#") and ln not in existing
                ]
                if new_lines:
                    with open(known_hosts, "a") as f:
                        f.write("\n".join(new_lines) + "\n")
            print("[MACHINE_SETUP] Copying SSH key...")
            # SSHPASS env var instead of -p so the password never shows up in
            # the process list.
            ssh_cmd = ["sshpass", "-e", "ssh-copy-id", host]
            result = run_subprocess(ssh_cmd, cwd=str(script_path.parent),
                                    env={"SSHPASS": ssh_pass})
            if result is None:
                return None
            all_output_lines.append(result.stdout)
            if result.returncode != 0:
                print(f"\n[MACHINE_SETUP] {step['script']} failed with exit code {result.returncode}")
                return SubprocessResult(returncode=result.returncode, stdout="\n".join(all_output_lines))
            # SSH key auth is now in place: detect a traditional sudo binary
            # (sudo-rs workaround) once, unless one was configured up front.
            if become_exe is None and not sudo_probed:
                sudo_probed = True
                become_exe = detect_traditional_sudo(host)
                if become_exe:
                    print(f"\n[MACHINE_SETUP] Detected traditional sudo at {become_exe} "
                          "(sudo-rs workaround for become)")
            continue

        playbook_path = playbooks_dir / step["playbook"]
        if not playbook_path.exists():
            print(f"Error: {step['playbook']} not found in playbooks/", file=sys.stderr)
            return None

        # Give ansible the sudo password non-interactively through a 0600
        # extra-vars file (same helper normal playbook runs use).
        ev_list = []
        for var_name in step["extra_vars"]:
            if var_name == "target_hostname":
                ev_list.append(f"target_hostname={hostname}")
            elif var_name == "reboot_timeout":
                ev_list.append("reboot_timeout=360")

        # Password stays global (delegated localhost tasks need it too); the
        # sudo-binary override is scoped to the target host via the inventory.
        with become_password_args(become_pass) as become_args, \
                setup_inventory(host, become_exe) as inventory:
            cmd = ["ansible-playbook", str(playbook_path), "-i", inventory]
            for ev in ev_list:
                cmd.extend(["-e", ev])
            cmd.extend(become_args)

            print(f"\n[MACHINE_SETUP] Running {step['playbook']}...")
            result = run_subprocess(cmd)

        if result is None:
            return None

        all_output_lines.append(result.stdout)

        if result.returncode != 0:
            print(f"\n[MACHINE_SETUP] {step['playbook']} failed with exit code {result.returncode}")
            hint = become_timeout_hint(result.stdout)
            if hint:
                print(hint)
            return SubprocessResult(returncode=result.returncode, stdout="\n".join(all_output_lines))

    return SubprocessResult(returncode=0, stdout="\n".join(all_output_lines))
