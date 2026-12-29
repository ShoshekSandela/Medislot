"""Infrastructure guardrails: MediSlot must not create customer-managed KMS keys."""

from pathlib import Path
import json
import re


ROOT = Path(__file__).resolve().parents[1]


def test_messaging_stack_does_not_create_customer_managed_kms_key():
    template = (ROOT / "cloudformation" / "messaging-stack.yaml").read_text(
        encoding="utf-8"
    )
    assert "AWS::KMS::Key" not in template
    assert "AWS::KMS::Alias" not in template
    assert "AlarmTopicKey" not in template


def test_alarm_sns_topic_is_not_kms_encrypted():
    template = (ROOT / "cloudformation" / "messaging-stack.yaml").read_text(
        encoding="utf-8"
    )
    match = re.search(
        r"(?ms)^  AlarmsTopic:\n(?P<body>.*?)(?=^  \w|^Outputs:)",
        template,
    )
    assert match, "AlarmsTopic resource must remain defined"
    assert "KmsMasterKeyId" not in match.group("body")


def test_notification_topics_keep_aws_managed_sns_encryption():
    template = (ROOT / "cloudformation" / "messaging-stack.yaml").read_text(
        encoding="utf-8"
    )
    assert template.count("KmsMasterKeyId: alias/aws/sns") == 2


def test_bootstrap_role_cannot_create_or_use_custom_kms_keys():
    template = json.loads(
        (ROOT / "cloudformation" / "deployment-execution-role-stack.json").read_text(
            encoding="utf-8"
        )
    )
    assert "ExecPolicyKmsKeyManagement" not in template["Resources"]
    statements = template["Resources"]["ExecPolicyDataStores"]["Properties"][
        "PolicyDocument"
    ]["Statement"]
    kms_actions = [
        action
        for statement in statements
        for action in (
            statement.get("Action", [])
            if isinstance(statement.get("Action", []), list)
            else [statement.get("Action")]
        )
        if isinstance(action, str) and action.startswith("kms:")
    ]
    assert set(kms_actions) <= {
        "kms:DescribeKey",
        "kms:ScheduleKeyDeletion",
        "kms:CancelKeyDeletion",
        "kms:DeleteAlias",
    }


def test_migration_stage_disables_topic_encryption_before_key_retirement():
    stage = (
        ROOT
        / "cloudformation"
        / "migrations"
        / "messaging-stack-disable-alarm-kms.yaml"
    ).read_text(encoding="utf-8")
    assert "AlarmTopicKey:" in stage
    assert "AlarmTopicKeyAlias:" in stage
    assert "KmsMasterKeyId: !GetAtt AlarmTopicKey.Arn" not in stage

    workflow = (ROOT / ".github" / "workflows" / "deploy.yaml").read_text(
        encoding="utf-8"
    )
    stage_step = workflow.index("Disable alarm-topic KMS before retiring legacy key")
    final_deploy_step = workflow.index("- name: Deploy Messaging Stack")
    assert stage_step < final_deploy_step
