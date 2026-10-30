"""T0.2 probe: SSH key auth -> DOCKER_HOST=ssh:// -> run container + exec -> structured output.

Usage:
    uv run python scripts/t02_docker_probe.py

Prereq (one-time, human per SPEC 7.1):
    type %USERPROFILE%\\.ssh\\id_ed25519.pub | ssh litmus-vm "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"

DoD (SPEC T0.2): exec returns structured output (JSON with exit code / stdout).
"""
import json
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8")

DOCKER = r"C:\Users\ZZCstupid\AppData\Local\Microsoft\WinGet\Links\docker.exe"
VM_ALIAS = "litmus-vm"
DOCKER_HOST = f"ssh://{VM_ALIAS}"
IMAGE = "python:3.12-slim"
NAME = "litmus-probe"


def run(cmd: list, env_extra: dict | None = None, timeout: int = 300) -> tuple[int, str]:
    import os

    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    p = subprocess.run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, env=env)
    return p.returncode, (p.stdout + p.stderr).strip()


results = {}

# 1. SSH key auth (BatchMode = fail instead of hanging on a password prompt)
rc, out = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", VM_ALIAS,
               "echo SSH_KEY_OK && docker --version"], timeout=30)
results["ssh_key_auth"] = {"ok": rc == 0 and "SSH_KEY_OK" in out, "detail": out[:200]}
if not results["ssh_key_auth"]["ok"]:
    print(json.dumps({"PROBE": "FAIL", "step": "ssh_key_auth", "detail": out[:300],
                      "hint": "VM down, or run the one-time key setup from SPEC 7.1"}, ensure_ascii=False))
    sys.exit(1)

# 2. docker reachable over DOCKER_HOST=ssh://
rc, out = run([DOCKER, "version", "--format", "{{.Server.Version}}"], env_extra={"DOCKER_HOST": DOCKER_HOST}, timeout=60)
results["docker_over_ssh"] = {"ok": rc == 0, "server_version": out[:80] if rc == 0 else out[:200]}

# 3. run a container + exec + structured output
rc, out = run([DOCKER, "run", "-d", "--name", NAME, IMAGE, "sleep", "60"],
              env_extra={"DOCKER_HOST": DOCKER_HOST}, timeout=300)
results["run_container"] = {"ok": rc == 0, "container_id": out[:12] if rc == 0 else ""}
try:
    exec_cmd = ["docker", "exec", NAME, "python", "-c",
                "import json,sys; print(json.dumps({'probe':'exec_ok','python':sys.version.split()[0]}))"]
    rc2, out2 = run([DOCKER] + exec_cmd[1:], env_extra={"DOCKER_HOST": DOCKER_HOST}, timeout=60)
    parsed = None
    try:
        parsed = json.loads(out2.splitlines()[-1] if out2 else "")
    except (ValueError, IndexError):
        pass
    results["exec_structured"] = {"ok": rc2 == 0 and parsed is not None, "exit_code": rc2,
                                  "parsed": parsed, "raw": out2[:200]}
finally:
    run([DOCKER, "rm", "-f", NAME], env_extra={"DOCKER_HOST": DOCKER_HOST}, timeout=60)
    results["cleanup"] = {"ok": True}

all_ok = all(v.get("ok") for v in results.values())
print(json.dumps({"PROBE": "PASS" if all_ok else "FAIL", "steps": results}, ensure_ascii=False, indent=2))
sys.exit(0 if all_ok else 1)
