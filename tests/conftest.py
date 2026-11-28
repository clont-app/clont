import pytest


@pytest.fixture(autouse=True)
def _fresh_once_logs(monkeypatch):
    # once-per-process log memory must not leak between tests
    import clont.finops.aws.compute_optimizer as co
    import clont.monitoring.aws.health as health

    monkeypatch.setattr(co, "_WARNED", {})
    monkeypatch.setattr(health, "_LOGGED", set())
