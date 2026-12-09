"""Shared pytest fixtures and helpers."""

import pytest

from litmus import Config, checkpoints, cli
from litmus import llm as llm_module
from litmus.tools import ALL_TOOLS


@pytest.fixture(autouse=True)
def _checkpoints_isolated(tmp_path, monkeypatch):
    """Checkpoint persistence must never touch the real ~/.litmus."""
    monkeypatch.setattr(checkpoints, "CHECKPOINTS_FILE", tmp_path / "checkpoints.json")
    checkpoints.clear()
    yield
    checkpoints.clear()


@pytest.fixture(autouse=True)
def _pricing_isolated(tmp_path, monkeypatch):
    """Cost estimates must never read the real ~/.litmus/pricing.json."""
    monkeypatch.setattr(llm_module, "PRICING_FILE", tmp_path / "pricing.json")


@pytest.fixture(autouse=True)
def _tracked_cwd_isolated():
    """Thread-local cwd must not leak between tests.

    A bash `cd` in one test would otherwise redirect resolve_tool_path in the
    next one, making path-based tests depend on execution order.
    """
    from litmus.tools.bash import set_tracked_cwd

    set_tracked_cwd(None)
    yield
    set_tracked_cwd(None)


def get_tool(name: str):
    """Look up a tool by name."""
    for t in ALL_TOOLS:
        if t.name == name:
            return t
    return None


def repl_with(monkeypatch, agent, inputs, config=None):
    """Drive the real REPL with a scripted list of inputs. Returns the config in use."""
    it = iter(inputs)
    monkeypatch.setattr(cli, "pt_prompt", lambda *a, **k: next(it))
    config = config or Config.from_env()
    cli._repl(agent, config)
    return config
