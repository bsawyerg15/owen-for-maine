import os

import pytest


def pytest_configure(config):
    # Tripwire: these tests never call a model. With an API key set, a mistake that wired in the real agent would
    # spend real money (without one, the SDK uses the claude.ai login), so refuse to run at all.
    if os.environ.get("ANTHROPIC_API_KEY"):
        raise pytest.UsageError("ANTHROPIC_API_KEY is set. Tests must never be able to spend money: unset it.")
