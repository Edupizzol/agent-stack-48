import importlib


def test_packages_import():
    for name in [
        "server",
        "server.main",
        "server.adapters",
        "server.receipts",
        "server.tools",
        "server.web",
        "agent",
        "agent.cli",
    ]:
        importlib.import_module(name)
