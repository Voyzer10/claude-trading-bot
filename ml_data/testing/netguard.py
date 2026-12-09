"""Offline network guard for default test runs and CI (Downloader Readiness V2, section 3).

``install()`` patches the following so that any non-loopback destination raises ``OfflineNetworkViolation``:

* ``socket.socket.connect``
* ``socket.socket.connect_ex``
* ``socket.socket.sendto``
* ``socket.getaddrinfo``

A second layer, a ``sys.addaudithook`` hook, covers what the Python-level patches cannot: the C-level audit events
``socket.connect`` (also ``connect_ex``), ``socket.sendto``, ``socket.sendmsg``, ``socket.getaddrinfo``,
``socket.gethostbyname`` (also ``gethostbyname_ex``), ``socket.gethostbyaddr`` and ``socket.getnameinfo``. These fire for ``_socket`` used
directly and for the ``gethostby*`` resolvers. Audit hooks cannot be removed once added.

Scope (honest): the guard covers Python processes only. Non-Python processes (``curl``, ``git``, ``npm``) are not
guarded, and a Python child started with ``-I`` (isolated mode) skips ``sitecustomize``, so it is guarded only if
it installs the guard itself.

Loopback (IPv4-mapped included), this machine's own host name (``socket.gethostname()``, so ``getfqdn()`` works;
its resolution normally uses the hosts file) and unix sockets stay allowed (local MLflow server, asyncio self-pipes). ``OfflineNetworkViolation`` is a
RuntimeError, not an OSError, so ``except OSError`` handlers do not swallow it.

Every violation is also appended to the file named by ``ML_OFFLINE_NETGUARD_LOG`` when that variable is set, and
kept in ``VIOLATIONS``. The pytest plugin fails the session, and the CI check step fails the job, even when the code
under test caught the exception.

The guard is standard library only and has no dependency on the rest of ``ml_data``, so CI's ``sitecustomize`` can
load it in every Python process. It never reads credentials and never opens a connection itself.

``install_lazy()``, used by CI's ``sitecustomize``, does not import ``socket``. It patches the module when something
first imports it. A process that never touches the network therefore never loads ``socket``, and existing tests that
assert a module set (``tests/scanner_v6/test_models.py``) still hold.
"""
from __future__ import annotations

import os
import sys
import threading
import traceback
from typing import Any, List

ENV_LOG = "ML_OFFLINE_NETGUARD_LOG"
ENV_CI = "CI_OFFLINE_NETGUARD"
ENV_LIVE = "ML_DATA_LIVE_INTEGRATION"
_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_BIND_ONLY = frozenset({"", "0.0.0.0", "::"})
VIOLATIONS: List[str] = []
_lock = threading.Lock()
_installed = False


class OfflineNetworkViolation(RuntimeError):
    """A default (offline) run tried to reach the network."""


def _is_local_host(host: Any, *, lookup: bool = False) -> bool:
    """Loopback, unspecified/bind-only and local names. ``lookup=True`` (name resolution only: getaddrinfo,
    gethostby*) also accepts this machine's own host name; a connect or send to it is never exempt (R3-04)."""
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    h = str(host).strip().lower().strip("[]")
    if h in _LOCAL_NAMES or h in _BIND_ONLY:
        return True
    h = h.split("%", 1)[0]
    import ipaddress

    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return lookup and h in _own_hostnames()
    mapped = getattr(ip, "ipv4_mapped", None)            # ::ffff:127.0.0.1 is loopback too
    return ip.is_loopback or (mapped is not None and mapped.is_loopback)


_OWN: List[str] = []


def _own_hostnames() -> frozenset:
    """This machine's own host name (``socket.gethostname()``): ``getfqdn()`` and similar resolve it locally (hosts
    file / local resolver), so it is not treated as external. Computed once; the call itself makes no request."""
    if not _OWN:
        import socket

        try:
            _OWN.append(socket.gethostname().strip().lower())
        except OSError:
            _OWN.append("")
    return frozenset(n for n in _OWN if n)


def _record(kind: str, target: Any) -> None:
    where = "".join(traceback.format_stack(limit=8)[:-2]).strip().splitlines()
    msg = f"OFFLINE NETWORK VIOLATION: {kind} to {target!r} (pid {os.getpid()}); last frame: {where[-1].strip() if where else '?'}"
    with _lock:
        VIOLATIONS.append(msg)
        path = os.environ.get(ENV_LOG)
        if path:
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(msg + "\n")
            except OSError:
                pass
    raise OfflineNetworkViolation(msg)


def _addr_host(sock: Any, address: Any) -> Any:
    import socket

    fam = getattr(sock, "family", None)
    if hasattr(socket, "AF_UNIX") and fam == getattr(socket, "AF_UNIX"):
        return None
    if isinstance(address, tuple) and address:
        return address[0]
    return address


def _patch(socket: Any) -> None:
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_sendto, real_gai = socket.socket.sendto, socket.getaddrinfo

    def connect(self, address):          # type: ignore[no-untyped-def]
        h = _addr_host(self, address)
        if not _is_local_host(h):
            _record("connect", address)
        return real_connect(self, address)

    def connect_ex(self, address):       # type: ignore[no-untyped-def]
        h = _addr_host(self, address)
        if not _is_local_host(h):
            _record("connect_ex", address)
        return real_connect_ex(self, address)

    def sendto(self, data, *args):       # type: ignore[no-untyped-def]
        address = args[-1] if args else None
        if address is not None and not _is_local_host(_addr_host(self, address)):
            _record("sendto", address)
        return real_sendto(self, data, *args)

    def getaddrinfo(host, *args, **kw):  # type: ignore[no-untyped-def]
        if not _is_local_host(host, lookup=True):
            _record("getaddrinfo", host)
        return real_gai(host, *args, **kw)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.socket.sendto = sendto
    socket.getaddrinfo = getaddrinfo


_AUDIT_HOST_ARG = {"socket.getaddrinfo": 0, "socket.gethostbyname": 0, "socket.gethostbyaddr": 0}
_AUDIT_SOCKADDR_ARG = {"socket.getnameinfo": 0}         # reverse DNS: args (sockaddr, flags)
_AUDIT_ADDR_ARG = {"socket.connect": 1, "socket.sendto": 1, "socket.sendmsg": 1}


def _audit(event: str, args: Any) -> None:
    """C-level backstop. Calls through the patched methods raise before reaching C, so they are not counted twice."""
    if not event.startswith("socket."):
        return
    if event in _AUDIT_HOST_ARG:
        host = args[_AUDIT_HOST_ARG[event]] if args else None
        if not _is_local_host(host, lookup=True):
            _record(event, host)
    elif event in _AUDIT_SOCKADDR_ARG:
        sa = args[0] if args else None
        host = sa[0] if isinstance(sa, tuple) and sa else sa
        if not _is_local_host(host):
            _record(event, sa)
    elif event in _AUDIT_ADDR_ARG:
        sock, address = (args[0], args[1]) if len(args) > 1 else (None, None)
        if address is None:
            return
        if not _is_local_host(_addr_host(sock, address)):
            _record(event, address)


def _install_audit_hook() -> None:
    sys.addaudithook(_audit)


def _claim() -> bool:
    global _installed
    with _lock:
        if _installed:
            return False
        _installed = True
        return True


def install() -> bool:
    """Install the guard once per process (imports ``socket`` now). Returns False if it was already installed."""
    if not _claim():
        return False
    import socket

    _patch(socket)
    _install_audit_hook()
    return True


class _SocketImportHook:
    """Meta-path finder that patches ``socket`` right after its first import, then removes itself."""

    def find_spec(self, name, path=None, target=None):  # type: ignore[no-untyped-def]
        if name != "socket":
            return None
        from importlib.machinery import PathFinder

        spec = PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return None
        real_exec = spec.loader.exec_module

        def exec_module(module):  # type: ignore[no-untyped-def]
            real_exec(module)
            _patch(module)
            if self in sys.meta_path:
                sys.meta_path.remove(self)
        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def install_lazy() -> bool:
    """Guard ``socket`` from its first import on, without importing it now (CI ``sitecustomize``)."""
    if not _claim():
        return False
    if "socket" in sys.modules:
        _patch(sys.modules["socket"])
    else:
        sys.meta_path.insert(0, _SocketImportHook())
    _install_audit_hook()
    return True


def installed() -> bool:
    return _installed


def live_integration_allowed() -> bool:
    """Live tests run only on explicit opt-in, never in the default CI workflow, never because credentials exist."""
    return os.environ.get(ENV_LIVE, "").strip() == "1" and os.environ.get(ENV_CI, "").strip() != "1"
