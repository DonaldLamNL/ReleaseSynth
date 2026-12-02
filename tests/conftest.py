import pytest


@pytest.fixture(autouse=True)
def _restore_agent_sandbox_flag(monkeypatch):
    """run_extraction_agent(endpoint=None) writes HOST_AGENT into os.environ; undo the sandbox flag after every test."""
    monkeypatch.delenv('INGEST_AGENT_SANDBOX', raising=False)
