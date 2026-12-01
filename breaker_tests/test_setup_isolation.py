"""Exercise optional setup wiring without a service, root access, or network."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def write_executable(path, body):
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def run_setup(home, *, helpers=False, isolation="n", delegate=False, group=False, role=True):
    checkout = home / "checkout"
    checkout.mkdir(exist_ok=True)
    for name in ("setup.sh", "claude-telegram-bridge.service.example"):
        shutil.copyfile(ROOT / name, checkout / name)
    shims = home / "shims"
    shims.mkdir(exist_ok=True)
    write_executable(shims / "sudo", 'if [ "$1" = "-n" ]; then shift; fi\nexec "$@"\n')
    write_executable(shims / "systemctl", "exit 0\n")
    write_executable(shims / "visudo", "exit 0\n")
    write_executable(shims / "install", "exit 0\n")
    write_executable(shims / "claude", "exit 0\n")
    write_executable(shims / "id", 'if [ "$1" = "-un" ]; then echo testbridge; else echo "$TEST_GROUPS"; fi\n')

    helper_dir = home / "helpers"
    helper_dir.mkdir(exist_ok=True)
    if helpers:
        write_executable(helper_dir / "tenant-provision", "exit 0\n")
        write_executable(helper_dir / "tenant-run", "exit 0\n")
        admins = '["123456789"]' if role else "[]"
        write_executable(helper_dir / "tenant-role", f"echo '{{\"static\":{admins},\"dynamic\":[]}}'\n")

    delegate_dir = home / "relay" / "_bridge" / "claude"
    if delegate:
        delegate_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": f"{shims}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "BOT_TOKEN": "123:fake-token",
        "OWNER_ID": "123456789",
        "SERVICE_NAME": "test-bridge",
        "LOCAL_BOT_API_SETUP": "n",
        "INSTALL_VOICE": "n",
        "ASSUME_YES": "1",
        "SKIP_TOKEN_CHECK": "1",
        "TENANT_HELPER_DIR": str(helper_dir),
        "RELAY_BRIDGE_DIR": str(delegate_dir),
        "BRIDGE_PEOPLE_FILE": str(home / "people" / "people.json"),
        "TEST_GROUPS": "testbridge telegram-relay" if group else "testbridge",
    }
    if isolation is not None:
        env["ENABLE_ISOLATION"] = isolation
    result = subprocess.run(["bash", str(checkout / "setup.sh")], cwd=checkout,
                            env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    return (checkout / "bridge.env").read_text(encoding="utf-8"), result.stdout + result.stderr


def main():
    with tempfile.TemporaryDirectory(prefix="setup_isolation_") as temporary:
        home = Path(temporary)
        environment, output = run_setup(home, isolation="y")
        assert "BRIDGE_ISOLATION=" not in environment
        assert "BRIDGE_DELEGATE_DIR=" not in environment
        assert "Enable tenant isolation" not in output

        environment, output = run_setup(home, helpers=True, isolation="y", role=False)
        assert "BRIDGE_ISOLATION=on\n" in environment
        assert "tenant-role grant 123456789" in output

        (home / "checkout" / "bridge.env").write_text(
            environment + "UNRELATED_KEY=keep-me\n", encoding="utf-8")
        environment, _ = run_setup(home, helpers=True, isolation="n")
        assert "BRIDGE_ISOLATION=on\n" in environment  # n leaves an existing key alone
        assert "UNRELATED_KEY=keep-me\n" in environment

    with tempfile.TemporaryDirectory(prefix="setup_isolation_n_") as temporary:
        environment, _ = run_setup(Path(temporary), helpers=True, isolation="n")
        assert "BRIDGE_ISOLATION=" not in environment

    with tempfile.TemporaryDirectory(prefix="setup_isolation_unattended_") as temporary:
        environment, _ = run_setup(Path(temporary), helpers=True, isolation=None)
        assert "BRIDGE_ISOLATION=" not in environment

    with tempfile.TemporaryDirectory(prefix="setup_isolation_admin_") as temporary:
        environment, output = run_setup(Path(temporary), helpers=True, isolation="y")
        assert "BRIDGE_ISOLATION=on\n" in environment
        assert "tenant-role grant" not in output

    with tempfile.TemporaryDirectory(prefix="setup_delegate_") as temporary:
        home = Path(temporary)
        environment, _ = run_setup(home, delegate=True, group=True)
        assert f"BRIDGE_DELEGATE_DIR={home / 'relay' / '_bridge' / 'claude'}\n" in environment
        environment, _ = run_setup(home, delegate=True, group=True)
        assert environment.count("BRIDGE_DELEGATE_DIR=") == 1

    with tempfile.TemporaryDirectory(prefix="setup_delegate_no_group_") as temporary:
        environment, output = run_setup(Path(temporary), delegate=True, group=False)
        assert "BRIDGE_DELEGATE_DIR=" not in environment
        assert "usermod -aG telegram-relay testbridge" in output


if __name__ == "__main__":
    main()
    print("CLOSED: setup isolation and shared delegation are optional and repeatable.")
