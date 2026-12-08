"""A small REAL mail server for ``verify_live_mail.py --dry-run`` and ``evals/test_live_mail_dryrun.py``.

Not a mock: it listens on real loopback TCP ports (19900-19999) with implicit TLS, a self-signed CA the clients must trust
(certificate verification stays ON in the code under test) and speaks enough SMTP (EHLO/AUTH PLAIN|LOGIN/MAIL/RCPT/DATA)
and IMAP (LOGIN/LIST with ``\\Sent`` special-use/SELECT/EXAMINE/UID SEARCH/UID FETCH/NOOP/LOGOUT) for stdlib ``smtplib`` and
``imaplib`` to drive it. Behaviours that matter to the checks:

* it counts every SMTP ``DATA`` transaction (``data_transactions``): the independent witness that nothing was sent twice;
* like Gmail it files each authenticated submission into the sender's Sent folder (``auto_file_sent``);
* ``UID SEARCH UID n:*`` returns the last message even when n is above every UID (RFC 3501 quirk), so a client that fails to
  filter ``uid > high-water mark`` would re-ingest it;
* ``BODY.PEEK[]`` leaves the ``\\Seen`` flag alone, ``BODY[]`` sets it (tests assert polling never marks mail read);
* ``bump_uidvalidity`` simulates a mailbox whose UIDVALIDITY changed (UIDs renumbered);
* plus-addressing like Gmail: a recipient ``user+tag@domain`` is delivered to the ``user@domain`` mailbox (the ``To:``
  header is left as written), so ONE account can play both Amber and the "vendor";
* ``rewrite_from=True`` replaces a submitted ``From:`` that is not the authenticated login with the login (what Gmail does
  for an address it does not accept as a send-as alias); the default keeps the client's ``From:``.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import email
import email.utils
import ipaddress
import re
import ssl
import tempfile
import threading
from dataclasses import dataclass, field
from email.utils import formatdate
from pathlib import Path
from typing import Any

from _mail_ports import free_port  # noqa: F401  (re-exported)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SENT = "[Gmail]/Sent Mail"
INBOX = "INBOX"
_TOK = re.compile(r'"(?:[^"\\]|\\.)*"|\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)|\S+')


def make_tls_material(out: Path) -> tuple[Path, Path, Path]:
    """Self-signed CA + a 127.0.0.1/localhost server cert. Returns (ca.pem, server.pem, server.key)."""
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "amber-live-mail-sim-ca")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
          .not_valid_after(now + dt.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    out.mkdir(parents=True, exist_ok=True)
    ca_p, crt_p, key_p = out / "ca.pem", out / "server.pem", out / "server.key"
    ca_p.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    crt_p.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
    key_p.chmod(0o600)
    return ca_p, crt_p, key_p


@dataclass
class Msg:
    uid: int
    raw: bytes
    when: dt.datetime
    flags: set[str] = field(default_factory=set)


@dataclass
class Folder:
    uidvalidity: int = 1
    next_uid: int = 1
    msgs: list[Msg] = field(default_factory=list)

    def add(self, raw: bytes) -> Msg:
        m = Msg(self.next_uid, raw, dt.datetime.now(dt.UTC).replace(microsecond=0))
        self.next_uid += 1
        self.msgs.append(m)
        return m


def _hdr(raw: bytes, name: str) -> str:
    return (email.message_from_bytes(raw).get(name) or "").strip()


class SimMailServer:
    def __init__(self, accounts: dict[str, str], *, auto_file_sent: bool = True, workdir: Path | None = None,
                 rewrite_from: bool = False) -> None:
        self.accounts = dict(accounts)
        self.auto_file_sent = auto_file_sent
        self.rewrite_from = rewrite_from
        self.boxes: dict[str, dict[str, Folder]] = {u: {INBOX: Folder(), SENT: Folder()} for u in accounts}
        self.data_transactions: list[dict[str, Any]] = []
        self.auth_failures = 0
        self.imap_commands: list[str] = []
        self._tmp = tempfile.TemporaryDirectory(prefix="amber-sim-tls-") if workdir is None else None
        self.workdir = Path(self._tmp.name if self._tmp else workdir)  # type: ignore[arg-type]
        self.ca_file, self._crt, self._key = make_tls_material(self.workdir)
        self.smtp_port = self.imap_port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------------------------------------- lifecycle
    def start(self) -> SimMailServer:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self._crt, self._key)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="mail-sim", daemon=True)
        self._thread.start()

        async def go() -> None:
            self.smtp_port = free_port()
            self._servers.append(await asyncio.start_server(self._smtp, "127.0.0.1", self.smtp_port, ssl=ctx))
            self.imap_port = free_port({self.smtp_port})
            self._servers.append(await asyncio.start_server(self._imap, "127.0.0.1", self.imap_port, ssl=ctx))
        asyncio.run_coroutine_threadsafe(go(), self._loop).result(15)
        return self

    def stop(self) -> None:
        if self._loop is None:
            return

        async def down() -> None:
            for s in self._servers:
                s.close()
        asyncio.run_coroutine_threadsafe(down(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(10)
        self._loop = None
        if self._tmp:
            self._tmp.cleanup()

    def __enter__(self) -> SimMailServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def write_account_file(self, user: str, path: Path) -> Path:
        path.write_text(f"host=127.0.0.1\nimap_port={self.imap_port}\nsmtp_port={self.smtp_port}\nuser={user}\n"
                        f"password={self.accounts[user]}\nca_file={self.ca_file}\ntimeout=15\n")
        path.chmod(0o600)
        return path

    # ---------------------------------------------------------------------------------------------- test helpers
    def count(self, user: str, folder: str, *, key: str | None = None, message_id: str | None = None) -> int:
        n = 0
        for m in list(self.boxes[user][folder].msgs):
            if key and _hdr(m.raw, "X-Amber-Key") != key:
                continue
            if message_id and _hdr(m.raw, "Message-ID") != message_id:
                continue
            n += 1
        return n

    def bump_uidvalidity(self, user: str, folder: str = INBOX) -> None:
        """Renumber every UID and change UIDVALIDITY, as a server does after a mailbox rebuild."""
        f = self.boxes[user][folder]
        f.uidvalidity += 1
        f.next_uid = 1000
        for m in f.msgs:
            m.uid = f.next_uid
            f.next_uid += 1

    def inject(self, user: str, raw: bytes, folder: str = INBOX) -> Msg:
        return self.boxes[user][folder].add(raw)

    # ---------------------------------------------------------------------------------------------- SMTP
    async def _smtp(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        async def say(s: str) -> None:
            w.write(s.encode() + b"\r\n")
            await w.drain()
        user: str | None = None
        mail_from, rcpts = "", []
        try:
            await say("220 sim.invalid ESMTP ready")
            while (line := await r.readline()):
                text = line.decode("utf-8", "replace").strip()
                cmd = text.split(" ", 1)[0].upper()
                if cmd in ("EHLO", "HELO"):
                    await say("250-sim.invalid\r\n250-AUTH PLAIN LOGIN\r\n250 8BITMIME")
                elif cmd == "AUTH":
                    parts = text.split()
                    mech = parts[1].upper() if len(parts) > 1 else ""
                    creds: tuple[str, str] | None = None
                    if mech == "PLAIN":
                        blob = parts[2] if len(parts) > 2 else None
                        if blob is None:
                            await say("334 ")
                            blob = (await r.readline()).decode().strip()
                        _, u, p = base64.b64decode(blob).decode().split("\0")
                        creds = (u, p)
                    elif mech == "LOGIN":
                        await say("334 " + base64.b64encode(b"Username:").decode())
                        u = base64.b64decode((await r.readline()).strip()).decode()
                        await say("334 " + base64.b64encode(b"Password:").decode())
                        p = base64.b64decode((await r.readline()).strip()).decode()
                        creds = (u, p)
                    if creds and self.accounts.get(creds[0]) == creds[1]:
                        user = creds[0]
                        await say("235 2.7.0 Authentication successful")
                    else:
                        self.auth_failures += 1
                        await say("535 5.7.8 Authentication credentials invalid")
                elif cmd == "MAIL":
                    if user is None:
                        await say("530 5.7.0 Authentication required")
                        continue
                    mail_from = text[text.index(":") + 1:].strip().strip("<>").split(">")[0]
                    rcpts = []
                    await say("250 OK")
                elif cmd == "RCPT":
                    rcpts.append(text[text.index(":") + 1:].strip().strip("<>").split(">")[0].lower())
                    await say("250 OK")
                elif cmd == "DATA":
                    await say("354 End data with <CR><LF>.<CR><LF>")
                    buf = bytearray()
                    while True:
                        ln = await r.readline()
                        if not ln or ln == b".\r\n":
                            break
                        buf += ln[1:] if ln.startswith(b"..") else ln
                    raw = bytes(buf)
                    self._deliver(user or "", mail_from, rcpts, raw)
                    await say("250 2.0.0 OK queued")
                elif cmd == "RSET":
                    mail_from, rcpts = "", []
                    await say("250 OK")
                elif cmd == "NOOP":
                    await say("250 OK")
                elif cmd == "QUIT":
                    await say("221 Bye")
                    break
                else:
                    await say("502 5.5.2 command not recognized")
        except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            w.close()

    @staticmethod
    def base_address(addr: str) -> str:
        """``user+tag@domain`` -> ``user@domain`` (plus-addressing), lower-cased."""
        local, at, dom = addr.strip().lower().partition("@")
        return local.split("+", 1)[0] + at + dom

    def _deliver(self, sender: str, mail_from: str, rcpts: list[str], raw: bytes) -> None:
        if self.rewrite_from and sender:
            msg = email.message_from_bytes(raw)
            if email.utils.parseaddr(msg.get("From", ""))[1].lower() != sender.lower():
                msg.replace_header("From", sender)
                raw = msg.as_bytes()
        self.data_transactions.append({"sender": sender, "mail_from": mail_from, "rcpts": list(rcpts),
                                       "message_id": _hdr(raw, "Message-ID"), "x_amber_key": _hdr(raw, "X-Amber-Key"),
                                       "from": _hdr(raw, "From")})
        for box in dict.fromkeys(self.base_address(rc) for rc in rcpts):  # one copy per mailbox, like Gmail
            if box in self.boxes:
                self.boxes[box][INBOX].add(raw)
        if self.auto_file_sent and sender in self.boxes:
            self.boxes[sender][SENT].add(raw)

    # ---------------------------------------------------------------------------------------------- IMAP
    async def _imap(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        user: str | None = None
        sel: Folder | None = None

        def out(s: str | bytes) -> None:
            w.write(s.encode() if isinstance(s, str) else s)
        try:
            out("* OK [CAPABILITY IMAP4rev1 UIDPLUS] sim ready\r\n")
            await w.drain()
            while (line := await r.readline()):
                parts = _TOK.findall(line.decode("utf-8", "replace").strip())
                if len(parts) < 2:
                    out("* BAD empty\r\n")
                    await w.drain()
                    continue
                tag, cmd, args = parts[0], parts[1].upper(), parts[2:]
                self.imap_commands.append(cmd)
                un = lambda s: re.sub(r"\\(.)", r"\1", s[1:-1]) if s.startswith('"') else s  # noqa: E731
                if cmd == "CAPABILITY":
                    out("* CAPABILITY IMAP4rev1 UIDPLUS\r\n" + f"{tag} OK done\r\n")
                elif cmd == "LOGIN":
                    u, p = (un(a) for a in args[:2])
                    if self.accounts.get(u) == p:
                        user = u
                        out(f"{tag} OK LOGIN completed\r\n")
                    else:
                        self.auth_failures += 1
                        out(f"{tag} NO [AUTHENTICATIONFAILED] invalid credentials\r\n")
                elif cmd == "LIST" and user:
                    out(f'* LIST (\\HasNoChildren) "/" "{INBOX}"\r\n* LIST (\\HasNoChildren \\Sent) "/" "{SENT}"\r\n'
                        f"{tag} OK done\r\n")
                elif cmd in ("SELECT", "EXAMINE") and user:
                    name = un(args[0])
                    f = self.boxes[user].get(name)
                    if f is None:
                        out(f"{tag} NO no such mailbox\r\n")
                    else:
                        sel = f
                        out(f"* {len(f.msgs)} EXISTS\r\n* 0 RECENT\r\n* OK [UIDVALIDITY {f.uidvalidity}] ok\r\n"
                            f"* OK [UIDNEXT {f.next_uid}] ok\r\n* FLAGS (\\Seen)\r\n"
                            f"{tag} OK [{'READ-ONLY' if cmd == 'EXAMINE' else 'READ-WRITE'}] done\r\n")
                elif cmd == "UID" and user and sel is not None and args:
                    sub = args[0].upper()
                    if sub == "SEARCH":
                        uids = self._search(sel, args[1:])
                        out("* SEARCH" + "".join(f" {u}" for u in uids) + f"\r\n{tag} OK SEARCH done\r\n")
                    elif sub == "FETCH":
                        self._fetch(out, sel, un(args[1]), args[2])
                        out(f"{tag} OK FETCH done\r\n")
                    else:
                        out(f"{tag} BAD unsupported UID command\r\n")
                elif cmd == "NOOP":
                    out(f"{tag} OK done\r\n")
                elif cmd == "CLOSE":
                    sel = None
                    out(f"{tag} OK done\r\n")
                elif cmd == "LOGOUT":
                    out(f"* BYE bye\r\n{tag} OK LOGOUT done\r\n")
                    await w.drain()
                    break
                else:
                    out(f"{tag} BAD unsupported or not authenticated\r\n")
                await w.drain()
        except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            w.close()

    @staticmethod
    def _uidset(spec: str, top: int) -> list[tuple[int, int]]:
        ranges = []
        for part in spec.split(","):
            a, _, b = part.partition(":")
            lo = top if a == "*" else int(a)
            hi = (top if b == "*" else int(b)) if b else lo
            ranges.append((min(lo, hi), max(lo, hi)))  # RFC 3501: "n:*" with n > max still matches the last message
        return ranges

    def _search(self, f: Folder, crit: list[str]) -> list[int]:
        top = max((m.uid for m in f.msgs), default=0)
        picked = list(f.msgs)
        i = 0
        while i < len(crit):
            c = crit[i].upper()
            if c == "UID":
                rng = self._uidset(crit[i + 1], top)
                picked = [m for m in picked if any(lo <= m.uid <= hi for lo, hi in rng)]
                i += 2
            elif c == "HEADER":
                name, val = crit[i + 1], crit[i + 2].strip('"')
                picked = [m for m in picked if val.lower() in _hdr(m.raw, name).lower()]
                i += 3
            elif c == "ALL":
                i += 1
            else:
                raise ValueError(f"unsupported search key {c}")
        return [m.uid for m in picked]

    def _fetch(self, out: Any, f: Folder, uidspec: str, items: str) -> None:
        top = max((m.uid for m in f.msgs), default=0)
        rng = self._uidset(uidspec, top)
        for seq, m in enumerate(f.msgs, 1):
            if not any(lo <= m.uid <= hi for lo, hi in rng):
                continue
            want = items.strip("()").upper()
            head = f"* {seq} FETCH (UID {m.uid}"
            if "FLAGS" in want:
                head += " FLAGS (" + " ".join(sorted(m.flags)) + ")"
            if "INTERNALDATE" in want:
                head += ' INTERNALDATE "' + m.when.strftime("%d-%b-%Y %H:%M:%S +0000") + '"'
            body: bytes | None = None
            label = ""
            hf = re.search(r"BODY(?:\.PEEK)?\[HEADER\.FIELDS \(([^)]*)\)\]", items, re.I)
            if hf:
                names = {n.upper() for n in hf.group(1).split()}
                msg = email.message_from_bytes(m.raw)
                lines = [f"{k}: {v}" for k, v in msg.items() if k.upper() in names]
                body, label = ("\r\n".join(lines) + "\r\n\r\n").encode(), f"BODY[HEADER.FIELDS ({hf.group(1)})]"
            elif re.search(r"BODY\.PEEK\[\]", items, re.I):
                body, label = m.raw, "BODY[]"
            elif re.search(r"BODY\[\]", items, re.I):
                body, label = m.raw, "BODY[]"
                m.flags.add("\\Seen")
            if body is not None:
                out(head.encode() + f" {label} {{{len(body)}}}\r\n".encode() + body + b")\r\n")
            else:
                out(head + ")\r\n")


def raw_message(*, frm: str, to: str, subject: str, body: str, message_id: str, in_reply_to: str | None = None) -> bytes:
    h = [f"From: {frm}", f"To: {to}", f"Subject: {subject}", f"Message-ID: {message_id}", f"Date: {formatdate()}"]
    if in_reply_to:
        h += [f"In-Reply-To: {in_reply_to}", f"References: {in_reply_to}"]
    return ("\r\n".join(h) + "\r\n\r\n" + body + "\r\n").encode()
