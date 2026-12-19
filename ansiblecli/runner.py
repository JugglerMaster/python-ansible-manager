import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from ansiblecli import approvals
from ansiblecli.config import get


class SubprocessResult:
    def __init__(self, returncode, stdout):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


# Ubuntu 26.04+ ships sudo-rs as /usr/bin/sudo. It wraps ansible's `-p`
# password prompt as "[sudo: [sudo via ansible, key=...] password:] Password: ",
# which ansible-core's startswith() prompt match never recognises — every
# become call then dies with "Timeout (12s) waiting for privilege escalation
# prompt: " before the password is ever sent. The traditional sudo package
# installs alongside sudo-rs as /usr/bin/sudo.ws; pointing ansible at that
# binary restores the prompt format it can match.
BECOME_TIMEOUT_SIGNATURE = "waiting for privilege escalation prompt"

SUDO_RS_HINT = (
    "Hint: the target's sudo is likely sudo-rs (Ubuntu 26.04+), which wraps "
    "ansible's password prompt so ansible-core can't match it — the run times "
    "out before the password is sent. Fixes:\n"
    "  - install traditional sudo on the target (provides /usr/bin/sudo.ws), or\n"
    "  - point ansible at it:  ansiblecli config become_exe /usr/bin/sudo.ws\n"
    "    (machine setup auto-detects this), or\n"
    "  - upgrade ansible-core to >= 2.20.11 / 2.21.6, where this is fixed."
)


def become_timeout_hint(output):
    """Return the sudo-rs hint when *output* shows a become-prompt timeout."""
    if output and BECOME_TIMEOUT_SIGNATURE in output:
        return SUDO_RS_HINT
    return None


@contextlib.contextmanager
def become_password_args(password, become_exe=None):
    """Yield the extra args that give ansible a non-interactive become setup.

    The password (and optional become-exe override) go through a 0600 temp
    file with `--extra-vars @file`:
    - inline (`-e ansible_become_password=...`) would leak it via `ps`
    - env alone isn't honoured by ansible, so sudo prompts and the run hangs

    *become_exe* pins the sudo binary ansible uses (ansible_become_exe) —
    needed on sudo-rs targets; see SUDO_RS_HINT.
    """
    if not password and not become_exe:
        yield []
        return

    payload = {}
    if password:
        payload["ansible_become_password"] = password
    if become_exe:
        payload["ansible_become_exe"] = become_exe

    fd, path = tempfile.mkstemp(prefix="ansiblecli-become-", suffix=".json")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        yield ["-e", f"@{path}"]
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def run_subprocess(cmd, cwd=None, env=None):
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    # Surface Tailscale SSH approval URLs while the run is in flight; a
    # Tailscale-held connection otherwise hangs silently with no output.
    monitor = approvals.start_watch()

    try:
        process = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=merged_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            # Sets a new process group so Ctrl-C reaches the whole ansible tree.
            preexec_fn=os.setsid,  # noqa: PLW1509
        )
        output_lines = []
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                output_lines.append(line)
            process.wait()
        except KeyboardInterrupt:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            process.wait()
            raise
        full_output = "".join(output_lines)
        return SubprocessResult(returncode=process.returncode, stdout=full_output)
    except FileNotFoundError:
        print(f"Error: command not found — {cmd[0]}", file=sys.stderr)
        return None
    except OSError as e:
        print(f"Error running command: {e}", file=sys.stderr)
        return None
    finally:
        if monitor is not None:
            monitor.stop()


def run_playbook(playbook_path, host=None, check_mode=False, tags=None, extra_vars=None,
                 become_password=None, become_exe=None, verbose=0):
    inventory_dir = Path(get("inventory_dir"))
    inventory_file = inventory_dir / get("inventory_file")

    if not inventory_file.exists():
        print(f"Error: inventory file not found at {inventory_file}", file=sys.stderr)
        print("Run 'ansiblecli inventory list' or 'ansiblecli init' first.", file=sys.stderr)
        return None

    cmd = ["ansible-playbook", str(playbook_path), "-i", str(inventory_file)]

    if host:
        cmd.extend(["-l", host])

    if check_mode:
        cmd.append("--check")

    if tags:
        cmd.extend(["-t", tags])

    if extra_vars:
        for ev in extra_vars.split(","):
            ev = ev.strip()
            if "=" in ev:
                cmd.extend(["-e", ev])

    # -v ... -vvvv (capped); ansible accepts repeated short flags.
    if isinstance(verbose, bool):
        verbose = 1 if verbose else 0
    cmd.extend(["-v"] * max(0, min(int(verbose or 0), 4)))

    # Fall back to the stored sudo password so `become` tasks don't hang.
    if not become_password:
        become_password = get("become_password") or None

    # Optional sudo-binary override (sudo-rs workaround), also from config.
    if not become_exe:
        become_exe = get("become_exe") or None

    with become_password_args(become_password, become_exe) as become_args:
        cmd.extend(become_args)
        result = run_subprocess(cmd)

    if result is not None:
        hint = become_timeout_hint(result.stdout)
        if hint:
            print(hint)
        return SubprocessResult(returncode=result.returncode, stdout=result.stdout)
    return None
