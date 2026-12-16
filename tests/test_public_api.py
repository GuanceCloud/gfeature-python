"""Keep the 1.x consumer call shapes valid, including keyword arguments."""
from inspect import signature

import gfeature as sdk


def test_v1_consumer_api() -> None:
    signature(sdk.Config).bind(endpoint="https://flags.test", client_token="example", environment="prod")
    signature(sdk.GFeatureProvider).bind(config=object())
    for name in ("refresh", "check_health", "diagnostics", "shutdown"):
        signature(getattr(sdk.GFeatureProvider, name)).bind(object())
    for kind in ("boolean", "string", "integer", "float", "object"):
        name = f"get_{kind}_decision"
        assert name in sdk.__all__
        read = signature(getattr(sdk, name))
        read.bind(object(), "checkout", False)
        read.bind(client=object(), flag_key="checkout", default_value=False, context=None,
                  branch="control", options=None)
    assert {"value", "variant", "reason", "error_code", "error_message", "branch_key", "branch_source"} <= set(
        sdk.Decision.__dataclass_fields__
    )
