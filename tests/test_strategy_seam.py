"""策略注入缝（T5.3 半自动）的契约测试——全离线。"""

import pytest

import litmus.governed_runner as gov
from litmus.demo import ScriptedLLM
from litmus.governed_runner import GovernedRunner
from tests.test_governed_runner import TASK, FakeVM, _make_fixture


@pytest.fixture()
def vm(monkeypatch):
    fake = FakeVM()
    monkeypatch.setattr(gov, "init_task", fake.init_task)
    monkeypatch.setattr(gov, "snapshot_round", fake.snapshot_round)
    monkeypatch.setattr(gov, "rollback_full", fake.rollback_full)
    monkeypatch.setattr(gov, "tree_hash", fake.tree_hash)
    monkeypatch.setattr(gov, "run_pytest_hardened", fake.run_pytest_hardened)
    monkeypatch.setattr(gov, "_sync_world", fake.sync_world)
    return fake


def test_strategy_body_injected_as_protected_block(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "s",
        staging=tmp_path / "st", strategy_body="Prefer edit_file over write_file.",
    )
    prompts = gr._stage_prompts()
    assert "[PROTECTED:STRATEGY]" in prompts["edit"]
    assert "Prefer edit_file over write_file." in prompts["edit"]


def test_strategy_empty_means_no_block(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "s2", staging=tmp_path / "st2",
    )
    prompts = gr._stage_prompts()
    assert "[PROTECTED:STRATEGY]" not in prompts["edit"]
