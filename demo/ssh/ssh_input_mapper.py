"""Otchri input mapper: an SSH client that speaks the protocol message by message.

Own packet layer (no paramiko Transport), so messages can be sent in any order:
  kex curve25519-sha256, cipher aes128-ctr, mac hmac-sha2-256, no compression.

Protocol state is kept honestly:
  * outbound packets use the new keys once we sent NEWKEYS after a key exchange whose keys we derived,
    inbound packets once the server's NEWKEYS arrived (per direction, as in RFC 4253 7.3);
  * an input that cannot be built properly (NEWKEYS without kex, UA_PK without session id, CH_DATA
    without channel) is still sent as the message it names;
  * strict kex (config strict=True): our KEXINIT carries kex-strict-c-v00@openssh.com; when the server's
    first KEXINIT carries kex-strict-s-v00@openssh.com, sequence numbers are reset to 0 after every
    NEWKEYS sent or received.

Config: host, port, user, password, client_key, reset_to ('connect' | 'kex' | 'auth'), strict (bool),
quiet (s of silence that ends a step), max_wait (s, upper bound of a step).
"""
import base64
import hashlib
import hmac
import os
import select
import socket
import struct
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, x25519
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from otchri.input_mapper import InputMapper, action

NAMES = {
    1: "DISCONNECT", 2: "IGNORE", 3: "UNIMPL", 4: "DEBUG", 5: "SR_REQUEST", 6: "SR_ACCEPT", 7: "EXT_INFO",
    20: "KEXINIT", 21: "NEWKEYS", 30: "KEX30", 31: "KEX31",
    50: "UA_REQUEST", 51: "UA_FAILURE", 52: "UA_SUCCESS", 53: "UA_BANNER", 60: "UA_60",
    80: "GLOBAL_REQUEST", 81: "REQUEST_SUCCESS", 82: "REQUEST_FAILURE",
    90: "CH_OPEN", 91: "CH_OPEN_SUCCESS", 92: "CH_OPEN_FAILURE", 93: "CH_WINDOW_ADJUST", 94: "CH_DATA",
    95: "CH_EXTENDED_DATA", 96: "CH_EOF", 97: "CH_CLOSE", 98: "CH_REQUEST", 99: "CH_SUCCESS",
    100: "CH_FAILURE",
}
HOSTKEY_ALGS = ["ssh-ed25519", "ecdsa-sha2-nistp256", "rsa-sha2-512", "rsa-sha2-256", "ssh-rsa"]
CLIENT_VERSION = b"SSH-2.0-OtchriClient_1.0"


def u32(n):
    return struct.pack(">I", n & 0xFFFFFFFF)


def sstr(b):
    if isinstance(b, str):
        b = b.encode()
    return u32(len(b)) + b


def namelist(items):
    return sstr(",".join(items))


def boolean(v):
    return b"\x01" if v else b"\x00"


def mpint(n):
    if n == 0:
        return u32(0)
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return sstr(b)


class Reader:
    def __init__(self, data):
        self.d, self.i = data, 0

    def byte(self):
        v = self.d[self.i]
        self.i += 1
        return v

    def u32(self):
        if self.i + 4 > len(self.d):
            raise ValueError("short")
        v = struct.unpack(">I", self.d[self.i:self.i + 4])[0]
        self.i += 4
        return v

    def string(self):
        n = self.u32()
        if self.i + n > len(self.d):
            raise ValueError("short")
        v = self.d[self.i:self.i + n]
        self.i += n
        return v

    def bool(self):
        return self.byte() != 0

    def namelist(self):
        s = self.string().decode()
        return s.split(",") if s else []


def load_key(path):
    data = open(path, "rb").read()
    if b"OPENSSH PRIVATE KEY" in data:
        return serialization.load_ssh_private_key(data, password=None)
    return serialization.load_pem_private_key(data, password=None)


def pub_blob(key):
    line = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    kt, b64 = line.split()[:2]
    return kt.decode(), base64.b64decode(b64)


def sig_alg(key):
    if isinstance(key, rsa.RSAPrivateKey):
        return "rsa-sha2-256"
    return pub_blob(key)[0]


def sign(key, data):
    alg = sig_alg(key)
    if isinstance(key, ed25519.Ed25519PrivateKey):
        return sstr(alg) + sstr(key.sign(data))
    if isinstance(key, rsa.RSAPrivateKey):
        return sstr(alg) + sstr(key.sign(data, padding.PKCS1v15(), hashes.SHA256()))
    if isinstance(key, ec.EllipticCurvePrivateKey):
        h = {256: hashes.SHA256(), 384: hashes.SHA384(), 521: hashes.SHA512()}[key.curve.key_size]
        r, s = decode_dss_signature(key.sign(data, ec.ECDSA(h)))
        return sstr(alg) + sstr(mpint(r) + mpint(s))
    raise ValueError("unsupported key type")


class SSHClient(InputMapper):
    def setup(self):
        c = self.config
        self.host = c.get("host", "127.0.0.1")
        self.port = int(c["port"])
        self.user = c.get("user", "tester")
        self.password = c.get("password", "secret")
        self.reset_to = c.get("reset_to", "connect")
        self.strict_opt = bool(c.get("strict", False))
        self.quiet = float(c.get("quiet", 0.2))
        self.max_wait = float(c.get("max_wait", 3.0))
        self.client_key = load_key(c["client_key"])
        self.other_key = ed25519.Ed25519PrivateKey.generate()  # not authorized on the servers
        self.sock = None

    # ------------------------------------------------------------------ connection lifecycle
    def _close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _init_state(self):
        self.rbuf = b""
        self.eof = False
        self.closed = False
        self.seq_in = self.seq_out = 0
        self.enc_out = self.mac_out = None
        self.dec_in = self.mac_in = None
        self.in_head = None
        self.pending_out = self.pending_in = None
        self.session_id = None
        self.I_C = self.I_S = None
        self.V_S = None
        self.kex_priv = self.Q_C = None
        self.strict = False
        self.server_kexinit_seen = False
        self.local_chan = 0
        self.remote_chan = None

    def reset(self):
        self._close()
        self._init_state()
        self.sock = socket.create_connection((self.host, self.port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.sendall(CLIENT_VERSION + b"\r\n")
        self._read_version()
        self._expect("KEXINIT")
        if self.reset_to in ("kex", "auth"):
            self._send(self._kexinit())
            self._send(self._kex30())
            self._expect("NEWKEYS")
            self._send(bytes([21]))
            self._collect(self.quiet, self.max_wait)
        if self.reset_to == "auth":
            self._send(bytes([5]) + sstr("ssh-userauth"))
            self._expect("SR_ACCEPT")
            self._send(self._ua("password", boolean(False) + sstr(self.password)))
            self._expect("UA_SUCCESS")
            self._collect(self.quiet, self.max_wait)
        if self.closed:
            raise RuntimeError("connection closed during reset")

    def _read_version(self):
        deadline = time.monotonic() + self.max_wait
        while True:
            while b"\n" in self.rbuf:
                line, self.rbuf = self.rbuf.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if line.startswith(b"SSH-"):
                    self.V_S = line
                    return
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError("no server version string")
            r, _, _ = select.select([self.sock], [], [], left)
            if r:
                data = self.sock.recv(65536)
                if not data:
                    raise RuntimeError("closed before version string")
                self.rbuf += data

    def _expect(self, name):
        deadline = time.monotonic() + self.max_wait
        seen = []
        while time.monotonic() < deadline and not self.closed:
            seen += self._collect(self.quiet, deadline - time.monotonic())
            if any(m["name"] == name for m in seen):
                return seen
        raise RuntimeError(f"reset: expected {name}, got {[m['name'] for m in seen]} closed={self.closed}")

    def _mark_closed(self):
        self.closed = True
        self._close()

    # ------------------------------------------------------------------ packet layer
    def _send(self, payload):
        bs = 16 if self.enc_out else 8
        padlen = bs - (5 + len(payload)) % bs
        if padlen < 4:
            padlen += bs
        pkt = u32(1 + len(payload) + padlen) + bytes([padlen]) + payload + os.urandom(padlen)
        if self.enc_out:
            mac = hmac.new(self.mac_out, u32(self.seq_out) + pkt, hashlib.sha256).digest()
            data = self.enc_out.update(pkt) + mac
        else:
            data = pkt
        self.seq_out = (self.seq_out + 1) & 0xFFFFFFFF
        if payload[:1] == bytes([21]):  # NEWKEYS sent: switch outbound keys (if any were derived)
            if self.pending_out:
                self.enc_out, self.mac_out = self.pending_out
                self.pending_out = None
            if self.strict:
                self.seq_out = 0
        self.sock.sendall(data)

    def _parse_packet(self):
        if self.dec_in is None:
            if len(self.rbuf) < 5:
                return None
            plen = struct.unpack(">I", self.rbuf[:4])[0]
            if plen > 256 * 1024 or plen < 1:
                raise ValueError(f"bad packet length {plen}")
            if len(self.rbuf) < 4 + plen:
                return None
            pkt, self.rbuf = self.rbuf[:4 + plen], self.rbuf[4 + plen:]
        else:
            if self.in_head is None:
                if len(self.rbuf) < 16:
                    return None
                self.in_head = self.dec_in.update(self.rbuf[:16])
                self.rbuf = self.rbuf[16:]
            plen = struct.unpack(">I", self.in_head[:4])[0]
            if plen > 256 * 1024 or plen < 12:
                raise ValueError(f"bad packet length {plen}")
            rest = 4 + plen - 16
            if len(self.rbuf) < rest + 32:
                return None
            body = self.dec_in.update(self.rbuf[:rest])
            mac = self.rbuf[rest:rest + 32]
            self.rbuf = self.rbuf[rest + 32:]
            pkt = self.in_head + body
            self.in_head = None
            exp = hmac.new(self.mac_in, u32(self.seq_in) + pkt, hashlib.sha256).digest()
            if not hmac.compare_digest(exp, mac):
                raise ValueError("MAC mismatch")
        padlen = pkt[4]
        payload = pkt[5:len(pkt) - padlen]
        self.seq_in = (self.seq_in + 1) & 0xFFFFFFFF
        return payload

    def _collect(self, quiet, max_wait):
        """Read and process packets until `quiet` seconds without data or `max_wait` in total."""
        msgs = []
        start = last = time.monotonic()
        while True:
            try:
                while True:
                    p = self._parse_packet()
                    if p is None:
                        break
                    msgs.append(self._handle(p))
                    last = time.monotonic()
            except Exception as e:  # undecryptable input: report it and give up the connection
                msgs.append({"name": "BAD_PACKET", "num": -1, "error": repr(e)})
                self.eof = True
            if self.eof:
                self._mark_closed()
                break
            wait = min(last + quiet, start + max_wait) - time.monotonic()
            if wait <= 0:
                break
            r, _, _ = select.select([self.sock], [], [], wait)
            if not r:
                continue
            try:
                data = self.sock.recv(65536)
            except OSError:
                data = b""
            if not data:
                self.eof = True
                continue
            self.rbuf += data
            last = time.monotonic()
        return msgs

    def _handle(self, payload):
        num = payload[0] if payload else -1
        m = {"name": NAMES.get(num, f"MSG{num}"), "num": num}
        try:
            r = Reader(payload)
            r.byte()
            if num == 20:
                self.I_S = payload
                r.i += 16
                kex_algs = r.namelist()
                m["strict"] = "kex-strict-s-v00@openssh.com" in kex_algs
                if not self.server_kexinit_seen:
                    self.server_kexinit_seen = True
                    self.strict = self.strict_opt and m["strict"]
            elif num == 31:
                k_s = r.string()
                q_s = r.string()
                m["keys"] = self._derive_keys(k_s, q_s)
            elif num == 21:
                if self.pending_in:
                    self.dec_in, self.mac_in = self.pending_in
                    self.pending_in = None
                if self.strict:
                    self.seq_in = 0
            elif num == 1:
                m["reason"] = r.u32()
                m["desc"] = r.string().decode(errors="replace")
            elif num == 3:
                m["seq"] = r.u32()
            elif num == 6:
                m["service"] = r.string().decode(errors="replace")
            elif num == 51:
                m["methods"] = r.string().decode(errors="replace")
                m["partial"] = r.bool()
            elif num == 80:
                m["request"] = r.string().decode(errors="replace")
            elif num == 91:
                r.u32()
                self.remote_chan = r.u32()
            elif num == 92:
                r.u32()
                m["reason"] = r.u32()
            elif num in (94, 95):
                r.u32()
                if num == 95:
                    r.u32()
                m["len"] = len(r.string())
            elif num == 98:
                r.u32()
                m["request"] = r.string().decode(errors="replace")
        except Exception as e:
            m["parse_error"] = repr(e)
        return m

    def _derive_keys(self, k_s, q_s):
        if self.kex_priv is None or self.I_C is None or self.I_S is None:
            return False
        try:
            shared = self.kex_priv.exchange(x25519.X25519PublicKey.from_public_bytes(q_s))
        except Exception:
            return False
        K = mpint(int.from_bytes(shared, "big"))
        H = hashlib.sha256(sstr(CLIENT_VERSION) + sstr(self.V_S) + sstr(self.I_C) + sstr(self.I_S)
                           + sstr(k_s) + sstr(self.Q_C) + sstr(q_s) + K).digest()
        if self.session_id is None:
            self.session_id = H

        def d(letter, n):
            return hashlib.sha256(K + H + letter + self.session_id).digest()[:n]

        iv_c, iv_s, k_c, k_sv, m_c, m_s = d(b"A", 16), d(b"B", 16), d(b"C", 16), d(b"D", 16), d(b"E", 32), d(b"F", 32)
        self.pending_out = (Cipher(algorithms.AES(k_c), modes.CTR(iv_c)).encryptor(), m_c)
        self.pending_in = (Cipher(algorithms.AES(k_sv), modes.CTR(iv_s)).decryptor(), m_s)
        return True

    # ------------------------------------------------------------------ message builders
    def _kexinit(self):
        kex = ["curve25519-sha256", "curve25519-sha256@libssh.org"]
        if self.strict_opt:
            kex.append("kex-strict-c-v00@openssh.com")
        p = (bytes([20]) + os.urandom(16) + namelist(kex) + namelist(HOSTKEY_ALGS)
             + namelist(["aes128-ctr"]) * 2 + namelist(["hmac-sha2-256"]) * 2 + namelist(["none"]) * 2
             + namelist([]) * 2 + boolean(False) + u32(0))
        self.I_C = p
        return p

    def _kex30(self):
        self.kex_priv = x25519.X25519PrivateKey.generate()
        self.Q_C = self.kex_priv.public_key().public_bytes(serialization.Encoding.Raw,
                                                           serialization.PublicFormat.Raw)
        return bytes([30]) + sstr(self.Q_C)

    def _ua(self, method, extra):
        return bytes([50]) + sstr(self.user) + sstr("ssh-connection") + sstr(method) + extra

    def _ua_pk(self, key):
        _, blob = pub_blob(key)
        body = self._ua("publickey", boolean(True) + sstr(sig_alg(key)) + sstr(blob))
        return body + sstr(sign(key, sstr(self.session_id or b"") + body))

    def _rc(self):
        return u32(self.remote_chan if self.remote_chan is not None else 0)

    def _step(self, build):
        if self.closed:
            return {"before": True, "msgs": [], "closed": True}
        payload = build()
        try:
            self._send(payload)
        except OSError:
            self.eof = True
        msgs = self._collect(self.quiet, self.max_wait)
        return {"before": False, "msgs": msgs, "closed": self.closed}

    # ------------------------------------------------------------------ transport inputs
    @action(doc="SSH_MSG_KEXINIT (curve25519-sha256, aes128-ctr, hmac-sha2-256; strict marker if configured)")
    def KEXINIT(self):
        return self._step(self._kexinit)

    @action(doc="SSH_MSG_KEX_ECDH_INIT with a fresh curve25519 key")
    def KEX30(self):
        return self._step(self._kex30)

    @action(doc="SSH_MSG_NEWKEYS; switches outbound keys if a key exchange produced them")
    def NEWKEYS(self):
        return self._step(lambda: bytes([21]))

    @action(doc="SSH_MSG_SERVICE_REQUEST ssh-userauth")
    def SR_AUTH(self):
        return self._step(lambda: bytes([5]) + sstr("ssh-userauth"))

    @action(doc="SSH_MSG_SERVICE_REQUEST ssh-connection")
    def SR_CONN(self):
        return self._step(lambda: bytes([5]) + sstr("ssh-connection"))

    @action(doc="SSH_MSG_IGNORE")
    def IGNORE(self):
        return self._step(lambda: bytes([2]) + sstr(b""))

    @action(doc="SSH_MSG_UNIMPLEMENTED")
    def UNIMPL(self):
        return self._step(lambda: bytes([3]) + u32(0))

    @action(doc="SSH_MSG_DEBUG")
    def DEBUG(self):
        return self._step(lambda: bytes([4]) + boolean(False) + sstr("otchri") + sstr(""))

    @action(doc="SSH_MSG_DISCONNECT (by application)")
    def DISCONNECT(self):
        return self._step(lambda: bytes([1]) + u32(11) + sstr("bye") + sstr(""))

    # ------------------------------------------------------------------ authentication inputs
    @action(doc="USERAUTH_REQUEST publickey, signed with the authorized client key")
    def UA_PK_OK(self):
        return self._step(lambda: self._ua_pk(self.client_key))

    @action(doc="USERAUTH_REQUEST publickey, signed with an unauthorized key")
    def UA_PK_NOK(self):
        return self._step(lambda: self._ua_pk(self.other_key))

    @action(doc="USERAUTH_REQUEST password, correct")
    def UA_PW_OK(self):
        return self._step(lambda: self._ua("password", boolean(False) + sstr(self.password)))

    @action(doc="USERAUTH_REQUEST password, wrong")
    def UA_PW_NOK(self):
        return self._step(lambda: self._ua("password", boolean(False) + sstr("wrong-password")))

    @action(doc="USERAUTH_REQUEST none")
    def UA_NONE(self):
        return self._step(lambda: self._ua("none", b""))

    # ------------------------------------------------------------------ connection inputs
    def _ch_open(self):
        p = bytes([90]) + sstr("session") + u32(self.local_chan) + u32(2 ** 21) + u32(32768)
        self.local_chan += 1
        return p

    @action(doc="CHANNEL_OPEN session (fresh local channel id)")
    def CH_OPEN(self):
        return self._step(self._ch_open)

    @action(doc="CHANNEL_REQUEST pty-req want_reply on the last opened server channel")
    def CH_REQUEST_PTY(self):
        return self._step(lambda: bytes([98]) + self._rc() + sstr("pty-req") + boolean(True) + sstr("vt100")
                          + u32(80) + u32(24) + u32(0) + u32(0) + sstr(b"\x00"))

    @action(doc="CHANNEL_REQUEST shell want_reply (diagnostic only, not in the learned alphabets)")
    def CH_SHELL(self):
        return self._step(lambda: bytes([98]) + self._rc() + sstr("shell") + boolean(True))

    @action(doc="CHANNEL_DATA 'hello\\n'")
    def CH_DATA(self):
        return self._step(lambda: bytes([94]) + self._rc() + sstr(b"hello\n"))

    @action(doc="CHANNEL_EOF")
    def CH_EOF(self):
        return self._step(lambda: bytes([96]) + self._rc())

    @action(doc="CHANNEL_CLOSE")
    def CH_CLOSE(self):
        return self._step(lambda: bytes([97]) + self._rc())
