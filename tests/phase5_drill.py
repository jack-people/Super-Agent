"""Run one disposable synchronous PostgreSQL + HTTPS + Worker fault domain lab."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

import ingress_drill as ingress
from p3_container_drill import TEST_FILES


INIT = r"""
umask 077
printf '%s\n' "$PGPASSWORD" > /tmp/pass
initdb --no-locale -E UTF8 -U postgres --auth=scram-sha-256 --pwfile=/tmp/pass -D "$1" >/dev/null
cat >> "$1/postgresql.conf" <<'EOF'
listen_addresses='*'
shared_buffers='24MB'
synchronous_commit=remote_apply
synchronous_standby_names=sa_peer
wal_receiver_status_interval='1s'
wal_retrieve_retry_interval='1s'
wal_sender_timeout='5s'
EOF
printf 'host all all all scram-sha-256\nhost replication postgres all scram-sha-256\n' >> "$1/pg_hba.conf"
pg_ctl -D "$1" -l /tmp/server.log -w start
"""
CLONE = r"""
pg_basebackup -h "$2" -U postgres -c fast -D "$1" -X stream -C -S sa_peer
pg_verifybackup "$1"
cat >> "$1/postgresql.auto.conf" <<EOF

primary_slot_name='sa_peer'
primary_conninfo='host=$2 user=postgres application_name=sa_peer connect_timeout=2 sslmode=disable'
EOF
touch "$1/standby.signal"
pg_ctl -D "$1" -l /tmp/server.log -w start
for n in $(seq 1 80); do
    if psql -XAt -h "$2" -U postgres -c "SELECT 1 FROM pg_stat_replication WHERE state='streaming'
        AND sync_state='sync' AND replay_lsn IS NOT NULL" | grep -qx 1; then exit 0; fi
    sleep 0.2
done
exit 1
"""
STOP = r"""
pg_ctl -D "$1" -m "$2" -w stop
test ! -e "$1/postmaster.pid"
if pg_isready -h 127.0.0.1 -t 1; then exit 1; else test "$?" = 2; fi
"""
DETACH = r"""
echo "primary_conninfo=''" >> "$1/postgresql.auto.conf"
pg_ctl -D "$1" reload
for n in $(seq 1 50); do
    if psql -XAt -U postgres -c "SELECT current_setting('primary_conninfo')=''
        AND NOT EXISTS (SELECT 1 FROM pg_stat_wal_receiver)" | grep -qx t; then exit 0; fi
    sleep 0.2
done
exit 1
"""
PROMOTE = r"""
pg_ctl -D "$1" -w promote
psql -X -v ON_ERROR_STOP=1 -U postgres -c CHECKPOINT
"""
ARCHIVE = r"""
pg_basebackup -h db -U postgres -c fast -D "$1" -X stream
pg_verifybackup "$1"
pg_ctl -D "$1" -l /tmp/server.log -w start -o \
  "-c synchronous_standby_names='' -c primary_conninfo='' -c default_transaction_read_only=on"
"""


def build(root):
    command = ingress.build_lab(root, "sa-phase5-" + secrets.token_hex(8))
    path = Path(command[-1])
    lab = json.loads(path.read_text(encoding="utf-8"))
    services = lab["services"]
    password = services["db"]["environment"]["POSTGRES_PASSWORD"]
    del services["crossed"]
    for node in ("db", "peer", "archive"):
        services[node] = dict(image="postgres:19", user="postgres", entrypoint=["sleep", "infinity"],
                              environment=dict(PGPASSWORD=password, PGCONNECT_TIMEOUT="3"))
    # Never mount the checkout, its local configuration or a Docker socket.
    source = root / "src"
    for name in ("super_agent", "web"):
        shutil.copytree(ingress.ROOT / name, source / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (source / "tests").mkdir()
    for name in (*TEST_FILES, "phase5_client.py", "ingress_drill.py"):
        if name == "__init__.py":
            continue
        shutil.copy2(ingress.ROOT / "tests" / name, source / "tests" / name)
    lab["volumes"]["shared"] = {}
    for name in ("client", "coord-a", "coord-b", "worker-a", "worker-b", "reader", "api-a", "api-b"):
        service = services.setdefault(name, dict(image=ingress.APP, entrypoint=["sleep", "infinity"],
                                                 healthcheck={"disable": True}, volumes=[], environment={}))
        service["working_dir"] = "/src"
        service["volumes"].append(f"{source}:/src:ro")
        service["environment"].update(PGPASSWORD=password, PYTHONPATH="/src", PHASE5_LAB="1",
                                      SUPER_AGENT_DATABASE_URL="postgresql://postgres@db,peer/postgres")
        if not name.startswith("api-"):
            service["volumes"].append("shared:/var/lib/super-agent")
            if name != "client":
                service["entrypoint"] = ["python", "-u", "tests/phase5_client.py", name]
    path.write_text(json.dumps(lab), encoding="utf-8")
    return command, password


def run(root):
    command, password = build(root)

    def compose(*args, timeout=110):
        result = subprocess.run([*command, *args], cwd=ingress.ROOT, timeout=timeout, capture_output=True,
                                text=True, encoding="utf8", errors="replace")
        if result.returncode:
            detail = (result.stderr + result.stdout).replace(password, "[redacted]")
            raise AssertionError(f"{args[0]} failed: {detail[-1400:]}")
        return result.stdout.strip()

    def up(*names):
        compose("up", "--no-deps", "-d", "--pull", "never", *names)

    def pg(node, script, path, *extra):
        compose("exec", "-T", node, "sh", "-ec", script, "lab", "/tmp/" + path, *extra)

    def transition(action):
        print("Stage", action, flush=True)
        if action == "loss":
            # All three failures overlap. Never restart the old data directory.
            with ThreadPoolExecutor(3) as pool:
                stopped = pool.submit(pg, "db", STOP, "original", "immediate")
                killed = pool.submit(compose, "kill", "-s", "SIGKILL", "api-a", "gateway-a", "worker-a", "coord-a")
                pool.submit(compose, "exec", "-T", "client", "python", "-c",
                            "from pathlib import Path; p=Path('/var/lib/super-agent/snapshots'); "
                            "p.rename(p.with_name('offline'))").result()
                stopped.result()
                killed.result()
            pg("peer", DETACH, "replica")
        elif action == "return":
            compose("stop", "-t", "2", "coord-b")
            pg("peer", STOP, "replica", "fast")
            pg("db", DETACH, "fresh")
        elif action == "promote-peer":
            pg("peer", PROMOTE, "replica")
        elif action == "promote-db":
            pg("db", PROMOTE, "fresh")
        elif action == "rebuild-db":
            pg("db", CLONE, "fresh", "peer")
        elif action == "rebuild-peer":
            pg("peer", CLONE, "rebuilt", "db")
            compose("start", "api-a", "gateway-a", "coord-a")
        elif action == "archive":
            pg("archive", ARCHIVE, "restore")
        elif action == "reader":
            compose("up", "--no-deps", "--pull", "never", "--exit-code-from", "reader", "reader")
        elif action in ("worker-a", "coord-b", "worker-b"):
            up(action)
        else:
            raise AssertionError("unexpected control message")

    client = ["exec", "-T", "client", "python", "-u", "tests/phase5_client.py"]
    try:
        up("db", "peer", "archive", "client")
        pg("db", INIT, "original")
        pg("peer", CLONE, "replica", "db")
        api = json.loads(compose(*client, "seed"))
        (root / "api.json").write_text(json.dumps(api), encoding="utf-8")
        up("relay-a", "relay-b")
        up("api-a", "api-b", "coord-a")
        up("gateway-a", "gateway-b")
        up("entry")
        with subprocess.Popen([*command, *client, "verify"], cwd=ingress.ROOT, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, encoding="utf8") as proc:
            try:
                for line in proc.stdout:
                    if line.startswith("@"):
                        transition(line.strip()[1:])
                        proc.stdin.write("\n")
                        proc.stdin.flush()
                    else:
                        print(line.strip(), flush=True)
                if proc.wait(timeout=15):
                    raise AssertionError("verification failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
        logs = compose("logs", "--no-color", "gateway-b")
        assert "submissions/api-b status=200" in logs
        print("PASS HTTPS replay via gateway B and API B.")
    except BaseException:
        print(compose("logs", "--no-color", "--tail", "8", "worker-a", "worker-b", "coord-a",
                      "coord-b", "api-b", "reader").replace(password, "[redacted]")[-3900:])
        raise
    finally:
        compose("down", "-v", "--timeout", "2")


if __name__ == "__main__":
    if not __debug__ or sys.argv[1:]:
        raise SystemExit("Run without arguments with assertions enabled")
    with tempfile.TemporaryDirectory(prefix="sa-phase5-") as directory:
        run(Path(directory))
