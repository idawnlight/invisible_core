"""Proxy translation: ONE reading of the endpoint, ONE road to the engine.

⛔ THERE USED TO BE THREE ROADS FOR ONE FACT - where does this session's
traffic go - and the scheme picked between them. SOCKS was routed by writing
``network.proxy.*``; HTTP/HTTPS was handed back for the Playwright driver to
route per channel; HTTP/HTTPS without a driver got different prefs and a
refusal whenever credentials were present. When the Node driver was removed the
middle road stopped existing, and ``proxy=`` with an ``http`` scheme was
accepted and dropped: the page resolved its own DNS and went out on the host
address while the timezone, the locale and the WebRTC candidate had all been
resolved THROUGH the proxy. Announcing one country and connecting from another
is the exact signal this package exists to avoid, manufactured by the package.

Reported from outside on 2026-08-30, and the report is what settled the design:
adding the missing call would have left two roads, which is the shape that
produced the defect. So the other roads are DELETED, not fixed.

**The one road is the engine's ``Browser.setBrowserProxy``.** It has always been
there, it carries credentials, and it covers ``http``, ``https``, ``socks`` and
``socks4`` alike - so the scheme decides nothing any more. ``parse_proxy`` reads
the endpoint once; whoever holds the protocol connection sends the command. A
caller with no connection is not given a second road: ``build_launch_plan``
refuses a proxy and names the wrapper.

What stays here is what was never routing: the prefs that close the channels a
proxied session can still leak through.
"""
from __future__ import annotations

import base64
import socket
import ssl
import struct
import time
from typing import Any, Dict, NamedTuple, Optional, Union
from urllib.parse import unquote


#: What a caller may write on the left, the four names the engine's
#: ``setBrowserProxy`` declares on the right. ``socks5`` is what everybody
#: writes and is NOT one of them.
_PROXY_TYPES = {"http": "http", "https": "https",
                "socks": "socks", "socks5": "socks", "socks4": "socks4"}

#: What the `udp` field of the proxy declaration may say (`_udp_exit` measures it).
UDP_EXIT_VALUES = ("coherent", "no", "unmeasured")

#: The port Playwright documents as the default for each scheme.
_DEFAULT_PORT = {"http": 80, "https": 443, "socks": 1080, "socks4": 1080}


class ProxyEndpoint(NamedTuple):
    """One proxy, in the terms the engine uses. ``type`` is one of the four."""

    type: str
    host: str
    port: int
    username: str
    password: str
    bypass: tuple
    #: The measured UDP exit of a SOCKS5 proxy: ``coherent``, ``no`` or ``unmeasured``. ``parse_proxy`` NEVER sets it
    #: (a ``udp`` key in what the caller wrote is not read, whatever road it came by): only `_udp_exit` does, from its
    #: measurement, with ``_replace``. None means nothing was measured, and the command then has no field.
    udp: Optional[str] = None
    #: Optional measured capability flags (never read from caller dicts; populated from capability probes via `_replace`).
    #: ``connect_by_name=True`` instructs the engine to send domain names (ATYP=0x03) over SOCKS5 when raw IP literals are refused.
    connect_by_name: Optional[bool] = None
    #: ``port80_connect=True`` instructs the engine to tunnel plain HTTP port-80 traffic via HTTP CONNECT (ALWAYS_TUNNEL_VIA_PROXY).
    port80_connect: Optional[bool] = None

    @property
    def is_socks(self) -> bool:
        return self.type in ("socks", "socks4")

    @property
    def has_credentials(self) -> bool:
        return bool(self.username or self.password)

    def as_engine_command(self) -> Dict[str, Any]:
        """The params of ``Browser.setBrowserProxy`` / ``setContextProxy``.

        Credentials are OMITTED rather than sent empty: the engine declares
        them Optional, and an empty string is a value, not an absence.
        """
        params: Dict[str, Any] = {"type": self.type, "host": self.host,
                                  "port": self.port, "bypass": list(self.bypass)}
        if self.username:
            params["username"] = self.username
        if self.password:
            params["password"] = self.password
        # The measured UDP exit travels WITH the proxy, for a SOCKS5 one only; absent means `no` to the engine.
        if self.udp is not None and self.type == "socks":
            params["udp"] = self.udp
        if self.connect_by_name is not None:
            params["connectByName"] = bool(self.connect_by_name)
        if self.port80_connect is not None:
            params["port80Connect"] = bool(self.port80_connect)
        return params


def _as_endpoint(proxy: Union[ProxyEndpoint, Dict[str, Any], None]) -> Optional[ProxyEndpoint]:
    if isinstance(proxy, ProxyEndpoint):
        return proxy
    if isinstance(proxy, dict):
        server = str(proxy.get("server") or "").strip()
        lower = server.lower()
        if lower.startswith("socks5h://"):
            proxy = dict(proxy, server="socks5://" + server[len("socks5h://"):])
        elif lower.startswith("socks4a://"):
            proxy = dict(proxy, server="socks4://" + server[len("socks4a://"):])
    try:
        return parse_proxy(proxy)
    except ValueError:
        return None


def _remaining_or_raise(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("proxy capability probe deadline exceeded")
    return remaining


def _sendall_deadline(sock: socket.socket, data: bytes, deadline: float) -> None:
    view = memoryview(data)
    while view:
        sock.settimeout(_remaining_or_raise(deadline))
        sent = sock.send(view)
        if sent <= 0:
            raise ConnectionError("proxy closed connection mid-send")
        view = view[sent:]


def _recv_exact(sock: socket.socket, count: int, deadline: float) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        sock.settimeout(_remaining_or_raise(deadline))
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("proxy closed connection mid-reply")
        buf.extend(chunk)
    return bytes(buf)


def _socks5_handshake(sock: socket.socket, endpoint: ProxyEndpoint, deadline: float) -> bool:
    """SOCKS5 greeting + optional RFC 1929 username/password auth. True on success."""
    if endpoint.has_credentials:
        _sendall_deadline(sock, b"\x05\x02\x00\x02", deadline)
    else:
        _sendall_deadline(sock, b"\x05\x01\x00", deadline)
    ver, method = _recv_exact(sock, 2, deadline)
    if ver != 5 or method == 0xFF:
        return False
    if method == 0x02:
        user_b = endpoint.username.encode("utf-8")
        pass_b = endpoint.password.encode("utf-8")
        if len(user_b) > 255 or len(pass_b) > 255:
            return False
        _sendall_deadline(
            sock,
            b"\x01" + bytes([len(user_b)]) + user_b + bytes([len(pass_b)]) + pass_b,
            deadline,
        )
        auth_ver, status = _recv_exact(sock, 2, deadline)
        if auth_ver != 1 or status != 0x00:
            return False
    elif method != 0x00:
        return False
    return True


#: Public IPv4 literal used to probe whether a SOCKS5 proxy refuses raw IP-literal CONNECT (zero host DNS).
_SOCKS5_LITERAL_PROBE_IP = "162.159.61.4"
_SOCKS5_LITERAL_PROBE_PORT = 443

#: SOCKS5 reply codes indicating the proxy refuses raw IPv4 literal CONNECT and requires connect-by-name (ATYP=0x03).
_SOCKS5_REFUSES_LITERAL_REPS = frozenset({0x01, 0x02, 0x08})


def probe_socks5_connect_by_name(
    proxy: Union[ProxyEndpoint, Dict[str, Any], None],
    timeout: float = 3.0,
) -> bool:
    """Probe whether a SOCKS5 proxy rejects raw IPv4 literal CONNECT (requiring ``connectByName=True``).

    Performs zero host DNS: connects to the proxy, authenticates if credentials are set,
    and sends raw SOCKS5 ``CONNECT ATYP=0x01 162.159.61.4:443``.

    Returns ``True`` when the proxy replies with a policy/address-type refusal
    (``REP`` in ``{0x01, 0x02, 0x08}``), ``False`` when the proxy accepts IPv4 literal
    CONNECT (``REP == 0x00``), is not a SOCKS5 proxy, fails authentication, or cannot be reached.
    """
    endpoint = _as_endpoint(proxy)
    if endpoint is None or endpoint.type != "socks":
        return False
    sock: Optional[socket.socket] = None
    deadline = time.monotonic() + max(float(timeout), 0.05)
    try:
        sock = socket.create_connection(
            (endpoint.host, endpoint.port), timeout=_remaining_or_raise(deadline)
        )
        sock.settimeout(_remaining_or_raise(deadline))
        if not _socks5_handshake(sock, endpoint, deadline):
            return False
        req = (
            b"\x05\x01\x00\x01"
            + socket.inet_aton(_SOCKS5_LITERAL_PROBE_IP)
            + struct.pack("!H", _SOCKS5_LITERAL_PROBE_PORT)
        )
        _sendall_deadline(sock, req, deadline)
        ver, rep, _rsv, _atyp = _recv_exact(sock, 4, deadline)
        if ver != 5:
            return False
        if rep == 0x00:
            return False
        return rep in _SOCKS5_REFUSES_LITERAL_REPS
    except Exception:  # noqa: BLE001
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def probe_http_port80_connect(
    proxy: Union[ProxyEndpoint, Dict[str, Any], None],
    timeout: float = 3.0,
) -> bool:
    """Probe whether an HTTP/HTTPS proxy permits ``CONNECT`` tunneling to port 80.

    Performs zero host DNS: connects to the proxy and sends raw
    ``CONNECT api.ipify.org:80 HTTP/1.1`` (with ``Proxy-Authorization: Basic ...`` when
    credentials are configured). Returns ``True`` on a ``2xx`` status line, ``False`` otherwise.
    """
    endpoint = _as_endpoint(proxy)
    if endpoint is None or endpoint.type not in ("http", "https"):
        return False
    raw_sock: Optional[socket.socket] = None
    sock: Optional[socket.socket] = None
    deadline = time.monotonic() + max(float(timeout), 0.05)
    try:
        raw_sock = socket.create_connection(
            (endpoint.host, endpoint.port), timeout=_remaining_or_raise(deadline)
        )
        raw_sock.settimeout(_remaining_or_raise(deadline))
        if endpoint.type == "https":
            ctx = ssl.create_default_context()
            raw_sock.settimeout(_remaining_or_raise(deadline))
            sock = ctx.wrap_socket(raw_sock, server_hostname=endpoint.host)
        else:
            sock = raw_sock
        lines = [
            "CONNECT api.ipify.org:80 HTTP/1.1",
            "Host: api.ipify.org:80",
        ]
        if endpoint.has_credentials:
            raw_cred = f"{endpoint.username}:{endpoint.password}".encode("utf-8")
            b64 = base64.b64encode(raw_cred).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {b64}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        _sendall_deadline(sock, payload, deadline)
        buf = bytearray()
        while b"\r\n" not in buf and len(buf) < 4096:
            sock.settimeout(_remaining_or_raise(deadline))
            chunk = sock.recv(1024)
            if not chunk:
                break
            buf.extend(chunk)
        status_line = bytes(buf).split(b"\r\n", 1)[0].decode("latin-1", errors="replace").strip()
        parts = status_line.split()
        if len(parts) < 2 or not parts[0].upper().startswith("HTTP/"):
            return False
        code = int(parts[1])
        return 200 <= code < 300
    except Exception:  # noqa: BLE001
        return False
    finally:
        for s in (sock, raw_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def probe_proxy_capabilities(
    proxy: Union[ProxyEndpoint, Dict[str, Any], None],
    timeout: float = 3.0,
) -> Optional[ProxyEndpoint]:
    """Probe proxy capability flags and return an updated :class:`ProxyEndpoint`.

    - For ``socks`` (``socks5`` / ``socks5h``): populates ``connect_by_name`` via
      :func:`probe_socks5_connect_by_name`.
    - For ``http`` / ``https``: populates ``port80_connect`` via
      :func:`probe_http_port80_connect`.
    - Returns ``None`` when ``proxy`` is empty/direct or unreadable.
    """
    endpoint = _as_endpoint(proxy)
    if endpoint is None:
        return None
    if endpoint.type == "socks":
        return endpoint._replace(
            connect_by_name=probe_socks5_connect_by_name(endpoint, timeout=timeout)
        )
    if endpoint.type in ("http", "https"):
        return endpoint._replace(
            port80_connect=probe_http_port80_connect(endpoint, timeout=timeout)
        )
    return endpoint


def parse_proxy(proxy: Optional[Dict[str, Any]]) -> Optional[ProxyEndpoint]:
    """The ONE place that reads what the caller wrote. Raises, never guesses.

    ``None`` means "no proxy was asked for", which is the only case a caller may
    treat as "carry on". Anything present and unreadable RAISES, because the
    caller cannot otherwise tell that apart from a proxy that was silently
    dropped - and a dropped proxy has to stop the launch.
    """
    if not proxy:
        return None
    server = str(proxy.get("server") or "").strip()
    if not server or server.lower() == "direct://":
        return None

    rest = server
    scheme = "http"                     # Playwright's default for a bare host
    if "://" in rest:
        scheme, rest = rest.split("://", 1)
        scheme = scheme.lower()
    if scheme not in _PROXY_TYPES:
        raise ValueError(
            "proxy server %r uses scheme %r, which the engine cannot express. "
            "It takes one of: %s"
            % (server, scheme, ", ".join(sorted(_PROXY_TYPES))))
    kind = _PROXY_TYPES[scheme]

    rest = rest.split("/", 1)[0]
    # Credentials in the URL (`http://user:pass@host:port`), percent-decoded
    # as a URL's userinfo is. They were read as part of the host, the colon of
    # `user:pass` taken for the port's. Given in the URL and in the fields
    # too, they are refused: which pair the caller meant is a guess.
    username = str(proxy.get("username") or "")
    password = str(proxy.get("password") or "")
    if "@" in rest:
        userinfo, _, rest = rest.rpartition("@")
        if username or password:
            raise ValueError(
                "proxy server %r carries credentials and so do the username "
                "and password fields: give them in one place" % server)
        user_text, _, password_text = userinfo.partition(":")
        username, password = unquote(user_text), unquote(password_text)
    if rest.startswith("["):            # an IPv6 literal keeps its brackets
        host, _, tail = rest.partition("]")
        host, port_text = host[1:], (tail[1:] if tail.startswith(":") else "")
    elif ":" in rest:
        # ⛔ `rpartition` ON THE COLON, and the branch has to be on whether a
        # colon EXISTS rather than on whether the head came back empty: with
        # the second test `http://:80` read as the host "80" on the default
        # port, which is a proxy nobody wrote. Caught by the known-bad case,
        # not by review.
        host, _, port_text = rest.rpartition(":")
    else:
        host, port_text = rest, ""
    if not host:
        raise ValueError("proxy server %r names no host" % server)

    if port_text:
        try:
            port = int(port_text)
        except ValueError:
            raise ValueError(
                "proxy server %r has a port that is not a number" % server)
        if not 1 <= port <= 65535:
            raise ValueError(
                "proxy server %r has a port outside 1-65535" % server)
    else:
        port = _DEFAULT_PORT[kind]

    bypass = proxy.get("bypass")
    if isinstance(bypass, str):
        bypass = [b.strip() for b in bypass.split(",") if b.strip()]
    # ⛔ `proxy.get("udp")` IS NOT READ, HERE OR ANYWHERE: this function is the one entry every road to the engine's
    # proxy command passes through (the launch, a context, a hand-made dict), so the caller cannot declare where the
    # UDP leaves from. The value is measured (`_udp_exit`) and attached to the endpoint after this returns.
    return ProxyEndpoint(type=kind, host=host, port=port,
                         username=username,
                         password=password,
                         bypass=tuple(bypass or ()))


def configure_proxy(
    proxy: Optional[Dict[str, str]],
    prefs: Dict[str, Any],
) -> Optional[Dict[str, str]]:
    """Validate the endpoint, close the leak channels, hand it on. NO routing.

    ⛔ THIS WRITES NO ``network.proxy.*``, AND THAT IS THE POINT. Routing is the
    engine command, sent by whoever holds the connection, for every scheme
    alike - see the module docstring for the three roads this replaced and the
    defect they produced.

    What remains is what was never routing: the prefs below close the channels
    a proxied session can still leak through. They were already applied to both
    schemes and they still are, unchanged.

    Returns the endpoint dict so the caller can hand it to the client that
    sends the command, ``None`` when no proxy was asked for. An unreadable
    endpoint RAISES: a caller cannot tell "none" from "dropped", and dropped
    has to stop the launch.
    """
    if parse_proxy(proxy) is None:
        return None

    # ⛔ `network.dns.disableIPv6 = True` WAS TRIED HERE AND REMOVED: IT IS INERT
    # BEHIND A PROXY, and a patch that moves no measurement is not a patch.
    #
    # The idea was to make the profile IPv4-only throughout, but HTTP could
    # still leave over IPv6 - measured 2026-08-25 on a dual-stack residential
    # peer: we declared `73.209.132.45` while the same page reached an echo
    # service on `2603:300a:92e:8600:...`.
    #
    # The pref changes nothing, and the counterfactual proves it: applied and
    # READ BACK from the browser's profile (`network.dns.disableIPv6 true`), the
    # echo still came out on the same IPv6. The reason is `socks_remote_dns`:
    # Firefox hands the proxy the NAME, not an address, so it is the proxy that
    # resolves and picks the family. Firefox's resolver is never consulted at
    # all, and the same holds for an HTTP proxy, where the name travels inside
    # the CONNECT.
    #
    # Worth knowing: **the address family behind a proxy is not ours to decide.**
    # If the peer has IPv6 and the site is dual-stack, we leave over IPv6 while
    # WebRTC announces an IPv4. The IPv6 of the session is the `v6` bit of the
    # declared network (`_webrtc_network`), not a switch from this side.

    result = dict(proxy)

    # ⛔ WHEN THE PROXY STUMBLES, FIREFOX'S FALLBACK IS TO GO OUT IN THE CLEAR.
    #
    # `network.proxy.allow_bypass` is `true` by default - read from our build's
    # GENERATED header, `dist/include/mozilla/StaticPrefList_network.h`, not from
    # the yaml - and a channel asking for `bypassProxy` skips `ResolveProxy()`
    # entirely (`netwerk/protocol/http/nsHttpChannel.cpp`, the `!BypassProxy()`
    # guard). That channel then resolves the name with the user's resolver,
    # because without `mProxyInfo` the DNS is FORCED with
    # `RESOLVE_IGNORE_SOCKS_DNS` (`DnsAndConnectSocket.cpp`; the upstream comment
    # says it: "force resolution despite global proxy-DNS configuration"). It is
    # not only DNS: it is a DIRECT connection, with the real IP, and it starts at
    # the very moment the proxy is already failing.
    #
    # Who uses it: `services/settings/Utils.sys.mjs` (`fallbackOrReject`, on
    # onerror/ontimeout/onabort) and `TelemetrySend.sys.mjs` (`retryRequest`).
    # Remote Settings runs every session, so the occasion is not rare.
    #
    # MEASURED 2026-08-25 with a local SOCKS5 that refuses those two hosts on
    # purpose and logs every CONNECT - and the log IS the control, because 98
    # CONNECTs all by NAME prove remote resolution was working:
    #
    #   without this pref ->  43 refusals, and `firefox.settings.services.mozilla.com`
    #                         RESOLVED 13 times on the home resolver
    #   with this pref    ->  45 refusals, and ZERO local resolutions; only
    #                         `127.0.0.1`, `local` and `localhost` remain, which
    #                         is the same set as a SOCKS5 that does not fail
    #
    # In both arms browsing stays fine and the relay forwards detectportal,
    # push.services, normandy and the rest as usual: the pref removes the
    # FALLBACK, not the traffic.
    #
    # ⛔ IT HOLDS FOR EVERY SCHEME, HTTP INCLUDED, and it sits AFTER the fork on
    # purpose: the two validations (the port, and credentials that cannot be
    # delivered) must be able to raise FIRST, leaving the dict as they found it.
    # The first draft put it before and dirtied the prefs on a malformed
    # endpoint: two existing tests went red and they were right.
    #
    # On the HTTP branch this is NOT a routing pref and does not touch
    # authentication: the contract pinned by
    # `test_the_delegating_path_does_NOT_change_behaviour` said "whoever
    # delegates writes no prefs" to protect ROUTING and 407, and it now says that
    # in those words instead of with `prefs == {}`.
    prefs["network.proxy.allow_bypass"] = False

    # NAMES: not declared here. The engine (Juggler) derives the DNS-over-HTTPS STATE (`network.trr.mode`,
    # `exclude-etc-hosts`, `excluded-domains`) from the proxies it is given, the browser proxy and every context proxy, so a
    # proxy given per context is covered too. The PROVIDER (`network.trr.uri`, `bootstrapAddr`) is declared once for every
    # session in `prefs.py`, with or without a proxy; this function writes no `network.trr.` key.
    return result
