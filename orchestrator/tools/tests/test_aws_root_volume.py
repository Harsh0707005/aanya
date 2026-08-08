"""The root volume must be sized on the AMI's OWN root device.

The bug: DeviceName was hardcoded to "/dev/xvda". That name has to MATCH the
image's RootDeviceName, or the mapping stops being a resize and becomes an
extra disk. Windows AMIs root at /dev/sda1, most Linux ones at /dev/xvda — so
asking for 200GB on Windows produced a machine running on the image's default
30GB root with 5.6GB free, while the 200GB sat attached, RAW and invisible to
the OS.

It fails silently: the instance launches fine and only looks wrong later, as a
machine mysteriously out of space. Hence these tests.
"""

import pytest

from orchestrator.tools import aws_integration as aws


class FakeClient:
    """Just enough EC2 to exercise the block-device logic."""

    def __init__(self, root_device="/dev/xvda", ami_size=30, images=None, fail=False):
        self.root_device = root_device
        self.ami_size = ami_size
        self.fail = fail
        self._images = images
        self.run_kwargs = None

    def describe_images(self, **kwargs):
        if self.fail:
            raise RuntimeError("AMI lookup exploded")
        if self._images is not None:
            return self._images
        return {"Images": [{
            "RootDeviceName": self.root_device,
            "BlockDeviceMappings": [
                {"DeviceName": self.root_device, "Ebs": {"VolumeSize": self.ami_size}}
            ],
        }]}

    def run_instances(self, **kwargs):
        self.run_kwargs = kwargs
        return {"Instances": [{"InstanceId": "i-test", "State": {"Name": "pending"}}]}


def _create(client, **kw):
    return aws._act_ec2_create_instance(
        client, ami_id="ami-test", instance_type="t3.micro", **kw
    )


def _mapping(client):
    return client.run_kwargs["BlockDeviceMappings"][0]


@pytest.mark.parametrize("root_device", ["/dev/sda1", "/dev/xvda", "xvdh"])
def test_the_size_lands_on_whatever_the_image_says_its_root_is(root_device):
    """The whole point: the device name comes from the image, never a guess."""
    client = FakeClient(root_device=root_device)
    _create(client, volume_size_gb=200)
    assert _mapping(client)["DeviceName"] == root_device
    assert _mapping(client)["Ebs"]["VolumeSize"] == 200


def test_windows_and_linux_images_get_different_device_names():
    """The regression in one assertion — the same request, two images."""
    win, linux = FakeClient(root_device="/dev/sda1"), FakeClient(root_device="/dev/xvda")
    _create(win, volume_size_gb=200)
    _create(linux, volume_size_gb=200)
    assert _mapping(win)["DeviceName"] == "/dev/sda1"
    assert _mapping(linux)["DeviceName"] == "/dev/xvda"
    assert _mapping(win)["DeviceName"] != _mapping(linux)["DeviceName"]


def test_a_size_below_the_images_own_root_is_raised_to_it():
    """AWS rejects shrinking a root volume; don't send a request that can't work."""
    client = FakeClient(root_device="/dev/sda1", ami_size=50)
    _create(client, volume_size_gb=20)
    assert _mapping(client)["Ebs"]["VolumeSize"] == 50


def test_volume_type_alone_still_targets_the_root():
    client = FakeClient(root_device="/dev/sda1")
    _create(client, volume_type="gp3")
    assert _mapping(client)["DeviceName"] == "/dev/sda1"
    assert _mapping(client)["Ebs"]["VolumeType"] == "gp3"


def test_no_mapping_at_all_when_neither_is_requested():
    """An untouched launch must not gain a block device mapping."""
    client = FakeClient()
    _create(client)
    assert "BlockDeviceMappings" not in client.run_kwargs


# ----------------------------------------------------- never guess

def test_an_unreadable_image_is_an_error_not_a_guess():
    """Guessing wrong recreates the bug, and it fails silently."""
    client = FakeClient(fail=True)
    with pytest.raises(aws._ConfigError) as e:
        _create(client, volume_size_gb=200)
    assert "root device" in str(e.value)
    assert client.run_kwargs is None, "must not launch on a guess"


def test_an_image_without_a_root_device_name_is_an_error():
    client = FakeClient(images={"Images": [{"BlockDeviceMappings": []}]})
    with pytest.raises(aws._ConfigError):
        _create(client, volume_size_gb=200)
    assert client.run_kwargs is None


def test_no_device_name_is_hardcoded_in_the_source():
    """A literal device name in the sizing path is how this broke."""
    import inspect

    source = inspect.getsource(aws._act_ec2_create_instance)
    body = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith("#")
    )
    for literal in ('"/dev/xvda"', "'/dev/xvda'", '"/dev/sda1"', "'/dev/sda1'"):
        assert literal not in body, f"{literal} is hardcoded in the sizing path"
