"""Business thresholds. Read from SSM Parameter Store when USE_SSM_SETTINGS=1
(deployed Lambdas), otherwise from MEDISLOT_<NAME> environment variables, and
finally from the documented default. Nothing business-related is hardcoded at
the call sites."""

import logging
import os

logger = logging.getLogger(__name__)

_cache = {}


def _env_name(name):
    return "MEDISLOT_" + name.upper().replace("/", "_").replace("-", "_")


def get_setting(name, default, cast=int):
    override = os.environ.get(_env_name(name))
    if override is not None:
        return cast(override)
    if os.environ.get("USE_SSM_SETTINGS") == "1":
        if name not in _cache:
            import boto3
            environment = os.environ.get("ENVIRONMENT", "dev")
            client = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "ap-southeast-2"))
            parameter_name = f"/medislot/{environment}/{name}"
            try:
                value = client.get_parameter(Name=parameter_name)["Parameter"]["Value"]
                _cache[name] = cast(value)
            except client.exceptions.ParameterNotFound:
                # Optional business thresholds must not turn a user request into
                # a Lambda 500 when a parameter has not yet been provisioned.
                # Keep the documented default and emit a warning so deployment
                # configuration gaps remain visible in CloudWatch.
                logger.warning(
                    "SSM setting %s is missing; using documented default %s",
                    parameter_name,
                    default,
                )
                _cache[name] = default
        return _cache[name]
    return default
