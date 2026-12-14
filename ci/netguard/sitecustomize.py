"""CI offline network guard: loaded by every Python process whose PYTHONPATH includes this directory.

The CI workflow enables it after dependencies are installed (pip needs the network; the tests must not). It is
active only when CI_OFFLINE_NETGUARD=1. Violations raise in the process and are appended to
$ML_OFFLINE_NETGUARD_LOG, which the workflow's last step requires to be empty.
"""
import importlib.util
import os

if os.environ.get("CI_OFFLINE_NETGUARD", "").strip() == "1":
    _here = os.path.dirname(os.path.abspath(__file__))
    _path = os.path.join(_here, "..", "..", "ml_data", "testing", "netguard.py")
    _spec = importlib.util.spec_from_file_location("_ci_offline_netguard", _path)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    _mod.install_lazy()   # patches socket on its first import; never imports it eagerly
