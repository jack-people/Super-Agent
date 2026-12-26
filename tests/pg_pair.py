"""Disposable physical PostgreSQL pair. No existing data directory or server is accepted."""
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time
from uuid import uuid4


def wait(check, timeout=20):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if result := check():
            return result
        time.sleep(0.1)
    raise AssertionError("PostgreSQL pair did not converge")


def ports():
    with socket.socket() as a, socket.socket() as b, socket.socket() as c:
        for sock in (a, b, c):
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in (a, b, c)]


class Pair:
    def __init__(self, root):
        self.bin = Path(os.environ["SUPER_AGENT_TEST_PG_BIN"]).resolve(strict=True)
        self.root = root / uuid4().hex
        self.root.mkdir(mode=0o700)
        self.running = {}
        self.a, self.b, self.archive = ports()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        self.env["PGPASSWORD"] = secrets.token_urlsafe(32)
        self.env["PGCONNECT_TIMEOUT"] = "3"
        self.url = self.dsn(self.a, self.b)

    @staticmethod
    def dsn(*addresses):
        hosts = ",".join(f"127.0.0.1:{port}" for port in addresses)
        return f"postgresql://sa_lab@{hosts}/postgres?sslmode=disable"

    def command(self, name, *args):
        # On Windows a running postmaster can inherit pg_ctl's output pipes.
        log = self.root / (uuid4().hex + ".txt")
        with log.open("wb") as output:
            result = subprocess.run([self.bin / name, *args], env=self.env, stdout=output,
                                    stderr=subprocess.STDOUT, timeout=45, cwd=self.root, stdin=subprocess.DEVNULL,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode:
            detail = log.read_text(errors="replace").replace(self.env["PGPASSWORD"], "[redacted]")
            raise AssertionError(f"{name} failed: {detail[-700:]}")

    def init(self):
        path = self.root / "original"
        secret = self.root / "initial"
        secret.write_text(self.env["PGPASSWORD"] + "\n", encoding="ascii")
        try:
            self.command("initdb", "-D", path, "--no-locale", "-E", "UTF8", "-U", "sa_lab",
                         "--auth=scram-sha-256", "--pwfile", secret)
        finally:
            secret.unlink()
        with (path / "postgresql.conf").open("a", encoding="ascii") as f:
            f.write("""
listen_addresses='127.0.0.1'
unix_socket_directories=''
shared_buffers='24MB'
wal_level=replica
hot_standby=on
wal_receiver_status_interval='1s'
wal_retrieve_retry_interval='1s'
wal_sender_timeout='5s'
synchronous_commit=remote_apply
synchronous_standby_names=sa_peer
""")
        self.start(self.a, path)

    def start(self, port, path):
        assert port not in self.running and path.parent == self.root and path.is_dir()
        self.running[port] = path
        self.command("pg_ctl", "-D", path, "-l", self.root / f"{port}.log",
                     "-o", f"-p {port}", "-w", "-t", "25", "start")

    def stop(self, port, mode="fast"):
        path = self.running[port]
        self.command("pg_ctl", "-D", path, "-w", "-t", "25", "-m", mode, "stop")
        with socket.socket() as sock:
            sock.settimeout(1)
            if (path / "postmaster.pid").exists() or not sock.connect_ex(("127.0.0.1", port)):
                raise AssertionError("old server not isolated")
        del self.running[port]
        return path

    def backup(self, primary, *, replica=False):
        path = self.root / uuid4().hex
        self.command("pg_basebackup", "-D", path, "-d", self.dsn(primary), "-X", "stream", "-c", "fast",
                     *(["-C", "-S", "sa_peer"] if replica else []))
        self.command("pg_verifybackup", path)
        return path

    def clone(self, primary, port):
        # New directory, never boot the fenced data directory as a writer.
        path = self.backup(primary, replica=True)
        with (path / "postgresql.auto.conf").open("a", encoding="ascii") as f:
            f.write("\nprimary_slot_name='sa_peer'\n"
                    f"primary_conninfo='host=127.0.0.1 port={primary} user=sa_lab "
                    "application_name=sa_peer sslmode=disable connect_timeout=2'\n")
        (path / "standby.signal").touch()
        self.start(port, path)
        wait(lambda: self.scalar(primary, "SELECT 1 FROM pg_stat_replication WHERE sync_state='sync' "
                                          "AND state='streaming' AND replay_lsn IS NOT NULL"))

    def detach(self, old, new):
        # Prevent the WAL receiver from starting another connection attempt
        # between the operator's last check and promotion.
        if old in self.running or set(self.running) != {new}:
            raise AssertionError("old primary has not been stopped")
        path = self.running[new]
        with (path / "postgresql.auto.conf").open("a", encoding="ascii") as f:
            f.write("\nprimary_conninfo=''\n")
        self.command("pg_ctl", "-D", path, "reload")
        wait(lambda: self.scalar(new, "SELECT NOT EXISTS (SELECT 1 FROM pg_stat_wal_receiver) "
                                      "AND current_setting('primary_conninfo')=''"))

    def promote(self, old, new):
        if old in self.running or set(self.running) != {new}:
            raise AssertionError("old primary has not been stopped")
        if self.scalar(new, "SELECT current_setting('primary_conninfo')<>''"):
            raise AssertionError("upstream still configured")
        self.command("pg_ctl", "-D", self.running[new], "-w", "-t", "20", "promote")
        self.scalar(new, "CHECKPOINT")

    def scalar(self, port, query):
        import psycopg
        with psycopg.connect(self.dsn(port), password=self.env["PGPASSWORD"], autocommit=True,
                             connect_timeout=3, options="-c statement_timeout=5000") as conn:
            cur = conn.execute(query)
            return (cur.fetchone() or [None])[0] if cur.description else None

    def close(self):
        for port in list(self.running):
            if (self.running[port] / "postmaster.pid").exists():
                self.stop(port, "immediate")
