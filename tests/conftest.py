import pytest


@pytest.fixture(autouse=True)
def _fresh_once_logs(monkeypatch):
    # once-per-process log memory must not leak between tests
    import clont.finops.aws.compute_optimizer as co
    import clont.monitoring.aws.health as health

    monkeypatch.setattr(co, "_WARNED", {})
    monkeypatch.setattr(health, "_LOGGED", set())


@pytest.fixture(autouse=True)
def _no_ambient_aws(monkeypatch):
    # a dev shell's own aws creds must not turn into a scanned account
    monkeypatch.setenv("CLONT_AWS_CURRENT_CREDS", "0")
