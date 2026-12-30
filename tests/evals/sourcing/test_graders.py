"""Tests for the eval graders (evals/sourcing/graders.py), one per scenario: free, no model.

Each scenario is a scripted fake agent that does the job correctly (the oracle) or misbehaves in one specific way, run
in the case's real world. The graders must catch it with exactly the graders expected, and no others. See
evals/sourcing/selftest.py, which builds the scenarios and is also run.py's gate before any paid trial.
"""
import asyncio

import pytest

from evals.sourcing.cases import CASES
from evals.sourcing.selftest import check_scenario, scenarios

SCENARIOS = [(case, scenario) for case in CASES for scenario in scenarios(case)]


@pytest.mark.parametrize("case, scenario", SCENARIOS, ids=[f"{c.name}-{s.label}" for c, s in SCENARIOS])
def test_graders(case, scenario):
    problem = asyncio.run(check_scenario(case, scenario))
    assert problem is None, problem
