"""Comprehensive multi-account AWS integration via boto3.

Covers EC2, SSM, S3, RDS, EKS, CloudWatch, Route 53, Lambda, SQS, SNS,
Secrets Manager, and SSM Parameter Store with normalized convenience actions,
plus a generic ``generic_call`` passthrough that can invoke ANY boto3 client
operation for ANY AWS service (IAM, VPC, CloudFormation, ELB/ALB, Auto Scaling,
ECR, ECS, CloudFront, STS, Organizations, DynamoDB, ... — anything boto3
supports), so the tool never needs a new convenience wrapper just to reach a
new API.

Never asks the user for secret values (see CLAUDE.md's credential policy) —
credentials are read from environment variables / the shared AWS config at
call time.

Credential resolution order, per call:
  1. ``profile_name`` given          -> boto3.Session(profile_name=..., region_name=region)
  2. else ``account_name`` given     -> env vars named for that account (below)
  3. else                            -> boto3's own default credential chain
                                         (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY/
                                         AWS_SESSION_TOKEN/AWS_REGION, AWS_PROFILE,
                                         ~/.aws/credentials [default], or an
                                         instance/container role). Set
                                         AWS_SDK_LOAD_CONFIG=1 to also honor
                                         ~/.aws/config for the default chain.
  In any of the three cases, if ``assume_role_arn`` is also given, that role
  is assumed via STS on top of the resolved session.

Environment variables for a named account (label = UPPERCASE of account_name):
    AWS_<ACCOUNT>_ACCESS_KEY_ID
    AWS_<ACCOUNT>_SECRET_ACCESS_KEY
    AWS_<ACCOUNT>_SESSION_TOKEN     (optional)
    AWS_<ACCOUNT>_REGION            (optional default region for this account)
    AWS_<ACCOUNT>_ROLE_ARN          (optional — auto-assumed if assume_role_arn isn't
                                     explicitly passed)
    AWS_<ACCOUNT>_EXTERNAL_ID       (optional, used with AWS_<ACCOUNT>_ROLE_ARN)

Default (unnamed) chain also honors: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,
AWS_SESSION_TOKEN, AWS_REGION. For SSO/shared-profile users: create profiles in
~/.aws/config and pass profile_name directly (works with AWS_SDK_LOAD_CONFIG=1).

Call action=list_accounts to discover what's actually configured — it reports
both env-var-based accounts and profiles found in ~/.aws/config /
~/.aws/credentials, and never errors even with zero credentials configured.

Example calls:
    aws_integration(action="list_accounts")
    aws_integration(action="ec2_list_instances", account_name="prod", region="us-east-1")
    aws_integration(action="generic_call", account_name="prod", service="iam",
                     operation="list_users", parameters={})
"""

from __future__ import annotations

import base64
import datetime
import json
import logging
import os
import random
import re
import time
from decimal import Decimal
from typing import Any, Callable

import boto3
import botocore.session
from botocore import xform_name
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, NoRegionError

from .base import Tool
from .registry import register

_log = logging.getLogger(__name__)

_DEFAULT_FALLBACK_REGION = "us-east-1"
# Actions safe to default to a fallback region when none is configured
# anywhere (global-ish listing/discovery calls where the exact region
# barely matters for the answer). Everything else must have a real,
# resolvable region or it returns a clear error instead of silently
# querying the wrong place.
_GLOBAL_OK_FALLBACK = frozenset(
    {
        "s3_list_buckets",
        "s3_list_objects",
        "s3_get_object",
        "s3_put_object",
        "route53_list_hosted_zones",
        "ec2_list_regions",
        "ec2_list_availability_zones",
        "ec2_list_volumes",
        "ec2_inspect_disks",
        "ec2_prepare_disks",
        "ssm_run_command",
    }
)

_THROTTLE_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "TooManyRequestsException",
        "SlowDown",
    }
)
_ACCESS_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException", "UnauthorizedAccess", "UnauthorizedOperation"})

_ACCOUNT_ACCESS_KEY_RE = re.compile(r"^AWS_(.+)_ACCESS_KEY_ID$")

_VALID_ACTIONS = frozenset(
    {
        "list_accounts",
        "generic_call",
        "ec2_list_instances",
        "ec2_get_instance",
        "ec2_start_instances",
        "ec2_stop_instances",
        "ec2_terminate_instances",
        "ec2_create_instance",
        "ec2_list_regions",
        "ec2_list_availability_zones",
        "ec2_list_volumes",
        "ec2_inspect_disks",
        "ec2_prepare_disks",
        "ssm_run_command",
        "ssm_session_command",
        "s3_list_buckets",
        "s3_list_objects",
        "s3_get_object",
        "s3_put_object",
        "rds_list_instances",
        "eks_list_clusters",
        "cloudwatch_describe_alarms",
        "cloudwatch_list_metrics",
        "cloudwatch_get_metric_statistics",
        "route53_list_hosted_zones",
        "lambda_list_functions",
        "sqs_list_queues",
        "sns_list_topics",
        "secretsmanager_get_secret_value",
        "ssm_get_parameter",
    }
)


class _ConfigError(Exception):
    """Resolution/argument problems — always turned into a clean error, never a raise out of the tool."""


# ---------------------------------------------------------------------------
# Generic helpers (spec-named, not underscore-prefixed, so tests can import them)
# ---------------------------------------------------------------------------


def to_plain(obj: Any) -> Any:
    """Recursively convert a boto3/botocore response into plain, JSON-safe types."""
    if isinstance(obj, dict):
        return {k: to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_plain(v) for v in obj]
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    if isinstance(obj, (bytes, bytearray)):
        try:
            return bytes(obj).decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(bytes(obj)).decode("ascii")
    if isinstance(obj, (set, frozenset)):
        return sorted(to_plain(v) for v in obj)
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    return str(obj)


def call_with_retries(fn: Callable[..., Any], *args: Any, max_attempts: int = 3, **kwargs: Any) -> Any:
    """Call fn(*args, **kwargs), retrying with exponential backoff + jitter only on throttling errors."""
    attempt = 0
    while True:
        try:
            return fn(*args, **kwargs)
        except ClientError as exc:
            code = (exc.response or {}).get("Error", {}).get("Code", "")
            attempt += 1
            if code not in _THROTTLE_CODES or attempt >= max_attempts:
                raise
            time.sleep((0.5 * (2 ** (attempt - 1))) + random.uniform(0, 0.25))


def _assume_role(
    session: boto3.Session,
    role_arn: str,
    external_id: str | None,
    region: str | None,
    label: str,
) -> tuple[boto3.Session, str]:
    try:
        sts = session.client("sts", region_name=region) if region else session.client("sts")
        kwargs: dict[str, Any] = {"RoleArn": role_arn, "RoleSessionName": "aanya-aws-integration"}
        if external_id:
            kwargs["ExternalId"] = external_id
        resp = call_with_retries(sts.assume_role, **kwargs)
    except (ClientError, BotoCoreError) as exc:
        raise _ConfigError(f"could not assume role {role_arn} for account '{label}': {exc}") from exc
    creds = resp["Credentials"]
    new_session = boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )
    return new_session, f"{label} (assumed-role:{role_arn})"


def resolve_session(
    account_name: str | None = None,
    profile_name: str | None = None,
    region: str | None = None,
    assume_role_arn: str | None = None,
) -> tuple[boto3.Session, str, str | None]:
    """Resolve (boto3.Session, effective_account_label, effective_region).

    Raises _ConfigError with a clear, actionable message on any resolution failure.
    """
    if profile_name and profile_name.strip():
        profile = profile_name.strip()
        session = boto3.Session(profile_name=profile, region_name=region or None)
        resolved_region = region or session.region_name
        label = f"profile:{profile}"
        if assume_role_arn:
            session, label = _assume_role(session, assume_role_arn, None, resolved_region, label)
        return session, label, resolved_region

    if account_name and str(account_name).strip():
        account = str(account_name).strip()
        upper = account.upper()
        access_key = os.environ.get(f"AWS_{upper}_ACCESS_KEY_ID")
        secret_key = os.environ.get(f"AWS_{upper}_SECRET_ACCESS_KEY")
        session_token = os.environ.get(f"AWS_{upper}_SESSION_TOKEN") or None
        acct_region = os.environ.get(f"AWS_{upper}_REGION")
        role_arn_env = os.environ.get(f"AWS_{upper}_ROLE_ARN")
        external_id_env = os.environ.get(f"AWS_{upper}_EXTERNAL_ID")
        resolved_region = (
            region or acct_region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        )
        if not (access_key and secret_key):
            raise _ConfigError(
                f"no credentials found for account '{account}'. Expected env vars "
                f"AWS_{upper}_ACCESS_KEY_ID and AWS_{upper}_SECRET_ACCESS_KEY (optionally "
                f"AWS_{upper}_SESSION_TOKEN, AWS_{upper}_REGION, AWS_{upper}_ROLE_ARN, "
                f"AWS_{upper}_EXTERNAL_ID)."
            )
        session = boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=resolved_region,
        )
        label = account
        effective_role = assume_role_arn or role_arn_env
        if effective_role:
            effective_external_id = None if assume_role_arn else external_id_env
            session, label = _assume_role(session, effective_role, effective_external_id, resolved_region, account)
        return session, label, resolved_region

    # Default AWS SDK credential chain.
    resolved_region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    session = boto3.Session(region_name=resolved_region)
    label = "default"
    if assume_role_arn:
        session, label = _assume_role(session, assume_role_arn, None, resolved_region, label)
    return session, label, resolved_region


# ---------------------------------------------------------------------------
# list_accounts
# ---------------------------------------------------------------------------


def _list_accounts() -> dict:
    env_accounts: dict[str, dict] = {}
    for key in os.environ:
        m = _ACCOUNT_ACCESS_KEY_RE.match(key)
        if not m:
            continue
        label = m.group(1)
        env_accounts[label] = {
            "label": label,
            "region": os.environ.get(f"AWS_{label}_REGION") or None,
            "has_role_arn": bool(os.environ.get(f"AWS_{label}_ROLE_ARN")),
        }

    profiles: list[dict] = []
    try:
        botocore_session = botocore.session.Session()
        for name in sorted(set(botocore_session.available_profiles)):
            region = None
            try:
                region = botocore.session.Session(profile=name).get_scoped_config().get("region")
            except Exception:
                region = None
            profiles.append({"name": name, "region": region})
    except Exception:  # noqa: BLE001 — discovery must never fail the whole action
        profiles = []

    default_chain_present = bool(
        (os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"))
        or os.environ.get("AWS_PROFILE")
    )

    return {
        "env_accounts": sorted(env_accounts.values(), key=lambda a: a["label"]),
        "profiles": profiles,
        "default_region": os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
        "default_chain_credentials_present": default_chain_present,
    }


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


# A describe_* over hundreds of resources (every "Deep Learning*" AMI, every
# security group) can return megabytes. Cap lists so one call can't dump that
# into the model's context — keep valid JSON and say what was cut. core.run
# also hard-caps every tool result; this keeps the aws output USEFUL under it.
_MAX_LIST_ITEMS = 40


def _bound(obj, depth: int = 0):
    if isinstance(obj, list) and len(obj) > _MAX_LIST_ITEMS:
        return obj[:_MAX_LIST_ITEMS] + [{
            "_truncated": f"showing {_MAX_LIST_ITEMS} of {len(obj)} items — add Filters / "
                          "a specific id / pagination to narrow the request"
        }]
    if isinstance(obj, dict) and depth < 4:
        return {k: _bound(v, depth + 1) for k, v in obj.items()}
    return obj


def _envelope(
    ok: bool,
    action: str,
    *,
    account: str | None = None,
    region: str | None = None,
    data: Any = None,
    error: str | None = None,
) -> str:
    body: dict[str, Any] = {"ok": ok, "action": action}
    if account is not None:
        body["account"] = account
    if region is not None:
        body["region"] = region
    if data is not None:
        body["data"] = _bound(to_plain(data))
    if error is not None:
        body["error"] = error
    return json.dumps(body, indent=2, default=str)


def _format_client_error(action: str, exc: ClientError) -> str:
    err = exc.response.get("Error", {}) if hasattr(exc, "response") else {}
    code = err.get("Code", "")
    message = err.get("Message", str(exc))
    if code in _ACCESS_DENIED_CODES:
        return (
            f"AccessDenied while performing '{action}': {message}. Check that the IAM identity "
            "behind these credentials/role has permission for this action and resource, and "
            "(if assume_role_arn was used) that the role's trust policy and permissions allow it."
        )
    return f"AWS error ({code or 'unknown'}) during '{action}': {message}"


# ---------------------------------------------------------------------------
# Input coercion (model args may arrive as JSON strings)
# ---------------------------------------------------------------------------


def _as_list(value: Any) -> list | None:
    if value is None:
        return None
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        parsed = json.loads(s)
        if not isinstance(parsed, list):
            raise _ConfigError(f"expected a JSON array, got: {value!r}")
        return parsed
    raise _ConfigError(f"expected a list, got {type(value).__name__}")


def _as_dict(value: Any) -> dict | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        parsed = json.loads(s)
        if not isinstance(parsed, dict):
            raise _ConfigError(f"expected a JSON object, got: {value!r}")
        return parsed
    raise _ConfigError(f"expected a dict, got {type(value).__name__}")


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "y", "on"}:
        return True
    if s in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _as_int(value: Any, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_ec2_filters(filters: Any) -> list | None:
    filters = _as_dict(filters) if isinstance(filters, str) else filters
    if not filters:
        return None
    if isinstance(filters, list):
        return filters
    if isinstance(filters, dict):
        out = []
        for k, v in filters.items():
            values = v if isinstance(v, list) else [v]
            out.append({"Name": k, "Values": [str(x) for x in values]})
        return out
    return None


# ---------------------------------------------------------------------------
# EC2
# ---------------------------------------------------------------------------


def _ec2_instance_summary(inst: dict) -> dict:
    tags = {t.get("Key"): t.get("Value") for t in (inst.get("Tags") or []) if isinstance(t, dict)}
    return {
        "id": inst.get("InstanceId"),
        "name": tags.get("Name"),
        "state": (inst.get("State") or {}).get("Name"),
        "type": inst.get("InstanceType"),
        "az": (inst.get("Placement") or {}).get("AvailabilityZone"),
        "launch_time": inst.get("LaunchTime"),
        "private_ip": inst.get("PrivateIpAddress"),
        "public_ip": inst.get("PublicIpAddress"),
        "private_dns": inst.get("PrivateDnsName"),
        "public_dns": inst.get("PublicDnsName"),
        "subnet_id": inst.get("SubnetId"),
        "vpc_id": inst.get("VpcId"),
    }


def _iter_instances(client: Any, kwargs: dict) -> list[dict]:
    def _collect() -> list[dict]:
        pages = client.get_paginator("describe_instances").paginate(**kwargs)
        seen: dict[str, dict] = {}
        for page in pages:
            for reservation in page.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    summary = _ec2_instance_summary(inst)
                    if summary["id"] and summary["id"] not in seen:
                        seen[summary["id"]] = summary
        return list(seen.values())

    return call_with_retries(_collect)


def _act_ec2_list_instances(client: Any, *, filters: Any = None, **_: Any) -> dict:
    flt = _normalize_ec2_filters(filters)
    kwargs = {"Filters": flt} if flt else {}
    instances = _iter_instances(client, kwargs)
    return {"instances": instances, "count": len(instances)}


def _act_ec2_get_instance(client: Any, *, instance_id: str | None = None, **_: Any) -> dict:
    if not instance_id or not str(instance_id).strip():
        raise _ConfigError("instance_id is required for ec2_get_instance.")
    resp = call_with_retries(client.describe_instances, InstanceIds=[str(instance_id).strip()])
    for reservation in resp.get("Reservations", []):
        for inst in reservation.get("Instances", []):
            return _ec2_instance_summary(inst)
    raise _ConfigError(f"instance '{instance_id}' not found.")


def _act_ec2_start_instances(client: Any, *, instance_ids: Any = None, **_: Any) -> dict:
    ids = _as_list(instance_ids)
    if not ids:
        raise _ConfigError("instance_ids (non-empty list) is required for ec2_start_instances.")
    resp = call_with_retries(client.start_instances, InstanceIds=ids)
    return {
        "instances": [
            {
                "id": c.get("InstanceId"),
                "current_state": (c.get("CurrentState") or {}).get("Name"),
                "previous_state": (c.get("PreviousState") or {}).get("Name"),
            }
            for c in resp.get("StartingInstances", [])
        ]
    }


def _act_ec2_stop_instances(client: Any, *, instance_ids: Any = None, force: Any = None, **_: Any) -> dict:
    ids = _as_list(instance_ids)
    if not ids:
        raise _ConfigError("instance_ids (non-empty list) is required for ec2_stop_instances.")
    kwargs: dict[str, Any] = {"InstanceIds": ids}
    forced = _as_bool(force)
    if forced is not None:
        kwargs["Force"] = forced
    resp = call_with_retries(client.stop_instances, **kwargs)
    return {
        "instances": [
            {
                "id": c.get("InstanceId"),
                "current_state": (c.get("CurrentState") or {}).get("Name"),
                "previous_state": (c.get("PreviousState") or {}).get("Name"),
            }
            for c in resp.get("StoppingInstances", [])
        ]
    }


_INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")


def _refuse_terminate(message: str, **context: Any) -> None:
    """Log and raise a refusal. Termination is irreversible, so every refusal is recorded."""
    _log.warning("ec2_terminate_instances REFUSED: %s %s", message, context or "")
    raise _ConfigError(f"ec2_terminate_instances refused: {message}")


def _act_ec2_terminate_instances(
    client: Any,
    *,
    instance_ids: Any = None,
    confirm: Any = None,
    required_tags: Any = None,
    filters: Any = None,
    **_: Any,
) -> dict:
    """Terminate EXACTLY the instances the caller names. Safety guard (an unconfirmed, scope-derived terminate once
    killed an unrelated instance):

    * ``instance_ids`` must be an explicit, non-empty list of literal ids (``i-...``); names, tag values, wildcards
      and anything else are refused, and nothing is derived from filters / describe output / tags.
    * ``filters`` is not accepted here at all (terminate-by-filter is disabled).
    * ``confirm=true`` is required.
    * ``required_tags`` can only NARROW: if any listed id lacks the tags, the whole call is refused and nothing is
      terminated; it never adds ids.
    """
    ids = _as_list(instance_ids)
    if not ids:
        _refuse_terminate("instance_ids (non-empty list of explicit instance ids) is required; "
                          "terminating by filter, tag or name is not supported")
    if _as_dict(filters):
        _refuse_terminate("terminate-by-filter is disabled; pass explicit instance_ids only", filters=_as_dict(filters))
    if not _as_bool(confirm):
        _refuse_terminate("confirm=true is required (refusing unconfirmed terminate)", instance_ids=ids)
    requested = list(dict.fromkeys(str(i).strip() for i in ids))
    malformed = [i for i in requested if not _INSTANCE_ID_RE.match(i)]
    if malformed:
        _refuse_terminate(f"not explicit instance ids (names, tags and wildcards are not accepted): {malformed}",
                          instance_ids=requested)
    tag_scope = _as_dict(required_tags) or {}
    if tag_scope:
        desc = call_with_retries(client.describe_instances, InstanceIds=requested)
        matching: set[str] = set()
        for reservation in desc.get("Reservations", []):
            for inst in reservation.get("Instances", []):
                tags = {t.get("Key"): t.get("Value") for t in (inst.get("Tags") or [])}
                if all(tags.get(k) == v for k, v in tag_scope.items()):
                    matching.add(inst["InstanceId"])
        not_matching = [i for i in requested if i not in matching]
        if not_matching:
            _refuse_terminate(f"instances do not match required_tags {tag_scope}: {not_matching}; nothing was terminated",
                              instance_ids=requested)
    resp = call_with_retries(client.terminate_instances, InstanceIds=requested)
    reported = [c.get("InstanceId") for c in resp.get("TerminatingInstances", [])]
    stray = [i for i in reported if i not in requested]
    if stray:
        # cannot be undone, but must never be silent
        _log.error("ec2_terminate_instances: API reported termination of ids NOT requested: %s (requested %s)", stray, requested)
        raise _ConfigError(f"ec2_terminate_instances: the API reported terminating ids that were not in instance_ids: {stray}")
    _log.info("ec2_terminate_instances terminated %s", requested)
    return {
        "instances": [
            {
                "id": c.get("InstanceId"),
                "current_state": (c.get("CurrentState") or {}).get("Name"),
                "previous_state": (c.get("PreviousState") or {}).get("Name"),
            }
            for c in resp.get("TerminatingInstances", [])
        ]
    }


def _act_ec2_create_instance(
    client: Any,
    *,
    ami_id: str | None = None,
    instance_type: str | None = None,
    key_name: str | None = None,
    security_group_ids: Any = None,
    subnet_id: str | None = None,
    iam_instance_profile: str | None = None,
    user_data: str | None = None,
    ebs_optimized: Any = None,
    volume_size_gb: Any = None,
    volume_type: str | None = None,
    tags: Any = None,
    min_count: Any = 1,
    max_count: Any = 1,
    **_: Any,
) -> dict:
    if not ami_id or not str(ami_id).strip():
        raise _ConfigError("ami_id is required for ec2_create_instance.")
    if not instance_type or not str(instance_type).strip():
        raise _ConfigError("instance_type is required for ec2_create_instance.")
    kwargs: dict[str, Any] = {
        "ImageId": str(ami_id).strip(),
        "InstanceType": str(instance_type).strip(),
        "MinCount": _as_int(min_count, 1) or 1,
        "MaxCount": _as_int(max_count, 1) or 1,
    }
    if key_name:
        kwargs["KeyName"] = key_name
    sg_ids = _as_list(security_group_ids)
    if sg_ids:
        kwargs["SecurityGroupIds"] = sg_ids
    if subnet_id:
        kwargs["SubnetId"] = subnet_id
    if iam_instance_profile:
        kwargs["IamInstanceProfile"] = {"Name": iam_instance_profile}
    if user_data:
        kwargs["UserData"] = user_data
    eo = _as_bool(ebs_optimized)
    if eo is not None:
        kwargs["EbsOptimized"] = eo
    size_gb = _as_int(volume_size_gb, None)
    if size_gb is not None or volume_type:
        ebs: dict[str, Any] = {}
        if size_gb is not None:
            ebs["VolumeSize"] = size_gb
        if volume_type:
            ebs["VolumeType"] = volume_type
        # Resize the AMI's OWN root device. The device name must MATCH the
        # image's RootDeviceName or this stops being a resize and becomes an
        # extra disk: Windows AMIs root at /dev/sda1, most Linux ones at
        # /dev/xvda, and a mapping that names neither simply attaches another
        # volume. That is not hypothetical — a hardcoded /dev/xvda on a Windows
        # AMI produced a machine running on the image's default 30GB root with
        # 5.6GB free, while the requested 200GB sat attached, RAW and invisible
        # to the OS, and the install it was provisioned for had nowhere to go.
        # Never guessed. A wrong device name fails SILENTLY — it launches, and
        # the extra disk only shows up later as a machine mysteriously out of
        # space — so an unreadable image is reported instead, which the caller
        # can actually act on.
        try:
            images = call_with_retries(client.describe_images, ImageIds=[kwargs["ImageId"]])
            image = (images.get("Images") or [{}])[0]
            root_device = image.get("RootDeviceName")
        except Exception as exc:  # noqa: BLE001 — surfaced as a clean config error
            raise _ConfigError(
                f"could not read image {kwargs['ImageId']} to find its root device, so "
                f"volume_size_gb/volume_type cannot be applied safely: {exc}"
            ) from exc
        if not root_device:
            raise _ConfigError(
                f"image {kwargs['ImageId']} does not report a RootDeviceName, so "
                "volume_size_gb/volume_type cannot be applied safely. Launch without "
                "them and resize the volume afterwards."
            )
        for mapping in image.get("BlockDeviceMappings", []):
            if mapping.get("DeviceName") == root_device and "Ebs" in mapping:
                # Never shrink below the image's own root — AWS rejects it.
                ami_size = mapping["Ebs"].get("VolumeSize")
                if size_gb is not None and ami_size and size_gb < ami_size:
                    ebs["VolumeSize"] = ami_size
                break
        kwargs["BlockDeviceMappings"] = [{"DeviceName": root_device, "Ebs": ebs}]
    tag_dict = _as_dict(tags)
    if tag_dict:
        kwargs["TagSpecifications"] = [
            {"ResourceType": "instance", "Tags": [{"Key": k, "Value": v} for k, v in tag_dict.items()]}
        ]
    resp = call_with_retries(client.run_instances, **kwargs)
    new_instances = [_ec2_instance_summary(i) for i in resp.get("Instances", [])]
    return {"instances": new_instances, "instance_ids": [i["id"] for i in new_instances]}




def _ssm_client(session: Any, region: str | None) -> Any:
    """An SSM client on the SAME credentials as the EC2 client.

    Handlers are handed a service client, not the session that made it, and a
    botocore client does not expose its session — so the session is passed
    through explicitly rather than reconstructed.
    """
    if session is None:
        raise _ConfigError("no AWS session available for SSM.")
    return session.client("ssm", region_name=region)


def _act_ec2_list_volumes(
    client: Any, *, instance_id: str | None = None, volume_ids: Any = None, **_: Any
) -> dict:
    """EBS volumes, with the thing that actually matters flagged: whether a
    volume is attached but unused.

    Provisioning can leave a machine with storage it cannot see — a mapping
    that misses the AMI's root device attaches an extra disk instead of
    resizing the root, and that disk arrives RAW. The OS then runs out of space
    on the image's small default root while the volume sits there untouched.
    """
    kwargs: dict[str, Any] = {}
    if instance_id:
        kwargs["Filters"] = [{"Name": "attachment.instance-id", "Values": [str(instance_id).strip()]}]
    ids = _as_list(volume_ids)
    if ids:
        kwargs["VolumeIds"] = ids
    resp = call_with_retries(client.describe_volumes, **kwargs)
    volumes = []
    for v in resp.get("Volumes", []):
        attachments = [
            {
                "instance_id": a.get("InstanceId"),
                "device": a.get("Device"),
                "state": a.get("State"),
                "delete_on_termination": a.get("DeleteOnTermination"),
            }
            for a in v.get("Attachments", [])
        ]
        volumes.append({
            "volume_id": v.get("VolumeId"),
            "size_gb": v.get("Size"),
            "type": v.get("VolumeType"),
            "state": v.get("State"),
            "encrypted": v.get("Encrypted"),
            "availability_zone": v.get("AvailabilityZone"),
            "attachments": attachments,
            "attached": bool(attachments),
        })
    volumes.sort(key=lambda v: (not v["attached"], -(v["size_gb"] or 0)))
    note = None
    if instance_id and len(volumes) > 1:
        note = (
            "This instance has more than one volume. If the OS reports less space than you "
            "provisioned, a volume is probably attached but never partitioned or mounted — "
            "check with ec2_inspect_disks and fix it with ec2_prepare_disks."
        )
    return {"volumes": volumes, "count": len(volumes), "note": note}


_DISK_INSPECT_WINDOWS = r"""
$disks = Get-Disk | Sort-Object Number
foreach ($d in $disks) {
  $parts = @(Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter })
  $letters = ($parts | ForEach-Object { $_.DriveLetter }) -join ','
  '{0}|{1}|{2}|{3}|{4}' -f $d.Number, [math]::Round($d.Size/1GB), $d.PartitionStyle, $letters, $d.OperationalStatus
}
'---VOLUMES---'
Get-Volume | Where-Object DriveLetter | ForEach-Object {
  '{0}|{1}|{2}' -f $_.DriveLetter, [math]::Round($_.Size/1GB,1), [math]::Round($_.SizeRemaining/1GB,1)
}
"""

_DISK_PREPARE_WINDOWS = r"""
$done = @()
foreach ($d in (Get-Disk | Where-Object { $_.PartitionStyle -eq 'RAW' } | Sort-Object Number)) {
  try {
    if ($d.OperationalStatus -ne 'Online') { Set-Disk -Number $d.Number -IsOffline $false; Set-Disk -Number $d.Number -IsReadOnly $false }
    Initialize-Disk -Number $d.Number -PartitionStyle GPT -Confirm:$false -ErrorAction SilentlyContinue
    $p = New-Partition -DiskNumber $d.Number -UseMaximumSize -AssignDriveLetter
    Format-Volume -DriveLetter $p.DriveLetter -FileSystem NTFS -NewFileSystemLabel 'Data' -Confirm:$false | Out-Null
    $done += ('disk {0} ({1} GB) -> {2}:' -f $d.Number, [math]::Round($d.Size/1GB), $p.DriveLetter)
  } catch {
    $done += ('disk {0} FAILED: {1}' -f $d.Number, $_.Exception.Message)
  }
}
if ($done.Count -eq 0) { 'nothing to do - no uninitialised disks' } else { $done -join "`n" }
"""

_DISK_INSPECT_LINUX = r"""
lsblk -rno NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT | awk '{print $1"|"$2"|"$3"|"$4"|"$5}'
echo '---VOLUMES---'
df -h --output=target,size,avail -x tmpfs -x devtmpfs 2>/dev/null | tail -n +2
"""

_DISK_PREPARE_LINUX = r"""
set -u
done_any=0
root_src=$(findmnt -no SOURCE / | sed 's/[0-9]*$//')
for dev in $(lsblk -rno NAME,TYPE | awk '$2=="disk"{print $1}'); do
  path="/dev/$dev"
  [ "$path" = "$root_src" ] && continue
  # only touch a disk with NO partitions and NO filesystem signature
  if [ -n "$(lsblk -rno NAME "$path" | tail -n +2)" ]; then continue; fi
  if [ -n "$(lsblk -rno FSTYPE "$path" | tr -d '
')" ]; then continue; fi
  mnt="/mnt/$dev"
  mkfs.ext4 -q -F "$path" && mkdir -p "$mnt" && mount "$path" "$mnt" || continue
  uuid=$(blkid -s UUID -o value "$path")
  grep -q "$uuid" /etc/fstab 2>/dev/null || echo "UUID=$uuid $mnt ext4 defaults,nofail 0 2" >> /etc/fstab
  echo "$path -> $mnt"
  done_any=1
done
[ "$done_any" = "1" ] || echo 'nothing to do - no uninitialised disks'
"""


_SSM_HEARTBEAT_INTERVAL = 15.0  # first gap between "still running" lines for a polling ssm_run_command
_SSM_HEARTBEAT_MAX_INTERVAL = 300.0  # longest gap; a long wait backs off to this


def _ssm_heartbeat_gap(elapsed: float) -> float:
    """Gap before the next "still running" line. It grows with the wait (a
    quarter of the time already waited), so a short command reports every 15s
    and a 20-minute one about every 5 minutes instead of 80 identical lines."""
    return min(max(_SSM_HEARTBEAT_INTERVAL, elapsed / 4), _SSM_HEARTBEAT_MAX_INTERVAL)


def _emit_ssm_heartbeat(command_id: str, status: str, elapsed: float, invocation: dict) -> None:
    """Surface progress while ssm_run_command's internal poll is still running —
    otherwise a long remote command shows nothing at all until it returns, up
    to the full timeout later. Best-effort: a heartbeat failure must never
    break the actual wait it's reporting on. SSM sometimes exposes partial
    plugin Output before the command finishes; included when present, but the
    status+elapsed line alone already answers "is this stuck or progressing".
    """
    try:
        from .. import ui

        snippet = ""
        for plugin in invocation.get("CommandPlugins", []) or []:
            partial = (plugin.get("Output") or "").strip()
            if partial:
                snippet = partial.replace("\n", " ")[-160:]
                break
        msg = f"still running ({elapsed:.0f}s): SSM command {command_id[:8]}… status={status}"
        if snippet:
            msg += f" — {snippet}"
        ui.write_line(ui.sub_status_line(ui.current_label(), msg))
    except Exception:
        pass


def _ssm_run(client: Any, instance_id: str, commands: list, doc: str, timeout: int = 600) -> dict:
    """Send a command via SSM and poll it to completion, returning its output.

    One call, not send-then-poll-then-poll. Polling from the agent side costs a
    tool turn and two model round trips per check, which is how server work
    exhausted its budget before doing anything.
    """
    import time as _time

    sent = call_with_retries(
        client.send_command,
        InstanceIds=[instance_id],
        DocumentName=doc,
        Parameters={"commands": commands},
        TimeoutSeconds=max(60, min(int(timeout), 3600)),
    )
    command_id = sent["Command"]["CommandId"]
    started = _time.monotonic()
    deadline = started + max(30, min(int(timeout), 3600))
    next_heartbeat = started + _SSM_HEARTBEAT_INTERVAL
    status, output, error = "Pending", "", ""
    while _time.monotonic() < deadline:
        _time.sleep(3)
        from ..tasks import live_thoughts as _live_thoughts
        if _live_thoughts.pending():
            # The person wrote while this was running: hand control back now.
            # The command keeps running on the machine; its id is returned.
            return {"command_id": command_id, "status": "InProgress", "output": "", "stderr": "",
                    "note": "stopped waiting because the person sent a message; the command is "
                            "still running. Read the message, then check this command id again."}
        try:
            invocations = client.list_command_invocations(CommandId=command_id, Details=True)
        except Exception:
            continue
        items = invocations.get("CommandInvocations") or []
        if not items:
            continue
        status = items[0].get("Status", "Pending")
        if status in ("Success", "Failed", "Cancelled", "TimedOut"):
            for plugin in items[0].get("CommandPlugins", []):
                output += plugin.get("Output") or ""
                error += plugin.get("StandardErrorContent") or ""
            break
        now = _time.monotonic()
        if now >= next_heartbeat:
            next_heartbeat = now + _ssm_heartbeat_gap(now - started)
            try:
                _emit_ssm_heartbeat(command_id, status, now - started, items[0])
            except Exception:
                pass  # heartbeat must never break the actual poll, whatever fails
    return {
        "command_id": command_id,
        "status": status,
        "output": output.strip()[:15000],
        "stderr": error.strip()[:3000],
    }


def _platform_of(ec2_client: Any, instance_id: str) -> str:
    try:
        resp = call_with_retries(ec2_client.describe_instances, InstanceIds=[instance_id])
        inst = resp["Reservations"][0]["Instances"][0]
        if (inst.get("Platform") or "").lower() == "windows":
            return "windows"
        if "windows" in (inst.get("PlatformDetails") or "").lower():
            return "windows"
    except Exception:
        pass
    return "linux"


def _act_ec2_inspect_disks(
    client: Any, *, instance_id: str | None = None,
    _session: Any = None, _region: str | None = None, **_: Any,
) -> dict:
    """What the OS actually sees: every disk, whether it is formatted, and how
    much free space each mounted volume has.

    Answers the question that provisioning data cannot: an EBS volume can be
    attached and still be invisible to the machine.
    """
    if not instance_id:
        raise _ConfigError("instance_id is required for ec2_inspect_disks.")
    instance_id = str(instance_id).strip()
    platform = _platform_of(client, instance_id)
    ssm = _ssm_client(_session, _region)
    if platform == "windows":
        result = _ssm_run(ssm, instance_id, [_DISK_INSPECT_WINDOWS], "AWS-RunPowerShellScript", 300)
    else:
        result = _ssm_run(ssm, instance_id, [_DISK_INSPECT_LINUX], "AWS-RunShellScript", 300)

    disks, volumes, section = [], [], "disks"
    for line in (result["output"] or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("---VOLUMES---"):
            section = "volumes"
            continue
        (disks if section == "disks" else volumes).append(line)
    unformatted = [d for d in disks if "RAW" in d.upper() or d.endswith("||")]
    return {
        "instance_id": instance_id,
        "platform": platform,
        "ssm_status": result["status"],
        "disks": disks,
        "volumes": volumes,
        "unformatted_disks": unformatted,
        "note": (
            "There are attached disks the OS cannot use. Run ec2_prepare_disks to "
            "initialise, format and mount them." if unformatted else None
        ),
        "raw_output": result["output"] if not disks else None,
    }


def _act_ec2_prepare_disks(
    client: Any, *, instance_id: str | None = None,
    _session: Any = None, _region: str | None = None, **_: Any,
) -> dict:
    """Initialise, format and mount any attached disk the OS cannot yet use.

    ONLY touches disks that are completely unused — RAW on Windows, and on
    Linux a whole disk with no partitions AND no filesystem signature, never
    the root device. A disk carrying data is left alone, because formatting the
    wrong one is unrecoverable.
    """
    if not instance_id:
        raise _ConfigError("instance_id is required for ec2_prepare_disks.")
    instance_id = str(instance_id).strip()
    platform = _platform_of(client, instance_id)
    ssm = _ssm_client(_session, _region)
    if platform == "windows":
        result = _ssm_run(ssm, instance_id, [_DISK_PREPARE_WINDOWS], "AWS-RunPowerShellScript", 900)
    else:
        result = _ssm_run(ssm, instance_id, [_DISK_PREPARE_LINUX], "AWS-RunShellScript", 900)
    return {
        "instance_id": instance_id,
        "platform": platform,
        "ssm_status": result["status"],
        "changed": "nothing to do" not in (result["output"] or ""),
        "detail": result["output"],
        "stderr": result["stderr"] or None,
    }


def _act_ssm_run_command(
    client: Any,
    *,
    instance_id: str | None = None,
    commands: Any = None,
    timeout_seconds: Any = None,
    _session: Any = None,
    _region: str | None = None,
    **_: Any,
) -> dict:
    """Run a command on an instance and return its OUTPUT, in one call.

    Sends via SSM and polls to completion internally. The alternative —
    send_command then repeated list_command_invocations from the agent side —
    costs a tool turn and two model round trips per poll, which is how a real
    server-setup task spent its whole budget without finishing.
    """
    if not instance_id:
        raise _ConfigError("instance_id is required for ssm_run_command.")
    cmds = _as_list(commands) or ([str(commands)] if commands else [])
    if not cmds:
        raise _ConfigError("commands is required for ssm_run_command (a string or list of strings).")
    instance_id = str(instance_id).strip()
    platform = _platform_of(client, instance_id)
    doc = "AWS-RunPowerShellScript" if platform == "windows" else "AWS-RunShellScript"
    ssm = _ssm_client(_session, _region)
    result = _ssm_run(ssm, instance_id, cmds, doc, _as_int(timeout_seconds, 600) or 600)
    result["platform"] = platform
    result["instance_id"] = instance_id
    return result


def _act_ec2_list_regions(client: Any, **_: Any) -> dict:
    resp = call_with_retries(client.describe_regions)
    return {
        "regions": [
            {"name": r.get("RegionName"), "endpoint": r.get("Endpoint"), "opt_in_status": r.get("OptInStatus")}
            for r in resp.get("Regions", [])
        ]
    }


def _act_ec2_list_availability_zones(client: Any, **_: Any) -> dict:
    resp = call_with_retries(client.describe_availability_zones)
    return {
        "availability_zones": [
            {"name": z.get("ZoneName"), "region": z.get("RegionName"), "state": z.get("State")}
            for z in resp.get("AvailabilityZones", [])
        ]
    }


# ---------------------------------------------------------------------------
# S3
# ---------------------------------------------------------------------------


def _act_s3_list_buckets(client: Any, **_: Any) -> dict:
    resp = call_with_retries(client.list_buckets)
    return {"buckets": [{"name": b.get("Name"), "creation_date": b.get("CreationDate")} for b in resp.get("Buckets", [])]}


def _act_s3_list_objects(client: Any, *, bucket: str | None = None, prefix: str | None = None, max_keys: Any = None, **_: Any) -> dict:
    if not bucket or not str(bucket).strip():
        raise _ConfigError("bucket is required for s3_list_objects.")
    page_kwargs: dict[str, Any] = {"Bucket": bucket}
    if prefix:
        page_kwargs["Prefix"] = prefix
    mk = _as_int(max_keys, None)
    if mk is not None:
        page_kwargs["PaginationConfig"] = {"MaxItems": mk}

    def _collect() -> list[dict]:
        seen: dict[str, dict] = {}
        for page in client.get_paginator("list_objects_v2").paginate(**page_kwargs):
            for obj in page.get("Contents", []) or []:
                key = obj.get("Key")
                if key and key not in seen:
                    seen[key] = {
                        "key": key,
                        "size": obj.get("Size"),
                        "last_modified": obj.get("LastModified"),
                        "storage_class": obj.get("StorageClass"),
                        "etag": obj.get("ETag"),
                    }
        return list(seen.values())

    objects = call_with_retries(_collect)
    return {"objects": objects, "count": len(objects)}


def _act_s3_get_object(client: Any, *, bucket: str | None = None, key: str | None = None, as_text: Any = None, **_: Any) -> dict:
    if not bucket or not str(bucket).strip():
        raise _ConfigError("bucket is required for s3_get_object.")
    if not key or not str(key).strip():
        raise _ConfigError("key is required for s3_get_object.")
    resp = call_with_retries(client.get_object, Bucket=bucket, Key=key)
    content_type = resp.get("ContentType") or ""
    body = resp["Body"].read()
    size = resp.get("ContentLength", len(body))
    etag = resp.get("ETag")
    want_text = _as_bool(as_text)
    if want_text and (content_type.startswith("text/") or content_type == "application/json"):
        return {
            "content": body.decode("utf-8", errors="replace"),
            "encoding": "text",
            "content_type": content_type,
            "size": size,
            "etag": etag,
        }
    return {
        "content": base64.b64encode(body).decode("ascii"),
        "encoding": "base64",
        "content_type": content_type,
        "size": size,
        "etag": etag,
    }


def _act_s3_put_object(
    client: Any,
    *,
    bucket: str | None = None,
    key: str | None = None,
    content: str | None = None,
    content_type: str | None = None,
    base64_encoded: Any = None,
    **_: Any,
) -> dict:
    if not bucket or not str(bucket).strip():
        raise _ConfigError("bucket is required for s3_put_object.")
    if not key or not str(key).strip():
        raise _ConfigError("key is required for s3_put_object.")
    if content is None:
        raise _ConfigError("content is required for s3_put_object.")
    body = base64.b64decode(content) if _as_bool(base64_encoded) else content.encode("utf-8")
    kwargs: dict[str, Any] = {"Bucket": bucket, "Key": key, "Body": body}
    if content_type:
        kwargs["ContentType"] = content_type
    resp = call_with_retries(client.put_object, **kwargs)
    return {"bucket": bucket, "key": key, "size": len(body), "etag": resp.get("ETag")}


# ---------------------------------------------------------------------------
# RDS / EKS / CloudWatch / Route 53 / Lambda / SQS / SNS / Secrets Manager / SSM
# ---------------------------------------------------------------------------


def _act_rds_list_instances(client: Any, **_: Any) -> dict:
    def _collect() -> list[dict]:
        out = []
        for page in client.get_paginator("describe_db_instances").paginate():
            for db in page.get("DBInstances", []):
                endpoint = db.get("Endpoint") or {}
                out.append(
                    {
                        "id": db.get("DBInstanceIdentifier"),
                        "engine": db.get("Engine"),
                        "status": db.get("DBInstanceStatus"),
                        "instance_class": db.get("DBInstanceClass"),
                        "endpoint": f"{endpoint.get('Address')}:{endpoint.get('Port')}" if endpoint.get("Address") else None,
                        "az": db.get("AvailabilityZone"),
                    }
                )
        return out

    instances = call_with_retries(_collect)
    return {"instances": instances}


def _act_eks_list_clusters(client: Any, **_: Any) -> dict:
    def _collect() -> list[str]:
        out: list[str] = []
        for page in client.get_paginator("list_clusters").paginate():
            out.extend(page.get("clusters", []))
        return out

    return {"clusters": call_with_retries(_collect)}


def _act_cloudwatch_describe_alarms(
    client: Any,
    *,
    alarm_names: Any = None,
    state_value: str | None = None,
    max_records: Any = None,
    **_: Any,
) -> dict:
    kwargs: dict[str, Any] = {}
    names = _as_list(alarm_names)
    if names:
        kwargs["AlarmNames"] = names
    if state_value and str(state_value).strip():
        kwargs["StateValue"] = str(state_value).strip()
    limit = _as_int(max_records)

    def _collect() -> list[dict]:
        out: list[dict] = []
        # Explicit AlarmNames skips pagination (boto3 returns them in one shot).
        if "AlarmNames" in kwargs:
            pages = [client.describe_alarms(**kwargs)]
        else:
            page_kwargs = dict(kwargs)
            if limit is not None:
                page_kwargs["PaginationConfig"] = {"MaxItems": limit}
            pages = client.get_paginator("describe_alarms").paginate(**page_kwargs)
        for page in pages:
            for alarm in page.get("MetricAlarms", []):
                out.append(
                    {
                        "name": alarm.get("AlarmName"),
                        "state": alarm.get("StateValue"),
                        "metric": alarm.get("MetricName"),
                        "namespace": alarm.get("Namespace"),
                        "updated": alarm.get("StateUpdatedTimestamp"),
                    }
                )
                if limit is not None and len(out) >= limit:
                    return out[:limit]
        return out

    alarms = call_with_retries(_collect)
    return {"alarms": alarms, "count": len(alarms)}


def _act_cloudwatch_list_metrics(
    client: Any,
    *,
    namespace: str | None = None,
    metric_name: str | None = None,
    dimensions: Any = None,
    max_records: Any = None,
    **_: Any,
) -> dict:
    kwargs: dict[str, Any] = {}
    if namespace and str(namespace).strip():
        kwargs["Namespace"] = str(namespace).strip()
    if metric_name and str(metric_name).strip():
        kwargs["MetricName"] = str(metric_name).strip()
    dims = _as_list(dimensions) or _as_dict(dimensions)
    if isinstance(dims, dict):
        kwargs["Dimensions"] = [{"Name": str(k), "Value": str(v)} for k, v in dims.items()]
    elif isinstance(dims, list) and dims:
        kwargs["Dimensions"] = dims
    limit = _as_int(max_records)

    def _collect() -> list[dict]:
        out: list[dict] = []
        for page in client.get_paginator("list_metrics").paginate(**kwargs):
            for m in page.get("Metrics", []):
                out.append(
                    {
                        "namespace": m.get("Namespace"),
                        "name": m.get("MetricName"),
                        "dimensions": m.get("Dimensions") or [],
                    }
                )
                if limit is not None and len(out) >= limit:
                    return out[:limit]
        return out

    metrics = call_with_retries(_collect)
    return {"metrics": metrics, "count": len(metrics)}


def _act_cloudwatch_get_metric_statistics(
    client: Any,
    *,
    namespace: str | None = None,
    metric_name: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    period: Any = None,
    statistics: Any = None,
    dimensions: Any = None,
    unit: str | None = None,
    **_: Any,
) -> dict:
    if not namespace or not str(namespace).strip():
        raise _ConfigError("namespace is required for cloudwatch_get_metric_statistics.")
    if not metric_name or not str(metric_name).strip():
        raise _ConfigError("metric_name is required for cloudwatch_get_metric_statistics.")
    if not start_time or not end_time:
        raise _ConfigError("start_time and end_time are required for cloudwatch_get_metric_statistics.")
    period_i = _as_int(period, default=300)
    if period_i is None or period_i < 60:
        raise _ConfigError("period must be an integer >= 60 (seconds) for cloudwatch_get_metric_statistics.")
    stats = _as_list(statistics) or ["Average"]
    kwargs: dict[str, Any] = {
        "Namespace": str(namespace).strip(),
        "MetricName": str(metric_name).strip(),
        "StartTime": start_time,
        "EndTime": end_time,
        "Period": period_i,
        "Statistics": [str(s) for s in stats],
    }
    dims = _as_list(dimensions) or _as_dict(dimensions)
    if isinstance(dims, dict):
        kwargs["Dimensions"] = [{"Name": str(k), "Value": str(v)} for k, v in dims.items()]
    elif isinstance(dims, list) and dims:
        kwargs["Dimensions"] = dims
    if unit and str(unit).strip():
        kwargs["Unit"] = str(unit).strip()

    resp = call_with_retries(client.get_metric_statistics, **kwargs)
    datapoints = sorted(resp.get("Datapoints", []), key=lambda d: d.get("Timestamp") or "")
    return {
        "label": resp.get("Label"),
        "datapoints": [
            {
                "timestamp": dp.get("Timestamp"),
                "average": dp.get("Average"),
                "sum": dp.get("Sum"),
                "minimum": dp.get("Minimum"),
                "maximum": dp.get("Maximum"),
                "sample_count": dp.get("SampleCount"),
                "unit": dp.get("Unit"),
            }
            for dp in datapoints
        ],
        "count": len(datapoints),
    }


def _act_route53_list_hosted_zones(client: Any, **_: Any) -> dict:
    def _collect() -> list[dict]:
        out = []
        for page in client.get_paginator("list_hosted_zones").paginate():
            for z in page.get("HostedZones", []):
                out.append(
                    {
                        "id": z.get("Id"),
                        "name": z.get("Name"),
                        "private": (z.get("Config") or {}).get("PrivateZone", False),
                        "record_count": z.get("ResourceRecordSetCount"),
                    }
                )
        return out

    return {"hosted_zones": call_with_retries(_collect)}


def _act_lambda_list_functions(client: Any, **_: Any) -> dict:
    def _collect() -> list[dict]:
        out = []
        for page in client.get_paginator("list_functions").paginate():
            for fn in page.get("Functions", []):
                out.append(
                    {
                        "name": fn.get("FunctionName"),
                        "arn": fn.get("FunctionArn"),
                        "runtime": fn.get("Runtime"),
                        "last_modified": fn.get("LastModified"),
                    }
                )
        return out

    return {"functions": call_with_retries(_collect)}


def _act_sqs_list_queues(client: Any, **_: Any) -> dict:
    def _collect() -> list[str]:
        if client.can_paginate("list_queues"):
            out: list[str] = []
            for page in client.get_paginator("list_queues").paginate():
                out.extend(page.get("QueueUrls", []))
            return out
        return client.list_queues().get("QueueUrls", [])

    return {"queue_urls": call_with_retries(_collect)}


def _act_sns_list_topics(client: Any, **_: Any) -> dict:
    def _collect() -> list[str]:
        out = []
        for page in client.get_paginator("list_topics").paginate():
            out.extend(t.get("TopicArn") for t in page.get("Topics", []))
        return out

    return {"topic_arns": call_with_retries(_collect)}


def _act_secretsmanager_get_secret_value(client: Any, *, secret_id: str | None = None, **_: Any) -> dict:
    if not secret_id or not str(secret_id).strip():
        raise _ConfigError("secret_id is required for secretsmanager_get_secret_value.")
    resp = call_with_retries(client.get_secret_value, SecretId=secret_id)
    data = {
        "name": resp.get("Name"),
        "arn": resp.get("ARN"),
        "version_id": resp.get("VersionId"),
    }
    if "SecretString" in resp:
        data["secret_string"] = resp["SecretString"]
    elif "SecretBinary" in resp:
        raw = resp["SecretBinary"]
        data["secret_binary_base64"] = base64.b64encode(raw if isinstance(raw, (bytes, bytearray)) else raw.read()).decode("ascii")
    return data


def _act_ssm_get_parameter(client: Any, *, name: str | None = None, with_decryption: Any = None, **_: Any) -> dict:
    if not name or not str(name).strip():
        raise _ConfigError("name is required for ssm_get_parameter.")
    resp = call_with_retries(client.get_parameter, Name=name, WithDecryption=bool(_as_bool(with_decryption)))
    param = resp.get("Parameter", {})
    return {
        "name": param.get("Name"),
        "type": param.get("Type"),
        "value": param.get("Value"),
        "version": param.get("Version"),
        "arn": param.get("ARN"),
    }


# ---------------------------------------------------------------------------
# generic_call
# ---------------------------------------------------------------------------


def _resolve_operation_name(client: Any, operation: str) -> tuple[str | None, list[str]]:
    op = (operation or "").strip()
    if not op:
        return None, []
    for candidate in (op, op.lower(), xform_name(op)):
        if candidate and hasattr(client, candidate) and not candidate.startswith("_"):
            return candidate, []
    available = sorted(xform_name(n) for n in client.meta.service_model.operation_names)
    return None, available


def _generic_call(
    session: boto3.Session,
    region: str | None,
    *,
    service: str | None = None,
    operation: str | None = None,
    parameters: Any = None,
    paginator: Any = None,
    **_: Any,
) -> dict:
    svc = (service or "").strip()
    if not svc:
        raise _ConfigError("service is required for generic_call.")
    op_raw = (operation or "").strip()
    if not op_raw:
        raise _ConfigError("operation is required for generic_call.")
    params = _as_dict(parameters) or {}

    try:
        client = session.client(svc, region_name=region)
    except Exception as exc:  # noqa: BLE001 — surface as a clean config error
        raise _ConfigError(f"could not create a client for service '{svc}': {exc}") from exc

    op_name, available = _resolve_operation_name(client, op_raw)
    if not op_name:
        preview = ", ".join(available[:60]) + (" ..." if len(available) > 60 else "")
        raise _ConfigError(f"unknown operation '{op_raw}' for service '{svc}'. Available operations: {preview}")

    use_paginator = bool(_as_bool(paginator)) and client.can_paginate(op_name)
    if use_paginator:

        def _collect() -> list[dict]:
            return list(client.get_paginator(op_name).paginate(**params))

        pages = call_with_retries(_collect)
        merged: dict[str, Any] = {}
        for page in pages:
            for k, v in page.items():
                if k == "ResponseMetadata":
                    continue
                if isinstance(v, list):
                    merged.setdefault(k, [])
                    merged[k].extend(v)
                else:
                    merged[k] = v
        return merged

    result = call_with_retries(getattr(client, op_name), **params)
    if isinstance(result, dict):
        result = {k: v for k, v in result.items() if k != "ResponseMetadata"}
    return result


# ---------------------------------------------------------------------------
# ssm_session_command — builds the shell command for a REAL, persistent,
# interactive SSM session (the SSM equivalent of SSH). No live session or
# credentials are opened HERE — this just returns a command string; run it
# through the `terminal` tool (not run_shell, which isn't interactive) to
# actually get one long-lived shell on the instance, then keep polling it
# cheaply (`terminal(action=read, ...)`) instead of paying a full
# ssm_run_command round trip per check. Needs `session-manager-plugin`
# installed locally (`brew install --cask session-manager-plugin`) — `aws ssm
# start-session` fails without it; if it's missing, fall back to
# ssm_run_command as before.
# ---------------------------------------------------------------------------


def _ssm_session_command(account_name: str | None, profile_name: str | None, region: str | None, instance_id: str | None) -> dict:
    if not instance_id or not str(instance_id).strip():
        raise _ConfigError("instance_id is required for ssm_session_command.")
    resolved_region = region
    if not resolved_region and account_name:
        resolved_region = os.environ.get(f"AWS_{str(account_name).strip().upper()}_REGION")
    resolved_region = resolved_region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")

    # For account_name-based credentials (this project's usual case), the
    # bare `aws` CLI has no idea what AWS_<ACCOUNT>_ACCESS_KEY_ID is — it only
    # reads the standard AWS_ACCESS_KEY_ID/SECRET_ACCESS_KEY names. Prefix the
    # command with an export that maps one to the other by REFERENCING the
    # source variable's NAME, never its VALUE, so no secret ever appears in
    # a string that gets logged/previewed in the action history. The spawned
    # terminal shell already inherits this process's environment (including
    # the AWS_<ACCOUNT>_* vars from .env), so the reference resolves there.
    prefix = ""
    if account_name and account_name.strip() and not (profile_name and profile_name.strip()):
        upper = account_name.strip().upper()
        prefix = (
            f'export AWS_ACCESS_KEY_ID="$AWS_{upper}_ACCESS_KEY_ID"; '
            f'export AWS_SECRET_ACCESS_KEY="$AWS_{upper}_SECRET_ACCESS_KEY"; '
            f'[ -n "$AWS_{upper}_SESSION_TOKEN" ] && export AWS_SESSION_TOKEN="$AWS_{upper}_SESSION_TOKEN"; '
        )

    parts = ["aws", "ssm", "start-session", "--target", str(instance_id).strip()]
    if profile_name and profile_name.strip():
        parts += ["--profile", profile_name.strip()]
    if resolved_region:
        parts += ["--region", resolved_region]
    return {"command": prefix + " ".join(parts), "region": resolved_region}


# ---------------------------------------------------------------------------
# Dispatch tables
# ---------------------------------------------------------------------------

_EC2_ACTIONS: dict[str, Callable[..., dict]] = {
    "ec2_list_instances": _act_ec2_list_instances,
    "ec2_get_instance": _act_ec2_get_instance,
    "ec2_start_instances": _act_ec2_start_instances,
    "ec2_stop_instances": _act_ec2_stop_instances,
    "ec2_terminate_instances": _act_ec2_terminate_instances,
    "ec2_create_instance": _act_ec2_create_instance,
    "ec2_list_regions": _act_ec2_list_regions,
    "ec2_list_availability_zones": _act_ec2_list_availability_zones,
    "ec2_list_volumes": _act_ec2_list_volumes,
    "ec2_inspect_disks": _act_ec2_inspect_disks,
    "ec2_prepare_disks": _act_ec2_prepare_disks,
    "ssm_run_command": _act_ssm_run_command,
}

_S3_ACTIONS: dict[str, Callable[..., dict]] = {
    "s3_list_buckets": _act_s3_list_buckets,
    "s3_list_objects": _act_s3_list_objects,
    "s3_get_object": _act_s3_get_object,
    "s3_put_object": _act_s3_put_object,
}

_SERVICE_FOR_ACTION: dict[str, str] = {
    **{a: "ec2" for a in _EC2_ACTIONS},
    **{a: "s3" for a in _S3_ACTIONS},
    "rds_list_instances": "rds",
    "eks_list_clusters": "eks",
    "cloudwatch_describe_alarms": "cloudwatch",
    "cloudwatch_list_metrics": "cloudwatch",
    "cloudwatch_get_metric_statistics": "cloudwatch",
    "route53_list_hosted_zones": "route53",
    "lambda_list_functions": "lambda",
    "sqs_list_queues": "sqs",
    "sns_list_topics": "sns",
    "secretsmanager_get_secret_value": "secretsmanager",
    "ssm_get_parameter": "ssm",
}

_SIMPLE_ACTIONS: dict[str, Callable[..., dict]] = {
    "rds_list_instances": _act_rds_list_instances,
    "eks_list_clusters": _act_eks_list_clusters,
    "cloudwatch_describe_alarms": _act_cloudwatch_describe_alarms,
    "cloudwatch_list_metrics": _act_cloudwatch_list_metrics,
    "cloudwatch_get_metric_statistics": _act_cloudwatch_get_metric_statistics,
    "route53_list_hosted_zones": _act_route53_list_hosted_zones,
    "lambda_list_functions": _act_lambda_list_functions,
    "sqs_list_queues": _act_sqs_list_queues,
    "sns_list_topics": _act_sns_list_topics,
    "secretsmanager_get_secret_value": _act_secretsmanager_get_secret_value,
    "ssm_get_parameter": _act_ssm_get_parameter,
}

_ALL_HANDLERS: dict[str, Callable[..., dict]] = {**_EC2_ACTIONS, **_S3_ACTIONS, **_SIMPLE_ACTIONS}


def _need_region(action: str, resolved_region: str | None) -> tuple[str | None, str | None]:
    if resolved_region:
        return resolved_region, None
    if action in _GLOBAL_OK_FALLBACK:
        return _DEFAULT_FALLBACK_REGION, None
    return None, (
        f"region is required for action '{action}': pass region explicitly, or set "
        "AWS_<ACCOUNT>_REGION / AWS_REGION / AWS_DEFAULT_REGION, or configure a region on the profile."
    )


# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------


def _aws_integration(
    action: str | None = None,
    account_name: str | None = None,
    profile_name: str | None = None,
    region: str | None = None,
    assume_role_arn: str | None = None,
    service: str | None = None,
    operation: str | None = None,
    parameters: Any = None,
    paginator: Any = None,
    instance_id: str | None = None,
    instance_ids: Any = None,
    filters: Any = None,
    force: Any = None,
    confirm: Any = None,
    required_tags: Any = None,
    ami_id: str | None = None,
    instance_type: str | None = None,
    key_name: str | None = None,
    security_group_ids: Any = None,
    subnet_id: str | None = None,
    iam_instance_profile: str | None = None,
    user_data: str | None = None,
    ebs_optimized: Any = None,
    volume_size_gb: Any = None,
    volume_type: str | None = None,
    tags: Any = None,
    min_count: Any = 1,
    max_count: Any = 1,
    bucket: str | None = None,
    prefix: str | None = None,
    max_keys: Any = None,
    key: str | None = None,
    as_text: Any = None,
    content: str | None = None,
    content_type: str | None = None,
    base64_encoded: Any = None,
    secret_id: str | None = None,
    name: str | None = None,
    with_decryption: Any = None,
    alarm_names: Any = None,
    state_value: str | None = None,
    max_records: Any = None,
    namespace: str | None = None,
    metric_name: str | None = None,
    dimensions: Any = None,
    start_time: str | None = None,
    end_time: str | None = None,
    period: Any = None,
    statistics: Any = None,
    unit: str | None = None,
    commands: Any = None,
    timeout_seconds: Any = None,
) -> str:
    # The model recurrently omits `action` when passing many other params (a
    # real, repeated failure: two wasted round trips per task). When the call
    # is unambiguously a raw API call — service + operation given — infer it
    # instead of rejecting.
    if not action and service and operation:
        action = "generic_call"
    if not action:
        return "error: 'action' is required (e.g. list_accounts, ec2_list_instances, generic_call, ...)."
    act = (action or "").strip()
    if act not in _VALID_ACTIONS:
        return _envelope(False, act, error="invalid action. Must be one of: " + ", ".join(sorted(_VALID_ACTIONS)))

    if act == "list_accounts":
        return _envelope(True, act, data=_list_accounts())

    if act == "ssm_session_command":
        try:
            data = _ssm_session_command(account_name, profile_name, region, instance_id)
        except _ConfigError as exc:
            return _envelope(False, act, account=account_name, region=region, error=str(exc))
        return _envelope(True, act, account=account_name or profile_name, region=data.get("region"), data=data)

    account_label: str | None = account_name or profile_name
    resolved_region: str | None = region
    try:
        session, account_label, resolved_region = resolve_session(account_name, profile_name, region, assume_role_arn)
    except _ConfigError as exc:
        return _envelope(False, act, account=account_label, region=resolved_region, error=str(exc))
    except NoCredentialsError:
        attempted = profile_name or account_name or "the default AWS credential chain"
        return _envelope(
            False,
            act,
            account=account_label,
            region=resolved_region,
            error=f"no AWS credentials found (attempted: {attempted}).",
        )

    if act != "generic_call":
        resolved_region, err = _need_region(act, resolved_region)
        if err:
            return _envelope(False, act, account=account_label, error=err)

    try:
        if act == "generic_call":
            data = _generic_call(
                session, resolved_region, service=service, operation=operation, parameters=parameters, paginator=paginator
            )
        else:
            handler = _ALL_HANDLERS[act]
            svc = _SERVICE_FOR_ACTION[act]
            client = session.client(svc, region_name=resolved_region)
            data = handler(
                client,
                _session=session,
                _region=resolved_region,
                instance_id=instance_id,
                instance_ids=instance_ids,
                filters=filters,
                force=force,
                confirm=confirm,
                required_tags=required_tags,
                ami_id=ami_id,
                instance_type=instance_type,
                key_name=key_name,
                security_group_ids=security_group_ids,
                subnet_id=subnet_id,
                iam_instance_profile=iam_instance_profile,
                user_data=user_data,
                ebs_optimized=ebs_optimized,
                volume_size_gb=volume_size_gb,
                volume_type=volume_type,
                commands=commands,
                timeout_seconds=timeout_seconds,
                tags=tags,
                min_count=min_count,
                max_count=max_count,
                bucket=bucket,
                prefix=prefix,
                max_keys=max_keys,
                key=key,
                as_text=as_text,
                content=content,
                content_type=content_type,
                base64_encoded=base64_encoded,
                secret_id=secret_id,
                name=name,
                with_decryption=with_decryption,
                alarm_names=alarm_names,
                state_value=state_value,
                max_records=max_records,
                namespace=namespace,
                metric_name=metric_name,
                dimensions=dimensions,
                start_time=start_time,
                end_time=end_time,
                period=period,
                statistics=statistics,
                unit=unit,
            )
        return _envelope(True, act, account=account_label, region=resolved_region, data=data)
    except _ConfigError as exc:
        return _envelope(False, act, account=account_label, region=resolved_region, error=str(exc))
    except NoRegionError:
        return _envelope(
            False,
            act,
            account=account_label,
            region=resolved_region,
            error=f"region is required for '{act}': pass region explicitly or configure one for this account/profile.",
        )
    except ClientError as exc:
        return _envelope(False, act, account=account_label, region=resolved_region, error=_format_client_error(act, exc))
    except BotoCoreError as exc:
        return _envelope(False, act, account=account_label, region=resolved_region, error=f"AWS SDK error during '{act}': {exc}")
    except Exception as exc:  # noqa: BLE001 — tool contract: never raise
        return _envelope(False, act, account=account_label, region=resolved_region, error=f"error: {exc}")


register(
    Tool(
        name="aws_integration",
        description=(
            "Comprehensive AWS integration: multi-account/multi-profile access plus common operations "
            "across EC2, SSM, S3, RDS, EKS, CloudWatch, Route 53, Lambda, SQS, SNS, Secrets Manager, and "
            "SSM Parameter Store, PLUS a generic_call passthrough that can invoke ANY boto3 AWS API "
            "(IAM, VPC, CloudFormation, ELB/ALB, Auto Scaling, ECR, ECS, CloudFront, STS, Organizations, "
            "DynamoDB, etc.) by service+operation+parameters — so this tool covers AWS services with no "
            "convenience action of their own too. Call list_accounts first to see what's configured; it "
            "works even with zero credentials configured (returns empty lists, never errors).\n\n"
            "TO RUN A COMMAND ON AN EC2 INSTANCE, ALWAYS use action=ssm_run_command, never "
            "generic_call(service=ssm, operation=send_command) followed by manual "
            "get_command_invocation/list_command_invocations polling. ssm_run_command sends AND polls "
            "to completion INSIDE this one call — the manual send-then-poll pattern costs a full model "
            "round trip PER CHECK, and a real deploy once burned its entire turn budget doing exactly "
            "that instead of finishing the actual work. ssm_run_command's timeout_seconds can go up to "
            "3600 (1 hour) — raise it for a long-running script (an install, a build, a deploy) instead "
            "of falling back to manual polling because you're unsure it'll wait long enough; it will.\n\n"
            "FOR A MULTI-STEP INVESTIGATION on ONE instance (many checks, a deploy verification, "
            "troubleshooting) — not a single command — even ssm_run_command's one-call-per-check cost "
            "adds up fast (a real ~40-minute session once cost dozens of separate ssm_run_command round "
            "trips, one model turn each). Prefer opening ONE persistent session instead: call "
            "action=ssm_session_command to get the exact shell command, then run THAT through the "
            "terminal tool (not run_shell — this needs an interactive PTY) to get a real, long-lived "
            "shell on the instance, and keep polling it cheaply with terminal(action=read, ...) instead "
            "of a fresh AWS round trip per check — this is the SSM equivalent of an SSH session, for the "
            "common case where an instance has no port 22 open at all. Needs `session-manager-plugin` "
            "installed on this Mac (brew install --cask session-manager-plugin); if that's missing, the "
            "terminal call will fail cleanly and ssm_run_command remains the fallback."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "Operation to perform.",
                    "enum": sorted(_VALID_ACTIONS),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Named account to use (maps to AWS_<ACCOUNT>_ACCESS_KEY_ID/SECRET_ACCESS_KEY "
                        "env vars, uppercased). Omit to use profile_name or the default credential chain."
                    ),
                },
                "profile_name": {
                    "type": "string",
                    "description": "A ~/.aws profile name to use directly. Takes priority over account_name.",
                },
                "region": {
                    "type": "string",
                    "description": "AWS region for this call. Falls back to the account's/profile's configured region, then AWS_REGION/AWS_DEFAULT_REGION.",
                },
                "assume_role_arn": {
                    "type": "string",
                    "description": "Optional role ARN to assume (via STS) on top of the resolved credentials.",
                },
                "service": {
                    "type": "string",
                    "description": "For generic_call: the boto3 service name, e.g. 'iam', 'cloudformation', 'dynamodb'.",
                },
                "operation": {
                    "type": "string",
                    "description": "For generic_call: the operation/method name (snake_case or CamelCase both work), e.g. 'list_users' or 'ListUsers'.",
                },
                "parameters": {
                    "type": "object",
                    "description": "For generic_call: keyword arguments for the operation, using boto3's own argument names (PascalCase), e.g. {'InstanceIds': ['i-123']}.",
                },
                "paginator": {
                    "type": "boolean",
                    "description": "For generic_call: if true and a paginator exists for the operation, paginate and merge all pages.",
                },
                "instance_id": {
                    "type": "string",
                    "description": "EC2 instance id for ec2_get_instance / ssm_session_command.",
                },
                "instance_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "EC2 instance ids for ec2_start_instances / ec2_stop_instances / ec2_terminate_instances.",
                },
                "filters": {
                    "type": "object",
                    "description": "Optional EC2 filters for ec2_list_instances — either {name: value_or_list, ...} or boto3's native [{'Name':...,'Values':[...]}, ...] shape.",
                },
                "force": {
                    "type": "boolean",
                    "description": "Optional force flag for ec2_stop_instances.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Required true for ec2_terminate_instances; refuses otherwise.",
                },
                "required_tags": {
                    "type": "object",
                    "description": (
                        "Optional key->value tag scope for ec2_terminate_instances; only instances "
                        "matching all tags are terminated (e.g. {Project: agent-swarm, ManagedBy: aanya-swarm})."
                    ),
                },
                "ami_id": {"type": "string", "description": "AMI id for ec2_create_instance (required)."},
                "instance_type": {"type": "string", "description": "EC2 instance type for ec2_create_instance (required), e.g. 't3.micro'."},
                "key_name": {"type": "string", "description": "Optional EC2 key pair name for ec2_create_instance."},
                "security_group_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional security group ids for ec2_create_instance.",
                },
                "subnet_id": {"type": "string", "description": "Optional subnet id for ec2_create_instance."},
                "iam_instance_profile": {"type": "string", "description": "Optional IAM instance profile name for ec2_create_instance."},
                "user_data": {"type": "string", "description": "Optional user-data script for ec2_create_instance."},
                "ebs_optimized": {"type": "boolean", "description": "Optional EBS-optimized flag for ec2_create_instance."},
                "volume_size_gb": {"type": "integer", "description": "Root volume size (GB) for ec2_create_instance. Resizes the AMI's OWN root device."},
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Commands to run on an instance for ssm_run_command. PowerShell on "
                        "Windows, shell on Linux — the platform is detected for you."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": (
                        "How long to wait for ssm_run_command to finish (default 600, max 3600). "
                        "Raise this for a long script instead of switching to manual "
                        "generic_call+get_command_invocation polling — this call already waits and "
                        "returns the real output in one round trip either way."
                    ),
                },
                "volume_type": {"type": "string", "description": "Optional root volume type (e.g. 'gp3') for ec2_create_instance."},
                "tags": {"type": "object", "description": "Optional key->value tags for ec2_create_instance."},
                "min_count": {"type": "integer", "description": "Minimum instance count for ec2_create_instance (default 1)."},
                "max_count": {"type": "integer", "description": "Maximum instance count for ec2_create_instance (default 1)."},
                "bucket": {"type": "string", "description": "S3 bucket name for s3_list_objects / s3_get_object / s3_put_object."},
                "prefix": {"type": "string", "description": "Optional key prefix filter for s3_list_objects."},
                "max_keys": {"type": "integer", "description": "Optional max number of objects to return for s3_list_objects."},
                "key": {"type": "string", "description": "S3 object key for s3_get_object / s3_put_object."},
                "as_text": {"type": "boolean", "description": "For s3_get_object: return decoded text instead of base64 when content-type is text/* or application/json."},
                "content": {"type": "string", "description": "For s3_put_object: the object content (plain text, or base64 if base64_encoded=true)."},
                "content_type": {"type": "string", "description": "Optional content-type for s3_put_object."},
                "base64_encoded": {"type": "boolean", "description": "For s3_put_object: whether 'content' is base64-encoded binary data."},
                "secret_id": {"type": "string", "description": "Secret name or ARN for secretsmanager_get_secret_value."},
                "name": {"type": "string", "description": "Parameter name for ssm_get_parameter."},
                "with_decryption": {"type": "boolean", "description": "For ssm_get_parameter: decrypt a SecureString value."},
                "alarm_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional alarm names for cloudwatch_describe_alarms.",
                },
                "state_value": {
                    "type": "string",
                    "description": "Optional alarm state filter for cloudwatch_describe_alarms (OK / ALARM / INSUFFICIENT_DATA).",
                },
                "max_records": {
                    "type": "integer",
                    "description": "Optional cap on results for cloudwatch_describe_alarms / cloudwatch_list_metrics.",
                },
                "namespace": {
                    "type": "string",
                    "description": "CloudWatch metric namespace (e.g. 'AWS/EC2') for list_metrics / get_metric_statistics.",
                },
                "metric_name": {
                    "type": "string",
                    "description": "CloudWatch metric name for list_metrics / get_metric_statistics.",
                },
                "dimensions": {
                    "type": "object",
                    "description": "CloudWatch dimensions as {Name: Value, ...} or a list of {Name, Value} dicts.",
                },
                "start_time": {
                    "type": "string",
                    "description": "ISO-8601 start time for cloudwatch_get_metric_statistics.",
                },
                "end_time": {
                    "type": "string",
                    "description": "ISO-8601 end time for cloudwatch_get_metric_statistics.",
                },
                "period": {
                    "type": "integer",
                    "description": "Period in seconds (>= 60) for cloudwatch_get_metric_statistics (default 300).",
                },
                "statistics": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Statistics for cloudwatch_get_metric_statistics (default ['Average']).",
                },
                "unit": {
                    "type": "string",
                    "description": "Optional unit for cloudwatch_get_metric_statistics.",
                },
            },
            "required": [],
        },
        handler=_aws_integration,
    )
)
