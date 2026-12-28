"""Guard: what stands up the verify daemon and hands it to the orchestrator (spec 2026-12-10, 8.1, 8.3 and 8.8).

The provisioning script needs root and a host of its own, so it is not run here. What can be held without one: the
egress script against a stand-in for iptables, the daemon's configuration against what the health probe asks for, and
the paths and settings that several files must agree on.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from embry0.config import Embry0Config
from embry0.workflows.verification_runs.local_runner.health import DAEMON_LABEL
from tests.unit.infra.test_rootless_overlay import BASE, INFRA, INFRA_ENV_EXAMPLE, REPO_ROOT, _compose_available
from tests.unit.infra.test_rootless_overlay import OVERLAY as SANDBOX_OVERLAY

ROOTLESS = INFRA / "rootless"
OVERLAY = INFRA / "docker-compose.verify.yml"
PROVISION = ROOTLESS / "provision-verify-daemon.sh"
SOCKET = "unix:///run/embry0-verify/docker.sock"


def _daemon() -> dict[str, Any]:
    text = (ROOTLESS / "verify-daemon.json").read_text()
    for name, value in {"HOME": "/h", "POOL": "10.214.0.0/16", "BIP": "10.214.255.1/24", "DNS": '"1.1.1.1"'}.items():
        text = text.replace(f"@{name}@", value)
    found: dict[str, Any] = json.loads(text)
    return found


def test_the_daemon_is_what_the_health_probe_recognises() -> None:
    daemon = _daemon()
    assert daemon["labels"] == [DAEMON_LABEL]
    assert daemon["features"] == {"containerd-snapshotter": False}, "a sweep reads pulled images off their digests"
    assert daemon["hosts"] == [SOCKET], "a unix socket only, never TCP"
    assert daemon["ip"] == "127.0.0.1" and daemon["cgroup-parent"] == "embry0-verify.slice"
    assert (ROOTLESS / daemon["cgroup-parent"]).exists()


def test_the_daemon_s_unit_keeps_the_network_the_runner_leans_on() -> None:
    """The verify daemon runs the sandbox daemon's unit: on another network path, ``host`` would be the real host's."""
    unit = (ROOTLESS / "docker.service").read_text()
    for line in ("_NET=slirp4netns", "_DISABLE_HOST_LOOPBACK=true", "_DETACH_NETNS=false"):
        assert f"Environment=DOCKERD_ROOTLESS_ROOTLESSKIT{line}\n" in unit, line
    assert '"$HERE/docker.service"' in PROVISION.read_text()


def test_one_socket_and_one_work_directory_everywhere() -> None:
    script = PROVISION.read_text()
    assert re.search(r"^SOCKET_DIR=/run/embry0-verify$", script, re.MULTILINE)
    home = re.search(r"^VERIFY_HOME=(.*)$", script, re.MULTILINE)
    assert home and Embry0Config.model_fields["verify_runner_work_path"].default == f"{home[1]}/work"
    orchestrator = yaml.safe_load(OVERLAY.read_text())["services"]["orchestrator"]
    assert orchestrator["environment"] == {"VERIFY_RUNNER_DOCKER_HOST": SOCKET}
    assert orchestrator["volumes"] == ["/run/embry0-verify:/run/embry0-verify:ro"]


def test_only_the_orchestrator_gets_the_verify_daemon_and_only_from_the_overlay() -> None:
    assert list(yaml.safe_load(OVERLAY.read_text())["services"]) == ["orchestrator"]
    for path in (BASE, SANDBOX_OVERLAY):
        assert "embry0-verify" not in path.read_text(), f"{path.name} names the verify daemon"


def test_the_overlay_s_variable_has_a_template_entry() -> None:
    assert "VERIFY_RUNNER_GID" in OVERLAY.read_text()
    assert re.search(r"^# VERIFY_RUNNER_GID=", INFRA_ENV_EXAMPLE.read_text(), re.MULTILINE)


@pytest.mark.skipif(not _compose_available(), reason="needs the docker compose CLI")
@pytest.mark.parametrize("sandboxes", [False, True])
def test_compose_merges_the_overlay_over_either_runtime(tmp_path: Path, sandboxes: bool) -> None:
    infra = tmp_path / "infra"
    infra.mkdir()
    files = [BASE, *([SANDBOX_OVERLAY] if sandboxes else []), OVERLAY]
    for path in files:
        shutil.copy(path, infra / path.name)
    (tmp_path / ".env").write_text("")
    env_file = tmp_path / "env"
    env_file.write_text(
        "POSTGRES_PASSWORD=x\nMINIO_ROOT_USER=x\nMINIO_ROOT_PASSWORD=x\nSANDBOX_DOCKER_GID=1\nVERIFY_RUNNER_GID=4321\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    env["DOCKER_HOST"] = f"unix://{tmp_path}/no-daemon.sock"
    named = [part for path in files for part in ("-f", str(infra / path.name))]
    done = subprocess.run(
        ["docker", "compose", *named, "--env-file", str(env_file), "config", "--format", "json"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert done.returncode == 0, done.stderr
    services = json.loads(done.stdout)["services"]
    orchestrator = services.pop("orchestrator")
    assert orchestrator["environment"]["VERIFY_RUNNER_DOCKER_HOST"] == SOCKET
    assert orchestrator["environment"]["DOCKER_HOST"] != SOCKET, "sandboxes never run on the verify daemon"
    assert "4321" in orchestrator["group_add"]
    assert "/run/embry0-verify" in {v["target"] for v in orchestrator["volumes"]}
    assert "embry0-verify" not in json.dumps(services), "another service was given the verify daemon"


# ---- the host's egress rules -------------------------------------------------------------------------------------

#: iptables, ip6tables and their -restore, over a file each: just what verify-egress.sh asks of them.
_IPTABLES = """#!/usr/bin/env python3
import os, sys
name, args = os.path.basename(sys.argv[0]), [a for a in sys.argv[1:] if a != "-w"]
six = name.startswith("ip6")
path = os.path.join(os.environ["STATE"], "6" if six else "4")
rules = open(path).read().splitlines() if os.path.exists(path) else ["-P OUTPUT ACCEPT"]
if name.endswith("-restore"):
    assert args == ["--noflush"], args
    lines = sys.stdin.read().splitlines()
    assert lines[0] == "*filter" and lines[-1] == "COMMIT"
    chain = lines[1][1:].split()[0]
    rules = [r for r in rules if not r.startswith(f"-A {chain} ") and r != f"-N {chain}"]
    rules += [f"-N {chain}"] + lines[2:-1]
elif args[0] == "-S":
    print("\\n".join(r for r in rules if r.split()[1] == args[1]))
else:
    own = [i for i, r in enumerate(rules) if r.startswith(f"-A {args[1]} ")]
    if args[0] == "-I":
        assert args[2] == "1"
        rules.insert(own[0] if own else len(rules), f"-A {args[1]} " + " ".join(args[3:]))
    else:
        assert args[0] == "-D"
        del rules[own[int(args[2]) - 1]]
with open(path, "w") as out:
    out.write("\\n".join(rules) + "\\n")
"""
_ID = "#!/bin/sh\necho 990\n"
_IP = """#!/bin/sh
case "$*" in
  *-4*) echo "2: eth0    inet 203.0.113.9/24 scope global eth0" ;;
  *-6*) [ -z "$GLOBAL6" ] || echo "2: eth0    inet6 $GLOBAL6/64 scope global" ;;
esac
"""


class Host:
    """A host with stand-ins for the commands the egress script runs."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir, self.bin = tmp_path, tmp_path / "bin"
        self.bin.mkdir()
        scripts = dict.fromkeys(("iptables", "ip6tables", "iptables-restore", "ip6tables-restore"), _IPTABLES)
        for name, text in {**scripts, "id": _ID, "ip": _IP}.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (tmp_path / "subuid").write_text("someone:100000:65536\nembry0-verify:300000:65536\n")
        (tmp_path / "conf").write_text(
            'VERIFY_USER="embry0-verify"\nHOST_RESOLVERS="127.0.0.53"\nBLOCKED_ADDRESSES="198.51.100.7 2001:db8:9::/48"\n'
        )

    def apply(self, *, global6: str = "") -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "STATE": str(self.dir),
            "SUBUID_FILE": str(self.dir / "subuid"),
            "GLOBAL6": global6,
        }
        script = ["bash", str(ROOTLESS / "verify-egress.sh"), str(self.dir / "conf")]
        return subprocess.run(script, env=env, capture_output=True, text=True, timeout=60)

    def rules(self, family: int, chain: str) -> list[str]:
        lines = (self.dir / str(family)).read_text().splitlines()
        return [line.removeprefix(f"-A {chain} ") for line in lines if line.startswith(f"-A {chain} ")]

    def verdict(self, address: str, port: int = 443) -> str:
        """What becomes of a TCP connect of the account's to ``address``."""
        target = ipaddress.ip_address(address)
        for rule in self.rules(target.version, "EMBRY0-VERIFY-OUT"):
            words = rule.split()
            given = dict(zip(words[::2], words[1::2], strict=True))
            if "-d" in given and target not in ipaddress.ip_network(given["-d"]):
                continue
            if given.get("-p", "tcp") != "tcp" or int(given.get("--dport", port)) != port:
                continue
            return given["-j"]
        return "RETURN"


JUMPS = [f"-m owner --uid-owner {who} -j EMBRY0-VERIFY-OUT" for who in ("990", "300000-365535")]


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_the_rules_let_the_internet_and_the_host_s_dns_through_and_nothing_near(host: Host) -> None:
    done = host.apply()
    assert done.returncode == 0, done.stderr
    for near in (
        "127.0.0.1", "10.1.2.3", "172.18.0.5", "192.168.1.1", "100.100.100.100", "169.254.169.254", "0.0.0.0",
        "224.0.0.1", "255.255.255.255", "203.0.113.9", "198.51.100.7",
    ):  # fmt: skip
        assert host.verdict(near) == "REJECT", f"{near} is reachable"
    assert host.verdict("8.8.8.8") == "RETURN" and host.verdict("203.0.113.10") == "RETURN"
    assert host.verdict("127.0.0.53", 53) == "RETURN" and host.verdict("127.0.0.53", 80) == "REJECT"
    assert host.verdict("127.0.0.1", 53) == "REJECT"


def test_the_rules_hold_the_account_and_every_id_it_can_take(host: Host) -> None:
    """newuidmap lets the account run a process of the host under a subordinate id, whose packets are not its own."""
    host.apply()
    assert host.rules(4, "OUTPUT") == JUMPS and host.rules(6, "OUTPUT") == JUMPS


def test_an_account_with_no_subordinate_ids_named_gets_no_silent_half(host: Host) -> None:
    (host.dir / "subuid").write_text("someone:100000:65536\n")
    assert host.apply().returncode != 0


def test_all_ipv6_is_rejected_unless_the_host_has_some(host: Host) -> None:
    host.apply()
    assert host.verdict("2606:4700::1") == "REJECT" and host.verdict("::1") == "REJECT"
    host.apply(global6="2001:db8::5")
    assert host.verdict("2606:4700::1") == "RETURN"
    for near in ("::1", "fd00::1", "fe80::1", "ff02::1", "::ffff:10.0.0.1", "2001:db8::5", "2001:db8:9::1"):
        assert host.verdict(near) == "REJECT", f"{near} is reachable"


def test_the_jumps_are_put_back_first_and_once(host: Host) -> None:
    host.apply()
    (host.dir / "4").write_text("-P OUTPUT ACCEPT\n-A OUTPUT -j ACCEPT\n" + f"-A OUTPUT {JUMPS[1]}\n")
    host.apply()
    assert host.rules(4, "OUTPUT") == [*JUMPS, "-j ACCEPT"]
    before = (host.dir / "4").read_text()
    host.apply()
    assert sorted((host.dir / "4").read_text().splitlines()) == sorted(before.splitlines())


# ---- the scripts -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("script", sorted(ROOTLESS.glob("*.sh")), ids=lambda p: p.name)
def test_the_scripts_parse(script: Path) -> None:
    done = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_script_s_settings_are_documented() -> None:
    settings = set(re.findall(r'^(VERIFY_\w+)="\$\{\1:-', PROVISION.read_text(), re.MULTILINE)) | {
        "VERIFY_HOST_RESOLVERS"
    }
    assert len(settings) >= 14, settings
    guide = (REPO_ROOT / "docs" / "ops" / "provisioning.md").read_text()
    assert {name for name in settings if f"`{name}`" not in guide} == set()


def test_the_account_s_manager_needs_the_rules_and_cannot_see_the_host() -> None:
    script = PROVISION.read_text()
    unit = script[script.index("/embry0-verify-egress.service <<EOF") :]
    assert "Before=user@$uid.service" in unit and "RequiredBy=user@$uid.service" in unit
    for line in ("DevicePolicy=closed", "InaccessiblePaths=-%s", "nodev,nosuid", "TasksMax=", "MemoryMax="):
        assert line in script, line
    assert script.index("restart embry0-verify-egress.service") < script.index('restart "user@$uid.service"')
