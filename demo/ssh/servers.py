"""Two SSH server implementations for the SSH demo: AsyncSSH and Paramiko, each on localhost with a test user, a
test key and an echo shell.

    python demo/ssh/servers.py asyncssh --port 2201 --keys /tmp/ssh-demo
    python demo/ssh/servers.py paramiko --port 2202 --keys /tmp/ssh-demo

The keys directory gets host_key, client_key and client_key.pub (created once, shared by both servers). The user
is `tester`, with password `secret` or client_key. The shell echoes each chunk of data and exits on EOF.
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import threading
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", message="DSA is deprecated")  # asyncssh's import-time warning

USER, PASSWORD = "tester", "secret"


def make_keys(keys: Path) -> None:
    import asyncssh

    keys.mkdir(parents=True, exist_ok=True)
    for name in ("host_key", "client_key"):
        if not (keys / name).exists():
            key = asyncssh.generate_private_key("ssh-ed25519")
            key.write_private_key(keys / name)
            (keys / name).chmod(0o600)
            key.write_public_key(keys / f"{name}.pub")


def run_asyncssh(port: int, keys: Path) -> None:
    import asyncssh

    client_key = asyncssh.read_public_key(keys / "client_key.pub")

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return True

        def validate_password(self, username: str, password: str) -> bool:
            return username == USER and password == PASSWORD

        def public_key_auth_supported(self) -> bool:
            return True

        def validate_public_key(self, username: str, key) -> bool:
            return username == USER and key == client_key

    async def shell(process: asyncssh.SSHServerProcess) -> None:
        try:
            while data := await process.stdin.read(4096):
                process.stdout.write(data)
        except asyncssh.BreakReceived:
            pass
        process.exit(0)

    async def main() -> None:
        await asyncssh.listen("127.0.0.1", port, server_factory=Server, server_host_keys=[str(keys / "host_key")],
                              process_factory=shell, encoding=None)
        print(f"asyncssh {asyncssh.__version__} listening on 127.0.0.1:{port}", flush=True)
        await asyncio.Event().wait()

    asyncio.run(main())


def run_paramiko(port: int, keys: Path) -> None:
    import paramiko

    host_key = paramiko.Ed25519Key(filename=str(keys / "host_key"))
    client_key = paramiko.Ed25519Key(filename=str(keys / "client_key"))

    class Server(paramiko.ServerInterface):
        def __init__(self) -> None:
            self.shell = threading.Event()

        def get_allowed_auths(self, username: str) -> str:
            return "publickey,password"

        def check_auth_password(self, username: str, password: str) -> int:
            ok = username == USER and password == PASSWORD
            return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

        def check_auth_publickey(self, username: str, key) -> int:
            ok = username == USER and key == client_key
            return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

        def check_channel_request(self, kind: str, chanid: int) -> int:
            if kind == "session":
                return paramiko.OPEN_SUCCEEDED
            return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

        def check_channel_pty_request(self, *args) -> bool:
            return True

        def check_channel_shell_request(self, channel) -> bool:
            threading.Thread(target=echo, args=(channel,), daemon=True).start()
            return True

    def echo(channel) -> None:
        try:
            while data := channel.recv(4096):
                channel.sendall(data)
            channel.send_exit_status(0)
        except OSError:
            pass
        finally:
            channel.close()

    def serve(conn: socket.socket) -> None:
        transport = paramiko.Transport(conn)
        transport.add_server_key(host_key)
        try:
            transport.start_server(server=Server())
            channels = []  # paramiko closes a channel when it is garbage collected
            while transport.is_active():
                if (channel := transport.accept(timeout=1)) is not None:
                    channels.append(channel)
        except (paramiko.SSHException, EOFError, OSError):
            pass
        finally:
            transport.close()

    listener = socket.create_server(("127.0.0.1", port), reuse_port=True)
    print(f"paramiko {paramiko.__version__} listening on 127.0.0.1:{port}", flush=True)
    while True:
        conn, _ = listener.accept()
        threading.Thread(target=serve, args=(conn,), daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("implementation", choices=["asyncssh", "paramiko"])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--keys", type=Path, required=True)
    args = parser.parse_args()
    make_keys(args.keys)
    {"asyncssh": run_asyncssh, "paramiko": run_paramiko}[args.implementation](args.port, args.keys)


if __name__ == "__main__":
    main()
