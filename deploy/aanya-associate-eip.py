#!/usr/bin/env python3
"""Self-associate the aanya-server Elastic IP with THIS instance, whatever
instance-id it happens to be. Run at boot (systemd, After=network-online.target
— see aanya-eip-associate.service in this directory).

Needed because aanya-server runs on a PERSISTENT spot request: AWS relaunches
a replacement instance automatically on interruption, using the same launch
spec (AMI, instance type, IAM profile, security group) -- but a fresh
instance-id and a fresh ephemeral public IP each time. Nothing else
re-attaches the known Elastic IP to the new instance, so the server silently
becomes unreachable at its known address until someone notices and fixes it
by hand. This script closes that gap: it runs on every boot (reboot, or a
fresh instance from a spot relaunch) and re-associates automatically.

Credentials: none needed on disk -- boto3 picks up the instance's own IAM
role automatically via the metadata service. That role needs an inline (or
attached) policy granting at least:
    ec2:AssociateAddress
    ec2:DescribeAddresses
(ec2:DisassociateAddress is convenient but not required by this script.)

The Elastic IP to hold onto comes from AANYA_EIP: the environment first, then
the AANYA_EIP= line in /opt/aanya/.env. With neither set the script does nothing.
"""
import os
import sys
import time
import urllib.request



def _configured_eip() -> str:
    value = os.environ.get("AANYA_EIP", "").strip()
    if value:
        return value
    try:
        for line in open("/opt/aanya/.env", encoding="utf-8"):
            if line.strip().startswith("AANYA_EIP="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


EIP = _configured_eip()
IMDS = "http://169.254.169.254/latest"


def _imds(path: str, token: str) -> str:
    req = urllib.request.Request(f"{IMDS}/{path}", headers={"X-aws-ec2-metadata-token": token})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode().strip()


def _token() -> str:
    req = urllib.request.Request(
        f"{IMDS}/api/token", method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode().strip()


def main() -> int:
    if not EIP:
        print("[aanya-eip] AANYA_EIP is not set; nothing to do")
        return 0
    import boto3

    token = _token()
    instance_id = _imds("meta-data/instance-id", token)
    region = _imds("meta-data/placement/region", token)
    print(f"[aanya-eip] instance={instance_id} region={region} target_eip={EIP}")

    ec2 = boto3.client("ec2", region_name=region)
    last_exc = None
    for attempt in range(1, 13):
        try:
            addrs = ec2.describe_addresses(PublicIps=[EIP])["Addresses"]
            current = addrs[0].get("InstanceId") if addrs else None
            if current == instance_id:
                print(f"[aanya-eip] already associated with {instance_id}, nothing to do")
                return 0
            ec2.associate_address(InstanceId=instance_id, PublicIp=EIP, AllowReassociation=True)
            print(f"[aanya-eip] associated {EIP} with {instance_id} (was: {current})")
            return 0
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            print(f"[aanya-eip] attempt {attempt} failed: {exc}", file=sys.stderr)
            time.sleep(5)
    print(f"[aanya-eip] giving up after retries: {last_exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
