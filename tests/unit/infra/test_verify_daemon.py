"""Guard: what stands up the verify daemon and hands it to the orchestrator (spec 2026-12-10, 8.1, 8.3 and 8.8).

The provisioning script needs root and a host of its own, so it is not run here. What can be held without one: the
egress script against a stand-in for iptables, the daemon's configuration against what the health probe asks for, and
the paths and settings that several files must agree on.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit.infra.test_rootless_overlay import BASE, INFRA, INFRA_ENV_EXAMPLE, REPO_ROOT, _compose_available
from tests.unit.infra.test_rootless_overlay import OVERLAY as SANDBOX_OVERLAY

ROOTLESS = INFRA / "rootless"
OVERLAY = INFRA / "docker-compose.verify.yml"
PROVISION = ROOTLESS / "provision-verify-daemon.sh"
IMAGES = ROOTLESS / "verify-images.sh"
LIB = ROOTLESS / "verify-lib.sh"
SOCKET = "unix:///run/embry0-verify/docker.sock"
#: What the local runner requires of the daemon and of its work directory (spec 8.1 and 8.2).
DAEMON_LABEL = "embry0.daemon=verify"
WORK = "/var/lib/embry0-verify/work"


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
    assert '"$HERE/docker.service"' in LIB.read_text()


def test_one_socket_and_one_work_directory_everywhere() -> None:
    script = LIB.read_text()
    assert re.search(r"^FRONT_DIR=/run/embry0-verify$", script, re.MULTILINE)
    home = re.search(r"^VERIFY_HOME=(.*)$", script, re.MULTILINE)
    assert home and f"{home[1]}/work" == WORK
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
if os.environ.get("BREAK") in sys.argv[1:]:
    sys.exit(4)
def printed(rule):
    # As iptables says a rule back: an address with its length, and how REJECT rejects.
    words = rule.split()
    if "-d" in words and "/" not in (address := words[words.index("-d") + 1]):
        words[words.index("-d") + 1] = address + ("/128" if ":" in address else "/32")
    if words[-1] == "REJECT":
        words += ["--reject-with", "icmp6-port-unreachable" if six else "icmp-port-unreachable"]
    return " ".join(words)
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
    rules += [f"-N {chain}"] + [printed(line) for line in lines[2:-1]]
elif args[0] in ("-F", "-X"):
    rules = [r for r in rules if r.split()[:2] != ["-A" if args[0] == "-F" else "-N", args[1]]]
elif args[0] == "-S":
    print("\\n".join(r for r in rules if r.split()[1] == args[1]))
else:
    own = [i for i, r in enumerate(rules) if r.startswith(f"-A {args[1]} ")]
    if args[0] == "-I":
        assert args[2] == "1"
        rules.insert(own[0] if own else len(rules), f"-A {args[1]} " + " ".join(args[3:]))
    else:
        assert args[0] == "-D" and not args[2].isdigit(), "by what the rule says: a number may have moved"
        rules.remove(f"-A {args[1]} " + " ".join(args[2:]))
with open(path, "w") as out:
    out.write("\\n".join(rules) + "\\n")
"""
_ID = "#!/bin/sh\necho 990\n"
_IP = """#!/bin/sh
case "$*" in
  *-4*route*)
    echo "default via 203.0.113.1 dev eth0 proto static"
    echo "203.0.113.0/24 dev eth0 proto kernel scope link src 203.0.113.9"
    echo "198.51.101.0/24 via 203.0.113.2 dev eth0"
    echo "0.0.0.0/1 dev tun0 scope link" ;;
  *-6*route*) [ -z "$GLOBAL6" ] || printf '%s\\n' "2001:db8::/64 dev eth0 proto kernel" "unreachable fd00::/8 dev lo" "default via fe80::1 dev eth0" ;;
  *-4*) printf '%s\\n' "2: eth0    inet 203.0.113.9/24 scope global eth0" "3: wg0    inet 192.0.2.77/32 scope global wg0" ;;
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
        (tmp_path / "resolv.conf").write_text("nameserver 127.0.0.53\nnameserver 2001:db8::53\n")
        (tmp_path / "conf").write_text(
            'VERIFY_USER="embry0-verify"\nVERIFY_BLOCKED_ADDRESSES="198.51.100.7 2001:db8:9::/48"\n'
        )

    def apply(self, *args: str, global6: str = "", **more: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "STATE": str(self.dir),
            "SUBUID_FILE": str(self.dir / "subuid"),
            "GLOBAL6": global6,
            "VERIFY_CONF": str(self.dir / "conf"),
            "RESOLV_FILES": f"{self.dir}/no-such-file {self.dir}/resolv.conf",
            **more,
        }
        script = ["bash", str(ROOTLESS / "verify-egress.sh"), *args]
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


def _jumps(tag: str) -> list[str]:
    return [
        f"-m owner --uid-owner {who} -m comment --comment embry0-verify-{tag} -j EMBRY0-VERIFY-OUT"
        for who in ("990", "300000-365535")
    ]


JUMPS = _jumps("a")


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def test_the_rules_let_the_internet_and_the_host_s_dns_through_and_nothing_near(host: Host) -> None:
    done = host.apply()
    assert done.returncode == 0, done.stderr
    for near in (
        "127.0.0.1", "10.1.2.3", "172.18.0.5", "192.168.1.1", "100.100.100.100", "169.254.169.254", "0.0.0.0",
        "224.0.0.1", "255.255.255.255", "203.0.113.9", "203.0.113.10", "192.0.2.77", "198.51.100.7",
    ):  # fmt: skip
        assert host.verdict(near) == "REJECT", f"{near} is reachable"
    assert host.verdict("8.8.8.8") == "RETURN" and host.verdict("203.0.114.1") == "RETURN"
    assert host.verdict("198.51.101.1") == "RETURN", "a network behind a gateway is no neighbour"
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
    for near in (
        "::1",
        "fd00::1",
        "fe80::1",
        "ff02::1",
        "::ffff:10.0.0.1",
        "2001:db8::5",
        "2001:db8::6",
        "2001:db8:9::1",
    ):
        assert host.verdict(near) == "REJECT", f"{near} is reachable"


def test_a_set_of_jumps_that_is_not_first_is_replaced_and_none_is_left(host: Host) -> None:
    host.apply()
    (host.dir / "4").write_text("-P OUTPUT ACCEPT\n-A OUTPUT -j ACCEPT\n" + f"-A OUTPUT {JUMPS[1]}\n")
    host.apply()
    assert host.rules(4, "OUTPUT") == [*JUMPS, "-j ACCEPT"]
    for before in ([JUMPS[0], "-j ACCEPT", JUMPS[1]], [*JUMPS, "-j ACCEPT", *JUMPS], [*_jumps("b"), *JUMPS]):
        (host.dir / "4").write_text("".join(f"-A OUTPUT {rule}\n" for rule in before))
        host.apply()
        found = [rule for rule in host.rules(4, "OUTPUT") if rule != "-j ACCEPT"]
        assert found in (JUMPS, _jumps("b")) and host.rules(4, "OUTPUT")[:2] == found, before
    before = (host.dir / "4").read_text()
    host.apply()
    assert sorted((host.dir / "4").read_text().splitlines()) == sorted(before.splitlines()), "it changes what is right"


def test_the_account_has_its_rules_all_the_while_they_are_replaced(host: Host) -> None:
    """The set that is first goes only once the new one is in: a run cut off half way leaves one of them."""
    host.apply()
    (host.dir / "4").write_text("".join(f"-A OUTPUT {rule}\n" for rule in [*JUMPS, "-j ACCEPT", JUMPS[0]]))
    assert host.apply(BREAK="-I").returncode != 0
    assert set(JUMPS) <= set(host.rules(4, "OUTPUT"))


def test_the_check_sees_what_is_missing_in_either_family(host: Host) -> None:
    assert host.apply("--check").returncode != 0, "nothing is there yet"
    host.apply(global6="2001:db8::5")
    assert host.apply("--check", global6="2001:db8::5").returncode == 0
    for family in ("4", "6"):
        whole = (host.dir / family).read_text()
        for gone in ("--uid-owner 300000", "169.254.0.0/16" if family == "4" else "fc00::/7"):
            lines = [line for line in whole.splitlines() if gone not in line]
            assert len(lines) == len(whole.splitlines()) - 1
            (host.dir / family).write_text("\n".join(lines) + "\n")
            assert host.apply("--check", global6="2001:db8::5").returncode != 0, (family, gone)
        (host.dir / family).write_text("-A OUTPUT -j ACCEPT\n" + whole)
        assert host.apply("--check", global6="2001:db8::5").returncode != 0, "rules after an ACCEPT hold nothing"
        (host.dir / family).write_text(whole)


def test_the_rules_are_taken_out_whole(host: Host) -> None:
    host.apply()
    assert host.apply("--remove").returncode == 0
    assert "EMBRY0" not in (host.dir / "4").read_text() + (host.dir / "6").read_text()


def test_a_host_with_no_resolver_file_gets_the_rules_and_is_told(host: Host) -> None:
    (host.dir / "resolv.conf").unlink()
    done = host.apply()
    assert (done.returncode, done.stderr) == (0, "") and "VERIFY_HOST_RESOLVERS" in done.stdout, done
    assert host.verdict("127.0.0.53", 53) == "REJECT" and host.verdict("8.8.8.8") == "RETURN"


# ---- settings and files --------------------------------------------------------------------------------------------


class Script:
    """verify-lib.sh and the scripts that share it, over a directory of the test's own in place of the host's."""

    def __init__(self, tmp_path: Path) -> None:
        self.dir, self.bin = tmp_path, tmp_path / "bin"
        for name in ("bin", "etc/embry0", "proc", "run", "images"):
            (tmp_path / name).mkdir(parents=True)
        (tmp_path / "etc" / "subuid").write_text("embry0-verify:300000:65536\n")
        self.log = tmp_path / "log"
        self.log.write_text("")
        self.stub("ip", 'echo "2: eth0    inet 203.0.113.9/24 scope global eth0"')

    def stub(self, name: str, body: str = "", *, logged: bool = True) -> None:
        log = f'echo "{name} $*" >>"{self.log}"\n' if logged else ""
        (self.bin / name).write_text(f"#!/bin/bash\n{log}{body}\n")
        (self.bin / name).chmod(0o755)

    def bash(self, body: str, **env: str) -> subprocess.CompletedProcess[str]:
        t = self.dir
        moved = f"""set -euo pipefail
HERE={ROOTLESS} PROG=test
. "$HERE/lib.sh"; . "$HERE/verify-lib.sh"; . "$HERE/verify-reset.sh"; . "$HERE/verify-check.sh"
ETC={t}/etc CONF_DIR={t}/etc/embry0 CONF={t}/etc/embry0/verify.conf LIB_DIR={t}/lib IMAGES_DIR={t}/images PROC={t}/proc
FRONT_DIR={t}/run/front BACK_DIR={t}/run/back SOCKET={t}/run/front/docker.sock
kill() {{ echo "kill $*" >>"{self.log}"; }}  # not bash's own: these tests' process ids are other processes'
"""
        full = {"PATH": f"{self.bin}:{os.environ['PATH']}", **env}
        return subprocess.run(["bash", "-c", moved + body], env=full, capture_output=True, text=True, timeout=60)

    def settings(self, *drops: str, **env: str) -> dict[str, str]:
        """What a provisioning with ``env`` keeps."""
        names = " ".join(f"'{drop}'" for drop in drops)
        done = self.bash(
            f'load_settings {names}; check_settings; render_settings >"$CONF.new"; mv "$CONF.new" "$CONF"', **env
        )
        assert done.returncode == 0, done.stderr
        lines = (self.dir / "etc/embry0/verify.conf").read_text().splitlines()
        return {k: v.strip('"') for k, _, v in (line.partition("=") for line in lines if not line.startswith("#"))}

    def loaded(self, body: str, **env: str) -> str:
        done = self.bash(f"load_settings; check_settings; {body}", **env)
        assert done.returncode == 0, done.stderr
        return done.stdout


@pytest.fixture
def script(tmp_path: Path) -> Script:
    return Script(tmp_path)


def test_a_setting_that_is_not_given_stays_as_it_was(script: Script) -> None:
    script.settings(
        VERIFY_MASKED_PATHS="/data /backup", VERIFY_BLOCKED_ADDRESSES="198.51.100.7", VERIFY_DATA_SIZE="50G"
    )
    kept = script.settings()
    assert kept["VERIFY_MASKED_PATHS"] == "/data /backup" and kept["VERIFY_BLOCKED_ADDRESSES"] == "198.51.100.7"
    assert kept["VERIFY_DATA_SIZE"] == "50G" and kept["VERIFY_CPU_QUOTA"] == "800%"
    assert script.settings(VERIFY_DATA_SIZE="60G")["VERIFY_DATA_SIZE"] == "60G"


def test_a_control_goes_only_when_it_is_dropped_by_name(script: Script) -> None:
    script.settings(VERIFY_MASKED_PATHS="/data /backup")
    assert script.settings(VERIFY_MASKED_PATHS="/more")["VERIFY_MASKED_PATHS"] == "/data /backup /more"
    assert script.settings("VERIFY_MASKED_PATHS=/backup")["VERIFY_MASKED_PATHS"] == "/data /more"
    script.settings(VERIFY_DNS="8.8.8.8")
    assert script.settings("VERIFY_DNS")["VERIFY_DNS"] == "1.1.1.1 9.9.9.9"
    for wrong in ("VERIFY_MASKED_PATHS=/dat", "VERIFY_NOTHING", "VERIFY_MASKED_PATHS"):
        assert script.bash(f"load_settings {wrong}").returncode != 0, wrong


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("VERIFY_MASKED_PATHS", "/var/"),
        ("VERIFY_MASKED_PATHS", "/var"),
        ("VERIFY_MASKED_PATHS", "/run"),
        ("VERIFY_MASKED_PATHS", "/usr"),
        ("VERIFY_MASKED_PATHS", "/run/foo"),
        ("VERIFY_MASKED_PATHS", "/data/../usr"),
        ("VERIFY_MASKED_PATHS", "/var//log"),
        ("VERIFY_MASKED_PATHS", "/var/lib/embry0-verify"),
        ("VERIFY_MEMORY_MAX", "24.5G"),
        ("VERIFY_MEMORY_EXTRA", "4GB"),
        ("VERIFY_DATA_SIZE", ""),
        ("VERIFY_BLOCKED_PROBES", "db.internal:5432"),
        ("VERIFY_BLOCKED_PROBES", "192.0.2.10"),
        ("VERIFY_BLOCKED_ADDRESSES", "example.org"),
        ("VERIFY_DNS", "$(id)"),
        ("VERIFY_CPU_QUOTA", "8"),
        ("VERIFY_ADDRESS_POOL", "10.214.0.0/24"),
        ("VERIFY_ALLOWED_SOCKETS", "run/x"),
    ],
)
def test_a_setting_that_says_nothing_usable_stops_the_script(script: Script, name: str, value: str) -> None:
    done = script.bash("load_settings; check_settings; echo went on", **{name: value})
    if value:
        assert done.returncode != 0 and "went on" not in done.stdout, f"{name}={value} was taken"
    else:
        assert done.returncode == 0, "an empty variable is one that is not given"


def test_a_changed_account_or_filesystem_is_another_daemon(script: Script) -> None:
    script.settings()
    assert "--remove" in script.bash("load_settings", VERIFY_USER="another").stderr


def test_the_settings_file_is_read_never_run(script: Script) -> None:
    (script.dir / "etc/embry0/verify.conf").write_text('VERIFY_DNS="$(touch ran)"\n')
    assert script.bash("load_settings").returncode != 0
    (script.dir / "etc/embry0/verify.conf").write_text('PATH="/tmp"\n')
    assert script.bash("load_settings").returncode != 0


def test_the_settings_are_documented() -> None:
    settings = set(re.findall(r"^  \[(VERIFY_\w+)\]=", LIB.read_text(), re.MULTILINE))
    assert len(settings) == 18, settings
    guide = (REPO_ROOT / "docs" / "ops" / "provisioning.md").read_text()
    assert {name for name in settings if f"`{name}`" not in guide} == set()


def _installed(script: Script) -> dict[str, str]:
    """Each file the provisioning writes, by its path on the host."""
    script.settings(
        VERIFY_MASKED_PATHS="/data", VERIFY_BLOCKED_ADDRESSES="198.51.100.7 10.0.0.0/8 10.0.2.0/25 2001:db8:9::/48"
    )
    out = script.loaded('files 990 | while read -r mode path writer; do echo "@@file $path"; $writer; done')
    found = {}
    for part in out.split("@@file ")[1:]:
        path, _, text = part.partition("\n")
        found[path.replace(str(script.dir), "")] = text
    return found


def test_no_file_of_the_daemon_s_is_the_account_s_to_change(script: Script) -> None:
    """Units, configuration and scripts stand in root's directories: a run that has the account changes none."""
    paths = list(_installed(script))
    assert len(paths) == len(set(paths)) == 22
    assert all(path.startswith(("/etc/", "/lib/")) for path in paths), paths
    dockerd = _installed(script)["/etc/systemd/user/embry0-verify-dockerd.service"]
    assert "ConditionUser=990\n" in dockerd and f"--config-file={script.dir}/etc/embry0/verify-daemon.json\n" in dockerd
    assert "%h" not in dockerd, "a file in the account's home"


def test_every_timer_is_enabled_checked_and_taken_down(script: Script) -> None:
    timers = {Path(path).name for path in _installed(script) if path.endswith(".timer")}
    assert len(timers) == 3
    lines = PROVISION.read_text().splitlines() + (ROOTLESS / "verify-check.sh").read_text().splitlines()
    for starts in ("  systemctl enable --now ", "  systemctl disable --now ", "  for unit in "):
        named = " ".join(line for line in lines if line.startswith(starts)).replace(";", " ").split()
        assert timers <= set(named), starts


def test_the_account_s_manager_sees_nothing_of_the_host_it_does_not_need(script: Script) -> None:
    files = _installed(script)
    lines = files["/etc/systemd/system/user@990.service.d/50-embry0-verify.conf"].splitlines()
    for line in (
        "ProtectSystem=strict", "TemporaryFileSystem=/run:mode=0755 /dev/shm:mode=1777", "PrivateTmp=yes",
        "PrivateIPC=yes", "DevicePolicy=closed", "InaccessiblePaths=-/data", "InaccessiblePaths=-/home",
        "ReadWritePaths=/var/lib/embry0-verify",
    ):  # fmt: skip
        assert line in lines, line
    bound = " ".join(line.partition("=")[2] for line in lines if line.startswith("Bind")).split()
    shared = {"-/run/user/990", f"-{script.dir}/run/back:{script.dir}/run/front"}
    shared |= {f"/run/systemd/{name}" for name in ("notify", "journal/stdout", "journal/socket", "system")}
    assert {b for b in bound if not b.startswith("-/run/systemd/resolve/")} == shared, "more of /run is let through"
    egress = files["/etc/systemd/system/embry0-verify-egress.service"]
    assert "Before=user@990.service" in egress and "RequiredBy=user@990.service" in egress
    assert "After=network-online.target" in egress and "Wants=network-online.target" in egress


def test_the_slice_refuses_the_host_s_addresses_and_no_container_s(script: Script) -> None:
    """systemd's filter sees the packets between a run's containers too: a network they use may not be named."""
    text = _installed(script)["/etc/systemd/system/user-990.slice.d/50-embry0-verify.conf"]
    denied = re.search(r"^IPAddressDeny=(.*)$", text, re.MULTILINE)
    assert denied and denied[1].split() == ["169.254.169.254", "203.0.113.9", "198.51.100.7", "2001:db8:9::/48"]
    assert f"MemoryMax={28 << 30}\n" in text and "TasksMax=10240\n" in text


def test_the_orchestrator_s_socket_is_root_s_and_its_proxy_sees_one_other(script: Script) -> None:
    files = _installed(script)
    socket = files["/etc/systemd/system/embry0-verify-docker.socket"]
    assert "SocketUser=root\n" in socket and "SocketMode=0660\n" in socket and "DirectoryMode=0755\n" in socket
    assert f"d {script.dir}/run/front 0755 root root -\n" in files["/etc/tmpfiles.d/embry0-verify.conf"]
    proxy = files["/etc/systemd/system/embry0-verify-docker.service"].splitlines()
    for line in (
        "DynamicUser=yes",
        "PrivateNetwork=yes",
        "TemporaryFileSystem=/run /dev/shm",
        "CapabilityBoundingSet=",
    ):
        assert line in proxy, line
    assert [line for line in proxy if line.startswith("Bind")] == [f"BindReadOnlyPaths={script.dir}/run/back"]


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="needs systemd-analyze")
def test_systemd_reads_every_unit(script: Script, tmp_path: Path) -> None:
    """Of a unit it takes no line it does not know: a misspelled control would be one that is not there."""
    units = tmp_path / "units"
    for path, text in _installed(script).items():
        if not path.startswith("/etc/systemd/"):
            continue
        name = path.split("/", 4)[4]
        if ".d/" in name:  # a drop-in, read as a unit of its own
            name = name.split(".d/")[0].replace("@990", "").replace("user", "embry0-dropin")
            text += "ExecStart=/bin/true\n" if name.endswith(".service") else ""
        (units / name).parent.mkdir(parents=True, exist_ok=True)
        (units / name).write_text(text)
    done = subprocess.run(
        ["systemd-analyze", "verify", "--man=no", *map(str, sorted(units.iterdir()))], capture_output=True, text=True
    )
    ours = [line for line in done.stderr.splitlines() if str(units) in line and "is not executable" not in line]
    assert ours == [], ours
    (units / "embry0-dropin.service").write_text("[Service]\nExecStart=/bin/true\nTemporaryFilesystem=/run\n")
    wrong = subprocess.run(
        ["systemd-analyze", "verify", "--man=no", str(units / "embry0-dropin.service")], capture_output=True, text=True
    )
    assert "TemporaryFilesystem" in wrong.stderr, "control: it says nothing of a line it does not know"


@pytest.mark.parametrize(
    ("files", "takes"),
    [
        ({}, {"cron": True, "at": False}),
        ({"deny": "someone\n"}, {"cron": True, "at": True}),
        ({"deny": "someone\nembry0-verify\n"}, {"cron": False, "at": False}),
        ({"allow": "someone\n"}, {"cron": False, "at": False}),
        ({"allow": "embry0-verify\n", "deny": "embry0-verify\n"}, {"cron": True, "at": True}),
    ],
)
def test_whether_cron_and_at_take_the_account_s_jobs(
    script: Script, files: dict[str, str], takes: dict[str, bool]
) -> None:
    for tool, expected in takes.items():
        for kind, text in files.items():
            (script.dir / "etc" / f"{tool}.{kind}").write_text(text)
        assert script.loaded(f"if takes_jobs {tool}; then echo yes; else echo no; fi").strip() == (
            "yes" if expected else "no"
        )


# ---- the reset ----------------------------------------------------------------------------------------------------


def _process(script: Script, pid: int, *uids: int) -> None:
    (script.dir / "proc" / str(pid)).mkdir()
    four = "\t".join(map(str, (uids * 4)[:4]))
    (script.dir / "proc" / str(pid) / "status").write_text(f"Name:\tx\nUid:\t{four}\nGid:\t0\t0\t0\t0\n")


def test_the_account_s_processes_are_those_of_every_id_it_can_take(script: Script) -> None:
    for pid, uids in {
        1: (0,),
        10: (990,),
        11: (300000,),
        12: (365535,),
        13: (365536,),
        14: (299999,),
        15: (1000,),
    }.items():
        _process(script, pid, *uids)
    _process(script, 16, 1000, 990, 1000, 1000)  # one that took the account's id for its effective one
    assert sorted(script.loaded("account_pids 990").split()) == ["10", "11", "12", "16"]


def _archive(path: Path, *, tag: str = "embry0-verify-runner:x", images: int = 1) -> str:
    config = b'{"os": "linux"}'
    name = hashlib.sha256(config).hexdigest()
    manifest = [{"Config": f"blobs/sha256/{name}", "RepoTags": [tag], "Layers": []}] * images
    with tarfile.open(path, "w") as tar:
        for member, data in {f"blobs/sha256/{name}": config, "manifest.json": json.dumps(manifest).encode()}.items():
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return f"sha256:{name}"


def test_an_archive_s_image_is_known_by_its_id_before_any_daemon_has_it(script: Script, tmp_path: Path) -> None:
    archive = tmp_path / "a.tar"
    expected = _archive(archive)
    assert script.loaded(f"archive_image_id {archive}").strip() == expected
    _archive(archive, tag="app:latest")
    assert "embry0-verify-runner" in script.bash(f"archive_image_id {archive}").stderr, "a sweep would remove it"
    _archive(archive, images=2)
    assert script.bash(f"archive_image_id {archive}").returncode != 0
    archive.write_text("not a tar")
    assert script.bash(f"archive_image_id {archive}").returncode != 0


class Reset:
    """A reset with a stand-in for each command that would change the host."""

    def __init__(self, script: Script) -> None:
        self.script, self.id = script, "sha256:" + "a" * 64
        for name in ("systemctl", "mkfs.ext4", "mount", "umount", "chown", "chmod"):
            script.stub(name)
        script.stub("mountpoint", "exit 1", logged=False)
        script.stub("id", "echo 990", logged=False)
        script.stub("sleep", "", logged=False)
        script.stub("df", "echo Avail; echo 999999999999", logged=False)
        script.stub("fallocate", 'truncate -s "$2" "$3"')
        real = shutil.which("install")
        script.stub(
            "install",
            f'args=(); while [ $# -gt 0 ]; do case "$1" in -o | -g) shift ;; *) args+=("$1") ;; esac; shift; done; exec {real} "${{args[@]}}"',
            logged=False,
        )
        self.docker()
        (script.dir / "images" / "x.tar").write_text("")
        (script.dir / "images" / "x.id").write_text(self.id + "\n")

    def docker(self, *, running: str = "", image: str | None = None, mode: str = "rootless") -> None:
        info = f'{{"SecurityOptions":["name={mode}"],"CgroupVersion":"2","MemoryLimit":true,"CpuCfsQuota":true,"PidsLimit":true}}'
        self.script.stub(
            "docker",
            f"""[ -d "$DOCKER_CONFIG" ] && [ -z "$(ls -A "$DOCKER_CONFIG")" ] || echo "docker with logins" >>"{self.script.log}"
case "$1" in ps) [ -e "{self.front}/resetting" ] || echo "runs were not told" >>"{self.script.log}"; {running or "true"} ;; info) echo '{info}' ;; load) touch "{self.loaded}" ;; image) [ ! -e "{self.loaded}" ] || echo "{image or self.id}" ;; esac""",
        )

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        t = self.script.dir
        return self.script.bash(
            f"load_settings; check_settings; VERIFY_HOME={t}/home; LOCK={t}/lock; take_lock; begin_reset; reset_daemon",
            VERIFY_DATA_IMAGE=f"{t}/fs.img",
            VERIFY_DATA_SIZE="1M",
            **env,
        )

    @property
    def done(self) -> list[str]:
        return self.script.log.read_text().splitlines()

    @property
    def loaded(self) -> Path:
        """There once the image is on the daemon."""
        return self.script.dir / "loaded"

    @property
    def front(self) -> Path:
        return self.script.dir / "run" / "front"


def test_a_reset_starts_from_nothing_and_opens_the_socket_last(script: Script) -> None:
    reset = Reset(script)
    (script.dir / "run" / "back").mkdir()
    (script.dir / "run" / "back" / "left").write_text("a run's")
    done = reset.run()
    assert done.returncode == 0, done.stderr
    steps = [
        "docker ps -aq",
        "docker ps -aq",
        "systemctl stop embry0-verify-docker.socket embry0-verify-docker.service",
        "systemctl stop user@990.service",
        f"mkfs.ext4 -q -F -E nodiscard {script.dir}/fs.img",
        f"mount {script.dir}/home",
        "systemctl start user@990.service",
        f"docker load -q -i {script.dir}/images/x.tar",
        "systemctl start embry0-verify-docker.socket",
    ]
    assert [line for line in reset.done if line in steps] == steps, reset.done
    assert reset.done[-1] == steps[-1] and "docker with logins" not in reset.done
    assert "runs were not told" not in reset.done
    assert not (script.dir / "run" / "back" / "left").exists()
    assert (reset.front / "reset").exists() and not (reset.front / "resetting").exists()


def test_a_process_that_will_not_go_stops_the_reset_and_the_daemon_stays_off(script: Script) -> None:
    reset = Reset(script)
    _process(script, 11, 300000)
    done = reset.run()
    assert done.returncode != 0 and "still there: 11" in done.stderr
    assert "kill -KILL 11" in reset.done and not any(line.startswith(("mkfs", "mount ")) for line in reset.done)
    assert "systemctl start embry0-verify-docker.socket" not in reset.done
    assert not (reset.front / "reset").exists() and not (reset.front / "resetting").exists()


def test_an_image_that_is_not_the_one_kept_opens_no_socket(script: Script) -> None:
    reset = Reset(script)
    reset.docker(image="sha256:" + "b" * 64)
    assert reset.run().returncode != 0
    assert "systemctl start embry0-verify-docker.socket" not in reset.done
    assert reset.done[-1] == "systemctl stop embry0-verify-docker.socket embry0-verify-docker.service"


def test_a_daemon_that_is_not_rootless_gets_no_socket(script: Script) -> None:
    reset = Reset(script)
    reset.docker(mode="seccomp")
    done = reset.run()
    assert done.returncode != 0 and "is not rootless" in done.stderr
    assert "systemctl start embry0-verify-docker.socket" not in reset.done


def test_a_reset_waits_for_runs_and_no_longer_than_it_is_told(script: Script) -> None:
    reset = Reset(script)
    reset.docker(running="echo c1")
    done = reset.run(VERIFY_RESET_DRAIN_MINUTES="0")
    assert done.returncode == 0 and "containers still there" in done.stdout


def test_a_reset_waits_until_embry0_has_swept(script: Script) -> None:
    """The command has ended, so nothing runs: embry0 reads its output and sweeps, with a moment of no container
    before the one it empties the work directories with."""
    reset = Reset(script)
    seen = script.dir / "seen"
    reset.docker(
        running=f"""echo >>{seen}; case "$(wc -l <{seen})" in
  1 | 2) [[ "$*" != *a* ]] || echo exited ;; 3) ;; 4) echo cleaning ;; esac"""
    )
    done = reset.run()
    assert done.returncode == 0, done.stderr
    assert len(seen.read_text()) == 6, "it did not wait for the end of the run's cleanup"


def test_an_image_a_run_removed_is_loaded_again_and_only_that(script: Script) -> None:
    reset = Reset(script)
    (script.dir / "images" / "y.tar").write_text("")
    (script.dir / "images" / "y.id").write_text("sha256:" + "b" * 64 + "\n")
    script.stub(
        "docker",
        f"""[ -d "$DOCKER_CONFIG" ] && [ -z "$(ls -A "$DOCKER_CONFIG")" ] || echo "docker with logins" >>"{script.log}"
case "$*" in *"load "*x.tar) touch "{reset.loaded}" ;; *{"a" * 64}) [ ! -e "{reset.loaded}" ] || echo "{reset.id}" ;;
*{"b" * 64}) echo sha256:{"b" * 64} ;; esac""",
    )
    text = IMAGES.read_text()
    function = text[text.index("restore_images() {") : text.index("\n}\n") + 3]
    body = f"LOCK={script.dir}/lock\n{function}restore_images"

    def loads() -> list[str]:
        done = script.bash(body)
        assert done.returncode == 0, done.stderr
        return [line for line in reset.done if line.startswith("docker load")]

    assert loads() == [], "with no daemon there it asked one"
    (script.dir / "run" / "back").mkdir()
    (script.dir / "run" / "back" / "docker.sock").touch()
    held = subprocess.Popen(["flock", str(script.dir / "lock"), "sleep", "60"])
    try:
        while subprocess.run(["flock", "-n", str(script.dir / "lock"), "true"]).returncode == 0:
            assert held.poll() is None
        assert loads() == [], "beside a reset it loaded one"
    finally:
        subprocess.run(["pkill", "-P", str(held.pid)])
        held.kill()
        held.wait()
    assert loads() == [f"docker load -q -i {script.dir}/images/x.tar"]
    assert len(loads()) == 1, "an image that is there was loaded again"
    assert "docker with logins" not in reset.done
    reset.loaded.unlink()
    reset.docker(image="sha256:" + "c" * 64)
    assert script.bash(body).returncode != 0, "an image that is not the one kept passed"


@pytest.mark.parametrize("why", ["no room", "no fallocate"])
def test_a_filesystem_that_cannot_be_made_leaves_nothing_behind(script: Script, why: str) -> None:
    reset = Reset(script)
    if why == "no room":
        script.stub("df", "echo Avail; echo 1100000", logged=False)
    else:
        script.stub("fallocate", 'truncate -s 10 "$3"; exit 1')
    assert reset.run().returncode != 0
    assert list(script.dir.glob("fs.img*")) == []


def test_a_new_size_makes_the_filesystem_again(script: Script) -> None:
    (script.dir / "fs.img").write_text("small")
    reset = Reset(script)
    assert reset.run().returncode == 0
    assert (script.dir / "fs.img").stat().st_size == 1 << 20


# ---- the check ------------------------------------------------------------------------------------------------------


def test_a_mask_is_read_from_the_mounts_not_from_a_listing(script: Script) -> None:
    info = script.dir / "mountinfo"
    info.write_text(
        "30 1 0:26 / /run rw - tmpfs tmpfs rw\n"
        "31 1 0:25 /systemd/inaccessible/dir /home ro - tmpfs tmpfs rw\n"
        "32 1 8:1 /root /root rw - ext4 /dev/sda1 rw\n"
    )
    said = f"for p in /home /root /data; do if masked_in {info} $p; then echo yes; else echo no; fi; done"
    assert script.loaded(said).split() == ["yes", "no", "no"]
    info.write_text(info.read_text() + "33 31 8:1 /home /home rw - ext4 /dev/sda1 rw\n")
    assert script.loaded(said).split()[0] == "no", "something is mounted over the mask"


def test_a_filesystem_nobody_named_is_found(script: Script) -> None:
    mounts = script.dir / "mounts"
    mounts.write_text(
        "/ ext4\n/boot/efi vfat\n/data ext4\n/data/x nfs\n/database ext4\n/snap/a squashfs\n/vault ext4\n"
        "/var/lib/embry0-verify ext4\n/run/user/1/doc fuse.portal\n"
    )
    said = script.loaded(f"unmasked_mounts {mounts}", VERIFY_MASKED_PATHS="/data")
    assert said.split() == ["/database", "/vault"]


def test_a_socket_nobody_named_is_found(script: Script) -> None:
    sockets = (
        "/run/user/990/bus\n/run/systemd/notify\n/run/vpn.sock\n@/tmp/.X11-unix/X0\n/run/user/9901/bus\n/opt/x.sock\n"
    )
    said = script.loaded(f"printf '{sockets}' | unexpected_sockets 990", VERIFY_ALLOWED_SOCKETS="/opt/x.sock")
    assert said.split() == ["/run/vpn.sock", "@/tmp/.X11-unix/X0", "/run/user/9901/bus"]


def test_the_listing_finds_a_path_and_an_abstract_socket(script: Script, tmp_path: Path) -> None:
    """The probe's own command, as this test's user: what it cannot find the check would pass."""
    short = Path(tempfile.mkdtemp(prefix="e0s", dir="/tmp"))
    name = f"\0embry0-test-{os.getpid()}"
    try:
        stream, datagram = socket.SOCK_STREAM, socket.SOCK_DGRAM
        with (
            socket.socket(socket.AF_UNIX, stream) as path,
            socket.socket(socket.AF_UNIX, stream) as abstract,
            socket.socket(socket.AF_UNIX, datagram) as messages,
        ):
            path.bind(str(short / "s"))
            path.listen()
            abstract.bind(name)
            abstract.listen()
            messages.bind(name + "-datagram")
            # find is kept to the test's directory: the whole filesystem of a developer's host takes minutes.
            said = script.loaded(f'bash -c "${{SOCKETS/find \\//find {short}}}" /nowhere')
    finally:
        shutil.rmtree(short)
    lines = said.splitlines()
    assert {f"{short}/s", "@" + name[1:], "@" + name[1:] + "-datagram"} <= set(lines) and lines[
        -1
    ] == "embry0: that is all"


def test_a_check_that_lists_no_socket_at_all_fails(script: Script) -> None:
    script.stub("systemd-run", 'echo "embry0: that is all"')
    said = script.loaded("check_sockets 990 990; echo failed=$checks_failed")
    assert "failed=1" in said and "its own daemon's was not among them" in said


def test_an_installed_file_that_is_not_what_the_settings_say_fails_the_check(script: Script) -> None:
    script.settings()
    script.loaded(
        'files 990 | while read -r mode path writer; do mkdir -p "$(dirname "$path")"; $writer >"$path"; chmod $mode "$path"; done'
    )
    script.stub(
        "stat", '[ "$2" = "%U %a" ] && { echo root "$(/usr/bin/stat -c %a "$3")"; exit; }; exec /usr/bin/stat "$@"'
    )
    script.stub("command", "")
    check = "check_files 990 | grep verify.conf || true"
    assert "FAILED" not in script.loaded(check)
    dropin = script.dir / "etc/systemd/system/user@990.service.d/50-embry0-verify.conf"
    dropin.write_text(dropin.read_text().replace("InaccessiblePaths=-/home\n", ""))
    assert f"FAILED: {dropin}" in script.loaded(check), "a mask that was taken out passes"
    conf = script.dir / "etc/embry0/verify.conf"
    conf.chmod(0o666)
    assert f"FAILED: {conf} is root 666" in script.loaded(check), "anyone may change it"


def test_the_check_goes_by_what_is_installed_and_starts_nothing_in_the_host_s_view() -> None:
    script = PROVISION.read_text()
    assert script.index('unset "${!DEFAULTS[@]}"') < script.index('load_settings "${drops[@]}"')
    check = (ROOTLESS / "verify-check.sh").read_text()
    assert re.findall(r"setpriv --reuid=(\S+)", check) == ["65534"], "the account's processes go through probe_as"
    everything = "".join(path.read_text() for path in ROOTLESS.glob("*verify*.sh"))
    assert "runuser" not in everything and "--machine=" not in everything
    assert "docker rm -f embry0-check-port" in check[check.index("check_ended()") :].split("}")[0]


# ---- the scripts --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", sorted(ROOTLESS.glob("*.sh")), ids=lambda p: p.name)
def test_the_scripts_parse(path: Path) -> None:
    done = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("size", ["8.5G", "", "G", "8GB", "-1G"])
def test_a_size_that_is_none_stops_the_sandbox_script_too(size: str) -> None:
    body = f"set -e; PROG=t; . {ROOTLESS}/lib.sh; parse_size bytes '{size}'; echo $((bytes + 1))"
    assert subprocess.run(["bash", "-c", body], capture_output=True, text=True).stdout == ""
    assert "to_bytes" not in "".join(path.read_text() for path in ROOTLESS.glob("*.sh"))


def test_taking_the_daemon_down_removes_every_file_that_set_it_up() -> None:
    script = PROVISION.read_text()
    remove = script[script.index("\nremove() {") : script.index("\nprovision() {")]
    assert 'done < <(files "$uid")' in remove
    for also in (
        "default.target.wants",
        "/etc/fstab",
        ".deny",
        "--remove",
        "userdel",
        "VERIFY_DATA_IMAGE",
        "IMAGES_DIR",
    ):
        assert also in remove, also
    assert remove.index("stop_account") < remove.index("verify-egress.sh"), "the rules outlive the account's processes"
