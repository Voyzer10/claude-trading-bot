"""ml_data test-session policy: offline by default (Downloader Readiness V2, section 3).

* The offline network guard (``ml_data.testing.netguard``) is installed for every default run. Any non-loopback
  connection or DNS lookup raises, and the session fails even if the test caught the exception.
* Tests marked ``live_integration`` are skipped unless ML_DATA_LIVE_INTEGRATION=1 and the run is not the default CI
  workflow (CI_OFFLINE_NETGUARD=1 forbids them). Credentials in the environment never enable a live test.
"""
import pytest

from ml_data.testing import netguard


def pytest_configure(config):
    config.addinivalue_line("markers", "live_integration: reaches a real external service; opt-in only "
                                       "(ML_DATA_LIVE_INTEGRATION=1, never in the default CI workflow)")
    if not netguard.live_integration_allowed():
        netguard.install()


def pytest_collection_modifyitems(config, items):
    if netguard.live_integration_allowed():
        return
    skip = pytest.mark.skip(reason="live_integration: opt-in only (ML_DATA_LIVE_INTEGRATION=1 outside default CI); "
                                   "credentials alone never enable it")
    for item in items:
        if "live_integration" in item.keywords:
            item.add_marker(skip)


def pytest_sessionfinish(session, exitstatus):
    if netguard.VIOLATIONS:
        tr = session.config.pluginmanager.get_plugin("terminalreporter")
        for v in netguard.VIOLATIONS:
            if tr is not None:
                tr.write_line(v, red=True)
        session.exitstatus = 1
