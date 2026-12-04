import os
import sys
import time
from gfeature import GFeatureProvider, load_config_from_env
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

flag_key = os.environ.get("FLAG_KEY", "")
targeting_key = os.environ.get("TARGETING_KEY", "")
if not flag_key.strip():
    sys.exit("Set FLAG_KEY to your published Boolean flag key")
if not targeting_key.strip():
    sys.exit("Set TARGETING_KEY to the subject's stable ID")
context = EvaluationContext(targeting_key=targeting_key)

try:
    api.set_provider_and_wait(GFeatureProvider(load_config_from_env()))
    windows = list(map(int, sys.argv[1:])) or [1]
    for index, count in enumerate(windows):
        if count < 1:
            raise ValueError("expected a positive evaluation count")
        for _ in range(count):
            result = api.get_client().get_boolean_details(flag_key, False, context)
            if result.error_code:
                raise RuntimeError(result.error_message or result.error_code)
            print(f"{str(result.value).lower()} / {result.variant} / {result.reason}")
        if index + 1 < len(windows):
            time.sleep(1.1)
finally:
    api.shutdown()
