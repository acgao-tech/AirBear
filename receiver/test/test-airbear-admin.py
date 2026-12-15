#!/usr/bin/env python3
#
# Checks managing a receiver from the app without dongles or root: airbear-admin, airbear apply, the bridge's SEND and
# the dongle parts of airbear_receiver.py, on a Mac as well as a Pi, with the standard library only.
#
#   python3 -I test/test-airbear-admin.py
#
# The protocol end to end against a real airbear-admin with simulated hardware (the scenarios in test/admin-scenarios/,
# which the app's tests use too): hello, the state, claiming, the admin code and its limits, assigning and swapping
# dongles, pinned roles, settings, listening with its progress and cancelling it, serial numbers with and without a
# replug, restarting and shutting down, and what's refused; accept() failing and a request nested too deep, in this
# process. airbear apply's checks, with a temporary airbear.conf and a stand-in systemctl. The bridge's SEND, through
# to a real airbear-admin, and a stream's reader that fails; its streams held back while its main loop hasn't got to
# them (8 KB each, the service's socket filling, the others going on, a stream closed while it waits, a request the
# service can't take), four voice streams a phone, and its main() ending on SIGTERM and SIGINT with its streams closed
# and its status file removed. The suggestions from listening, with the counts atc-pi2
# gave on 23 October 2026; the reasons for each dongle's role, a spare that stays idle, USB paths in librtlsdr's
# order, the serial number moves, and the package's files. Nothing is written to a dongle.
#
import collections
import errno
import json
import os
import queue
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # (python3 -I leaves the test's directory off the path)
import receiver_testing  # noqa: E402
from receiver_testing import (HERE, LIB, RECEIVER, Apply, changelog_version, check, equal, failing_accept,  # noqa: E402
                              fake_sysfs, finish, load, nested_too_deep, output_of, receiver, start_process,
                              stop_process, wait_until)

SCENARIOS = os.path.join(HERE, "admin-scenarios")
ADMIN = os.path.join(LIB, "airbear-admin")

admin = load(ADMIN)


D = receiver.Dongle
PI = [D(0, "Realtek, RTL2838UHIDIR", "RTLADSB1"), D(1, "Realtek, RTL2838UHIDIR", "RTLAPRS1")]
# what atc-pi2's dongles heard on 23 October 2026
PI_HEARD = {"RTLAPRS1": {"adsb": 397, "uat": 0, "vdl2": 0, "acars": 0, "ais": 0, "aprs": 2},
            "RTLADSB1": {"adsb": 18, "uat": 0, "vdl2": 0, "acars": 0, "ais": 0, "aprs": 0}}


class Simulator:
    """A real airbear-admin, simulating a scenario's hardware, in a process of its own, on a port picked for it (and
    on another, from the scenario again, should that one be taken before it has it: start_process)."""

    def __init__(self, scenario, listen_seconds=0.6):
        self.dir = tempfile.mkdtemp(prefix="admin-")
        self.state_dir = os.path.join(self.dir, "state")
        self.log = os.path.join(self.dir, "out.txt")

        def command(ports):
            shutil.rmtree(self.state_dir, ignore_errors=True)  # (each try from the scenario as it is)
            return [sys.executable, "-I", ADMIN, "--simulate", os.path.join(SCENARIOS, scenario), "--port",
                    str(ports[0]), "--state-dir", self.state_dir, "--listen-seconds", str(listen_seconds)]

        try:
            self.process, (self.port,) = start_process(command, 1, self.log, greets=True, what="airbear-admin")
        except RuntimeError:
            shutil.rmtree(self.dir, ignore_errors=True)
            raise

    def connect(self):
        return Connection(self.port)

    def file(self, name):
        return receiver.read_json(os.path.join(self.state_dir, name))

    def stop(self) -> str:
        stop_process(self.process, timeout=5)
        out = output_of(self.log)
        shutil.rmtree(self.dir, ignore_errors=True)
        return out


class Connection:
    """A client of the protocol, as the app is: requests with ids, and the events kept as they come."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=15)
        self.stream = self.sock.makefile("rb")
        self.events = []
        self.next_id = 1
        self.hello = self.read()
        self.state = self.wait_event("state")["state"]

    def read(self):
        line = self.stream.readline()
        if not line:
            raise EOFError("closed")
        return json.loads(line)

    def send_line(self, data: bytes):
        self.sock.sendall(data)

    def request(self, op, **args):
        rid = self.next_id
        self.next_id += 1
        self.send_line((json.dumps({"id": rid, "op": op, **args}) + "\n").encode())
        return self.reply(rid)

    def reply(self, rid):
        while True:
            message = self.read()
            if "event" in message:
                self.keep(message)
            elif message.get("id") == rid:
                return message

    def keep(self, message):
        self.events.append(message)
        if message["event"] == "state":
            self.state = message["state"]

    def wait_event(self, kind, matching=lambda m: True, timeout=10):
        for message in self.events:
            if message.get("event") == kind and matching(message):
                self.events.remove(message)
                return message
        self.sock.settimeout(timeout)
        try:
            while True:
                message = self.read()
                if message.get("event") == kind and matching(message):
                    if kind == "state":
                        self.state = message["state"]
                    return message
                if "event" in message:
                    self.keep(message)
        finally:
            self.sock.settimeout(15)

    def wait_state(self, condition, timeout=10):
        """The state once `condition` holds of it (it may already)."""
        if condition(self.state):
            return self.state
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                state = self.wait_event("state", timeout=max(0.1, deadline - time.time()))["state"]
            except (socket.timeout, TimeoutError):
                break
            if condition(state):
                return state
        return None

    def closed(self, timeout=5):
        self.sock.settimeout(timeout)
        try:
            while True:
                if not self.stream.readline():
                    return True
        except (socket.timeout, TimeoutError, OSError):
            return False

    def close(self):
        self.sock.close()


def role_of(state, key):
    return next((d["role"] for d in state["dongles"] if d["key"] == key), "gone")


def role_item(state, role):
    return next(r for r in state["roles"] if r["role"] == role)


# MARK: - Suggestions from listening

def test_suggestions():
    suggested, verdicts = receiver.suggest_roles(PI_HEARD)
    equal(suggested, {"RTLAPRS1": "adsb", "RTLADSB1": "none"},
          "atc-pi2: ADS-B to the dongle that hears aircraft, and the one that hears next to nothing a spare")
    equal(verdicts, {"RTLAPRS1": "hears aircraft at 1090 MHz and APRS at 144 MHz", "RTLADSB1": "hears next to nothing"},
          "and what each hears, as the plan has it (18 messages beside 397 are next to nothing)")

    # Atlanta: 1090 MHz, 2 m, and two airband antennas that both hear VDL2 and ACARS
    atl = {"A": {"adsb": 900, "uat": 30, "aprs": 0}, "B": {"adsb": 2, "aprs": 9}, "C": {"vdl2": 40, "acars": 20},
           "D": {"vdl2": 31, "acars": 25}}
    suggested, verdicts = receiver.suggest_roles(atl)
    equal(suggested, {"A": "adsb", "B": "aprs", "C": "vdl2", "D": "acars"},
          "two airband antennas: VDL2 the one that hears it best, ACARS the other, as detect_roles does")
    equal(verdicts["A"], "hears aircraft at 1090 MHz and UAT at 978 MHz", "UAT heard on the ADS-B antenna, which won ADS-B")

    suggested, _ = receiver.suggest_roles({"A": {"adsb": 40, "aprs": 3}, "B": {"adsb": 25, "aprs": 2}})
    equal(suggested, {}, "nobody clearly wins (less than four times the next): no suggestion, and neither is a spare")
    suggested, _ = receiver.suggest_roles({"A": {"adsb": 9}, "B": {"adsb": 0}})
    equal(suggested, {"A": "none", "B": "none"}, "below ADS-B's threshold of 10: nothing to suggest")
    suggested, _ = receiver.suggest_roles({"A": {"ais": 6, "aprs": 0}, "B": {"ais": 1, "aprs": 4}})
    equal(suggested, {"B": "aprs", "A": "ais"}, "in ROLES' order, APRS before AIS")
    suggested, verdicts = receiver.suggest_roles({"A": {"adsb": -1, "aprs": -1}, "B": {"adsb": 0, "aprs": 0}},
                                                 current={"B": "sonde"})
    equal((suggested, verdicts["A"]), ({"B": "sonde"}, "couldn't be opened"),
          "a dongle that couldn't be opened gets no suggestion; the sonde dongle keeps its job, since sondes aren't "
          "listened for")
    check("sondes aren't listened for" in verdicts["B"], verdicts["B"])
    equal([band for band, _ in receiver.LISTEN_BANDS], ["adsb", "uat", "vdl2", "acars", "ais", "aprs"], "the bands")
    equal(sum(seconds for _, seconds in receiver.LISTEN_BANDS), 140, "about 2 1/3 minutes in all")


# MARK: - Roles and their reasons

def test_reasons():
    config = dict(receiver.DEFAULTS)
    explained = receiver.explain_roles(config, PI, {"roles": {"RTLAPRS1": "adsb", "RTLADSB1": "aprs"}, "how": "detected"})
    equal(explained, {"RTLADSB1": ("aprs", "detected"), "RTLAPRS1": ("adsb", "detected")}, "atc-pi2: detected")

    four = [D(0, "x", "RTL1090"), D(1, "x", "APRS2M"), D(2, "x", "SPARE"), D(3, "x", "OTHER")]
    explained = receiver.explain_roles(dict(config, ADSB_DONGLE="RTL1090"), four,
                                       {"roles": {"SPARE": "ais", "OTHER": "none"}, "how": "chosen"})
    equal(explained, {"RTL1090": ("adsb", "conf"), "APRS2M": ("aprs", "serial"), "SPARE": ("ais", "chosen"),
                      "OTHER": ("none", "none")}, "conf, serial, chosen, and a spare")
    explained = receiver.explain_roles(config, four[:3], {"roles": {"RTL1090": "adsb"}, "how": "chosen",
                                                          "hows": {"RTL1090": "kept"}})
    equal(explained["SPARE"], ("ais", "leftover"), "the one dongle left over")
    equal(explained["RTL1090"], ("adsb", "kept"), "each dongle's own reason, from hows")
    explained = receiver.explain_roles(config, [D(0, "x", "00000001"), D(1, "x", "00000001"), D(2, "x", "00000001")], {})
    equal(set(explained.values()), {(None, None)}, "three unexplained twins: no role yet, until detection")

    # a remembered "none" keeps a dongle idle: before 1.8.0 a dongle setup left as "nothing" was the one left over
    two = [D(0, "x", "00000001"), D(1, "x", "00000002")]
    assigned, needs = receiver.assign_roles(config, two, remembered={"00000001": "adsb", "00000002": "none"})
    equal((assigned["adsb"].serial, assigned["aprs"], needs), ("00000001", None, False),
          "the spare stays idle; APRS waits")
    assigned, _ = receiver.assign_roles(config, two, remembered={"00000001": "adsb"})
    equal(assigned["aprs"].serial, "00000002", "without it, the one left over goes to APRS, as before")
    assigned, needs = receiver.assign_roles(config, [D(0, "x", "A"), D(1, "x", "B"), D(2, "x", "C")],
                                            remembered={"C": "none"})
    check(needs, "two unexplained dongles still need working out, the spare left aside")

    saved = (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.ask, receiver.detect_roles, receiver.read_config,
             receiver.write_config_values)
    import builtins
    saved_print = builtins.print
    with tempfile.TemporaryDirectory() as state:
        try:
            receiver.STATE_DIR = state
            receiver.ROLES_PATH = os.path.join(state, "dongles.json")
            answers = ["1", str(len(receiver.ROLE_MENU) + 1)]  # ADS-B, and "nothing"
            receiver.ask = lambda question, default="": answers.pop(0)
            receiver.detect_roles = lambda dongles, progress=None, everything=False: None
            receiver.read_config = lambda path=None: dict(receiver.DEFAULTS)
            builtins.print = lambda *a, **k: None
            receiver.choose_roles(two)
            roles_file = receiver.read_json(receiver.ROLES_PATH)
            equal(roles_file["roles"], {"00000001": "adsb", "00000002": "none"}, "setup remembers \"nothing\" as a spare")
            equal(roles_file["hows"], {"00000001": "chosen", "00000002": "none"}, "with the reasons")
            assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS), two)
            equal(assigned["aprs"], None, "so the spare isn't taken by APRS")

            # detection elsewhere doesn't take the spare, and leaves it remembered
            receiver.remember_roles({"00000002": "aprs"}, "detected")
            equal(receiver.read_json(receiver.ROLES_PATH)["roles"], {"00000001": "adsb", "00000002": "aprs"},
                  "a role decided for a dongle replaces its own entry")
            receiver.remember_roles({"A": "none", "B": "none"}, "chosen", replace=True)
            receiver.remember_roles({"C": "none"}, "chosen")
            equal(receiver.read_json(receiver.ROLES_PATH)["roles"], {"A": "none", "B": "none", "C": "none"},
                  "any number of spares")
        finally:
            (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.ask, receiver.detect_roles, receiver.read_config,
             receiver.write_config_values) = saved
            builtins.print = saved_print


# MARK: - USB and serial numbers

def test_listening():
    """The real listeners' parts that don't need a dongle: readsb's count, a second try for a dongle that couldn't be
    opened, and each dongle's frequency correction."""
    D = receiver.Dongle
    pi = [D(0, "Realtek, RTL2838UHIDIR", "RTLADSB1"), D(1, "Realtek, RTL2838UHIDIR", "RTLAPRS1")]
    saved = {name: getattr(receiver, name) for name in ("READSB", "RUN_DIR", "CORRECTIONS_PATH", "count_uat_messages",
                                                         "count_aprs_packets", "log")}
    receiver.log = lambda message: None
    with tempfile.TemporaryDirectory() as tmp:
        # readsb as listening on atc-pi2 found it: stats.json's ten-second buckets said 85 while the feed took 695
        readsb = os.path.join(tmp, "readsb")
        with open(readsb, "w") as f:
            f.write('#!/bin/sh\nwhile [ "$1" != "--write-json" ]; do shift; done\n'
                    'printf \'{"messages": 695, "aircraft": [{}, {}]}\' > "$2/aircraft.json"\n'
                    'printf \'{"total": {"messages_valid": 85}}\' > "$2/stats.json"\nexec sleep 30\n')
        os.chmod(readsb, 0o755)
        # (and timeout as coreutils' behaves, which a Mac doesn't have)
        with open(os.path.join(tmp, "timeout"), "w") as f:
            f.write('#!/bin/sh\nseconds=$1; shift\n"$@" &\npid=$!\nsleep "$seconds"\nkill "$pid"\nwait "$pid"\nexit 124\n')
        os.chmod(os.path.join(tmp, "timeout"), 0o755)
        path = os.environ["PATH"]
        os.environ["PATH"] = f"{tmp}:{path}"
        receiver.READSB, receiver.RUN_DIR = readsb, tmp
        equal(receiver.count_adsb_messages(pi[1], pi, seconds=1), 695, "ADS-B: readsb's running total, not its buckets")
        os.environ["PATH"] = path

        # UAT on two dongles at once: the first couldn't open its dongle, and gets a second try once the other's done
        tries, reports = [], []

        def uat(d, dongles, seconds):
            tries.append(d.serial)
            return -1 if tries.count(d.serial) == 1 and d.index == 0 else 7

        receiver.count_uat_messages = uat
        counts = receiver.listen_on("uat", pi, pi, 1, dict(receiver.DEFAULTS), lambda k, c: reports.append((k, c)))
        equal(counts, {"RTLADSB1": 7, "RTLAPRS1": 7}, "a dongle that couldn't be opened is tried again")
        equal(sorted(reports), [("RTLADSB1", 7), ("RTLAPRS1", 7)], "and reported once, with its second count")
        cancelled = threading.Event()
        cancelled.set()
        tries.clear()
        counts = receiver.listen_on("uat", pi, pi, 1, dict(receiver.DEFAULTS), None, cancelled)
        equal((counts["RTLADSB1"], tries.count("RTLADSB1")), (-1, 1), "but not when listening was cancelled")

        # APRS with each dongle's correction: RTLADSB1, 59 ppm off, hears nothing without it
        receiver.CORRECTIONS_PATH = os.path.join(tmp, "corrections.json")
        receiver.remember_correction("RTLADSB1", 59, now=1000)
        given = {}

        def aprs(d, dongles, seconds, frequency, ppm):
            given[d.serial] = (frequency, ppm)
            return 4

        receiver.count_aprs_packets = aprs
        receiver.listen_on("aprs", pi, pi, 1, dict(receiver.DEFAULTS))
        equal(given, {"RTLADSB1": ("144.39M", 59), "RTLAPRS1": ("144.39M", 0)},
              "APRS listened for with each dongle's frequency correction (none for one not yet measured)")
    for name, value in saved.items():
        setattr(receiver, name, value)


def test_usb():
    with tempfile.TemporaryDirectory() as root:
        # atc-pi2 as sysfs had it on 23 October: rtl_test calls 3-1's dongle 0 and 1-1's dongle 1
        bus = fake_sysfs(root, [
            ("1-1", "0bda", "2838", "RTLAPRS1", "1", "2", "axi/1000120000.pcie/1f00200000.usb/xhci-hcd.0/usb1/1-1"),
            ("3-1", "0bda", "2838", "RTLADSB1", "3", "2", "axi/1000120000.pcie/1f00300000.usb/xhci-hcd.1/usb3/3-1"),
            ("3-2", "067b", "23a3", "A7BN0000000", "3", "3", "axi/1000120000.pcie/1f00300000.usb/xhci-hcd.1/usb3/3-2"),
        ])
        usb = receiver.usb_dongles(bus)
        equal([u["port"] for u in usb], ["3-1", "1-1"], "librtlsdr's order: the sysfs paths' reversed; the GPS left out")
        equal(receiver.usb_path(PI[0], PI, usb), {"port": "3-1", "node": "/dev/bus/usb/003/002"}, "RTLADSB1, by serial")
        equal(receiver.usb_path(PI[1], PI, usb)["port"], "1-1", "RTLAPRS1")

    with tempfile.TemporaryDirectory() as root:
        bus = fake_sysfs(root, [(f"1-1.{n}", "0bda", "2838", "00000001", "1", str(n + 3), f"usb1/1-1/1-1.{n}")
                                for n in (1, 2, 3)])
        twins = [D(n, "x", "00000001") for n in range(3)]
        usb = receiver.usb_dongles(bus)
        equal([receiver.usb_path(d, twins, usb)["port"] for d in twins], ["1-1.3", "1-1.2", "1-1.1"],
              "dongles that share a serial, by librtlsdr's order")
        equal(receiver.usb_path(twins[0], twins + [D(3, "x", "00000001")], usb), None,
              "and none when sysfs and librtlsdr don't list the same dongles")
    equal(receiver.usb_path(PI[0], PI, []), None, "not on USB (here, a Mac)")
    check(not receiver.reset_usb("/nonexistent/bus/usb/001/002"), "no device node, no reset")


def test_serial_moves():
    twins = [D(0, "x", "00000001"), D(1, "x", "00000001")]
    equal(receiver.serial_moves({1: "AIRBEAR1"}, twins), {"#0": "00000001", "#1": "AIRBEAR1"},
          "renaming one twin changes the other's key too, to its now unique serial")
    equal(receiver.serial_moves({0: "AIRBEAR1", 1: "AIRBEAR2"}, twins), {"#0": "AIRBEAR1", "#1": "AIRBEAR2"}, "both")
    equal(receiver.serial_moves({1: "SONDE1"}, PI), {"RTLAPRS1": "SONDE1"}, "a serial of its own")

    saved = (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.write_serial, receiver.usb_dongles, receiver.reset_usb,
             receiver.list_dongles, receiver.time.sleep)
    with tempfile.TemporaryDirectory() as state:
        try:
            receiver.STATE_DIR = state
            receiver.ROLES_PATH = os.path.join(state, "dongles.json")
            written, resets = [], []
            listed = [list(twins)]
            receiver.write_serial = lambda d, serial: written.append((d.index, serial)) or None
            receiver.usb_dongles = lambda root=None: [{"port": "1-1.2", "serial": "00000001", "bus": "1", "device": "4",
                                                       "path": "b"},
                                                      {"port": "1-1.1", "serial": "00000001", "bus": "1", "device": "3",
                                                       "path": "a"}]
            receiver.reset_usb = lambda node: resets.append(node) or True
            receiver.list_dongles = lambda: listed[0]
            receiver.time.sleep = lambda seconds: listed.__setitem__(0, [D(0, "x", "AIRBEAR1"), D(1, "x", "AIRBEAR2")])

            receiver.remember_roles({"#0": "adsb", "#1": "aprs"}, "chosen", replace=True)
            replug, problems = receiver.write_serials({0: "AIRBEAR1", 1: "AIRBEAR2"}, twins, wait_seconds=5)
            equal((replug, problems), (False, []), "both reset and came back with their new serials")
            equal(written, [(0, "AIRBEAR1"), (1, "AIRBEAR2")], "rtl_eeprom for each, by index")
            equal(resets, ["/dev/bus/usb/001/004", "/dev/bus/usb/001/003"], "each one's own USB device reset")
            roles_file = receiver.read_json(receiver.ROLES_PATH)
            equal(roles_file["roles"], {"AIRBEAR1": "adsb", "AIRBEAR2": "aprs"}, "the roles moved to the new serials")
            check("renamed" not in roles_file, "nothing waiting to be replugged")

            # a reset that doesn't take: the old keys keep their roles until the dongles are replugged
            listed[0] = list(twins)
            receiver.time.sleep = lambda seconds: None
            receiver.remember_roles({"#0": "adsb", "#1": "aprs"}, "chosen", replace=True)
            receiver.reset_usb = lambda node: False
            replug, _ = receiver.write_serials({0: "AIRBEAR1", 1: "AIRBEAR2"}, twins, wait_seconds=0)
            check(replug, "a dongle that couldn't be reset has to be replugged")
            roles_file = receiver.read_json(receiver.ROLES_PATH)
            equal(roles_file["renamed"], {"#0": "AIRBEAR1", "#1": "AIRBEAR2"}, "remembered as renamed")
            assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS), twins)
            equal((assigned["adsb"].index, assigned["aprs"].index), (0, 1), "and they keep their roles meanwhile")
            assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS), [D(0, "x", "AIRBEAR2"), D(1, "x", "AIRBEAR1")])
            equal((assigned["adsb"].serial, assigned["aprs"].serial), ("AIRBEAR1", "AIRBEAR2"),
                  "and after the replug, by their new serials, whatever the USB order")

            receiver.reset_usb = lambda node: True
            receiver.write_serial = lambda d, serial: "Error writing eeprom" if d.index == 1 else None
            receiver.remember_roles({"#0": "adsb", "#1": "aprs"}, "chosen", replace=True)
            listed[0] = [D(0, "x", "AIRBEAR1"), D(1, "x", "00000001")]
            replug, problems = receiver.write_serials({0: "AIRBEAR1", 1: "AIRBEAR2"}, twins, wait_seconds=1)
            equal(problems, ["dongle 1: Error writing eeprom"], "what rtl_eeprom said when it failed")
            equal(receiver.read_json(receiver.ROLES_PATH)["roles"], {"AIRBEAR1": "adsb", "00000001": "aprs"},
                  "the one written moves, and its twin's serial is its own now")
        finally:
            (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.write_serial, receiver.usb_dongles, receiver.reset_usb,
             receiver.list_dongles, receiver.time.sleep) = saved


# MARK: - airbear apply

def test_apply():
    with Apply() as apply:
        run, calls = apply.run, apply.calls
        conf, request_path, result_path = apply.conf, apply.request_path, apply.result_path
        code, result = run({"seq": 7, "config": {"APRS_FREQUENCY": "144.8M", "LATITUDE": "33.6407",
                                                 "ACARS_FREQUENCIES": "131.525 131.550 131.725"},
                            "stop": ["airbear-aprs"], "restart": ["airbear-adsb", "airbear-acars"]})
        equal((code, result), (0, {"seq": 7, "ok": True}), "a request that's all allowed")
        config = receiver.read_config(conf)
        equal((config["APRS_FREQUENCY"], config["LATITUDE"], config["ACARS_FREQUENCIES"]),
              ("144.8M", "33.6407", "131.525 131.550 131.725"), "airbear.conf set")
        with open(conf) as f:
            check("# The APRS frequency" in f.read(), "its comments kept")
        equal(calls(), ["stop airbear-aprs", "--no-block restart airbear-adsb airbear-acars"],
              "stop waits for the services; restart doesn't")
        equal(stat.S_IMODE(os.stat(result_path).st_mode), 0o644, "the result is readable by airbear-admin")

        code, result = run({"seq": 8, "config": {"ADSB_DONGLE": "auto", "APRS_DONGLE": "auto"},
                            "start": list(receiver.RADIO_UNITS)})
        equal(result, {"seq": 8, "ok": True}, "the dongle keys back to auto")
        equal(calls(), ["--no-block start " + " ".join(receiver.RADIO_UNITS)], "and the radio services started")

        refused = [
            ({"seq": 9, "config": {"BLUETOOTH_NAME": "x"}}, "a key the app can't set"),
            ({"seq": 9, "config": {"ALLOW_SHUTDOWN": "yes"}}, "nor ALLOW_SHUTDOWN, the Pi's own to set"),
            ({"seq": 9, "config": {"ADSB_DONGLE": "RTLADSB1"}}, "a dongle key set to anything but auto"),
            ({"seq": 9, "config": {"APRS_FREQUENCY": "144.39M; reboot"}}, "a value outside its pattern"),
            ({"seq": 9, "config": {"APRS_FREQUENCY": "144.39M\nALLOW_SHUTDOWN=yes"}}, "a line break"),
            ({"seq": 9, "config": {"LATITUDE": "95"}}, "a latitude past the pole"),
            ({"seq": 9, "config": {"VDL2_GAIN": "60"}}, "a gain the tuner hasn't"),
            ({"seq": 9, "config": {"ACARS_FREQUENCIES": "129.125 131.550"}}, "channels too far apart for a dongle"),
            ({"seq": 9, "config": {"APRS_FREQUENCY": 144}}, "a number, not text"),
            ({"seq": 9, "stop": ["ssh"]}, "a unit that isn't AirBear's"),
            ({"seq": 9, "restart": ["airbear-adsb; reboot"]}, "a unit name with more in it"),
            ({"seq": 9, "start": ["airbear-gps"]}, "AirBear's, but not a radio service"),
            ({"seq": 9, "restart": "airbear-adsb"}, "units not in a list"),
            ({"seq": 9, "power": "halt"}, "power that isn't reboot or poweroff"),
            ({"seq": 9, "shell": "rm -rf /"}, "anything else"),
            ({"seq": "9"}, "a seq that isn't a number"),
        ]
        for request, what in refused:
            code, result = run(request)
            check(code == 1 and result.get("ok") is False and result.get("error"), f"refused: {what}: {result}")
            equal(calls(), [], f"nothing run: {what}")
        equal(receiver.read_config(conf)["APRS_FREQUENCY"], "144.8M", "and airbear.conf as it was")

        code, result = run({"seq": 10, "config": {"APRS_FREQUENCY": "144.39M"}, "stop": ["ssh"]})
        equal((result["ok"], receiver.read_config(conf)["APRS_FREQUENCY"]), (False, "144.8M"),
              "a request with one bad part does nothing at all")

        code, result = run(None, raw="not json")
        equal((code, result["seq"]), (0, 10), "garbage is ignored")

        receiver.write_config_values({"ALLOW_SHUTDOWN": "no"}, conf)
        code, result = run({"seq": 11, "power": "poweroff"})
        check(not result["ok"] and "ALLOW_SHUTDOWN=no" in result["error"], f"power refused: {result}")
        equal(calls(), [], "and not powered off")
        receiver.write_config_values({"ALLOW_SHUTDOWN": "yes"}, conf)
        code, result = run({"seq": 12, "power": "reboot"})
        equal((result, calls()), ({"seq": 12, "ok": True}, ["--no-block reboot"]), "rebooting, answered first")

        # a request that's a link to some other file is never read
        secret = apply.path("secret.json")
        with open(secret, "w") as f:
            json.dump({"seq": 13, "config": {"APRS_FREQUENCY": "145.175M"}}, f)
        os.symlink(secret, request_path)
        receiver.apply(request_path, result_path, conf)
        equal(receiver.read_config(conf)["APRS_FREQUENCY"], "144.8M", "a link isn't followed")
        check(os.path.exists(secret) and not os.path.lexists(request_path), "the link is removed, not its file")

        # request_apply, with an airbear apply answering on another thread
        def answer():
            wait_until(lambda: os.path.exists(request_path), every=0.01)
            receiver.apply(request_path, result_path, conf)

        threading.Thread(target=answer).start()
        result = receiver.request_apply({"restart": ["airbear-aprs"]}, timeout=5, request_path=request_path,
                                        result_path=result_path)
        check(result["ok"] and result["seq"] > 12, f"request_apply gets its answer: {result}")
        equal(calls(), ["--no-block restart airbear-aprs"], "and it was done")
        result = receiver.request_apply({"restart": ["airbear-aprs"]}, timeout=0.3, request_path=request_path,
                                        result_path=result_path)
        check(not result["ok"] and "airbear-apply" in result["error"], f"no answer: {result}")


def test_apply_failure_recovery():
    request = {"seq": 20, "config": {"SPECTRUM_CENTER": "146.800M"},
               "stop": ["airbear-aprs"], "restart": ["airbear-spectrum"]}
    with Apply() as apply:
        failure = OSError(errno.EROFS, "Read-only file system", receiver.SPECTRUM_SETTINGS_PATH)
        with patch.object(receiver, "forget_spectrum_runtime", side_effect=failure):
            code, result = apply.run(request)
        equal((code, result["ok"]), (1, False), "a failed runtime reset is reported")
        check("Read-only file system" in result["error"], "the result retains the reset failure")
        equal(apply.calls(), ["stop airbear-aprs airbear-spectrum", "--no-block start airbear-spectrum"],
              "a failed reset resumes Spectrum but leaves the explicit stop-only radio stopped")

        with patch.object(receiver, "write_config_values", side_effect=OSError("configuration is read-only")):
            code, result = apply.run(request)
        equal((code, result["ok"], apply.calls()), (1, False, []),
              "a config failure before stopping radios does not start any radio")

    with Apply('if [ "$1" = stop ]; then echo "partial stop failed" >&2; exit 1; fi\n') as apply:
        code, result = apply.run(request)
        equal((code, result["ok"], result["error"]), (1, False, "partial stop failed"),
              "a partially failed stop retains its original error")
        equal(apply.calls(), ["stop airbear-aprs airbear-spectrum", "--no-block start airbear-spectrum"],
              "recovery also covers radios stopped before systemctl reported a failure")

    with Apply('if [ "$2" = restart ]; then echo "restart failed" >&2; exit 1; fi\n') as apply:
        with patch.object(receiver, "forget_spectrum_runtime"):
            code, result = apply.run(request)
        equal((code, result["ok"], result["error"]), (1, False, "restart failed"),
              "a failed restart is reported")
        equal(apply.calls(), ["stop airbear-aprs airbear-spectrum", "--no-block restart airbear-spectrum",
                              "--no-block start airbear-spectrum"], "a failed restart gets a recovery start")

    with Apply('if [ "$2" = start ] && [ "$3" = airbear-dmr ]; then\n'
               '    echo "DMR recovery failed" >&2; exit 1\nfi\n') as apply:
        both = {"seq": 21, "config": {"DMR_GAIN": "auto", "SPECTRUM_CENTER": "146.800M"},
                "restart": ["airbear-dmr", "airbear-spectrum"]}
        with patch.object(receiver, "forget_dmr_gains"), \
                patch.object(receiver, "forget_spectrum_runtime", side_effect=failure):
            code, result = apply.run(both)
        equal((code, result["ok"]), (1, False), "a recovery failure does not hide the apply failure")
        check("Read-only file system" in result["error"] and "DMR recovery failed" in result["error"],
              "the result includes the apply failure and the recovery failure")
        equal(apply.calls(), ["stop airbear-dmr airbear-spectrum", "--no-block start airbear-dmr",
                              "--no-block start airbear-spectrum"],
              "one failed recovery does not prevent the other radio from starting")


# MARK: - The admin code

def test_codes():
    codes = {receiver.new_admin_code() for _ in range(200)}
    equal(len(codes), 200, "codes are random")
    check(all(re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}", c) for c in codes),
          "eight characters of Crockford's base 32, shown as K7QF-M2XD")
    equal(receiver.normal_code(" k7qf-m2xd "), "K7QFM2XD", "typed in lower case, with the dash and spaces")
    equal(receiver.normal_code("O1IL"), "0111", "O, I and L read as 0, 1 and 1")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "admin.json")
        equal(receiver.admin_identity(path, create=False), None, "none yet")
        identity = receiver.admin_identity(path)
        check(re.fullmatch(r"[0-9a-f-]{36}", identity["id"]) and identity["claimed"] is False, f"made: {identity}")
        equal(stat.S_IMODE(os.stat(path).st_mode), 0o600, "admin.json is airbear's alone")
        equal(receiver.admin_identity(path), identity, "and kept")


def test_status_line():
    saved = (receiver.list_dongles, receiver.service_state, receiver.client_count, receiver.read_json,
             receiver.read_config, receiver.addresses)
    files = {receiver.ROLES_PATH: {"roles": {"RTLAPRS1": "adsb", "RTLADSB1": "aprs"}, "how": "detected"}}
    try:
        receiver.list_dongles = lambda: PI
        receiver.service_state = lambda unit: "active"
        receiver.client_count = lambda port: 2 if port == receiver.ADMIN_PORT else 0
        receiver.read_json = lambda path: files.get(path)
        receiver.read_config = lambda path=None: dict(receiver.DEFAULTS)
        receiver.addresses = lambda: []
        line = next(line for line in receiver.status_lines() if " Admin " in line)
        equal(line, "  ● Admin      active      port 30100, 2 clients  not claimed yet: the first app to manage this "
                    "receiver claims it", "the Admin line, not claimed")
        files[receiver.ADMIN_STATUS_PATH] = {"claimed": True, "claimedBy": "Owner's iPhone"}
        line = next(line for line in receiver.status_lines() if " Admin " in line)
        check(line.endswith("claimed by Owner's iPhone (sudo airbear code shows the code)"), line)
        history = next(line for line in receiver.status_lines() if " History " in line)
        equal(history, "  ● History    active      port 30200  recording", "the History line, recording")
        files[receiver.HISTORY_STATUS_PATH] = {"state": "paused"}
        history = next(line for line in receiver.status_lines() if " History " in line)
        check(history.endswith("recording is off; the last six hours are kept"), history)
        files[receiver.HISTORY_STATUS_PATH] = {"sightings": 12, "reports": 34}
        history = next(line for line in receiver.status_lines() if " History " in line)
        check(history.endswith("recording, 12 sightings, 34 reports"), history)
        files[receiver.ROLES_PATH] = {"roles": {"RTLAPRS1": "adsb", "RTLADSB1": "none"}, "how": "chosen",
                                      "hows": {"RTLAPRS1": "chosen", "RTLADSB1": "none"}}
        aprs = next(line for line in receiver.status_lines() if " APRS " in line)
        check(aprs.endswith("waiting for a dongle"), f"a spare isn't taken by APRS: {aprs}")
    finally:
        (receiver.list_dongles, receiver.service_state, receiver.client_count, receiver.read_json,
         receiver.read_config, receiver.addresses) = saved


# MARK: - The protocol, against airbear-admin --simulate

def problems_of(state):
    return {p["code"]: p["dongles"] for p in state["problems"]}


def test_atc_pi2():
    sim = Simulator("atc-pi2.json")
    try:
        app = sim.connect()
        version = ".".join(map(str, changelog_version()))
        equal(app.hello, {"event": "hello", "protocol": 1, "receiver": {"id": "6f1c2a4e-5b7d-4e0a-9c3b-0d2e8f7a1b23",
                                                                       "name": "atc-pi2", "version": version},
                          "claimed": False}, "hello")
        state = app.state
        equal(state["authorized"], False, "not authorized yet")
        equal([(d["key"], d["index"], d["serial"], d["name"], d["usb"], d["role"], d["how"]) for d in state["dongles"]],
              [("RTLADSB1", 0, "RTLADSB1", "Realtek RTL2838UHIDIR", "3-1", "aprs", "detected"),
               ("RTLAPRS1", 1, "RTLAPRS1", "Realtek RTL2838UHIDIR", "1-1", "adsb", "detected")], "the dongles")
        aprs = role_item(state, "aprs")
        equal((aprs["title"], aprs["job"], aprs["band"], aprs["feeds"], aprs["dongle"], aprs["pinned"], aprs["service"],
               aprs["clients"], aprs["detail"]),
              ("APRS", "APRS stations", "144.390 MHz", {"aprs": 8001}, "RTLADSB1", None, "active", 1,
               "on 144.390 MHz, nothing heard in 6 days"), "APRS on the dongle that hears nothing")
        equal((aprs["heard"]["hour"], aprs["heard"]["last"]), (0, None), "and the numbers behind it")
        check(abs(time.time() - 6 * 86400 - aprs["heard"]["started"]) < 60, "started six days ago")
        equal(role_item(state, "adsb")["feeds"], {"adsb": 30047, "sbs": 30003}, "ADS-B's two feeds")
        equal(role_item(state, "uat")["detail"], "waiting for a dongle", "UAT waits")
        equal([r["role"] for r in state["roles"]], list(receiver.ROLES), "every role, in order")
        equal(problems_of(state), {"not-set-up": ["RTLADSB1", "RTLAPRS1"]}, "listening chose, not the person")
        equal(state["location"], {"latitude": 33.6407, "longitude": -84.4277, "from": "gps"}, "the GPS's location")
        equal((state["allowShutdown"], state["busy"], state["lastListen"]), (True, None, None), "and the rest")
        equal(state["settings"]["APRS_FREQUENCY"], "144.39M", "the settings")
        equal(state["choices"]["aprs"][0], ["North America", "144.39M"], "the choices for them")
        equal(state["receiver"]["addresses"], ["192.168.1.20"], "its addresses")

        equal(app.request("state")["state"]["dongles"], state["dongles"], "state on request, without the code")
        reply = app.request("assign", dongles={"RTLAPRS1": "aprs", "RTLADSB1": "adsb"})
        equal((reply["ok"], reply["error"]), (False, "unauthorized"), "changing anything needs the code")
        equal(app.request("bogus")["error"], "unknown-op", "an op it doesn't know")
        app.send_line(b"this isn't json\n")
        equal(app.reply(None)["error"], "invalid", "a line that isn't JSON")

        reply = app.request("claim", device="Owner's iPhone")
        equal(reply, {"id": reply["id"], "ok": True, "code": "K7QF-M2XD"}, "the first app claims it and is given the code")
        check(app.wait_state(lambda s: s["authorized"]) is not None, "and is authorized")
        other = sim.connect()
        equal(other.hello["claimed"], True, "the next sees it's claimed")
        equal(other.request("claim", device="iPad")["error"], "claimed", "and can't claim it")
        started = time.time()
        equal(other.request("auth", code="K7QF-M2XE")["error"], "bad-code", "a wrong code")
        check(time.time() - started >= 1.9, "answered after two seconds")
        equal(other.request("auth", code="k7qf m2xd")["ok"], True, "the code, however it's typed")
        equal(sim.file("admin-status.json")["claimed"], True, "airbear status sees it's claimed")

        reply = app.request("assign", dongles={"RTLAPRS1": "aprs", "RTLADSB1": "aprs"})
        equal((reply["error"], reply["message"]), ("invalid", "APRS can have one dongle, not two."), "one dongle a role")
        equal(app.request("assign", dongles={"RTLX": "aprs"})["error"], "invalid", "a dongle that isn't there")
        equal(app.request("assign", dongles={"RTLAPRS1": "radio"})["error"], "invalid", "a role that isn't one")

        reply = app.request("listen")
        equal(reply["ok"], True, f"listening: {reply.get('message')}")
        equal(reply["results"], PI_HEARD, "every band on both dongles, the counts the scenario hears")
        equal(reply["suggested"], {"RTLAPRS1": "adsb", "RTLADSB1": "none"}, "the suggestion")
        equal(reply["verdicts"]["RTLADSB1"], "hears next to nothing", "and the verdicts")
        progress = [e for e in app.events if e.get("event") == "listen"]
        equal(len(progress), 12, "a progress event for each band and dongle")
        equal([e["band"] for e in progress[::2]], ["adsb", "uat", "vdl2", "acars", "ais", "aprs"], "band by band")
        check(all(e["id"] == reply["id"] for e in progress), "naming the listen")
        equal((progress[0]["progress"], progress[-1]["progress"]), (0.071, 1.0), "with how far along it is")
        equal((progress[-1]["dongle"], progress[-1]["count"]), ("RTLAPRS1", 2), "and each count")
        busy = [e["state"]["busy"] for e in app.events if e.get("event") == "state" and e["state"]["busy"]]
        check(busy and busy[0]["op"] == "listen" and busy[0]["id"] == reply["id"], f"busy while listening: {busy[:1]}")
        check(any(role_item(e["state"], "adsb")["service"] == "inactive" for e in app.events
                  if e.get("event") == "state"), "the radio services paused while it listened")
        seen = [other.wait_event("listen", timeout=5) for _ in range(12)]
        equal([(e["band"], e["dongle"], e["count"]) for e in seen],
              [(e["band"], e["dongle"], e["count"]) for e in progress], "every client sees the progress")
        state = app.wait_state(lambda s: s["busy"] is None and s["lastListen"])
        check(state is not None, "then the last listen in the state")
        equal(state["lastListen"]["suggested"], {"RTLAPRS1": "adsb", "RTLADSB1": "none"}, "with its suggestion")
        equal(problems_of(state).get("unheard"), ["RTLADSB1"], "and the dongle that hears nothing is a problem")
        equal(role_item(state, "adsb")["service"], "active", "the services back")
        equal(sim.file("listen.json")["results"], PI_HEARD, "kept in listen.json")
        app.events.clear()

        reply = app.request("assign", dongles={"RTLAPRS1": "adsb", "RTLADSB1": "none"})
        equal(reply["ok"], True, "assigning the suggestion")
        state = app.wait_state(lambda s: role_of(s, "RTLADSB1") == "none")
        check(state is not None, "the state follows")
        if state:
            equal([(d["key"], d["role"], d["how"]) for d in state["dongles"]],
                  [("RTLADSB1", "none", "none"), ("RTLAPRS1", "adsb", "chosen")], "chosen, and a spare")
            equal(role_item(state, "aprs")["dongle"], None, "APRS waits for a dongle")
            check("not-set-up" not in problems_of(state), "set up now")
        equal(sim.file("dongles.json")["roles"], {"RTLAPRS1": "adsb", "RTLADSB1": "none"}, "remembered")

        reply = app.request("assign", dongles={"RTLAPRS1": "aprs", "RTLADSB1": "adsb"})
        state = app.wait_state(lambda s: role_of(s, "RTLAPRS1") == "aprs")
        check(reply["ok"] and state and role_of(state, "RTLADSB1") == "adsb", "swapping")

        equal(app.request("settings", values={"BLUETOOTH_NAME": "x"})["error"], "invalid", "a setting it can't change")
        equal(app.request("settings", values={"APRS_DONGLE": "auto"})["error"], "invalid", "nor a dongle key")
        reply = app.request("settings", values={"VDL2_FREQUENCIES": "136.975 131.550"})
        check(reply["error"] == "invalid" and "VDL2" in reply["message"], f"channels one dongle can't cover: {reply}")
        reply = app.request("settings", values={"APRS_FREQUENCY": "144.8M", "LATITUDE": "33.6407",
                                                "LONGITUDE": "-84.4277"})
        equal(reply["ok"], True, "settings")
        state = app.wait_state(lambda s: s["settings"]["APRS_FREQUENCY"] == "144.8M")
        check(state and role_item(state, "aprs")["band"] == "144.800 MHz" and state["location"]["from"] == "conf",
              "in the state, the band and location following")

        equal(app.request("restart", what="feeds")["ok"], True, "restarting the feeds")
        equal(app.request("restart", what="everything")["error"], "invalid", "restart what?")
        equal(app.request("serials", fix=True), {"id": app.next_id - 1, "ok": True, "replug": False},
              "no serial number needs fixing")
        equal(app.request("cancel", of=99)["error"], "invalid", "cancelling nothing")

        reply = other.request("code", reset=True)
        check(reply["ok"] and reply["code"] != "K7QF-M2XD", "a new code")
        check(app.wait_state(lambda s: not s["authorized"]) is not None, "the other device has to be given it")
        equal(app.request("restart", what="feeds")["error"], "unauthorized", "until it is")
        equal(app.request("auth", code=reply["code"])["ok"], True, "and then it's in again")

        equal(app.request("restart", what="receiver")["ok"], True, "restarting the receiver")
        check(app.closed() and other.closed(), "drops every connection, as a reboot would")
        again = sim.connect()
        equal(again.request("auth", code=reply["code"])["ok"], True, "and the code still works")
        equal(again.request("shutdown")["ok"], True, "shutting down")
        check(again.closed(), "drops the connection")
        try:
            sim.process.wait(5)
        except subprocess.TimeoutExpired:
            pass
        equal(sim.process.returncode, 0, "and the simulated receiver goes away")
    finally:
        out = sim.stop()
        if receiver_testing.failures:
            print(out)


def test_fresh_three():
    sim = Simulator("fresh-three.json")
    try:
        app = sim.connect()
        state = app.state
        equal([d["key"] for d in state["dongles"]], ["#0", "#1", "#2"], "dongles that share a serial, by index")
        equal(problems_of(state).get("duplicate-serials"), ["#0", "#1", "#2"], "the problem")
        check(state["problems"][0]["message"].startswith("Three dongles share serial number 00000001"),
              state["problems"][0]["message"])
        equal({d["role"] for d in state["dongles"]}, {None}, "nothing chosen")
        equal(role_item(state, "adsb")["detail"], "two dongles found; working out which is which", "as status says")
        equal((role_item(state, "dmr")["dongle"], role_item(state, "dmr")["band"]), (None, "441.000 MHz"),
              "DMR waits, never worked out by listening")
        equal(state["location"], None, "no location")
        equal(app.request("claim", device="iPhone")["ok"], True, "claimed")

        reply = app.request("serials", dongles={"#0": "AIRBEAR1", "#1": "AIRBEAR1"})
        equal(reply["error"], "invalid", "two dongles can't be given the same serial")
        equal(app.request("serials", dongles={"#0": "has space"})["error"], "invalid", "nor one with a space")
        equal(app.request("serials", dongles={"#0": "x" * 17})["error"], "invalid", "nor one too long")
        reply = app.request("serials", fix=True)
        equal(reply["ok"], True, f"giving them their own: {reply.get('message')}")
        equal(reply.get("replug"), False, "reset, so nothing to replug")
        renamed = ["AIRBEAR1", "AIRBEAR2", "AIRBEAR3"]
        state = app.wait_state(lambda s: s["busy"] is None and [d["key"] for d in s["dongles"]] == renamed)
        check(state is not None and "duplicate-serials" not in problems_of(state), "AIRBEAR1, 2 and 3")

        reply = app.request("listen", bands=["adsb", "aprs", "ais"])
        equal(reply["suggested"], {"AIRBEAR1": "adsb", "AIRBEAR2": "aprs", "AIRBEAR3": "ais"}, "a listen suggests")
        equal(set(reply["results"]["AIRBEAR1"]), {"adsb", "aprs", "ais"}, "for the bands asked")
        equal(app.request("listen", bands=["sonde"])["error"], "invalid", "sondes aren't listened for")
        equal(app.request("listen", dongles=["AIRBEAR9"])["error"], "invalid", "nor a dongle that isn't there")
        equal(app.request("assign", dongles=reply["suggested"])["ok"], True, "and the suggestion applied")
        reply = app.request("serials", dongles={"AIRBEAR2": "APRS2M"})
        state = app.wait_state(lambda s: role_of(s, "APRS2M") == "aprs")
        check(reply["ok"] and state is not None, "a dongle renamed keeps its job")
        equal(sim.file("dongles.json")["roles"], {"AIRBEAR1": "adsb", "APRS2M": "aprs", "AIRBEAR3": "ais"},
              "remembered by its new serial")
    finally:
        sim.stop()


def test_cancel():
    sim = Simulator("fresh-three.json", listen_seconds=30)
    try:
        app = sim.connect()
        app.request("claim", device="iPhone")
        rid = app.next_id
        app.send_line((json.dumps({"id": rid, "op": "listen"}) + "\n").encode())
        app.next_id += 1
        check(app.wait_state(lambda s: s["busy"] and s["busy"]["op"] == "listen") is not None, "listening")
        equal(app.request("settings", values={"APRS_FREQUENCY": "144.8M"})["error"], "busy", "one thing at a time")
        equal(app.request("serials", fix=True)["error"], "busy", "serials wait too")
        started = time.time()
        equal(app.request("cancel", of=rid)["ok"], True, "cancelling")
        reply = app.reply(rid)
        equal((reply["ok"], reply["error"]), (False, "cancelled"), "the listen answers that it was cancelled")
        check(time.time() - started < 5, "at once")
        state = app.wait_state(lambda s: s["busy"] is None)
        check(state is not None and role_item(state, "adsb")["service"] == "active", "the services back")
        check(not os.path.exists(os.path.join(sim.state_dir, "listen.json")), "and nothing kept of it")
    finally:
        sim.stop()


def test_sonde_numeric():
    sim = Simulator("sonde-numeric.json")
    try:
        app = sim.connect()
        state = app.state
        equal(problems_of(state), {"numeric-serial": ["00000001"]}, "the sonde dongle's serial is a number")
        equal(role_item(state, "sonde")["detail"], "its serial number, 00000001, is a number, so it needs one of its own",
              "and the Sonde feed says so")
        equal(role_item(state, "aprs")["detail"], "on 144.390 MHz, 37 packets in the last hour", "APRS is fine")
        equal(app.request("claim", device="iPad")["error"], "claimed", "claimed by another device")
        equal(app.request("auth", code="r3vw9tqh")["ok"], True, "its code")
        reply = app.request("serials", fix=True)
        equal((reply["ok"], reply["replug"]), (True, True), "the new serial needs a replug")
        state = app.wait_state(lambda s: s["busy"] is None)
        equal(role_of(state, "00000001"), "sonde", "until then it's the same dongle, and still the sonde's")
        equal(sim.file("dongles.json")["renamed"], {"00000001": "AIRBEAR1"}, "waiting for its new serial")
        app.request("restart", what="receiver")
        check(app.closed(), "a restart")
        app = sim.connect()
        state = app.state
        equal(role_of(state, "AIRBEAR1"), "sonde", "and it comes back as AIRBEAR1, still the sonde dongle")
        equal(problems_of(state), {}, "with nothing wrong")
    finally:
        sim.stop()


def test_old_conf_pins():
    sim = Simulator("old-conf-pins.json")
    try:
        app = sim.connect()
        state = app.state
        equal([(d["key"], d["role"], d["how"]) for d in state["dongles"]],
              [("RTL1090", "adsb", "conf"), ("RTLAPRS", "aprs", "chosen"), ("SPARE", "acars", "leftover")],
              "pinned in airbear.conf, chosen in setup, and the one left over")
        equal((role_item(state, "adsb")["pinned"], role_item(state, "ais")["pinned"]), ("RTL1090", "none"), "the pins")
        equal(role_item(state, "ais")["detail"], "switched off in airbear.conf", "AIS switched off")
        check(role_item(state, "acars")["detail"].endswith("3 messages in the last minute"),
              role_item(state, "acars")["detail"])
        equal((state["allowShutdown"], state["location"]["from"]), (False, "conf"), "no shutting down; a location")
        equal(problems_of(state), {"not-set-up": ["SPARE"]}, "the spare wasn't chosen")
        equal(app.request("auth", code="4HXN-PZ7C")["ok"], True, "authorized")
        reply = app.request("assign", dongles={"RTL1090": "aprs", "RTLAPRS": "adsb"})
        check(reply["error"] == "invalid" and "ADSB_DONGLE=RTL1090" in reply["message"] and "unpin" in reply["message"],
              f"a pinned role needs unpin: {reply}")
        reply = app.request("assign", dongles={"SPARE": "ais"})
        check(reply["error"] == "invalid" and "AIS_DONGLE=none" in reply["message"], f"so does one switched off: {reply}")
        equal(app.request("shutdown")["error"], "not-allowed", "ALLOW_SHUTDOWN=no")
        equal(app.request("restart", what="receiver")["error"], "not-allowed", "restarting the receiver too")
        reply = app.request("assign", dongles={"RTL1090": "aprs", "RTLAPRS": "adsb", "SPARE": "ais"}, unpin=True)
        equal(reply["ok"], True, f"with unpin: {reply.get('message')}")
        state = app.wait_state(lambda s: role_of(s, "SPARE") == "ais")
        check(state is not None and [r["pinned"] for r in state["roles"]] == [None] * len(receiver.ROLES),
              "nothing pinned now")
        config = receiver.read_config(os.path.join(sim.state_dir, "airbear.conf"))
        equal((config["ADSB_DONGLE"], config["AIS_DONGLE"], config["APRS_FREQUENCY"]), ("auto", "auto", "144.8M"),
              "airbear.conf's dongle keys back to auto, its other settings as they were")

        # sudo airbear code --reset on the Pi: a new code, and nobody's claim
        path = os.path.join(sim.state_dir, "admin.json")
        identity = receiver.read_json(path)
        receiver.write_json(path, dict(identity, code="ZZZZ-1234", claimed=False), mode=0o600)
        check(app.closed(), "every connection is closed")
        app = sim.connect()
        equal(app.hello["claimed"], False, "and the next app to manage it claims it")
        equal(app.request("claim", device="iPhone")["code"], "ZZZZ-1234", "with the new code")
    finally:
        sim.stop()


def test_atc_pi2_dmr():
    """atc-pi2 on 30 October 2026, ready for DMR's rollout (Docs/DMR.md, section 11): the Nooelec takes DMR from APRS
    and gives it back, DMR's settings, and the problem a dongle without a TCXO has. (Some of this was test-airbear-dmr's
    test_state, the same receiver_state() with a probe of its own: what that checked and this didn't is here now.)"""
    sim = Simulator("atc-pi2-dmr.json")
    try:
        app = sim.connect()
        state = app.state
        equal((role_of(state, "12345678"), role_of(state, "RTLAPRS1")), ("aprs", "adsb"), "APRS on the Nooelec")
        dmr = role_item(state, "dmr")
        equal((dmr["title"], dmr["job"], dmr["band"], dmr["feeds"], dmr["dongle"], dmr["detail"]),
              ("DMR", "DMR radios", "441.000 MHz", {"dmr": 4410, "dmrvoice": 4411}, None, "waiting for a dongle"),
              "DMR waits, its feed and its voice")
        equal([role["role"] for role in state["roles"]], list(receiver.ROLES), "all roles retain their declared order")
        equal((state["settings"]["DMR_FREQUENCY"], state["settings"]["DMR_GAIN"], state["settings"]["DMR_VOICE"]),
              ("441.000M", "auto", "yes"), "its settings")
        equal([value for _, value in state["choices"]["dmrVoice"]], ["yes", "no"], "voice on or off")
        equal(state["choices"]["dmr"], [["US national simplex calling channel", "441.000M"]], "the channels offered")
        equal(state["choices"]["dmrGain"][0], ["Automatic (lowers itself if the signal overloads the dongle)", "auto"],
              "and the gains, automatic first")
        equal([value for _, value in state["choices"]["dmrGain"]], ["auto", "3", "10", "20", "30", "40"],
              "then 3 to 40 dB")
        equal(next(d for d in state["dongles"] if d["key"] == "12345678")["ppm"], None,
              "FREQUENCY_CORRECTION=off: no correction")
        equal(problems_of(state), {}, "no problems")
        equal(app.request("auth", code="D4MR-K7QF")["ok"], True, "the owner's code")

        equal(app.request("assign", dongles={"12345678": "dmr"})["ok"], True, "the Nooelec takes DMR")
        state = app.wait_state(lambda s: role_item(s, "dmr")["dongle"] == "12345678")
        check(state is not None, "DMR has the Nooelec")
        if state:
            aprs = role_item(state, "aprs")
            equal((aprs["dongle"], aprs["detail"]), (None, "waiting for a dongle"), "and APRS waits")
            dmr = role_item(state, "dmr")
            equal(dmr["detail"], "on 441.000 MHz, gain 8 dB (auto), 2 positions and 1 call in the last hour, from 1 "
                  "radio", "DMR's detail, from its status file")
            equal(dmr["heard"]["hour"], 4, "and what it heard")
            # (the scenario's status file has a radio last heard 25 s ago, from a service started 939 s ago)
            check(abs(time.time() - 25 - dmr["heard"]["last"]) < 60 and
                  abs(time.time() - 939 - dmr["heard"]["started"]) < 60, f"when, and since when: {dmr['heard']}")
            equal(dmr["clients"], 1, "its client")
            equal(problems_of(state), {}, "a TCXO dongle: no needs-tcxo")
        equal(sim.file("dongles.json")["roles"], {"12345678": "dmr", "RTLAPRS1": "adsb"}, "remembered")

        reply = app.request("settings", values={"DMR_FREQUENCY": "440.7125M", "DMR_GAIN": "3"})
        equal(reply["ok"], True, f"a repeater's output and 3 dB: {reply.get('message')}")
        conf = receiver.read_config(os.path.join(sim.state_dir, "airbear.conf"))
        equal((conf["DMR_FREQUENCY"], conf["DMR_GAIN"]), ("440.7125M", "3"), "written to airbear.conf")
        state = app.wait_state(lambda s: role_item(s, "dmr")["band"] == "440.7125 MHz")
        check(state is not None, "the band follows the frequency")
        equal(app.request("settings", values={"DMR_VOICE": "no"})["ok"], True, "voice switched off")
        state = app.wait_state(lambda s: s["settings"]["DMR_VOICE"] == "no")
        check(state is not None, "and the state says so")
        equal(receiver.read_config(os.path.join(sim.state_dir, "airbear.conf"))["DMR_VOICE"], "no",
              "written to airbear.conf")
        for values in ({"DMR_FREQUENCY": "500M"}, {"DMR_FREQUENCY": "441.000"}, {"DMR_GAIN": "0"},
                       {"DMR_GAIN": "50"}, {"DMR_AUTO_PPM": "yes"}, {"DMR_VOICE": "off"}):
            equal(app.request("settings", values=values)["error"], "invalid", f"refused: {values}")
        equal(app.request("listen", bands=["dmr"])["error"], "invalid", "DMR isn't listened for")

        equal(app.request("assign", dongles={"RTLAPRS1": "dmr", "12345678": "adsb"})["ok"], True, "a generic dongle")
        state = app.wait_state(lambda s: role_item(s, "dmr")["dongle"] == "RTLAPRS1")
        check(state is not None and problems_of(state).get("needs-tcxo") == ["RTLAPRS1"],
              f"needs-tcxo on it: {state and problems_of(state)}")
        if state:
            problem = next((p for p in state["problems"] if p["code"] == "needs-tcxo"), {})
            check("TCXO" in problem.get("message", "") and "may not decode" in problem.get("message", ""),
                  f"in words: {problem}")
            equal(next(d for d in state["dongles"] if d["key"] == "RTLAPRS1")["problems"], ["needs-tcxo"],
                  "on the dongle")
        # airbear-dmr starting again on it, as systemd has it then (said again until the restart the assignment asked
        # for, on a thread of its own, has stopped making it active again)
        services, dmr = os.path.join(sim.state_dir, "services.json"), {}

        def starting():
            receiver.write_json(services, dict(sim.file("services.json"), **{"airbear-dmr": "activating"}))
            dmr.update(role_item(app.request("state")["state"], "dmr"))
            return dmr["service"] == "activating"

        wait_until(starting, every=0.1)
        equal((dmr["service"], dmr["band"], dmr["detail"]), ("activating", "440.7125 MHz", ""),
              "the frequency set, and no detail while starting")
        receiver.write_json(services, dict(sim.file("services.json"), **{"airbear-dmr": "active"}))
        equal(app.request("assign", dongles={"12345678": "aprs", "RTLAPRS1": "adsb"})["ok"], True, "swapped back")
        state = app.wait_state(lambda s: role_of(s, "12345678") == "aprs" and role_item(s, "dmr")["dongle"] is None)
        check(state is not None and role_item(state, "dmr")["detail"] == "waiting for a dongle",
              "DMR waits again, APRS has the Nooelec")
        app.close()
    finally:
        sim.stop()

# MARK: - The code's limits (in this process, with the waits made short)

def test_code_limits():
    names = ("STATE_DIR", "RUN_DIR", "ROLES_PATH", "ADMIN_PATH", "ADMIN_STATUS_PATH", "LISTEN_PATH", "SYSTEMCTL",
             "VERSION")
    saved = {name: getattr(receiver, name) for name in names}
    timing = (admin.WRONG_CODE_SECONDS, admin.WRONG_CODES_PER_WINDOW, admin.log)
    state_dir = tempfile.mkdtemp(prefix="admin-")
    try:
        admin.WRONG_CODE_SECONDS, admin.WRONG_CODES_PER_WINDOW = 0.01, 8
        admin.log = lambda message: None
        server = admin.Admin(admin.Simulation(os.path.join(SCENARIOS, "old-conf-pins.json"), state_dir, 0), port=0)
        threading.Thread(target=server.serve, daemon=True).start()
        first = Connection(server.port)
        for n in range(4):
            equal(first.request("auth", code="AAAA-AAAA")["error"], "bad-code", f"wrong code {n + 1}")
        equal(first.request("auth", code="AAAA-AAAA")["error"], "bad-code", "the fifth")
        check(first.closed(), "closes the connection")
        second = Connection(server.port)
        for n in range(3):  # eight wrong codes in all, standing for twenty
            second.request("auth", code="BBBB-BBBB")
        reply = second.request("auth", code="4HXN-PZ7C")
        equal(reply["error"], "locked", "too many wrong codes from anyone: even the right one is refused")
        check("Try again in 10 minutes" in reply["message"], reply["message"])
        equal(second.request("claim", device="x")["error"], "locked", "and claiming too")
        # (the lockout's ten minutes are the monotonic clock's: NTP setting the receiver's clock a day forward doesn't
        # lift it, and setting it back doesn't keep it for a day)
        clock = admin.time
        for step in (86400, -86400):
            admin.time = types.SimpleNamespace(time=lambda: clock.time() + step, monotonic=clock.monotonic,
                                               sleep=clock.sleep)
            try:
                equal(second.request("auth", code="4HXN-PZ7C")["error"], "locked",
                      f"the receiver's clock set {step:+} s: still locked")
            finally:
                admin.time = clock
        server.locked_until = 0
        equal(second.request("auth", code="4HXN-PZ7C")["ok"], True, "until the ten minutes are up")
        second.close()
        server.shutdown()
    finally:
        for name, value in saved.items():
            setattr(receiver, name, value)
        admin.WRONG_CODE_SECONDS, admin.WRONG_CODES_PER_WINDOW, admin.log = timing
        shutil.rmtree(state_dir, ignore_errors=True)


# MARK: - What used to end the server

def test_server_failures():
    """accept() failing (out of file descriptors, say) used to end serve(), and the service with it (every client
    dropped, until systemd started it again); a request nested deeper than json reads ended the client's connection
    without an answer. In this process."""
    names = ("STATE_DIR", "RUN_DIR", "ROLES_PATH", "ADMIN_PATH", "ADMIN_STATUS_PATH", "LISTEN_PATH", "SYSTEMCTL",
             "VERSION")
    saved = {name: getattr(receiver, name) for name in names}
    logs = (admin.log, receiver.log)
    logged = []
    state_dir = tempfile.mkdtemp(prefix="admin-")
    try:
        admin.log = receiver.log = logged.append
        server = admin.Admin(admin.Simulation(os.path.join(SCENARIOS, "old-conf-pins.json"), state_dir, 0), port=0)
        with failing_accept(server.port, 3) as left:
            threading.Thread(target=server.serve, daemon=True).start()
            app = Connection(server.port)
        equal((app.hello["event"], left), ("hello", [0]), "greeted after accept() failed three times")
        said = [m for m in logged if f"TCP port {server.port}" in m]
        equal(len(said), 2, f"the failure said once, and again when it's over: {said}")
        with nested_too_deep():
            app.send_line(b"[" * 2000 + b"]" * 2000 + b"\n")
            equal(app.reply(None)["error"], "invalid", "a line nested too deep for json isn't a line of JSON")
        check(app.request("state")["ok"], "and the connection carries on")
        app.close()
        server.shutdown()
    finally:
        for name, value in saved.items():
            setattr(receiver, name, value)
        admin.log, receiver.log = logs
        shutil.rmtree(state_dir, ignore_errors=True)


# MARK: - The bridge's SEND

def load_bridge():
    """airbear-bridge, with stand-ins for D-Bus and GLib where they aren't installed (a Mac): only its Bridge is used."""
    try:
        import dbus  # noqa: F401
        import gi  # noqa: F401
    except ImportError:
        def decorator(*args, **kwargs):
            return lambda f: f

        service = types.ModuleType("dbus.service")
        service.Object = type("Object", (), {"__init__": lambda self, *a, **k: None})
        service.method = service.signal = decorator
        glib = types.ModuleType("dbus.mainloop.glib")
        glib.DBusGMainLoop = lambda **kwargs: None
        mainloop = types.ModuleType("dbus.mainloop")
        mainloop.glib = glib
        dbus = types.ModuleType("dbus")
        dbus.service, dbus.mainloop = service, mainloop
        repository = types.ModuleType("gi.repository")
        repository.GLib = types.SimpleNamespace(idle_add=lambda f, *a: f(*a))
        gi = types.ModuleType("gi")
        gi.repository = repository
        sys.modules.update({"dbus": dbus, "dbus.service": service, "dbus.mainloop": mainloop,
                            "dbus.mainloop.glib": glib, "gi": gi, "gi.repository": repository})
    return load("airbear-bridge")


def frames(notifications: list) -> list:
    """The ABM messages in the notifications, with each DATA's bytes put back together."""
    stream = b"".join(notifications)
    found = []
    while stream:
        if stream.startswith(b"ABM:DATA:"):
            _, _, sid, length, rest = stream.split(b":", 4)
            found.append(("DATA", int(sid), rest[:int(length)]))
            stream = rest[int(length):]
        else:
            kind, _, rest = stream[4:].partition(b":")
            if kind == b"ERROR":
                token, length, rest = rest.split(b":", 2)
                found.append(("ERROR", token.decode(), rest[:int(length)].decode()))
                stream = rest[int(length):]
            else:
                body, _, stream = rest.partition(b"ABM:")
                stream = (b"ABM:" + stream) if stream else b""
                found.append((kind.decode(), body.decode()))
    return found


def test_bridge():
    bridge_module = load_bridge()
    bridge_module.log = lambda message: None
    check(30100 in bridge_module.ALLOWED_PORTS, "the bridge reaches airbear-admin on 30100")
    sim = Simulator("atc-pi2.json")
    notes = []
    lock = threading.Lock()

    def notify(payload):
        with lock:
            notes.append(bytes(payload))

    def wait_for(condition, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with lock:
                found = frames(notes)
            if condition(found):
                return found
            time.sleep(0.02)
        return frames(notes)

    try:
        bridge_module.ALLOWED_PORTS.add(sim.port)  # (the simulator's port, standing for 30100)
        bridge = bridge_module.Bridge(notify=notify, schedule=lambda f, *a: f(*a), poweroff=lambda: None)
        phone, tablet = "/org/bluez/hci0/dev_AA", "/org/bluez/hci0/dev_BB"
        bridge.handle_write(b"HELLO:2\n", phone)
        bridge.handle_write(b"HELLO:2", tablet)
        equal(bridge.devices[phone].version, 2, "commands are text, as before")
        bridge.handle_write(f"CONNECT:tok1:localhost:{sim.port}".encode(), phone)
        found = wait_for(lambda f: any(b'"event":"state"' in d[2] for d in f if d[0] == "DATA"))
        connected = [f for f in found if f[0] == "CONNECTED"]
        check(connected, f"connected: {found[:3]}")
        sid = int(connected[0][1].split(":")[1])
        data = b"".join(d[2] for d in found if d[0] == "DATA" and d[1] == sid)
        check(data.startswith(b'{"event":"hello","protocol":1'), "the hello comes over Bluetooth")

        request = b'{"id":41,"op":"claim","device":"Owner\'s iPhone"}\n'
        for piece in (request[:10], request[10:25], request[25:]):  # split as the app splits a long request
            bridge.handle_write(f"SEND:{sid}:".encode() + piece, phone)
        found = wait_for(lambda f: b'"id":41' in b"".join(d[2] for d in f if d[0] == "DATA"))
        data = b"".join(d[2] for d in found if d[0] == "DATA" and d[1] == sid)
        check(b'{"id":41,"ok":true,"code":"K7QF-M2XD"}\n' in data, "a request in three SENDs, newline and all, answered")

        notes.clear()
        bridge.handle_write(f"SEND:{sid}:".encode() + b'{"id":42,"op":"code"}\n', tablet)
        found = wait_for(lambda f: any(x[0] == "ERROR" for x in f))
        errors = [f for f in found if f[0] == "ERROR"]
        check(errors and errors[0][1] == "" and "No stream" in errors[0][2], f"another device can't write to it: {found}")
        time.sleep(0.3)
        check(b'"id":42' not in b"".join(d[2] for d in frames(notes) if d[0] == "DATA"), "and nothing reached the server")
        notes.clear()
        bridge.handle_write(b"SEND:200:" + b"{}\n", phone)
        bridge.handle_write(b"SEND:x:" + b"{}\n", phone)
        equal(len([f for f in wait_for(lambda f: len(f) >= 2) if f[0] == "ERROR"]), 2, "nor to a stream that isn't there")
        bridge.handle_write(f"DISCONNECT:{sid}".encode(), phone)
        check(sid not in bridge.streams, "closed as before")

        # a stream's reader that fails some other way (a bug) still ends its stream, rather than holding one of the
        # device's few for good
        scheduled = []

        def failing_schedule(f, *args):
            if f.__name__ == "_on_data":
                raise RuntimeError("a stand-in bug")
            scheduled.append(f.__name__)

        failing = bridge_module.Bridge(notify=notify, schedule=failing_schedule, poweroff=lambda: None)
        near, far = socket.socketpair()
        far.sendall(b"x")
        failing._read_worker(bridge_module.Stream(7, "tok7", phone, near))
        equal(scheduled, ["_on_stream_ended"], "a reader that fails ends its stream")
        near.close()
        far.close()
    finally:
        sim.stop()


PATTERN = bytes(range(251))  # (a period that no read or write size divides, so bytes out of order show)


def flood(conn: socket.socket, result: list, most=None):
    """A service writing PATTERN over and over, as fast as it's taken, until `most` bytes have gone or the socket has
    stayed full for a second: how many bytes went, in `result`."""
    conn.setblocking(False)
    piece = PATTERN * 17
    total = 0
    while most is None or total < most:
        if not select.select([], [conn], [], 1.0)[1]:
            break
        start = total % len(PATTERN)
        try:
            total += conn.send(piece[start:start + min(4096, (most or total + 4096) - total)])
        except BlockingIOError:
            continue
        except OSError:
            break
    result.append(total)


def patterned(count: int) -> bytes:
    return (PATTERN * (count // len(PATTERN) + 1))[:count]


def test_bridge_backpressure():
    """A stream's bytes read from TCP and not yet handed to D-Bus held to STREAM_QUEUE_BYTES, its reader reading no
    more until the main loop has sent some, so TCP holds the rest back and the service finds its socket full; another
    stream going on all the while; the stream read again, every byte in order, once the main loop gets to it; a stream
    closed while its reader waits for room, the reader woken and ended; and a SEND to a service that isn't taking what
    it's sent closing the stream, not holding the main loop. The bridge used to read every stream as fast as it could
    and queue it all for the main loop, so no service ever felt a slow main loop. (The main loop here is the test, which
    keeps a stream's data back as a main loop that hasn't got to it would.)"""
    bridge_module = load_bridge()
    bridge_module.log = lambda message: None
    idle = queue.Queue()
    notes = []
    bridge = bridge_module.Bridge(notify=notes.append, schedule=lambda f, *a: idle.put((f, a)), poweroff=lambda: None)
    phone = "/org/bluez/hci0/dev_AA"
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(5)
    port = listener.getsockname()[1]
    bridge_module.ALLOWED_PORTS.add(port)
    parked, ended, delivered = [], [], collections.Counter()

    def pump(seconds, hold=(), until=lambda: False):
        """Runs the main loop's callbacks for up to `seconds`, keeping the data of the streams in `hold` back."""
        deadline = time.monotonic() + seconds
        while not until() and (left := deadline - time.monotonic()) > 0:
            try:
                f, args = idle.get(timeout=min(left, 0.05))
            except queue.Empty:
                continue
            run(f, args, hold)

    def run(f, args, hold=()):
        if f == bridge._on_data:
            if args[0] in hold:
                parked.append((f, args))
                return
            delivered[args[0]] += len(args[1])
        if f == bridge._on_stream_ended:
            ended.append(args[0])
        f(*args)

    def open_stream(token):
        bridge.handle_write(f"CONNECT:{token}:127.0.0.1:{port}".encode(), phone)
        conn, _ = listener.accept()
        pump(5, until=lambda: any(s.token == token for s in bridge.streams.values()))
        return next(s for s in bridge.streams.values() if s.token == token), conn

    def received(stream) -> bytes:
        """What the notifications carried of the stream (slow: not for pump()'s `until`)."""
        return b"".join(d[2] for d in frames(notes) if d[0] == "DATA" and d[1] == stream.sid)

    bridge.handle_write(b"HELLO:2", phone)
    held, held_conn = open_stream("held")
    other, other_conn = open_stream("other")
    closing, closing_conn = open_stream("closing")
    equal((held.port, other.port), (port, port), "a stream knows its port")
    held_out, other_out, closing_out = [], [], []
    floods = [threading.Thread(target=flood, args=(held_conn, held_out), daemon=True),
              threading.Thread(target=flood, args=(other_conn, other_out, 2 * 1024 * 1024), daemon=True),
              threading.Thread(target=flood, args=(closing_conn, closing_out), daemon=True)]
    for thread in floods:
        thread.start()
    pump(30, hold=(held, closing), until=lambda: not any(thread.is_alive() for thread in floods))
    check(held_out and closing_out, "the service writing to a stream the main loop doesn't get to finds its socket full")
    pump(2, hold=(held, closing), until=lambda: delivered[other] == 2 * 1024 * 1024)
    equal(delivered[other], 2 * 1024 * 1024, "another stream carried 2 MB meanwhile")
    check(received(other) == patterned(2 * 1024 * 1024), "every byte of it, in order")
    waiting = sum(len(args[1]) for f, args in parked if args[0] is held)
    check(bridge_module.STREAM_QUEUE_BYTES - bridge_module.READ_SIZE < held.queued <= bridge_module.STREAM_QUEUE_BYTES,
          f"the held stream's reader stopped with STREAM_QUEUE_BYTES at most waiting for the main loop: {held.queued}")
    equal(waiting, held.queued, "the bytes counted are those waiting")

    # the main loop gets to it: read again, and every byte the service wrote arrives, in order
    for f, args in [p for p in parked if p[1][0] is held]:
        run(f, args)
    more = []
    writer = threading.Thread(target=flood, args=(held_conn, more, 64 * 1024), daemon=True)
    writer.start()
    pump(10, hold=(closing,), until=lambda: more and delivered[held] == held_out[0] + more[0])
    equal(more, [64 * 1024], "the held stream read again once the main loop got to it: the service writes 64 KB more")
    equal(delivered[held], held_out[0] + 64 * 1024, f"and all {held_out[0]} + 64 KB bytes it wrote went out")
    check(received(held) == patterned(held_out[0]) + patterned(64 * 1024), "in order")
    equal(held.queued, 0, "nothing waiting once the main loop has sent it all")

    # closed while its reader waits for room: woken, and ended
    check(closing.queued > bridge_module.STREAM_QUEUE_BYTES - bridge_module.READ_SIZE,
          f"a stream whose reader waits for room: {closing.queued}")
    bridge.handle_write(f"DISCONNECT:{closing.sid}".encode(), phone)
    pump(3, until=lambda: closing in ended)
    check(closing in ended, "closed, its reader wakes and ends")
    closing_conn.settimeout(3)
    try:
        while closing_conn.recv(65536):
            pass
        gone = True
    except (ConnectionResetError, BrokenPipeError):
        gone = True
    except OSError:
        gone = False
    check(gone, "and its service sees the connection end")

    # a SEND that the service's socket can't take all of, at once
    class Full:
        def __init__(self, takes):
            self.takes = takes

        def send(self, data, flags):
            check(flags & socket.MSG_DONTWAIT, "a SEND doesn't wait")
            if self.takes is None:
                raise BlockingIOError(errno.EAGAIN, "full")
            return min(self.takes, len(data))

        def shutdown(self, how):
            pass

        def close(self):
            pass

    for sid, takes, what in ((90, None, "none of it"), (91, 3, "only some of it")):
        bridge.streams[sid] = bridge_module.Stream(sid, f"tok{sid}", phone, Full(takes), port)
        notes.clear()
        started = time.monotonic()
        bridge.handle_write(f"SEND:{sid}:".encode() + b'{"op":"get","call":"1-1"}\n', phone)
        check(sid not in bridge.streams and frames(notes) == [("DISCONNECTED", f"{sid}:")] and
              time.monotonic() - started < 0.5,
              f"a SEND the service's socket takes {what}: the stream closed at once, and the app told")
    bridge.streams[92] = bridge_module.Stream(92, "tok92", phone, Full(1000), port)
    bridge.handle_write(b'SEND:92:{"op":"live","on":true}\n', phone)
    check(92 in bridge.streams, "one it takes all of, as before")

    bridge.close_all("done")
    for conn in (held_conn, other_conn, closing_conn):
        conn.close()
    listener.close()


def test_bridge_voice_streams():
    """A phone holds MAX_VOICE_STREAMS_PER_DEVICE (four) streams to the DMR voice port at most, those connecting
    counted, as airbear-dmr holds an address to four clients but not the receiver's own, the bridge's; its other feeds
    aren't held to it, another phone has four of its own, and one closed makes room for another."""
    bridge_module = load_bridge()
    bridge_module.log = lambda message: None
    idle = queue.Queue()
    notes = []
    bridge = bridge_module.Bridge(notify=notes.append, schedule=lambda f, *a: idle.put((f, a)), poweroff=lambda: None)
    voice, other = socket.create_server(("127.0.0.1", 0)), socket.create_server(("127.0.0.1", 0))
    voice_port, other_port = voice.getsockname()[1], other.getsockname()[1]
    bridge_module.VOICE_PORT = voice_port  # (standing for 4411)
    bridge_module.ALLOWED_PORTS.update({voice_port, other_port})
    equal(bridge_module.MAX_VOICE_STREAMS_PER_DEVICE, 4, "four voice streams a phone")
    phone, tablet = "/org/bluez/hci0/dev_AA", "/org/bluez/hci0/dev_BB"
    for device in (phone, tablet):
        bridge.handle_write(b"HELLO:2", device)

    def run(until, seconds=5):
        deadline = time.monotonic() + seconds
        while not until() and time.monotonic() < deadline:
            try:
                f, args = idle.get(timeout=0.05)
            except queue.Empty:
                continue
            f(*args)

    def answers():
        return [f for f in frames(notes) if f[0] in ("CONNECTED", "ERROR")]

    for n in range(5):  # (all asked for before any has connected)
        bridge.handle_write(f"CONNECT:v{n}:127.0.0.1:{voice_port}".encode(), phone)
    run(lambda: len(answers()) == 5)
    equal(sorted(f[1].split(":")[0] if f[0] == "CONNECTED" else f"{f[1]} {f[2]}" for f in answers()),
          ["v0", "v1", "v2", "v3", "v4 Too many voice streams"], "four voice streams, the fifth refused while they connect")
    notes.clear()
    bridge.handle_write(f"CONNECT:o1:127.0.0.1:{other_port}".encode(), phone)
    bridge.handle_write(f"CONNECT:t1:127.0.0.1:{voice_port}".encode(), tablet)
    run(lambda: len(answers()) == 2)
    equal(sorted(f[0] + " " + f[1].split(":")[0] for f in answers()), ["CONNECTED o1", "CONNECTED t1"],
          "another feed, and another phone's voice stream, go on")
    notes.clear()
    bridge.handle_write(f"CONNECT:v5:127.0.0.1:{voice_port}".encode(), phone)
    run(lambda: len(answers()) == 1)
    equal(answers(), [("ERROR", "v5", "Too many voice streams")], "a fifth once they're connected refused too")
    first = next(s for s in bridge.streams.values() if s.token == "v0")
    bridge.handle_write(f"DISCONNECT:{first.sid}".encode(), phone)
    notes.clear()
    bridge.handle_write(f"CONNECT:v6:127.0.0.1:{voice_port}".encode(), phone)
    run(lambda: len(answers()) == 1)
    equal([f[0] for f in answers()], ["CONNECTED"], "one closed makes room for another")
    bridge.close_all("done")
    voice.close()
    other.close()


def test_bridge_main():
    """airbear-bridge's main() with stand-ins for BlueZ, D-Bus and GLib's main loop: SIGTERM (systemctl stop) and
    SIGINT each end the main loop, so what follows it runs, the streams closed (the service sees its connection end) and
    the status file removed, and it exits with 0. There was no handler, and the bridge died of SIGTERM on the spot,
    leaving the status file for airbear status to go on reading."""
    bridge_module = load_bridge()
    names = ("dbus", "GLib", "GattApplication", "GattService", "GattCharacteristic", "Advertisement",
             "BLUETOOTH_STATUS_PATH", "log")
    saved = {name: getattr(bridge_module, name) for name in names}
    idle, signals, characteristics, logged = queue.Queue(), {}, [], []
    folder = tempfile.mkdtemp(prefix="bridge-")
    status_path = os.path.join(folder, "bluetooth.json")

    class Loop:
        def __init__(self):
            self.running = False

        def run(self):
            self.running = True
            while self.running:
                f, args = idle.get(timeout=10)
                f(*args)

        def quit(self):
            self.running = False

    class Interface:
        def __init__(self, obj, name):
            pass

        def GetManagedObjects(self):
            return {"/org/bluez/hci0": {"org.bluez.Adapter1": {}}}

        def Get(self, interface, name):
            return True

        def RegisterApplication(self, path, options, reply_handler, error_handler):
            reply_handler()

        RegisterAdvertisement = RegisterApplication

    class Bus:
        def get_object(self, name, path):
            return None

        def add_signal_receiver(self, *args, **kwargs):
            pass

    class Gatt:
        def __init__(self, bus, path, index=0, uuid=None, *more, **options):
            self.path, self.uuid, self.notes = f"{path}/{index}", uuid, []
            self.write_callback = self.notify_callback = None
            characteristics.append(self)

        def add_service(self, service):
            pass

        add_characteristic = add_service

        def notify(self, payload):
            self.notes.append(bytes(payload))

    def run_main() -> int:
        try:
            bridge_module.main()
        except SystemExit as e:
            return e.code
        return "returned"

    def by_uuid(uuid):
        found = [c for c in characteristics if c.uuid == uuid and (c.write_callback or uuid != bridge_module.CMD_UUID)]
        return found[-1] if found else None

    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(5)
    port = listener.getsockname()[1]
    seen = {}

    def scenario():
        """BlueZ and a phone, on the main loop as their calls would come: a stream opened, then SIGTERM."""
        deadline = time.monotonic() + 5
        while not (by_uuid(bridge_module.CMD_UUID) and os.path.exists(status_path)) and time.monotonic() < deadline:
            time.sleep(0.01)
        write = by_uuid(bridge_module.CMD_UUID).write_callback
        idle.put((write, (b"HELLO:2", {"device": "/org/bluez/hci0/dev_AA"})))
        idle.put((write, (f"CONNECT:tok:127.0.0.1:{port}".encode(), {"device": "/org/bluez/hci0/dev_AA"})))
        conn, _ = listener.accept()
        tx = by_uuid(bridge_module.NUS_TX_UUID)
        while not any(n.startswith(b"ABM:CONNECTED:tok:") for n in tx.notes) and time.monotonic() < deadline:
            time.sleep(0.01)
        seen["status"] = os.path.exists(status_path)
        idle.put((signals[signal.SIGTERM], ()))
        conn.settimeout(5)
        try:
            seen["service"] = conn.recv(100)
        except OSError as e:
            seen["service"] = e
        conn.close()

    try:
        bridge_module.dbus = types.SimpleNamespace(
            SystemBus=Bus, Interface=Interface, Boolean=bool, Dictionary=lambda value, signature: value,
            DBusException=Exception,
            mainloop=types.SimpleNamespace(glib=types.SimpleNamespace(DBusGMainLoop=lambda **options: None)))
        bridge_module.GLib = types.SimpleNamespace(
            MainLoop=Loop, PRIORITY_DEFAULT=0, idle_add=lambda f, *args: idle.put((f, args)),
            timeout_add_seconds=lambda seconds, f, *args: None,
            unix_signal_add=lambda priority, number, f: signals.__setitem__(number, f))
        bridge_module.GattApplication = bridge_module.GattService = Gatt
        bridge_module.GattCharacteristic = bridge_module.Advertisement = Gatt
        bridge_module.BLUETOOTH_STATUS_PATH = status_path
        bridge_module.log = logged.append
        bridge_module.ALLOWED_PORTS.add(port)

        thread = threading.Thread(target=scenario, daemon=True)
        thread.start()
        code = run_main()
        thread.join(5)
        equal(sorted(signals), sorted([signal.SIGTERM, signal.SIGINT]), "SIGTERM and SIGINT handled")
        check(seen.get("status"), "the status file written while it ran")
        equal(code, 0, "SIGTERM: main() ends with 0")
        check("Closed 1 stream(s): exiting" in logged, f"its streams closed: {logged[-3:]}")
        check(seen.get("service") in (b"",) or isinstance(seen.get("service"), ConnectionResetError),
              f"the service sees its connection end: {seen.get('service')!r}")
        check(not os.path.exists(status_path), "the status file removed")
        equal(signals[signal.SIGTERM](), False, "its handler returns False: GLib takes it away, so a second SIGTERM, "
                                                "while it closes, ends it at once")

        signals.clear()
        characteristics.clear()
        def interrupt():
            deadline = time.monotonic() + 5
            while signal.SIGINT not in signals and time.monotonic() < deadline:
                time.sleep(0.01)
            idle.put((signals[signal.SIGINT], ()))

        threading.Thread(target=interrupt, daemon=True).start()
        equal(run_main(), 0, "SIGINT (Ctrl-C) ends it too")
        check(not os.path.exists(status_path), "the status file removed again")
    finally:
        for name, value in saved.items():
            setattr(bridge_module, name, value)
        listener.close()
        shutil.rmtree(folder, ignore_errors=True)


# MARK: - The package

def test_package():
    def read(*parts):
        with open(os.path.join(RECEIVER, *parts)) as f:
            return f.read()

    units = ("root", "usr", "lib", "systemd", "system")
    service = read(*units, "airbear-admin.service")
    for line in ("User=airbear", "ExecStart=/usr/lib/airbear/airbear-admin", "Restart=always", "NoNewPrivileges=yes",
                 "ProtectSystem=strict", "ReadWritePaths=/run/airbear /var/lib/airbear", "PartOf=airbear.target"):
        check(line in service.splitlines(), f"airbear-admin.service: {line}")
    path = read(*units, "airbear-apply.path")
    check("PathExists=/run/airbear/apply.json" in path and "Unit=airbear-apply.service" in path, "airbear-apply.path")
    apply_unit = read(*units, "airbear-apply.service")
    check("Type=oneshot" in apply_unit and "ExecStart=/usr/bin/airbear apply" in apply_unit and
          "User=" not in apply_unit and "ProtectSystem=strict" in apply_unit.splitlines() and
          "ReadWritePaths=/etc/airbear /run/airbear /var/lib/airbear" in apply_unit.splitlines(),
          "airbear-apply.service can change config, requests and saved radio settings under the strict sandbox")
    target = read(*units, "airbear.target")
    check("airbear-admin.service" in target and "airbear-apply.path" in target, "airbear.target starts both")
    prerm = read("debian", "prerm")
    check("airbear-admin.service" in prerm and "airbear-apply.path" in prerm, "prerm stops them")
    check("<txt-record>admin=30100</txt-record>" in read("root", "etc", "avahi", "services", "airbear.service"),
          "Bonjour advertises admin=30100")
    check(changelog_version() >= (1, 10, 0), "the changelog's top entry is 1.10.0 or later")
    check(os.stat(ADMIN).st_mode & 0o111, "airbear-admin is executable in the source")
    check(re.fullmatch(r"usr/lib/airbear/airbear-[^/.]+", "usr/lib/airbear/airbear-admin") is not None,
          "and build.py installs it executable")
    for name in os.listdir(SCENARIOS):
        scenario = json.loads(read("test", "admin-scenarios", name))
        check(scenario.get("description") and scenario.get("dongles"), f"scenario {name}")
    equal(sorted(os.listdir(SCENARIOS)), ["atc-pi2-dmr.json", "atc-pi2-spectrum.json", "atc-pi2.json",
                                          "fresh-three.json", "old-conf-pins.json", "sonde-numeric.json"],
          "the six scenarios")


def main():
    test_suggestions()
    test_reasons()
    test_listening()
    test_usb()
    test_serial_moves()
    test_apply()
    test_apply_failure_recovery()
    test_codes()
    test_status_line()
    test_atc_pi2()
    test_fresh_three()
    test_cancel()
    test_sonde_numeric()
    test_old_conf_pins()
    test_atc_pi2_dmr()
    test_code_limits()
    test_server_failures()
    test_bridge()
    test_bridge_backpressure()
    test_bridge_voice_streams()
    test_bridge_main()
    test_package()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
