"""Where a SOCKS5 proxy's UDP leaves from, MEASURED, and declared with the proxy.

A page behind a proxy that grants SOCKS5 UDP ASSOCIATE, but whose UDP leaves from an address other than the TCP
exit, sees a server-reflexive candidate that is not the address of its HTTP: the classic leak. A home line has ONE
address. So the exit discovery the core already makes for the TCP side (:func:`invisible_core._geo.discover_egress_ip`:
address, zone, city) also measures the UDP side through the same proxy, and the answer travels IN THE
PROXY DECLARATION on the pipe: the optional field ``udp`` of ``Browser.setBrowserProxy`` and
``Browser.setContextProxy``, one of

    ``coherent``    a STUN Binding response came back through the relay and its mapped address IS the TCP exit
    ``no``          the proxy refused UDP (ASSOCIATE refused, or the method refused), or the UDP leaves from
                    ANOTHER address
    ``unmeasured``  the schedule of the exchange ended with no response, the control connection closed, or an error
                    before the answer
    (absent)        not a SOCKS5 proxy: nothing measured. The engine reads absent as ``no``

The engine acts on ``coherent`` only; ``no`` and ``unmeasured`` are both "a router that drops UDP". The distinction is
reported, not acted on: a silence is not a refusal. Only these three values (or none) are ever declared: a proxy goes to
the engine with its FINAL verdict, never with a promise of one (a page could see the hold).

NO DEADLINE OF OUR OWN
----------------------
A page must see a server-reflexive candidate or not depending on the proxy, never on the speed of the host that
measured it. Until 70.83.0 the measurement had a wall-clock budget of three seconds of its own: a host that took longer
to reach the proxy (a loaded runner, a slow first connection) read the same proxy as ``unmeasured`` and the page saw no
srflx. Now the exchange ends only by one of

* an answer (a Binding success: ``coherent`` or ``no``),
* a refusal (ASSOCIATE or the method refused: ``no``),
* the control connection closing (the association dies with it: ``unmeasured``),
* the schedule of nICEr, the STUN client of the engine (:func:`nicer_schedule`: the time Firefox itself gives a STUN
  server, 11.1 s): no response by then is the answer Firefox itself would get (``unmeasured``).

The verdict is an object (:class:`UdpVerdict`) that is final or not yet. WHAT A PAGE CAN SEE NEVER DEPENDS ON THE WAIT:
a launch (``prepare_session_geo``) and a context given a proxy (``Browser.new_context``) wait for the final value and
only then send the proxy, with it, to the engine. There is no value for "still running" on the pipe and no command that
completes a declaration later. A launch handed a verdict that is not final refuses (:func:`launch_proxy_command`).

Within one browser the final verdict of a proxy endpoint is kept (:class:`UdpExitCache`, held by the ``Browser``, gone
with it): only the first context with that proxy pays the wait.

The measurement is pure sockets (no third-party code), and it never resolves a name on the host: the STUN servers
are IP LITERALS. (The proxy itself is reached the way the TCP discovery reaches it.) The credentials are used on the
socket and nowhere else: not logged, not in the environment, not on a command line.

How it asks, and why
--------------------
TCP connect to the proxy, the greeting (method 0x02 offered with the credentials when there are any), UDP ASSOCIATE
(CMD 0x03, DST 0.0.0.0:0), then a STUN Binding request (RFC 5389/8489: the 20-byte header, the magic cookie
0x2112A442, a random 96-bit transaction id, no attributes) wrapped in the SOCKS5 UDP header (RSV 0x0000, FRAG 0x00,
ATYP 0x01, IPv4, port) and sent to the relay. The control connection stays open for the whole exchange: the
association dies with it.

RETRANSMISSION is nICEr's (:func:`nicer_schedule`): at 0, 100, 300, 700, 1500, 3100 and 6300 ms, the same transaction
id each time, so a lost first datagram still gives ``coherent``. EVERY transmission goes to BOTH servers, and not
alternately: alternating would give each server fewer transmissions and a dead server would cost a round; sending to
both gives each transmission two independent chances (a server down, a datagram lost, one anycast site slow). The
transaction id is per server and constant across retransmissions, so a reply says which server it came from and a
duplicate is harmless. The clock of the schedule starts with the exchange, connect and handshake included: what is due
while the association is not made goes out ONCE when it is (the engine holds its datagrams the same way). The exchange
ends at the end of nICEr's schedule, 11.1 s after it began, if nothing ended it before.

The comparison is on the address after ``ipaddress`` normalisation. IPv4 STUN only: when the TCP exit is IPv6 the
mapped IPv4 address differs from it and the answer is ``no`` (an IPv4-mapped IPv6 result never equals either).

THE SERVERS ARE AN EXPLICIT PARAMETER OF THE LAUNCH, never an environment variable and never a browser declaration.
:data:`DEFAULT_STUN_SERVERS` are the defaults; ``udp_stun_servers`` (a list of ``"ip:port"`` IPv4 literals) overrides them, and
is how a hermetic test points the measurement at a fake STUN only the relay can reach. It is a keyword of
``prepare_session_geo``, ``build_launch_plan``, ``get_default_stealth_prefs``, ``invisible_core.juggler.launch`` and, in the
Playwright wrapper, of ``InvisiblePlaywright(...)`` and ``launch_server(...)``, which keep it on the session so the
launch and every later ``new_context(proxy=...)`` measure with the SAME list. A name, an IPv6 literal or a bad port
raises ``ValueError`` naming ``udp_stun_servers``. The list is used by the Python process alone: it is not written
to the browser's environment, argv, prefs or pipe.
"""
from __future__ import annotations

import hashlib
import errno
import ipaddress
import logging
import os
import select
import socket
import struct
import threading
import time
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple, Union

from ._proxy import UDP_EXIT_VALUES, ProxyEndpoint, parse_proxy

log = logging.getLogger(__name__)

#: The two STUN servers asked when the launch names none: two public anycast STUN addresses, in the form the
#: ``udp_stun_servers`` parameter takes (``"ip:port"``, an IPv4 literal and a port: the core never resolves a name).
#: Two different anycast prefixes, so a lost datagram, a slow site or one prefix refused by the proxy's network does
#: not make the measurement blind. Source and date of verification are recorded in the study notes
#: (invisible_WebRTC/notes), not here. The addresses are not guaranteed by their operator: a change makes the answer
#: ``unmeasured``, never a wrong ``coherent``.
DEFAULT_STUN_SERVERS: Tuple[str, ...] = ("141.101.90.1:3478", "162.159.207.1:3478")

# ── the schedule: nICEr's, not ours ─────────────────────────────────────────
#: The STUN client of the engine (nICEr, `stun_client_ctx.cpp`, read at engine commit 2f8d1d70a7) retransmits a Binding
#: request on a timer that starts at ``rto_ms`` (100: the registry key of the retransmission timeout is never set) and
#: is multiplied by ``retransmission_backoff_factor`` (2.0) after every transmission, up to ``maximum_transmits`` (7:
#: `mStunClientMaxTransmits` in `nricectx.h`, the default of the pref); after the last transmission it waits another
#: ``maximum_transmits_timeout_ms`` (16 * rto) and gives up (`NR_STUN_CLIENT_STATE_TIMED_OUT`). The four numbers are
#: copied from there, with their names; a change of those lines of the engine is a change of these.
NICER_RTO_MS = 100
NICER_BACKOFF = 2.0
NICER_MAX_TRANSMITS = 7
NICER_FINAL_FACTOR = 16


def nicer_schedule(rto_ms: float = NICER_RTO_MS, backoff: float = NICER_BACKOFF,
                   max_transmits: int = NICER_MAX_TRANSMITS,
                   final_factor: float = NICER_FINAL_FACTOR) -> Tuple[Tuple[float, ...], float]:
    """When nICEr transmits a Binding request and when it gives up, in seconds from the first transmission: the timer
    of `nr_stun_client_send_request` after each transmission and the check of `nr_stun_client_timer_expired_cb`, as is."""
    sends = [0.0]
    elapsed_ms = 0.0
    timeout_ms = 0.0
    for sent in range(1, max_transmits + 1):
        if sent >= max_transmits:
            timeout_ms += final_factor * rto_ms          # the final timeout, after the last transmission
        elif timeout_ms:
            timeout_ms *= backoff                        # exponential backoff
        else:
            timeout_ms = rto_ms                          # the initial timeout
        elapsed_ms += timeout_ms
        if sent < max_transmits:
            sends.append(round(elapsed_ms / 1000.0, 6))
    return tuple(sends), round(elapsed_ms / 1000.0, 6)


#: When each round of the request is sent, in seconds from the start of the exchange, and when the exchange ends.
SCHEDULE, END = nicer_schedule()

COHERENT = "coherent"
NO = "no"
UNMEASURED = "unmeasured"
#: The values of the ``udp`` field.
VALUES = UDP_EXIT_VALUES
#: The final ones: what a verdict becomes (every value the field may carry).
FINAL_VALUES = UDP_EXIT_VALUES

_MAGIC = b"\x21\x12\xa4\x42"
_BINDING_REQUEST = b"\x00\x01\x00\x00" + _MAGIC
_BINDING_SUCCESS = 0x0101
_MAPPED_ADDRESS = 0x0001
_XOR_MAPPED_ADDRESS = 0x0020

Server = Tuple[str, int]


# ── the servers ─────────────────────────────────────────────────────────────
def _server(entry: Any) -> Server:
    """One server, from ``"ip:port"`` or from an ``(ip, port)`` pair; an IPv4 literal and a port, or ValueError."""
    try:
        if isinstance(entry, str):
            host, sep, port_text = entry.strip().rpartition(":")
            if not sep:
                raise ValueError("no port")
            port = int(port_text)
        else:
            host, port = entry
            port = int(port)
        address = ipaddress.ip_address(host)
        if address.version != 4:
            raise ValueError("IPv4 only")
        if not 1 <= port <= 65535:
            raise ValueError("port outside 1-65535")
    except (ValueError, TypeError) as exc:
        raise ValueError(
            "udp_stun_servers: %r is not an IPv4 literal with a port (\"ip:port\"), the form the STUN servers "
            "are given in: %s" % (entry, exc))
    return str(address), port


def stun_servers(udp_stun_servers: Optional[Sequence[Any]] = None) -> Tuple[Server, ...]:
    """The STUN servers the measurement asks: the ``udp_stun_servers`` parameter of the launch (``"ip:port"`` IPv4
    literals, validated: a name or a bad port raises ValueError naming the parameter), else :data:`DEFAULT_STUN_SERVERS`.
    ``None`` means the defaults; an EMPTY list is refused (it would measure nothing and say so late)."""
    if udp_stun_servers is None:
        return tuple(_server(entry) for entry in DEFAULT_STUN_SERVERS)
    if isinstance(udp_stun_servers, str):
        raise ValueError("udp_stun_servers: give a list of \"ip:port\" strings, not one string")
    servers = tuple(_server(entry) for entry in udp_stun_servers)
    if not servers:
        raise ValueError("udp_stun_servers: the list is empty; pass None for the defaults")
    return servers


# ── the exchange ────────────────────────────────────────────────────────────
class UdpProbe(NamedTuple):
    """What the exchange saw, before it is compared with the TCP exit.

    ``outcome``: ``mapped`` (a response; ``ip`` is its mapped address), ``refused`` (ASSOCIATE or the method
    refused), ``silent`` (the end of the schedule came with no response), ``closed`` (the proxy closed the control
    connection: the association is over) or ``error``."""

    outcome: str
    ip: Optional[str] = None


def _monotonic() -> float:
    """The clock of the exchange: one name, so that a test can move it."""
    return time.monotonic()


class _Budget:
    """The end of the exchange: ``seconds`` after it began (the end of nICEr's schedule, see :data:`END`)."""

    def __init__(self, seconds: float) -> None:
        self.start = _monotonic()
        self.end = self.start + seconds

    def left(self) -> float:
        return self.end - _monotonic()


class _Cancelled(Exception):
    """The caller cancelled the background UDP measurement."""


_IN_PROGRESS_ERRNOS = frozenset({
    errno.EINPROGRESS,
    errno.EWOULDBLOCK,
    errno.EALREADY,
    10035,  # WSAEWOULDBLOCK on Windows
    10036,  # WSAEINPROGRESS on Windows
})


def _connect_cancellable(
    host: str,
    port: int,
    budget: _Budget,
    cancel: Optional[threading.Event] = None,
) -> socket.socket:
    """Connect a TCP socket using non-blocking ``select`` slices so ``cancel`` aborts within ~50ms."""
    if cancel is not None and cancel.is_set():
        raise _Cancelled()
    if budget.left() <= 0:
        raise TimeoutError("end of the schedule")
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    last_err: Optional[OSError] = None
    for af, socktype, proto, _canonname, sa in infos:
        if cancel is not None and cancel.is_set():
            raise _Cancelled()
        if budget.left() <= 0:
            raise TimeoutError("end of the schedule")
        sock = socket.socket(af, socktype, proto)
        try:
            sock.setblocking(False)
            err = sock.connect_ex(sa)
            while err in _IN_PROGRESS_ERRNOS:
                if cancel is not None and cancel.is_set():
                    raise _Cancelled()
                left = budget.left()
                if left <= 0:
                    raise TimeoutError("end of the schedule")
                wait = min(left, 0.05) if cancel is not None else min(left, 0.1)
                _, writable, errored = select.select([], [sock], [sock], max(wait, 0.001))
                if cancel is not None and cancel.is_set():
                    raise _Cancelled()
                if writable or errored:
                    err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    break
            if err == 0:
                return sock
            last_err = OSError(err, os.strerror(err))
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        try:
            sock.close()
        except OSError:
            pass
    raise last_err or OSError("could not connect to proxy")


def _sendall_cancellable(
    sock: socket.socket,
    data: bytes,
    budget: _Budget,
    cancel: Optional[threading.Event] = None,
) -> None:
    sock.setblocking(False)
    view = memoryview(data)
    while view:
        if cancel is not None and cancel.is_set():
            raise _Cancelled()
        left = budget.left()
        if left <= 0:
            raise TimeoutError("end of the schedule")
        wait = min(left, 0.05) if cancel is not None else min(left, 0.1)
        _, writable, _ = select.select([], [sock], [], max(wait, 0.001))
        if cancel is not None and cancel.is_set():
            raise _Cancelled()
        if not writable:
            continue
        try:
            sent = sock.send(view)
        except BlockingIOError:
            continue
        if sent <= 0:
            raise ConnectionError("closed")
        view = view[sent:]


def _read(
    sock: socket.socket,
    n: int,
    budget: _Budget,
    cancel: Optional[threading.Event] = None,
) -> bytes:
    sock.setblocking(False)
    data = bytearray()
    while len(data) < n:
        if cancel is not None and cancel.is_set():
            raise _Cancelled()
        left = budget.left()
        if left <= 0:
            raise TimeoutError("end of the schedule")
        wait = min(left, 0.05) if cancel is not None else min(left, 0.1)
        readable, _, _ = select.select([sock], [], [], max(wait, 0.001))
        if cancel is not None and cancel.is_set():
            raise _Cancelled()
        if not readable:
            continue
        try:
            chunk = sock.recv(n - len(data))
        except BlockingIOError:
            continue
        if not chunk:
            raise ConnectionError("closed")
        data.extend(chunk)
    return bytes(data)


class _Refused(Exception):
    """The proxy said no to UDP: a reply code other than 0, or no method it accepts."""


def _associate(
    ctl: socket.socket,
    endpoint: ProxyEndpoint,
    budget: _Budget,
    cancel: Optional[threading.Event] = None,
) -> Tuple[str, int]:
    """Greeting, authentication and UDP ASSOCIATE on the control connection; the relay's (address, port)."""
    user = endpoint.username.encode("utf-8")
    password = endpoint.password.encode("utf-8")
    with_credentials = bool(user or password)
    _sendall_cancellable(ctl, b"\x05\x02\x00\x02" if with_credentials else b"\x05\x01\x00", budget, cancel)
    version, method = _read(ctl, 2, budget, cancel)
    if version != 5:
        raise ValueError("not a SOCKS5 proxy")
    if method == 0x02 and with_credentials:
        if len(user) > 255 or len(password) > 255:
            raise ValueError("credentials too long for the method")
        _sendall_cancellable(
            ctl,
            b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password,
            budget,
            cancel,
        )
        _, status = _read(ctl, 2, budget, cancel)
        if status != 0:
            raise _Refused()
    elif method != 0x00:
        raise _Refused()
    _sendall_cancellable(ctl, b"\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00", budget, cancel)
    version, reply, _rsv, atyp = _read(ctl, 4, budget, cancel)
    if version != 5:
        raise ValueError("not a SOCKS5 proxy")
    if reply != 0:
        raise _Refused()
    peer = ctl.getpeername()[0]
    if atyp == 1:
        host = socket.inet_ntoa(_read(ctl, 4, budget, cancel))
    elif atyp == 4:
        host = socket.inet_ntop(socket.AF_INET6, _read(ctl, 16, budget, cancel))
    elif atyp == 3:
        _read(ctl, _read(ctl, 1, budget, cancel)[0], budget, cancel)   # a NAME is never resolved here
        host = peer
    else:
        raise ValueError("unknown address type")
    port = struct.unpack("!H", _read(ctl, 2, budget, cancel))[0]
    if ipaddress.ip_address(host.split("%", 1)[0]).is_unspecified:
        host = peer          # a relay that names no address is reached where the proxy was
    return host, port


def _parse_reply(datagram: bytes, transaction_ids: Dict[bytes, Server]) -> Optional[str]:
    """The mapped address of a Binding success response to one of our requests, wrapped in the SOCKS5 UDP header;
    None for anything else."""
    if len(datagram) < 10 or datagram[0:2] != b"\x00\x00" or datagram[2] != 0:
        return None                           # RSV, and FRAG: a fragment is dropped
    atyp = datagram[3]
    if atyp == 1:
        offset = 10
    elif atyp == 4:
        offset = 22
    elif atyp == 3:
        offset = 5 + datagram[4] + 2
    else:
        return None
    stun = datagram[offset:]
    if len(stun) < 20:
        return None
    message_type, length = struct.unpack("!HH", stun[:4])
    transaction_id = stun[8:20]
    if (message_type != _BINDING_SUCCESS or stun[4:8] != _MAGIC
            or transaction_id not in transaction_ids or 20 + length > len(stun)):
        return None
    mapped = xor_mapped = None
    body, i = stun[20:20 + length], 0
    while i + 4 <= len(body):
        kind, size = struct.unpack("!HH", body[i:i + 4])
        value = body[i + 4:i + 4 + size]
        if len(value) < size:
            break
        if kind in (_MAPPED_ADDRESS, _XOR_MAPPED_ADDRESS) and len(value) >= 4:
            family, raw = value[1], value[4:]
            if kind == _XOR_MAPPED_ADDRESS:
                key = _MAGIC + transaction_id
                raw = bytes(a ^ b for a, b in zip(raw, key))
            try:
                if family == 1 and len(raw) == 4:
                    address = str(ipaddress.IPv4Address(raw))
                elif family == 2 and len(raw) == 16:
                    address = str(ipaddress.IPv6Address(raw))
                else:
                    address = None
            except ValueError:
                address = None
            if address is not None:
                if kind == _XOR_MAPPED_ADDRESS:
                    xor_mapped = address
                else:
                    mapped = address
        i += 4 + ((size + 3) & ~3)
    return xor_mapped or mapped


def _has_matching_family(tcp_exit_ip: Optional[str], servers: Sequence[Server]) -> bool:
    """Return True when ``tcp_exit_ip`` has an unknown IP family or shares an IP
    version with at least one STUN server in ``servers``."""
    raw = (tcp_exit_ip or "").strip()
    if not raw:
        return True
    try:
        exit_version = ipaddress.ip_address(raw).version
    except ValueError:
        return True
    for host, _port in servers:
        try:
            if ipaddress.ip_address(host).version == exit_version:
                return True
        except ValueError:
            continue
    return False


def probe_udp_exit(endpoint: ProxyEndpoint, servers: Sequence[Server], budget: Optional[float] = None,
                   schedule: Optional[Sequence[float]] = None,
                   cancel: Optional[threading.Event] = None) -> UdpProbe:
    """The exchange, for a SOCKS5 endpoint. Never raises: whatever goes wrong is an outcome.

    It ends by an answer, a refusal, the control connection closing, or the end of the schedule (``budget`` seconds
    after it began: :data:`END`, nICEr's, unless a test gives a shorter one with its own ``schedule``)."""
    if cancel is not None and cancel.is_set():
        return UdpProbe("cancelled")
    schedule = SCHEDULE if schedule is None else tuple(schedule)
    clock = _Budget(END if budget is None else budget)
    ctl: Optional[socket.socket] = None
    udp: Optional[socket.socket] = None
    try:
        ctl = _connect_cancellable(endpoint.host, endpoint.port, clock, cancel)
        relay = _associate(ctl, endpoint, clock, cancel)
        udp = socket.socket(socket.AF_INET6 if ":" in relay[0] else socket.AF_INET, socket.SOCK_DGRAM)
        # One transaction id per server, the same across retransmissions (ICE's rule).
        transaction_ids: Dict[bytes, Server] = {os.urandom(12): server for server in servers}
        requests: List[bytes] = []
        for transaction_id, (host, port) in transaction_ids.items():
            requests.append(b"\x00\x00\x00\x01" + socket.inet_aton(host) + struct.pack("!H", port)
                            + _BINDING_REQUEST + transaction_id)
        sent = 0
        while True:
            if cancel is not None and cancel.is_set():
                return UdpProbe("cancelled")
            elapsed = _monotonic() - clock.start
            left = clock.left()
            if left <= 0:
                return UdpProbe("silent")
            # What is due is sent ONCE, however many rounds of the schedule it covers: the rounds that fell due while
            # the association was being made are the same request, and the engine holds them as one.
            due = sum(1 for at in schedule if at <= elapsed)
            if due > sent:
                for request in requests:
                    udp.sendto(request, relay)
                sent = due
                continue
            wake = min(left, (schedule[sent] - elapsed) if sent < len(schedule) else left)
            slice_wait = min(wake, 0.05) if cancel is not None else wake
            ready, _, _ = select.select([udp, ctl], [], [], max(slice_wait, 0.001))
            if cancel is not None and cancel.is_set():
                return UdpProbe("cancelled")
            if udp in ready:
                try:
                    datagram, _source = udp.recvfrom(65535)
                except (socket.timeout, BlockingIOError, ConnectionResetError):
                    continue   # (Windows reports an ICMP port-unreachable of an earlier send as a reset)
                address = _parse_reply(datagram, transaction_ids)
                if address is not None:
                    return UdpProbe("mapped", address)
            if ctl in ready:
                # The control connection is readable: the proxy closed it (the association dies with it), or said
                # something nobody reads. An answer that came in the same instant was taken above.
                try:
                    ctl.settimeout(0.001)
                    if not ctl.recv(1024):
                        return UdpProbe("closed")
                except (BlockingIOError, socket.timeout):
                    pass
                except OSError:
                    return UdpProbe("closed")
    except _Cancelled:
        return UdpProbe("cancelled")
    except _Refused:
        return UdpProbe("refused")
    except TimeoutError:
        return UdpProbe("silent")
    except ConnectionError:
        return UdpProbe("closed")    # the proxy closed the control connection before the association was made
    except Exception as exc:  # noqa: BLE001 - an outcome, not a crash; the TYPE only: no text that could carry a secret
        log.debug("the UDP exit could not be measured: %s", type(exc).__name__)
        return UdpProbe("error")
    finally:
        for sock in (udp, ctl):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def judge(probe: UdpProbe, tcp_exit_ip: Optional[str]) -> str:
    """What a probe means for a proxy whose TCP exit is ``tcp_exit_ip``."""
    if probe.outcome == "refused":
        return NO
    if probe.outcome != "mapped" or probe.ip is None:
        return UNMEASURED
    try:
        exit_ip = ipaddress.ip_address((tcp_exit_ip or "").strip())
        mapped = ipaddress.ip_address(probe.ip)
    except ValueError:
        return UNMEASURED
    return COHERENT if mapped == exit_ip else NO


def _endpoint_to_measure(proxy: Optional[Dict[str, Any]]) -> Optional[ProxyEndpoint]:
    """The endpoint when it is a SOCKS5 proxy, else None (nothing to measure; also for one that cannot be read:
    the launch refuses that on its own)."""
    try:
        endpoint = parse_proxy(proxy)
    except ValueError:
        return None
    return endpoint if endpoint is not None and endpoint.type == "socks" else None


class UdpVerdict:
    """The UDP exit of a proxy: not final until the exchange ends, then one of :data:`FINAL_VALUES`, for good.
    Thread-safe.

    It is never declared while it is not final: whoever sends a proxy to the engine waits for it (:meth:`wait`) first,
    so what a page sees never depends on how fast the host got there."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._value: Optional[str] = None

    @property
    def value(self) -> Optional[str]:
        """The final value, or None while the exchange runs."""
        return self._value

    @property
    def final(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: Optional[float] = None) -> Optional[str]:
        """Block until the verdict is final (``timeout`` is the CALLER's, for a test or a client that gives up; the
        exchange itself has none); the final value, or None if the caller's timeout ended first."""
        self._done.wait(timeout)
        return self._value

    def finish(self, value: str) -> None:
        """Make the verdict final (once: a second call changes nothing)."""
        if value not in FINAL_VALUES:
            raise ValueError("a verdict ends as one of %r, not %r" % (FINAL_VALUES, value))
        with self._lock:
            if self._done.is_set():
                return
            self._value = value
            self._done.set()

    def __repr__(self) -> str:
        return "UdpVerdict(%s)" % (self._value or "not final")


def measure_udp_exit(proxy: Optional[Dict[str, Any]], tcp_exit_ip: Optional[str], *,
                     udp_stun_servers: Optional[Sequence[Any]] = None, budget: Optional[float] = None,
                     schedule: Optional[Sequence[float]] = None) -> Optional[str]:
    """``coherent`` / ``no`` / ``unmeasured`` for a SOCKS5 ``proxy`` (``{"server", "username", "password"}``) whose
    TCP exit is ``tcp_exit_ip``; None for any other proxy (nothing is measured and no field is declared).

    ``udp_stun_servers`` (``"ip:port"`` IPv4 literals) defaults to :data:`DEFAULT_STUN_SERVERS`. ``schedule`` and
    ``budget`` default to nICEr's (:data:`SCHEDULE`, :data:`END`): they are for a test that wants a shorter exchange.
    Blocks until the exchange ends."""
    servers = stun_servers(udp_stun_servers)
    endpoint = _endpoint_to_measure(proxy)
    if endpoint is None:
        return None
    if tcp_exit_ip is not None and not _has_matching_family(tcp_exit_ip, servers):
        log.debug("the UDP exit through the proxy: %s (no STUN server matches TCP exit IP family)", NO)
        return NO
    probe = probe_udp_exit(endpoint, servers, budget, schedule)
    verdict = judge(probe, tcp_exit_ip)
    log.debug("the UDP exit through the proxy: %s", verdict)
    return verdict


class PendingMeasurement:
    """A measurement running beside the TCP discovery. :meth:`verdict_for` gives the verdict once the TCP exit is
    known; :meth:`result` is that verdict, waited for."""

    def __init__(self, endpoint: ProxyEndpoint, servers: Sequence[Server], budget: Optional[float] = None,
                 schedule: Optional[Sequence[float]] = None) -> None:
        self._lock = threading.Lock()
        self._servers: Tuple[Server, ...] = tuple(servers)
        self._cancel = threading.Event()
        self._probe: Optional[UdpProbe] = None
        self._verdicts: List[Tuple[UdpVerdict, Optional[str]]] = []
        self._thread = threading.Thread(target=self._run, args=(endpoint, self._servers, budget, schedule),
                                        name="invisible-udp-exit", daemon=True)
        self._thread.start()

    def _run(self, endpoint, servers, budget, schedule) -> None:
        try:
            try:
                probe = probe_udp_exit(endpoint, servers, budget, schedule, cancel=self._cancel)
            except TypeError:
                probe = probe_udp_exit(endpoint, servers, budget, schedule)
        except BaseException:  # noqa: BLE001 - a verdict that never ends would hold a launch for good
            probe = UdpProbe("error")
        with self._lock:
            self._probe = probe
            waiting, self._verdicts = self._verdicts, []
        for verdict, tcp_exit_ip in waiting:
            self._settle(verdict, probe, tcp_exit_ip)

    @staticmethod
    def _settle(verdict: UdpVerdict, probe: UdpProbe, tcp_exit_ip: Optional[str]) -> None:
        final = judge(probe, tcp_exit_ip)
        log.debug("the UDP exit through the proxy: %s", final)
        verdict.finish(final)

    def cancel(self, join_timeout: float = 0.5) -> None:
        """Signal the background UDP probe to stop and optionally join its thread."""
        self._cancel.set()
        if (
            join_timeout is not None
            and join_timeout > 0
            and self._thread is not threading.current_thread()
        ):
            self._thread.join(timeout=join_timeout)

    def verdict_for(self, tcp_exit_ip: Optional[str]) -> UdpVerdict:
        """The verdict for a proxy whose TCP exit is ``tcp_exit_ip`` (None: not known). Never waits."""
        verdict = UdpVerdict()
        if tcp_exit_ip is not None and not _has_matching_family(tcp_exit_ip, self._servers):
            self.cancel(join_timeout=0.5)
            log.debug("the UDP exit through the proxy: %s (early exit: no STUN server matches TCP exit IP family)", NO)
            verdict.finish(NO)
            return verdict
        with self._lock:
            probe = self._probe
            if probe is None:
                self._verdicts.append((verdict, tcp_exit_ip))
        if probe is not None:
            self._settle(verdict, probe, tcp_exit_ip)
        return verdict

    def result(self, tcp_exit_ip: Optional[str]) -> str:
        """The final value. Waits for the exchange to end: it ends by itself (an answer, a refusal, the control
        connection closing, the end of nICEr's schedule)."""
        return self.verdict_for(tcp_exit_ip).wait()


def start_measurement(proxy: Optional[Dict[str, Any]],
                      udp_stun_servers: Optional[Sequence[Any]] = None) -> Optional[PendingMeasurement]:
    """Start measuring a SOCKS5 proxy's UDP exit on a thread, to be joined with the TCP exit once it is known;
    None when the proxy is not SOCKS5."""
    servers = stun_servers(udp_stun_servers)
    endpoint = _endpoint_to_measure(proxy)
    if endpoint is None:
        return None
    return PendingMeasurement(endpoint, servers)


# ── what a context's proxy costs ────────────────────────────────────────────
def _measured(proxy: Optional[Dict[str, Any]],
              udp_stun_servers: Optional[Sequence[Any]]) -> Tuple[Optional[str], bool]:
    """``(final value, conclusive)`` for ``proxy``, waiting for the exchange to end. ``conclusive`` is False when the TCP
    exit could not be discovered: the value is then ``unmeasured`` because nothing could be compared, which says
    nothing of the proxy's UDP, and no cache keeps it."""
    servers = stun_servers(udp_stun_servers)
    if _endpoint_to_measure(proxy) is None:
        return None, False
    from . import _geo
    pending = start_measurement(proxy, servers)
    exit_ip: Optional[str] = None
    try:
        exit_ip = _geo.discover_egress_ip(proxy)
    except Exception:  # noqa: BLE001 - without the TCP exit nothing can be compared: unmeasured
        exit_ip = None
    except BaseException:
        if pending is not None:
            pending.cancel(join_timeout=0.5)
        raise
    if exit_ip is None:
        verdict = pending.verdict_for(None)
        if verdict.wait(0.25) is None:
            pending.cancel(join_timeout=0.5)
            verdict.finish(UNMEASURED)
        return verdict.value or UNMEASURED, False
    return pending.result(exit_ip), True


def measure_proxy_udp(proxy: Optional[Dict[str, Any]],
                      udp_stun_servers: Optional[Sequence[Any]] = None) -> Optional[str]:
    """The FINAL ``udp`` field for ``proxy``, discovering what it needs: the TCP exit through the proxy (the core's own
    discovery, which has its own limits) and, beside it, the UDP exit, which has none. It returns when the exchange has
    ended: at most nICEr's schedule after the TCP exit is known. None for a proxy that is not SOCKS5.

    This is where the wait lives. Called BEFORE ``Browser.setContextProxy`` is sent, so the engine is never told a
    proxy without its verdict. Nothing is kept here: a :class:`UdpExitCache` is what a browser keeps."""
    return _measured(proxy, udp_stun_servers)[0]


class UdpExitCache:
    """The final verdicts a browser has measured, per proxy endpoint, for the life of that browser.

    The ``Browser`` holds one and it dies with it: the core keeps no memory of a verdict between two launches (the
    state is an object a browser owns, never a module's). The key is the endpoint's scheme, host and port and the
    IDENTITY of its credentials (a digest: the secret itself is never a key, a log line or a repr). Only a verdict that
    compared a TCP exit is kept (:func:`_measured`). Two contexts given the same endpoint at the same time run ONE
    measurement: the second waits for the first and reuses its value."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: Dict[Tuple[Any, ...], str] = {}
        self._flights: Dict[Tuple[Any, ...], threading.Lock] = {}

    @staticmethod
    def key(proxy: Optional[Dict[str, Any]]) -> Optional[Tuple[Any, ...]]:
        """``(scheme, host, port, credentials digest)`` of a SOCKS5 ``proxy``; None for any other."""
        endpoint = _endpoint_to_measure(proxy)
        if endpoint is None:
            return None
        identity = hashlib.sha256(
            endpoint.username.encode("utf-8") + b"\x00" + endpoint.password.encode("utf-8")).hexdigest()
        return (endpoint.type, endpoint.host, endpoint.port, identity)

    def remember(self, proxy: Optional[Dict[str, Any]], value: Optional[str]) -> None:
        """Keep a CONCLUSIVE final value measured elsewhere (the launch's geo step: ``coherent`` or ``no``)."""
        key = self.key(proxy)
        if key is not None and value in (COHERENT, NO):
            with self._lock:
                self._values.setdefault(key, value)

    def final_for(self, proxy: Optional[Dict[str, Any]],
                  udp_stun_servers: Optional[Sequence[Any]] = None) -> Optional[str]:
        """The final value for ``proxy``: the kept one at once, else measured (waiting for the end of the exchange) and
        kept. None for a proxy that is not SOCKS5."""
        key = self.key(proxy)
        if key is None:
            return None
        with self._lock:
            value = self._values.get(key)
            if value is not None:
                return value
            flight = self._flights.setdefault(key, threading.Lock())
        with flight:
            with self._lock:
                value = self._values.get(key)
            if value is not None:
                return value
            value, conclusive = _measured(proxy, udp_stun_servers)
            if value is not None and conclusive:
                with self._lock:
                    self._values[key] = value
            return value

    def __repr__(self) -> str:
        return "UdpExitCache(%d endpoints)" % len(self._values)


def _command(
    proxy: Dict[str, Any],
    udp: Any,
    *,
    connect_by_name: Optional[bool] = None,
    port80_connect: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """The engine command of ``proxy`` with ``udp`` as the measurement says. ``parse_proxy`` is the ONE reader of
    what the caller wrote and it never reads a ``udp`` key: the field comes from here and from nowhere else."""
    endpoint = parse_proxy(proxy)
    if endpoint is None:
        return None
    if endpoint.type == "socks":
        endpoint = endpoint._replace(udp=udp)
    if connect_by_name is not None:
        endpoint = endpoint._replace(connect_by_name=bool(connect_by_name))
    if port80_connect is not None:
        endpoint = endpoint._replace(port80_connect=bool(port80_connect))
    return endpoint.as_engine_command()


def context_proxy_command(proxy: Dict[str, Any], udp_stun_servers: Optional[Sequence[Any]] = None,
                          cache: Optional[UdpExitCache] = None, *,
                          connect_by_name: Optional[bool] = None,
                          port80_connect: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """The params of ``Browser.setContextProxy`` (without the context id) for ``proxy``: the proxy as
    ``parse_proxy(...).as_engine_command()`` renders it, and for a SOCKS5 one the FINAL ``udp`` (``unmeasured`` when the
    measurement could not run). It waits for the exchange to end, so the command is never sent before its verdict; with
    the browser's ``cache`` only the first context with an endpoint waits. Call it BEFORE the command is sent. Whatever
    the caller wrote under ``udp`` is not read. ValueError for a proxy that cannot be read."""
    endpoint = parse_proxy(proxy)
    if endpoint is None or endpoint.type != "socks":
        return _command(proxy, None, connect_by_name=connect_by_name, port80_connect=port80_connect)
    if cache is not None:
        value = cache.final_for(proxy, udp_stun_servers)
    else:
        value = measure_proxy_udp(proxy, udp_stun_servers)
    return _command(proxy, value or UNMEASURED, connect_by_name=connect_by_name, port80_connect=port80_connect)


def launch_proxy_command(proxy: Dict[str, Any], *,
                         udp_exit: Union[str, UdpVerdict, None] = None,
                         connect_by_name: Optional[bool] = None,
                         port80_connect: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """The params of ``Browser.setBrowserProxy`` for ``proxy``, WITHOUT touching the network.

    The measurement belongs to the launch's geo step (``prepare_session_geo``, beside the TCP discovery, which waits for
    it): its FINAL verdict (``SessionGeo.udp_exit``) is the ``udp_exit`` argument, handed here by whoever launches; a
    :class:`UdpVerdict` is accepted when it is final. A verdict that is not final, or a value that is not one of
    :data:`VALUES`, refuses with a ValueError: the proxy is declared once, with its verdict, never with a promise of
    one. ``unmeasured`` when none is given (a client that composed no session): never ``coherent`` without a
    measurement. Whatever the caller wrote under ``udp`` is not read."""
    endpoint = parse_proxy(proxy)
    if endpoint is None or endpoint.type != "socks":
        return _command(proxy, None, connect_by_name=connect_by_name, port80_connect=port80_connect)
    if isinstance(udp_exit, UdpVerdict):
        if not udp_exit.final:
            raise ValueError(
                "launch: the UDP verdict handed with the proxy is not final, the exchange is still running. A proxy "
                "is declared to the engine once, with its final verdict (%s): a page could see a hold otherwise. "
                "Wait for it before launching (UdpVerdict.wait()), or pass SessionGeo.udp_exit, which "
                "prepare_session_geo returns final. Rule: the proxy is declared with a final UDP verdict."
                % ", ".join(FINAL_VALUES))
        udp_exit = udp_exit.value
    if udp_exit is not None and udp_exit not in VALUES:
        raise ValueError(
            "launch: udp_exit=%r is not a verdict. The proxy's UDP exit is declared as one of %s, measured by "
            "prepare_session_geo (SessionGeo.udp_exit); pass that or nothing. Rule: the proxy is declared with a "
            "final UDP verdict." % (udp_exit, ", ".join(VALUES)))
    return _command(proxy, udp_exit or UNMEASURED, connect_by_name=connect_by_name, port80_connect=port80_connect)
