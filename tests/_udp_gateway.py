"""A SOCKS5 gateway with a UDP relay, and a STUN responder, on loopback.

For the tests of the UDP-exit measurement (`invisible_core._udp_exit`). Nothing
here touches the internet: the "STUN servers" are sockets on 127.0.0.1 that
only the relay can be asked to reach, and every address a test reports as an
exit is chosen by the test.

What a test can make the gateway do:

* ``associate_reply``  the reply code of UDP ASSOCIATE (0 = granted, 7 = command not supported);
* ``drop_first``       the relay silently drops the first N datagrams sent to EACH destination
                       (a lost first datagram, a lost second one...);
* ``silent``           the relay swallows everything (a firewall that drops UDP);
* ``user``/``password`` the gateway demands them (method 0x02); without them it offers only 0x00 and
                       answers 0xFF to a client that does not offer it;
* ``unspecified_bnd``  BND.ADDR of the grant is 0.0.0.0, so the client must use the address it
                       reached the proxy at;
* ``hold``             a ``threading.Event``: the relay receives and records a datagram but forwards it (and so
                       answers it) only once the event is set: a slow proxy, a slow host;
* ``close_after_associate``  the gateway closes the control connection right after granting the association.

Everything it saw is kept: ``associates``, ``datagrams`` (destination, payload, as the relay received
them), ``credentials_seen``, and ``control_open_during_udp`` (was the TCP control connection still
open when a datagram came in: the association dies with it).

The relay reads on a thread of its own, so a datagram the product has already sent may not be in ``datagrams`` yet when
the product returns. A test that reads ``datagrams`` (or any other record) after the measurement waits first:
``wait_for_datagrams(n)`` or ``wait_until(predicate, what)``.
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

#: How long a test waits for the gateway's own thread to read what was already sent to it. It is a hang guard, not a
#: verdict: a healthy wait ends in microseconds, and a wait that runs out fails with what the gateway did see.
HANG_GUARD = 60

_MAGIC = b"\x21\x12\xa4\x42"


def _recv_exact(s: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


class FakeStun:
    """A UDP STUN server on loopback that answers every Binding request with
    ``mapped_ip``. ``wrong_txid`` answers with a transaction id that is not the
    request's; ``mode`` is ``xor`` (XOR-MAPPED-ADDRESS) or ``plain`` (MAPPED-ADDRESS)."""

    def __init__(self, mapped_ip: str, mapped_port: int = 40000, *, mode: str = "xor",
                 wrong_txid: bool = False, answer: bool = True):
        self.mapped_ip, self.mapped_port = mapped_ip, mapped_port
        self.mode, self.wrong_txid, self.answer = mode, wrong_txid, answer
        self.requests = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("127.0.0.1", 0))
        self.address: Tuple[str, int] = self._sock.getsockname()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                data, peer = self._sock.recvfrom(2048)
            except OSError:
                return
            if len(data) < 20 or data[0:2] != b"\x00\x01" or data[4:8] != _MAGIC:
                continue
            self.requests += 1
            if not self.answer:
                continue
            txid = data[8:20]
            if self.wrong_txid:
                txid = bytes(b ^ 0xFF for b in txid)
            ip = socket.inet_aton(self.mapped_ip)
            if self.mode == "xor":
                attr = (struct.pack("!HH", 0x0020, 8) + b"\x00\x01"
                        + struct.pack("!H", self.mapped_port ^ 0x2112)
                        + bytes(a ^ b for a, b in zip(ip, _MAGIC)))
            else:
                attr = (struct.pack("!HH", 0x0001, 8) + b"\x00\x01"
                        + struct.pack("!H", self.mapped_port) + ip)
            reply = b"\x01\x01" + struct.pack("!H", len(attr)) + _MAGIC + txid + attr
            try:
                self._sock.sendto(reply, peer)
            except OSError:
                return

    def close(self) -> None:
        self._sock.close()


#: What a test sends to `UdpGateway.relay_address` (SOCKS5 UDP framing, any destination) to know the relay has logged everything sent to it
#: before: one socket takes datagrams in the order they were sent. The relay logs it and does nothing else with it.
END_OF_THE_COUNT = b"end-of-the-count"


class UdpGateway:
    def __init__(self, *, associate_reply: int = 0, drop_first: int = 0, silent: bool = False,
                 user: Optional[str] = None, password: Optional[str] = None,
                 unspecified_bnd: bool = False, hold: Optional[threading.Event] = None,
                 close_after_associate: bool = False):
        self.hold, self.close_after_associate = hold, close_after_associate
        self.associate_reply, self.drop_first, self.silent = associate_reply, drop_first, silent
        self.user, self.password = user, password
        self.unspecified_bnd = unspecified_bnd
        self.associates = 0
        #: Where the relay of the last association listens: a test sends a marker there to know the relay has taken in everything
        #: sent before it (datagrams to one socket arrive in the order they were sent).
        self.relay_address: Optional[Tuple[str, int]] = None
        self.accepts = 0
        self.datagrams: List[Tuple[str, int, bytes]] = []
        self._read = threading.Condition()
        self.credentials_seen: List[Tuple[str, str]] = []
        self.control_open_during_udp: List[bool] = []
        self._per_destination: Dict[Tuple[str, int], int] = {}
        self._control_open = False
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self.port: int = self._listener.getsockname()[1]
        self._closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    # --- what the test hands to the product ---
    @property
    def proxy(self) -> dict:
        out = {"server": "socks5://127.0.0.1:%d" % self.port}
        if self.user is not None:
            out.update(username=self.user, password=self.password)
        return out

    def close(self) -> None:
        self._closed = True
        try:
            self._listener.close()
        except OSError:
            pass

    def wait_until(self, predicate: Callable[[List[Tuple[str, int, bytes]]], bool], what: str,
                   hang_guard: float = HANG_GUARD) -> None:
        """Block until ``predicate(datagrams)`` holds on what the relay has read so far. The bound is a hang guard
        only; if it runs out the test fails and says what the gateway had read."""
        end = time.monotonic() + hang_guard
        with self._read:
            while not predicate(list(self.datagrams)):
                left = end - time.monotonic()
                if left <= 0:
                    raise AssertionError("the gateway never read %s; it read %d datagram(s): %r"
                                         % (what, len(self.datagrams), [(h, p) for h, p, _ in self.datagrams]))
                self._read.wait(left)

    def wait_for_datagrams(self, n: int, hang_guard: float = HANG_GUARD) -> None:
        """Block until the relay has read at least ``n`` datagrams."""
        self.wait_until(lambda d: len(d) >= n, "%d datagram(s)" % n, hang_guard)

    def __enter__(self) -> "UdpGateway":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- the TCP side ---
    def _accept(self) -> None:
        while not self._closed:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self.accepts += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _greet(self, c: socket.socket) -> bool:
        ver, n = _recv_exact(c, 2)
        methods = _recv_exact(c, n)
        if ver != 5:
            return False
        if self.user is not None:
            if 2 not in methods:
                c.sendall(b"\x05\xff")
                return False
            c.sendall(b"\x05\x02")
            _recv_exact(c, 1)
            u = _recv_exact(c, _recv_exact(c, 1)[0]).decode()
            p = _recv_exact(c, _recv_exact(c, 1)[0]).decode()
            self.credentials_seen.append((u, p))
            ok = (u, p) == (self.user, self.password)
            c.sendall(b"\x01" + (b"\x00" if ok else b"\x01"))
            return ok
        if 0 not in methods:
            c.sendall(b"\x05\xff")
            return False
        c.sendall(b"\x05\x00")
        return True

    def _handle(self, c: socket.socket) -> None:
        try:
            c.settimeout(30)
            if not self._greet(c):
                return
            _ver, cmd, _rsv, atyp = _recv_exact(c, 4)
            if atyp == 1:
                _recv_exact(c, 4)
            elif atyp == 4:
                _recv_exact(c, 16)
            else:
                _recv_exact(c, _recv_exact(c, 1)[0])
            _recv_exact(c, 2)
            if cmd == 3:
                self._associate(c)
            else:
                c.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
        except (OSError, ConnectionError):
            pass
        finally:
            self._control_open = False
            try:
                c.close()
            except OSError:
                pass

    # --- the UDP side ---
    def _forward_when_released(self, out: socket.socket, payload: bytes, to: Tuple[str, int]) -> None:
        self.hold.wait(60)
        try:
            out.sendto(payload, to)
        except OSError:
            pass

    def _associate(self, c: socket.socket) -> None:
        self.associates += 1
        if self.associate_reply != 0:
            c.sendall(b"\x05" + bytes([self.associate_reply]) + b"\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        relay.bind(("127.0.0.1", 0))
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        out.bind(("127.0.0.1", 0))
        client: List[Optional[Tuple[str, int]]] = [None]
        bnd = "0.0.0.0" if self.unspecified_bnd else "127.0.0.1"
        self.relay_address = relay.getsockname()
        self._control_open = True
        c.sendall(b"\x05\x00\x00\x01" + socket.inet_aton(bnd) + struct.pack("!H", relay.getsockname()[1]))

        if self.close_after_associate:
            # Closed before any thread reads the relay: a datagram the product sends there is never answered. (With the threads
            # running first, a request could reach the STUN server and its answer come back before the close: a race.)
            relay.close()
            out.close()
            return

        def inbound() -> None:
            while True:
                try:
                    d, peer = relay.recvfrom(65536)
                except OSError:
                    return
                if len(d) < 10 or d[0:3] != b"\x00\x00\x00" or d[3] != 1:
                    continue
                if d[10:] == END_OF_THE_COUNT:
                    # A test's own marker: logged, and it is neither the client (the replies go to the product) nor forwarded.
                    self.datagrams.append((socket.inet_ntoa(d[4:8]), struct.unpack("!H", d[8:10])[0], d[10:]))
                    continue
                self.control_open_during_udp.append(self._control_open)
                client[0] = peer
                host, dport = socket.inet_ntoa(d[4:8]), struct.unpack("!H", d[8:10])[0]
                with self._read:
                    self.datagrams.append((host, dport, d[10:]))
                    self._read.notify_all()
                seen = self._per_destination.get((host, dport), 0) + 1
                self._per_destination[(host, dport)] = seen
                if self.silent or seen <= self.drop_first:
                    continue
                if self.hold is not None:
                    # Recorded now, forwarded when the event is set (a thread each: the relay goes on receiving).
                    threading.Thread(target=self._forward_when_released, args=(out, d[10:], (host, dport)),
                                     daemon=True).start()
                    continue
                try:
                    out.sendto(d[10:], (host, dport))
                except OSError:
                    pass

        def outbound() -> None:
            while True:
                try:
                    d, src = out.recvfrom(65536)
                except OSError:
                    return
                if client[0] is None:
                    continue
                hdr = b"\x00\x00\x00\x01" + socket.inet_aton(src[0]) + struct.pack("!H", src[1])
                try:
                    relay.sendto(hdr + d, client[0])
                except OSError:
                    pass

        threading.Thread(target=inbound, daemon=True).start()
        threading.Thread(target=outbound, daemon=True).start()
        try:  # the association lives as long as the control connection
            c.settimeout(None)
            while c.recv(1024):
                pass
        except OSError:
            pass
        finally:
            relay.close()
            out.close()
