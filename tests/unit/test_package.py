# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
from importlib.metadata import version


def test_package_installed() -> None:
    assert version("quant-platform")
