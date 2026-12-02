"""A tiny scripted IMAP server so the client is tested through real imaplib."""

from __future__ import annotations

import contextlib
import re
import socket
import threading

_HEADER_FIELDS_RE = re.compile(rb"HEADER\.FIELDS \(([^)]*)\)", re.IGNORECASE)


def _uid_set(spec: str, known: list[int]) -> list[int]:
    top = max(known, default=0)
    wanted: set[int] = set()
    for part in spec.split(","):
        if ":" in part:
            low, high = (top if p == "*" else int(p) for p in part.split(":"))
            low, high = min(low, high), max(low, high)
            wanted.update(u for u in known if low <= u <= high)
        else:
            value = top if part == "*" else int(part)
            if value in known:
                wanted.add(value)
    return sorted(wanted)


class FakeImapServer:
    """Serves one mailbox over plain TCP on localhost and records commands."""

    def __init__(
        self,
        messages: dict[int, bytes] | None = None,
        *,
        folders: tuple[str, ...] = ("INBOX",),
        password: str = "secret",
        uid_validity: int = 42,
        metadata_after_literal: bool = False,
        send_uidnext: bool = True,
    ) -> None:
        self.messages = dict(messages or {})
        self.folders = folders
        self.password = password
        self.uid_validity = uid_validity
        self.metadata_after_literal = metadata_after_literal
        self.send_uidnext = send_uidnext
        self.commands: list[str] = []
        self.seen: set[int] = set()
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop accepting and wait for the server thread to finish."""
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)  # unblocks accept()
        self._sock.close()
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn, contextlib.suppress(OSError):
                self._session(conn)

    def _session(self, conn: socket.socket) -> None:
        reader = conn.makefile("rb")
        send = conn.sendall
        send(b"* OK fake IMAP ready\r\n")
        for raw in reader:
            line = raw.decode("utf-8").rstrip("\r\n")
            self.commands.append(line.split(" ", 1)[1] if " " in line else line)
            tag, _, rest = line.partition(" ")
            name, _, args = rest.partition(" ")
            name = name.upper()
            t = tag.encode()

            if name == "CAPABILITY":
                send(b"* CAPABILITY IMAP4rev1\r\n" + t + b" OK done\r\n")
            elif name == "LOGIN":
                if args.endswith('"' + self.password + '"'):
                    send(t + b" OK logged in\r\n")
                else:
                    send(t + b" NO [AUTHENTICATIONFAILED] bad credentials\r\n")
            elif name == "SELECT":
                folder = args.strip()
                if folder.startswith('"'):
                    folder = folder[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                if folder not in self.folders:
                    send(t + b" NO [NONEXISTENT] unknown mailbox\r\n")
                    continue
                send(f"* {len(self.messages)} EXISTS\r\n".encode())
                send(f"* OK [UIDVALIDITY {self.uid_validity}] ok\r\n".encode())
                if self.send_uidnext:
                    nxt = max(self.messages, default=0) + 1
                    send(f"* OK [UIDNEXT {nxt}] ok\r\n".encode())
                send(t + b" OK [READ-WRITE] selected\r\n")
            elif name == "UID":
                self._uid(send, t, args)
            elif name == "LOGOUT":
                send(b"* BYE bye\r\n" + t + b" OK bye\r\n")
                return
            else:
                send(t + b" BAD unknown command\r\n")

    def _uid(self, send, t: bytes, args: str) -> None:
        sub, _, rest = args.partition(" ")
        sub = sub.upper()
        known = sorted(self.messages)
        if sub == "SEARCH":
            if rest.upper().startswith("UID "):
                found = _uid_set(rest.split(" ", 1)[1], known)
            else:  # SINCE <date>: the fake returns everything
                found = known
            send(b"* SEARCH " + " ".join(map(str, found)).encode() + b"\r\n")
            send(t + b" OK search done\r\n")
        elif sub == "FETCH":
            spec, _, parts = rest.partition(" ")
            for seq, uid in enumerate(_uid_set(spec, known), start=1):
                raw = self.messages[uid]
                fields = _HEADER_FIELDS_RE.search(parts.encode())
                if fields:
                    names = {n.lower() for n in fields.group(1).split()}
                    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
                    kept, keep = [], False
                    for hline in head.splitlines():
                        if hline[:1] not in (b" ", b"\t"):
                            keep = hline.split(b":", 1)[0].strip().lower() in names
                        if keep:
                            kept.append(hline)
                    literal = b"\r\n".join(kept) + b"\r\n\r\n"
                    section = b"BODY[HEADER.FIELDS (" + fields.group(1) + b")]"
                else:
                    literal = raw
                    section = b"BODY[]"
                meta = f'UID {uid} INTERNALDATE "23-Nov-2026 10:00:0{uid % 10} +0000"'.encode()
                size = b"{" + str(len(literal)).encode() + b"}\r\n"
                prefix = f"* {seq} FETCH (".encode()
                if self.metadata_after_literal:
                    send(prefix + section + b" " + size + literal + b" " + meta + b")\r\n")
                else:
                    send(prefix + meta + b" " + section + b" " + size + literal + b")\r\n")
            send(t + b" OK fetch done\r\n")
        elif sub == "STORE":
            spec = rest.split(" ", 1)[0]
            if "\\Seen" in rest:
                self.seen.update(_uid_set(spec, known))
            send(t + b" OK store done\r\n")
        else:
            send(t + b" BAD unknown uid command\r\n")
