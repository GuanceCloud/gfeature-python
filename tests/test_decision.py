import json
import os
from pathlib import Path

import pytest
from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.flag_evaluation import FlagEvaluationOptions
from openfeature.hook import Hook

from gfeature import Config, Mode, get_boolean_decision, get_string_decision
from metrics_fixture import make_provider


class RejectDecision(Hook):
    def after(self, hook_context, details, hints):
        raise RuntimeError("application rejected result")


@pytest.mark.parametrize("mode", [Mode.LOCAL_SNAPSHOT, Mode.REMOTE_OFREP])
def test_decision_from_client(mode):
    endpoint = os.getenv("GFEATURE_TEST_OFREP_ENDPOINT")
    if mode == Mode.REMOTE_OFREP and not endpoint:
        pytest.skip("OFREP endpoint not configured")
    snapshot = json.loads((Path(__file__).parents[1] / "testdata/evaluator-rollout/snapshot.json").read_text())
    source = {"initial_snapshot": snapshot} if mode == Mode.LOCAL_SNAPSHOT else {"endpoint": endpoint}
    provider = make_provider(Config(project="rollout", environment="test", mode=mode, **source))
    api.set_provider_and_wait(provider, domain="decisions")
    client = api.get_client("decisions")
    user = EvaluationContext(targeting_key="user-3")
    try:
        ok = get_string_decision(client, "version-targeting", "fallback", user, branch="safe")
        assert (ok.value, ok.variant, ok.branch_key, ok.branch_source) == ("old", "control", "control", "evaluation")
        rejected = get_string_decision(client, "version-targeting", "fallback", user, branch="safe",
                                       options=FlagEvaluationOptions(hooks=[RejectDecision()]))
        assert (rejected.value, rejected.error_code, rejected.variant, rejected.branch_key, rejected.branch_source) == (
            "fallback", "GENERAL", None, "safe", "caller")
        for branch in ["safe", None]:
            d = get_boolean_decision(client, "version-targeting", False, user, branch=branch)
            assert (d.value, d.variant, d.reason, d.error_code, d.branch_key, d.branch_source) == (
                False, None, "ERROR", "TYPE_MISMATCH", branch, "caller" if branch else "none")
        if mode == Mode.LOCAL_SNAPSHOT:
            invalid = EvaluationContext(targeting_key="user-3", attributes={"invalid": float("inf")})
            d = get_string_decision(client, "version-targeting", "old", invalid)
            assert (d.error_code, d.variant, d.branch_key, d.branch_source) == ("INVALID_CONTEXT", None, "control", "snapshot")
    finally:
        api.shutdown()
