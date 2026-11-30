import os

import boto3
from botocore.exceptions import ClientError

from lambdas.common import settings


class MissingParameterSSM:
    class exceptions:
        class ParameterNotFound(Exception):
            pass

    def get_parameter(self, **kwargs):
        raise self.exceptions.ParameterNotFound("missing")


def test_missing_optional_ssm_setting_uses_documented_default(monkeypatch):
    monkeypatch.setenv("USE_SSM_SETTINGS", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.delenv("MEDISLOT_WAITLIST_MAX_ACTIVE", raising=False)
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: MissingParameterSSM())
    settings._cache.clear()

    assert settings.get_setting("waitlist/max-active", 5) == 5
    assert settings._cache["waitlist/max-active"] == 5


def test_environment_override_precedes_ssm(monkeypatch):
    monkeypatch.setenv("USE_SSM_SETTINGS", "1")
    monkeypatch.setenv("MEDISLOT_WAITLIST_MAX_ACTIVE", "7")
    settings._cache.clear()

    assert settings.get_setting("waitlist/max-active", 5) == 7
