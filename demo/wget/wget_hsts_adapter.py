import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading

from otchri.adapter import Adapter, action


def _set_safe_umask():
    os.umask(0o022)


class WgetHttpsHsts(Adapter):
    """Drives GNU Wget HSTS database (--hsts-file) across HTTPS and HTTP requests to localhost."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_hsts_w{self.worker}_")
        self.hsts_path = os.path.join(self.tmpdir, "hsts")
        self.out_path = os.path.join(self.tmpdir, "out")
        self.cert_file = self.config["cert_file"]
        self.key_file = self.config["key_file"]
        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.load_cert_chain(self.cert_file, self.key_file)

        def _bind():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            s.listen(8)
            return s, s.getsockname()[1]

        self.sock_tls, self.port_tls = _bind()
        self.sock_other, self.port_other = _bind()

    def teardown(self):
        for s in (self.sock_tls, self.sock_other):
            try:
                s.close()
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def reset(self):
        for p in (self.hsts_path, self.out_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _read_hsts_entries(self):
        entries = []
        if not os.path.exists(self.hsts_path):
            return entries
        with open(self.hsts_path, encoding="latin-1") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    parts = line.split("\t")
                    if len(parts) >= 5:
                        port = int(parts[1])
                        port_label = "P1" if port == self.port_tls else ("P2" if port == self.port_other else "OTHER")
                        entries.append(
                            {
                                "host": parts[0],
                                "port_label": port_label,
                                "include_subdomains": parts[2],
                                "max_age": int(parts[4]),
                            }
                        )
        return entries

    def _advance_virtual_clock(self):
        """Backdate stored HSTS created timestamps by 10s so each step occurs in a newer logical second."""
        if not os.path.exists(self.hsts_path):
            return
        lines = []
        with open(self.hsts_path, encoding="latin-1") as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    parts = stripped.split("\t")
                    if len(parts) >= 5 and parts[3].isdigit():
                        parts[3] = str(max(1, int(parts[3]) - 10))
                        lines.append("\t".join(parts) + "\n")
                        continue
                lines.append(line)
        with open(self.hsts_path, "w", encoding="latin-1") as f:
            f.writelines(lines)
        os.chmod(self.hsts_path, 0o644)

    def _run_wget(self, sock, url, extra_flags, sts_header=None):
        self._advance_virtual_clock()
        obs = {}
        err_holder = []

        def _serve():
            try:
                sock.settimeout(3.0)
                conn, _ = sock.accept()
                conn.settimeout(2.0)
                first = conn.recv(1, socket.MSG_PEEK)
                is_tls = first == b"\x16"
                obs["transport"] = "TLS" if is_tls else "PLAIN"
                if is_tls:
                    c = self.ssl_ctx.wrap_socket(conn, server_side=True)
                else:
                    c = conn
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                hdr = f"Strict-Transport-Security: {sts_header}\r\n" if sts_header else ""
                resp = (
                    "HTTP/1.1 200 OK\r\n"
                    f"{hdr}"
                    "Content-Length: 2\r\n"
                    "Connection: close\r\n\r\nok"
                ).encode("latin-1")
                c.sendall(resp)
                c.close()
            except Exception as exc:
                err_holder.append(str(exc))

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        cmd = [
            "wget",
            "--no-config",
            "--no-proxy",
            "--no-netrc",
            "-q",
            "-O",
            self.out_path,
            "--tries=1",
            "--timeout=2",
            f"--hsts-file={self.hsts_path}",
        ] + extra_flags + [url]
        p = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=5,
            preexec_fn=_set_safe_umask,
        )
        t.join(timeout=3.0)
        return {
            "exit_code": p.returncode,
            "transport": obs.get("transport"),
            "entries": self._read_hsts_entries(),
            "server_error": err_holder[0] if err_holder else None,
        }

    @action(doc="Trusted HTTPS request to localhost:P1 with Strict-Transport-Security: max-age=3600")
    def https_sts_set(self):
        return self._run_wget(
            self.sock_tls,
            f"https://localhost:{self.port_tls}/set",
            [f"--ca-certificate={self.cert_file}"],
            sts_header="max-age=3600",
        )

    @action(doc="Trusted HTTPS request to localhost:P1 with Strict-Transport-Security: max-age=0 (must clear HSTS)")
    def https_sts_clear(self):
        return self._run_wget(
            self.sock_tls,
            f"https://localhost:{self.port_tls}/clear",
            [f"--ca-certificate={self.cert_file}"],
            sts_header="max-age=0",
        )

    @action(doc="Trusted HTTPS request to localhost:P1 with invalid duplicate max-age=3600; max-age=7200")
    def https_sts_dup(self):
        return self._run_wget(
            self.sock_tls,
            f"https://localhost:{self.port_tls}/dup",
            [f"--ca-certificate={self.cert_file}"],
            sts_header="max-age=3600; max-age=7200",
        )

    @action(doc="Untrusted HTTPS (--no-check-certificate) to localhost:P1 with max-age=3600 (RFC 6797 §8.1 forbids storing)")
    def https_untrusted_sts(self):
        return self._run_wget(
            self.sock_tls,
            f"https://localhost:{self.port_tls}/untrusted",
            ["--no-check-certificate"],
            sts_header="max-age=3600",
        )

    @action(doc="Plain HTTP URL http://localhost:P1/probe (observes whether HSTS upgrades to TLS)")
    def http_same_port(self):
        return self._run_wget(
            self.sock_tls,
            f"http://localhost:{self.port_tls}/probe",
            [f"--ca-certificate={self.cert_file}"],
        )

    @action(doc="Plain HTTP URL http://localhost:P2/probe on different port of same host localhost")
    def http_diff_port(self):
        return self._run_wget(
            self.sock_other,
            f"http://localhost:{self.port_other}/probe",
            [f"--ca-certificate={self.cert_file}"],
        )

    @action(doc="Plain HTTP URL http://localhost:P2/sts returning STS header over HTTP (RFC 6797 §8.1 must ignore)")
    def http_plain_sts(self):
        return self._run_wget(
            self.sock_other,
            f"http://localhost:{self.port_other}/sts",
            [f"--ca-certificate={self.cert_file}"],
            sts_header="max-age=3600",
        )
