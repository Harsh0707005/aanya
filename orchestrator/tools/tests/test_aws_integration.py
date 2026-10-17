"""Hermetic tests for aws_integration (boto3 mocked; no live AWS calls)."""

from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.aws_integration import (
    _ConfigError,
    _act_ec2_terminate_instances,
    _aws_integration,
    _list_accounts,
    resolve_session,
)


def _parse(result: str) -> dict:
    data = json.loads(result)
    assert isinstance(data, dict)
    return data


# ---------------------------------------------------------------------------
# Credential resolution priority + region picking
# ---------------------------------------------------------------------------


def test_resolve_session_via_profile_name():
    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session = MagicMock()
        mock_session.region_name = None
        mock_session_cls.return_value = mock_session
        session, label, region = resolve_session(profile_name="prod-profile", region=None)

    assert session is mock_session
    assert label == "profile:prod-profile"
    assert region is None
    mock_session_cls.assert_called_once_with(profile_name="prod-profile", region_name=None)


def test_resolve_session_via_static_keys_and_region(monkeypatch):
    monkeypatch.setenv("AWS_DEV_ACCESS_KEY_ID", "AKIA_FAKE")
    monkeypatch.setenv("AWS_DEV_SECRET_ACCESS_KEY", "secret_fake")
    monkeypatch.setenv("AWS_DEV_REGION", "eu-west-1")

    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session_cls.return_value = MagicMock()
        session, label, region = resolve_session(account_name="dev")

    assert label == "dev"
    assert region == "eu-west-1"
    mock_session_cls.assert_called_once_with(
        aws_access_key_id="AKIA_FAKE",
        aws_secret_access_key="secret_fake",
        aws_session_token=None,
        region_name="eu-west-1",
    )


def test_resolve_session_explicit_region_overrides_account_region(monkeypatch):
    monkeypatch.setenv("AWS_DEV_ACCESS_KEY_ID", "AKIA_FAKE")
    monkeypatch.setenv("AWS_DEV_SECRET_ACCESS_KEY", "secret_fake")
    monkeypatch.setenv("AWS_DEV_REGION", "eu-west-1")

    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session_cls.return_value = MagicMock()
        _session, _label, region = resolve_session(account_name="dev", region="ap-south-1")

    assert region == "ap-south-1"


def test_resolve_session_default_chain_when_no_account(monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)

    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session_cls.return_value = MagicMock()
        session, label, region = resolve_session()

    assert label == "default"
    assert region is None
    mock_session_cls.assert_called_once_with(region_name=None)


def test_resolve_session_unknown_account_raises_helpful_error(monkeypatch):
    for var in (
        "AWS_BOGUS_ACCESS_KEY_ID",
        "AWS_BOGUS_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    with pytest.raises(_ConfigError, match="no credentials found for account 'bogus'"):
        resolve_session(account_name="bogus")


def test_list_accounts_lists_configured_labels(monkeypatch):
    monkeypatch.setenv("AWS_PROD_ACCESS_KEY_ID", "AKIA_PROD")
    monkeypatch.setenv("AWS_PROD_SECRET_ACCESS_KEY", "secret_prod")
    monkeypatch.setenv("AWS_DEV_ACCESS_KEY_ID", "AKIA_FAKE")
    monkeypatch.setenv("AWS_DEV_SECRET_ACCESS_KEY", "secret_fake")
    monkeypatch.setenv("AWS_DEV_REGION", "us-west-2")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)

    with patch("orchestrator.tools.aws_integration.botocore.session.Session") as mock_bc:
        mock_bc.return_value.available_profiles = []
        accounts = _list_accounts()

    labels = {a["label"] for a in accounts["env_accounts"]}
    assert "PROD" in labels
    assert "DEV" in labels
    dev = next(a for a in accounts["env_accounts"] if a["label"] == "DEV")
    assert dev["region"] == "us-west-2"
    assert accounts["default_chain_credentials_present"] is False


# ---------------------------------------------------------------------------
# ec2_list_instances concise shape
# ---------------------------------------------------------------------------


def test_ec2_list_instances_returns_concise_shape(monkeypatch):
    monkeypatch.setenv("AWS_TEST_ACCESS_KEY_ID", "AKIA_FAKE")
    monkeypatch.setenv("AWS_TEST_SECRET_ACCESS_KEY", "secret_fake")
    monkeypatch.delenv("AWS_TEST_ROLE_ARN", raising=False)

    launch_time = datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    fake_page = {
        "Reservations": [
            {
                "Instances": [
                    {
                        "InstanceId": "i-0123456789abcdef0",
                        "State": {"Name": "running"},
                        "InstanceType": "t3.micro",
                        "Placement": {"AvailabilityZone": "us-east-1a"},
                        "LaunchTime": launch_time,
                        "Tags": [{"Key": "Name", "Value": "web-1"}],
                    }
                ]
            }
        ]
    }

    fake_paginator = MagicMock()
    fake_paginator.paginate.return_value = [fake_page]
    fake_client = MagicMock()
    fake_client.get_paginator.return_value = fake_paginator

    fake_session = MagicMock()
    fake_session.client.return_value = fake_client

    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session_cls.return_value = fake_session
        result = _aws_integration(
            action="ec2_list_instances", account_name="test", region="us-east-1"
        )

    data = _parse(result)
    assert data["ok"] is True
    assert data["region"] == "us-east-1"
    instances = data["data"]["instances"]
    assert instances == [
        {
            "id": "i-0123456789abcdef0",
            "name": "web-1",
            "state": "running",
            "type": "t3.micro",
            "az": "us-east-1a",
            "launch_time": "2024-01-01T00:00:00+00:00",
            "private_ip": None,
            "public_ip": None,
            "private_dns": None,
            "public_dns": None,
            "subnet_id": None,
            "vpc_id": None,
        }
    ]
    fake_client.get_paginator.assert_called_once_with("describe_instances")


def test_ec2_list_instances_requires_region_when_none_configured(monkeypatch):
    monkeypatch.setenv("AWS_TEST_ACCESS_KEY_ID", "AKIA_FAKE")
    monkeypatch.setenv("AWS_TEST_SECRET_ACCESS_KEY", "secret_fake")
    monkeypatch.delenv("AWS_TEST_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)

    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session_cls.return_value = MagicMock()
        result = _aws_integration(action="ec2_list_instances", account_name="test")

    data = _parse(result)
    assert data["ok"] is False
    assert "region is required" in data["error"]


# ---------------------------------------------------------------------------
# CloudWatch + misc behavior
# ---------------------------------------------------------------------------


def test_cloudwatch_describe_alarms_concise_shape(monkeypatch):
    monkeypatch.setenv("AWS_TEST_ACCESS_KEY_ID", "AKIA_FAKE")
    monkeypatch.setenv("AWS_TEST_SECRET_ACCESS_KEY", "secret_fake")

    fake_page = {
        "MetricAlarms": [
            {
                "AlarmName": "cpu-high",
                "StateValue": "ALARM",
                "MetricName": "CPUUtilization",
                "Namespace": "AWS/EC2",
                "StateUpdatedTimestamp": datetime.datetime(2024, 1, 2, tzinfo=datetime.timezone.utc),
            }
        ]
    }
    fake_paginator = MagicMock()
    fake_paginator.paginate.return_value = [fake_page]
    fake_client = MagicMock()
    fake_client.get_paginator.return_value = fake_paginator
    fake_session = MagicMock()
    fake_session.client.return_value = fake_client

    with patch("orchestrator.tools.aws_integration.boto3.Session") as mock_session_cls:
        mock_session_cls.return_value = fake_session
        result = _aws_integration(
            action="cloudwatch_describe_alarms",
            account_name="test",
            region="us-east-1",
            state_value="ALARM",
        )

    data = _parse(result)
    assert data["ok"] is True
    assert data["data"]["alarms"] == [
        {
            "name": "cpu-high",
            "state": "ALARM",
            "metric": "CPUUtilization",
            "namespace": "AWS/EC2",
            "updated": "2024-01-02T00:00:00+00:00",
        }
    ]


def test_invalid_action_returns_clean_error():
    data = _parse(_aws_integration(action="not_a_real_action", account_name="default"))
    assert data["ok"] is False
    assert "invalid action" in data["error"]


def test_missing_account_credentials_returns_clean_error(monkeypatch):
    monkeypatch.delenv("AWS_MISSING_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_MISSING_SECRET_ACCESS_KEY", raising=False)
    data = _parse(_aws_integration(action="s3_list_buckets", account_name="missing"))
    assert data["ok"] is False
    assert "no credentials found for account 'missing'" in data["error"]


def test_ssm_session_command_uses_profile_and_region(monkeypatch):
    monkeypatch.setenv("AWS_PROD_REGION", "us-west-2")

    result = _aws_integration(
        action="ssm_session_command",
        account_name="prod",
        profile_name="prod-profile",
        instance_id="i-abc123",
    )
    data = _parse(result)
    assert data["ok"] is True
    assert data["data"]["command"] == (
        "aws ssm start-session --target i-abc123 --profile prod-profile --region us-west-2"
    )


def test_ssm_session_command_with_account_name_exports_credentials_by_reference(monkeypatch):
    """account_name (this project's usual case, no profile_name) needs the
    bare `aws` CLI to see AWS_ACCESS_KEY_ID/SECRET_ACCESS_KEY, which don't
    exist under that name — the command must map them from the account's own
    AWS_<ACCOUNT>_* vars by REFERENCING the variable NAME, never embedding
    the actual secret VALUE (which would leak into logs/action history)."""
    monkeypatch.setenv("AWS_PERSONAL_ACCESS_KEY_ID", "AKIA_TOTALLY_SECRET_VALUE")
    monkeypatch.setenv("AWS_PERSONAL_SECRET_ACCESS_KEY", "shh_dont_leak_this")
    monkeypatch.setenv("AWS_PERSONAL_REGION", "ap-south-1")

    result = _aws_integration(
        action="ssm_session_command",
        account_name="PERSONAL",
        instance_id="i-abc123",
    )
    data = _parse(result)
    assert data["ok"] is True
    command = data["data"]["command"]

    assert 'export AWS_ACCESS_KEY_ID="$AWS_PERSONAL_ACCESS_KEY_ID"' in command
    assert 'export AWS_SECRET_ACCESS_KEY="$AWS_PERSONAL_SECRET_ACCESS_KEY"' in command
    assert command.endswith(
        "aws ssm start-session --target i-abc123 --region ap-south-1"
    )
    # The actual secret values must never appear in the returned string.
    assert "AKIA_TOTALLY_SECRET_VALUE" not in command
    assert "shh_dont_leak_this" not in command


def test_ssm_session_command_without_account_or_profile_has_no_export_prefix():
    result = _aws_integration(
        action="ssm_session_command",
        instance_id="i-abc123",
        region="eu-west-1",
    )
    data = _parse(result)
    assert data["data"]["command"] == (
        "aws ssm start-session --target i-abc123 --region eu-west-1"
    )


def test_ec2_terminate_instances_requires_confirm():
    client = MagicMock()
    with pytest.raises(_ConfigError, match="confirm=true"):
        _act_ec2_terminate_instances(client, instance_ids=["i-abc"], confirm=False)
    client.terminate_instances.assert_not_called()


# --- ec2_terminate_instances safety guard -------------------------------------------------------------
LISTED = "i-0aaaaaaaaaaaaaaa1"
UNLISTED = "i-0bbbbbbbbbbbbbbb2"


def _terminate_client(tagged_listed=True):
    client = MagicMock()
    client.describe_instances.return_value = {
        "Reservations": [{"Instances": [
            {"InstanceId": LISTED, "Tags": [{"Key": "Project", "Value": "agent-swarm"}] if tagged_listed else []},
            {"InstanceId": UNLISTED, "Tags": [{"Key": "Project", "Value": "agent-swarm"}]},
        ]}]
    }
    client.terminate_instances.side_effect = lambda InstanceIds: {
        "TerminatingInstances": [
            {"InstanceId": i, "CurrentState": {"Name": "shutting-down"}, "PreviousState": {"Name": "running"}}
            for i in InstanceIds
        ]
    }
    return client


def test_terminate_by_filter_or_tags_alone_cannot_kill_anything():
    client = _terminate_client()
    # a tag-only / filter-only terminate has no explicit ids: refused, and nothing is described or terminated
    with pytest.raises(_ConfigError, match="instance_ids"):
        _act_ec2_terminate_instances(client, confirm=True, required_tags={"Project": "agent-swarm"})
    with pytest.raises(_ConfigError, match="instance_ids"):
        _act_ec2_terminate_instances(client, confirm=True, filters={"tag:Project": "agent-swarm"})
    with pytest.raises(_ConfigError, match="terminate-by-filter is disabled"):
        _act_ec2_terminate_instances(client, instance_ids=[LISTED], confirm=True, filters={"tag:Project": "agent-swarm"})
    client.terminate_instances.assert_not_called()
    client.describe_instances.assert_not_called()


def test_terminate_never_expands_beyond_the_listed_ids():
    client = _terminate_client()
    # UNLISTED matches the same tags but was not named: only LISTED is terminated
    out = _act_ec2_terminate_instances(client, instance_ids=[LISTED], confirm=True, required_tags={"Project": "agent-swarm"})
    client.terminate_instances.assert_called_once_with(InstanceIds=[LISTED])
    assert [i["id"] for i in out["instances"]] == [LISTED]


def test_terminate_refuses_non_id_entries_with_a_clear_message(caplog):
    client = _terminate_client()
    with caplog.at_level("WARNING"):
        with pytest.raises(_ConfigError) as exc:
            _act_ec2_terminate_instances(client, instance_ids=[LISTED, "msp-server", "i-*"], confirm=True)
    assert "msp-server" in str(exc.value) and "i-*" in str(exc.value) and LISTED not in str(exc.value).split("[")[-1]
    assert "REFUSED" in caplog.text and "msp-server" in caplog.text
    client.terminate_instances.assert_not_called()


def test_terminate_refuses_listed_id_that_fails_required_tags_and_terminates_nothing():
    client = _terminate_client(tagged_listed=False)
    with pytest.raises(_ConfigError, match=LISTED) as exc:
        _act_ec2_terminate_instances(client, instance_ids=[LISTED], confirm=True, required_tags={"Project": "agent-swarm"})
    assert "nothing was terminated" in str(exc.value)
    client.terminate_instances.assert_not_called()


def test_terminate_happy_path_with_explicit_ids_and_confirm():
    client = _terminate_client()
    out = _act_ec2_terminate_instances(client, instance_ids=[LISTED, UNLISTED], confirm="true")
    client.terminate_instances.assert_called_once_with(InstanceIds=[LISTED, UNLISTED])
    assert {i["id"] for i in out["instances"]} == {LISTED, UNLISTED}
    assert all(i["current_state"] == "shutting-down" for i in out["instances"])


def test_terminate_flags_api_reporting_unrequested_ids():
    client = _terminate_client()
    client.terminate_instances.side_effect = None
    client.terminate_instances.return_value = {"TerminatingInstances": [{"InstanceId": LISTED}, {"InstanceId": UNLISTED}]}
    with pytest.raises(_ConfigError, match=UNLISTED):
        _act_ec2_terminate_instances(client, instance_ids=[LISTED], confirm=True)
