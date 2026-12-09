"""Offline enforcement (section 3): the network guard, live-test opt-in, and default CI workflow hygiene.

Guard behaviour is tested in child processes, so that the deliberate violations never enter this session's record.
Every blocked destination is a reserved TEST-NET address or an ``.invalid`` name. The guard raises before any packet
is sent.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ml_data.testing import netguard

REPO = Path(__file__).resolve().parents[3]
CI = REPO / ".github" / "workflows" / "ci.yml"
PY_JOBS = ("python", "v6", "ml_data_phase1", "ml_data_mlflow")

_CHILD = r"""
import json, socket, sys
sys.path.insert(0, sys.argv[1])
from ml_data.testing import netguard
netguard.install()
out = {}
def attempt(name, fn):
    try:
        fn(); out[name] = "allowed"
    except netguard.OfflineNetworkViolation:
        out[name] = "blocked"
    except OSError as e:
        out[name] = "oserror"
s = socket.socket(); s.settimeout(1)
attempt("connect_testnet", lambda: s.connect(("203.0.113.7", 9)))
attempt("connect_ex_testnet", lambda: socket.socket().connect_ex(("198.51.100.7", 443)))
attempt("dns_external", lambda: socket.getaddrinfo("market-data.example.invalid", 443))
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
attempt("udp_external", lambda: u.sendto(b"x", ("192.0.2.1", 53)))
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
attempt("connect_loopback", lambda: socket.create_connection(srv.getsockname(), timeout=2).close())
attempt("dns_localhost", lambda: socket.getaddrinfo("localhost", 80))
try:
    socket.socket().connect(("203.0.113.9", 80))
except OSError:
    out["swallowed_by_oserror_handler"] = True
except netguard.OfflineNetworkViolation:
    out["swallowed_by_oserror_handler"] = False
out["violations"] = len(netguard.VIOLATIONS)
print(json.dumps(out))
"""


def _env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "PYTHONPATH")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def test_guard_blocks_external_and_allows_loopback(tmp_path):
    log = tmp_path / "ng.log"
    r = subprocess.run([sys.executable, "-c", _CHILD, str(REPO)], env=_env(ML_OFFLINE_NETGUARD_LOG=str(log)),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["connect_testnet"] == out["connect_ex_testnet"] == out["dns_external"] == out["udp_external"] == "blocked"
    assert out["connect_loopback"] == "allowed" and out["dns_localhost"] == "allowed"
    assert out["swallowed_by_oserror_handler"] is False      # not an OSError: generic handlers do not hide it
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == out["violations"] == 5 and all(l.startswith("OFFLINE NETWORK VIOLATION") for l in lines)


_CHILD_C_LEVEL = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from ml_data.testing import netguard
getattr(netguard, sys.argv[2])()
import _socket, socket
out = {}
def attempt(name, fn):
    try:
        fn(); out[name] = "allowed"
    except netguard.OfflineNetworkViolation:
        out[name] = "blocked"
    except OSError:
        out[name] = "oserror"
attempt("gethostbyname", lambda: socket.gethostbyname("feed.example.invalid"))
attempt("gethostbyname_ex", lambda: socket.gethostbyname_ex("feed.example.invalid"))
attempt("gethostbyaddr", lambda: socket.gethostbyaddr("203.0.113.5"))
raw = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM); raw.settimeout(1)
attempt("raw_socket_connect", lambda: raw.connect(("203.0.113.8", 80)))
attempt("raw_getaddrinfo", lambda: _socket.getaddrinfo("feed.example.invalid", 443))
if hasattr(socket.socket, "sendmsg"):
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    attempt("sendmsg", lambda: u.sendmsg([b"x"], [], 0, ("192.0.2.2", 53)))
attempt("gethostbyname_localhost", lambda: socket.gethostbyname("localhost"))
attempt("getnameinfo_external", lambda: socket.getnameinfo(("203.0.113.6", 80), 0))
attempt("getfqdn_own_host", lambda: socket.getfqdn())
own = socket.gethostname()
c1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM); c1.settimeout(0.2)
attempt("connect_own_host", lambda: c1.connect((own, 9)))
c2 = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM); c2.settimeout(0.2)
attempt("raw_connect_own_host", lambda: c2.connect((own, 9)))
out["own_host_local_for_connect"] = netguard._is_local_host(own)
out["own_host_local_for_lookup"] = netguard._is_local_host(own, lookup=True)
out["ipv4_mapped_loopback_local"] = netguard._is_local_host("::ffff:127.0.0.1")
out["ipv4_mapped_external_local"] = netguard._is_local_host("::ffff:203.0.113.4")
out["patch_layer_active"] = socket.socket.connect is not _socket.socket.connect
out["violations"] = len(netguard.VIOLATIONS)
print(json.dumps(out))
"""


@pytest.mark.parametrize("mode", ["install", "install_lazy"])
def test_guard_covers_c_level_and_resolver_paths(tmp_path, mode):
    """Audit-hook layer: _socket used directly, the gethostby* resolvers and sendmsg are blocked too (R1-05)."""
    log = tmp_path / "c.log"
    r = subprocess.run([sys.executable, "-c", _CHILD_C_LEVEL, str(REPO), mode], env=_env(ML_OFFLINE_NETGUARD_LOG=str(log)),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    blocked = [k for k in ("gethostbyname", "gethostbyname_ex", "gethostbyaddr", "raw_socket_connect",
                           "raw_getaddrinfo", "sendmsg", "getnameinfo_external") if k in out]
    assert all(out[k] == "blocked" for k in blocked), out
    assert out["gethostbyname_localhost"] == "allowed"
    assert out["getfqdn_own_host"] == "allowed"           # own host name resolves locally (R2-06) ...
    assert out["connect_own_host"] == out["raw_connect_own_host"] == "blocked"   # ... but is not a connect target (R3-04)
    assert out["own_host_local_for_connect"] is False and out["own_host_local_for_lookup"] is True
    assert out["ipv4_mapped_loopback_local"] is True and out["ipv4_mapped_external_local"] is False
    assert out["patch_layer_active"] is True             # both layers, not the audit hook alone
    assert len(log.read_text(encoding="utf-8").splitlines()) == out["violations"] == len(blocked) + 2


def test_ci_sitecustomize_guards_every_python_process(tmp_path):
    log = tmp_path / "ci.log"
    code = "import sys\nprint('preloaded', 'socket' in sys.modules)\nimport socket\ntry:\n    socket.getaddrinfo('data.example.invalid', 443)\nexcept Exception as e:\n    print(type(e).__name__)"
    env = _env(PYTHONPATH=str(REPO / "ci" / "netguard"), CI_OFFLINE_NETGUARD="1", ML_OFFLINE_NETGUARD_LOG=str(log))
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert r.stdout.split() == ["preloaded", "False", "OfflineNetworkViolation"], r.stdout + r.stderr
    assert "data.example.invalid" in log.read_text(encoding="utf-8")
    env.pop("CI_OFFLINE_NETGUARD")
    r2 = subprocess.run([sys.executable, "-c", "import socket,sys; print('socket' in sys.modules and "
                         "socket.getaddrinfo.__module__)"], env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert r2.stdout.strip() == "socket"                      # not enabled without CI_OFFLINE_NETGUARD=1


def test_default_session_runs_with_the_guard_installed():
    if netguard.live_integration_allowed():
        pytest.skip("explicit live-integration session")
    assert netguard.installed()


@pytest.mark.parametrize("env,allowed", [
    ({}, False),
    ({"ALPACA_KEY_ID": "k", "ALPACA_SECRET_KEY": "s"}, False),          # credentials never enable live tests
    ({"V6_FAKEPACA_NETWORK_SMOKE": "1"}, False),
    ({"ML_DATA_LIVE_INTEGRATION": "1", "CI_OFFLINE_NETGUARD": "1"}, False),   # default CI forbids it
    ({"ML_DATA_LIVE_INTEGRATION": "1"}, True),
])
def test_live_integration_is_explicit_opt_in_only(monkeypatch, env, allowed):
    for k in ("ML_DATA_LIVE_INTEGRATION", "CI_OFFLINE_NETGUARD", "V6_FAKEPACA_NETWORK_SMOKE", "ALPACA_KEY_ID", "ALPACA_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert netguard.live_integration_allowed() is allowed


def _jobs(text):
    parts = re.split(r"\n  ([A-Za-z0-9_]+):\n", "\n" + text.split("\njobs:\n", 1)[1])
    return dict(zip(parts[1::2], parts[2::2]))


def test_default_ci_workflow_is_offline_and_never_opts_in():
    text = CI.read_text(encoding="utf-8")
    assert "secrets." not in text
    for forbidden in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY", "ALPACA_API_KEY", "V6_FAKEPACA_NETWORK_SMOKE",
                      "ML_DATA_LIVE_INTEGRATION", "workflow_dispatch"):
        assert forbidden not in text, forbidden
    jobs = _jobs(text)
    assert set(PY_JOBS) <= set(jobs)
    for name in PY_JOBS:
        body = jobs[name]
        steps = body.split("\n      - ")
        idx_enable = next(i for i, s in enumerate(steps) if "Enable the offline network guard" in s)
        idx_install = max(i for i, s in enumerate(steps) if "pip install" in s)
        first_test = next(i for i, s in enumerate(steps) if i > 0 and re.search(
            r"-m pytest|python (-B )?tests/|python -B \"\$f\"|-m compileall|python -c", s))
        assert idx_install < idx_enable < first_test, name
        enable = steps[idx_enable]
        assert "CI_OFFLINE_NETGUARD=1" in enable and "ci/netguard" in enable and "ML_OFFLINE_NETGUARD_LOG" in enable
        last = steps[-1]
        assert "Offline network guard - no unexpected network access" in last and "if: always()" in last, name
    assert (REPO / "ci" / "netguard" / "sitecustomize.py").is_file()


def test_network_tests_carry_the_live_marker():
    p = REPO / "ml_data" / "tests" / "prospective_shadow" / "test_storage_security_and_fakepaca.py"
    src = p.read_text(encoding="utf-8")
    i = src.index("def test_fakepaca_smoke_endpoint_strictly_test_only")
    assert "@pytest.mark.live_integration" in src[max(0, i - 600):i]


_PLUGIN_TESTS = '''
import socket
import pytest


def test_swallowed_violation():
    try:
        socket.getaddrinfo("swallowed.example.invalid", 443)
    except Exception:
        pass


@pytest.mark.live_integration
def test_live_never_runs_by_default():
    raise AssertionError("a live_integration test ran in a default session")
'''


def test_conftest_plugin_fails_swallowed_violations_and_skips_live_tests(tmp_path):
    (tmp_path / "test_plugin_probe.py").write_text(_PLUGIN_TESTS, encoding="utf-8")
    env = _env(PYTHONPATH=str(REPO))
    for k in ("ML_DATA_LIVE_INTEGRATION", "CI_OFFLINE_NETGUARD", "ML_OFFLINE_NETGUARD_LOG"):
        env.pop(k, None)
    r = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "-p", "ml_data.tests.conftest",
                        "--rootdir", str(tmp_path), str(tmp_path / "test_plugin_probe.py")],
                       cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=300)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out                                   # session failed although the test "passed"
    assert "OFFLINE NETWORK VIOLATION" in out and "swallowed.example.invalid" in out
    assert "1 passed, 1 skipped" in out and "live_integration: opt-in only" in out, out
