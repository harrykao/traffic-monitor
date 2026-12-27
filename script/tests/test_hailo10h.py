"""The Hailo-10H: the boards and packages the installer accepts, and the order it sets the board up in."""

import re

import pytest
from tmsetup_render import _environment, evaluate, load_role_yaml, render

VARS = load_role_yaml("vars/main.yml")
VERSION = VARS["tmsetup_hailo_version"]
SUMS = ("a" * 64, "b" * 64)
PACKAGES = [{"file": f"hailort_{VERSION}_arm64.deb", "sha256": SUMS[0]},
            {"file": f"hailort-{VERSION}-cp311-cp311-linux_aarch64.whl", "sha256": SUMS[1]}]
BRIDGE = "0000:00:00.0 PCI bridge [0604]: Broadcom Inc. and subsidiaries BCM2712 PCIe Bridge [14e4:2712] (rev 21)\n"


def fact(task_file, name, **variables):
    (task,) = [task for task in load_role_yaml(task_file) if "ansible.builtin.set_fact" in task]
    return evaluate(task["ansible.builtin.set_fact"][name], **variables)


def render_text(text, **variables):
    return _environment().from_string(text).render(**variables)


def names(task_file):
    return [task["name"] for task in load_role_yaml(task_file)]


@pytest.mark.parametrize("device, unsupported", [
    ("", False),
    ("0001:01:00.0 Co-processor [0b40]: Hailo Technologies Ltd. Hailo-8 AI Processor [1e60:2864] (rev 01)\n", True),
    ("0001:01:00.0 Co-processor [0b40]: Hailo Technologies Ltd. Device [1E60:45C4] (rev 01)\n", False),
    ("0001:01:00.0 Co-processor [0b40]: Hailo Technologies Ltd. Device [1e60:45c4] (rev 01)\n", False),
    ("0001:01:00.0 System peripheral [0880]: Global Unichip Corp. Coral Edge TPU [1ac1:089a]\n", False),
])
def test_only_a_hailo_that_is_not_a_10h_is_refused(device, unsupported):
    register = {"stdout": BRIDGE + device}
    assert fact("tasks/hailo_board_check.yml", "tmsetup_hailo_unsupported",
                tmsetup_hailo_lspci_register=register) is unsupported


@pytest.mark.parametrize("stats, pinned, ready", [
    ([{"exists": True, "checksum": SUMS[0]}, {"exists": True, "checksum": SUMS[1]}], PACKAGES, True),
    ([{"exists": True, "checksum": SUMS[0]}, {"exists": False}], PACKAGES, False),
    ([{"exists": True, "checksum": SUMS[0]}, {"exists": True, "checksum": "c" * 64}], PACKAGES, False),
    # no checksum in vars/main.yml: a file that is there isn't trusted, and a missing one doesn't match either
    ([{"exists": True, "checksum": SUMS[0]}] * 2, [{**package, "sha256": ""} for package in PACKAGES], False),
    ([{"exists": False}] * 2, [{**package, "sha256": ""} for package in PACKAGES], False),
])
def test_both_packages_must_match_their_checksums(stats, pinned, ready):
    assert fact("tasks/hailort_packages_check.yml", "tmsetup_hailort_packages_ready",
                tmsetup_hailort_packages_register={"results": [{"stat": stat} for stat in stats]},
                tmsetup_hailort_packages=pinned) is ready


def test_the_installer_stops_before_it_changes_anything():
    order = names("tasks/main.yml")
    base = order.index("TMSetup - Main - Setup base")
    tasks = {task["name"]: task for task in load_role_yaml("tasks/main.yml")}
    board, packages = "TMSetup - Main - Stop on a Hailo this version can't use", "TMSetup - Main - Stop without the HailoRT packages"
    assert order.index(board) < order.index(packages) < base
    assert tasks[board]["tags"] == ["always"]
    # every tag that builds the Frigate image
    assert set(tasks["TMSetup - Main - Setup Frigate"]["tags"]) <= set(tasks[packages]["tags"])


def test_the_stop_names_each_package_and_its_checksum():
    (stop,) = [task for task in load_role_yaml("tasks/main.yml") if task["name"].endswith("Stop without the HailoRT packages")]
    text = render_text(stop["ansible.builtin.fail"]["msg"],
        tmsetup_hailort_packages_dir="/packages", tmsetup_hailort_packages=[PACKAGES[0], {**PACKAGES[1], "sha256": ""}])
    assert "/packages" in text and PACKAGES[0]["file"] in text and SUMS[0] in text
    assert PACKAGES[1]["file"] in text and "not set in the installer" in text


def test_the_firmware_is_in_place_before_the_driver_loads():
    order = names("tasks/hailo10h_setup.yml")
    load = order.index("TMSetup - Hailo-10H Setup - Load hailo1x_pci kernel module")
    assert order.index("TMSetup - Hailo-10H Setup - Unpack the firmware") < load
    assert order.index("TMSetup - Hailo-10H Setup - Copy modprobe hailo1x_pci.conf") < load


def test_dkms_builds_the_driver_for_every_kernel_of_this_kind():
    """A kernel that is installed but not yet running counts too, or the next restart has no driver."""
    tasks = {task["name"].rsplit(" - ", 1)[1]: task for task in load_role_yaml("tasks/hailo10h_setup.yml")}
    find, build = tasks["Find the kernels to build the driver for"], tasks["Build and install the driver"]
    pattern = render_text(find["ansible.builtin.find"]["patterns"], ansible_facts={"kernel": "6.12.47+rpt-rpi-2712"})
    assert pattern == "*-rpi-2712"
    assert render_text(find["ansible.builtin.find"]["patterns"], ansible_facts={"kernel": "6.12.0"}) == "*6.12.0"
    files = [{"path": f"/lib/modules/{kernel}"} for kernel in ("6.18.1+rpt-rpi-2712", "6.12.47+rpt-rpi-2712")]
    assert evaluate(build["loop"], tmsetup_hailo_kernels_register={"files": files}) == [
        "6.12.47+rpt-rpi-2712", "6.18.1+rpt-rpi-2712"]
    order = names("tasks/hailo10h_setup.yml")
    assert order.index(build["name"]) < order.index(tasks["Load hailo1x_pci kernel module"]["name"])


def test_the_image_installs_the_packages_the_installer_copies():
    text = render("container/frigate/Containerfile.j2", **VARS)
    for package in PACKAGES:
        assert f"/tmp/hailort/{package['file']}" in text
    assert [entry["file"].replace("{{ tmsetup_hailo_version }}", VERSION) for entry in VARS["tmsetup_hailort_packages"]] == [
        package["file"] for package in PACKAGES]
    assert text.index("sha256sum -c") < text.index("python3 /tmp/hailo10h_patch.py")


def test_the_default_model_is_the_file_the_detector_looks_for():
    """With no path in the config, the plugin runs model_cache/yolov6n.hef; without it, it asks an address that is gone."""
    assert VARS["tmsetup_frigate_hailo_model_file"] == "yolov6n.hef"
    downloads = [task for task in load_role_yaml("tasks/frigate_setup.yml") if "Hailo-10H model" in task["name"]]
    assert [next(key for key in task if key.startswith("ansible.")) for task in downloads] == [
        "ansible.builtin.get_url", "ansible.builtin.copy"]


@pytest.mark.parametrize("package", VARS["tmsetup_hailort_packages"], ids=lambda package: package["file"][:8])
def test_each_package_has_its_checksum(package):
    """Fails until the files' SHA-256 are in vars/main.yml: the installer stops on every device while one is empty."""
    assert re.fullmatch(r"[0-9a-f]{64}", package["sha256"]), f"{package['file']}: add its sha256sum to vars/main.yml"


def test_the_board_check_has_no_backslash():
    """Ansible doubles a backslash in a task's template and plain Jinja, which these tests use, doesn't, so a pattern
    with one can pass here and stop every install."""
    (task,) = [task for task in load_role_yaml("tasks/hailo_board_check.yml") if "ansible.builtin.set_fact" in task]
    assert "\\" not in task["ansible.builtin.set_fact"]["tmsetup_hailo_unsupported"]
