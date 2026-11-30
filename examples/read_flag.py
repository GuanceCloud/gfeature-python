from gfeature import GFeatureProvider, load_config_from_env
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

try:
    api.set_provider_and_wait(GFeatureProvider(load_config_from_env()))
    context = EvaluationContext(targeting_key="user-42", attributes={"plan": "pro"})
    result = api.get_client().get_boolean_details("demo.enabled", False, context)
    print(f"{str(result.value).lower()} / {result.variant} / {result.reason}")
finally:
    api.shutdown()
