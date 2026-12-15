#!/usr/bin/env python3
#
# Checks the ACARS and VDL2 feeds without a dongle: airbear-datalink, the airbear-acars and airbear-vdl2 launchers, and
# the datalink parts of airbear_receiver.py, on a Mac as well as a Pi, with the standard library only.
#
#   python3 -I test/test-airbear-datalink.py
#
# Messages from both decoders (the app's fixtures, Tests/ACARS/Fixtures, when they're there) sent as datagrams through
# a real airbear-datalink to TCP clients; anything that isn't one JSON object refused and counted; the status file and
# line; the launchers' command lines; the frequency and gain settings; setup's region question; the role order and
# hints, listening with simulated dongles, and keep-spare-roles on an upgrade (nothing is written to a dongle, and
# no decoder is run).
#
import builtins
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # (python3 -I leaves the test's directory off the path)
from receiver_testing import (CONF, LIB, RECEIVER, changelog_version, check, equal, finish, load,  # noqa: E402
                              receiver, wait_until)

FIXTURES = os.path.join(RECEIVER, "..", "..", "Tests", "ACARS", "Fixtures")

datalink = load("airbear-datalink")


ACARSDEC_LINE = ('{"timestamp":1792675622.9961989,"station_id":"atc-pi2","channel":0,"freq":131.550,"level":-9.8,'
                 '"noise":-77.1,"error":0,"mode":"G","label":"H1","block_id":"3","ack":false,"tail":"F-GTAE",'
                 '"flight":"AF7728","msgno":"D65C","text":"00000/V206,05","sublabel":"DF","assstat":"out of sequence",'
                 '"app":{"name":"acarsdec","ver":"4.6"}}')
DUMPVDL2_LINE = ('{"vdl2":{"app":{"name":"dumpvdl2","ver":"2.7.0"},"station":"atc-pi2","t":{"sec":1792675631,'
                 '"usec":26119},"freq":136975000,"burst_len_octets":24,"hdr_bits_fixed":0,"octets_corrected_by_fec":0,'
                 '"idx":0,"sig_level":-9.840631,"noise_level":-41.799103,"freq_skew":-0.070476,"avlc":{"src":'
                 '{"addr":"A23721","type":"Aircraft","status":"Airborne"},"dst":{"addr":"10E0A8","type":"Ground '
                 'station"},"cr":"Command","frame_type":"S","cmd":"Receive Ready","pf":false,"rseq":1}}}')


def fixture_lines(name, limit=200):
    path = os.path.join(FIXTURES, name)
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [line.rstrip("\n") for line in f if line.strip()][:limit]


# MARK: - Settings

def test_settings():
    shipped = receiver.read_config(CONF)
    for key in ("ACARS_DONGLE", "VDL2_DONGLE", "ACARS_FREQUENCIES", "VDL2_FREQUENCIES", "ACARS_GAIN", "VDL2_GAIN"):
        equal(shipped.get(key), receiver.DEFAULTS[key], f"airbear.conf ships {key} at its default")
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
        f.write("ADSB_DONGLE=auto\nAPRS_FREQUENCY=144.39M\nSONDE_FREQUENCIES=scan\n")  # from before 1.7.0
    old = receiver.read_config(f.name)
    os.remove(f.name)
    equal((old["ACARS_DONGLE"], old["VDL2_DONGLE"], old["ACARS_GAIN"], old["VDL2_GAIN"]), ("auto", "auto", "40", "40"),
          "an old airbear.conf gets the datalink defaults")
    equal(receiver.tuning_arguments("acars", old), ["-g", "40", "130.025", "130.450", "131.125", "131.550", "131.725"],
          "and North America's ACARS channels")

    f = receiver.datalink_frequencies
    equal(f("acars", "131.550 130.025"), [131.55, 130.025], "two ACARS channels, in the order given")
    equal(f("acars", "131.550,130.025;131.550M"), [131.55, 130.025], "commas, semicolons, an M and a repeat")
    equal(f("acars", "131.550 136.975 129.125"), [131.55], "channels more than 1.7 MHz from the others are left out")
    equal(f("acars", "162.025 abc"), f("acars", receiver.DEFAULTS["ACARS_FREQUENCIES"]),
          "nothing usable is the default list")
    equal(f("acars", ""), [130.025, 130.45, 131.125, 131.55, 131.725], "empty is the default list")
    equal(f("vdl2", "136.975 136.725 136.775 136.875"), [136.975, 136.725, 136.775, 136.875], "Europe's VDL2 channels")
    equal(f("vdl2", "136.975 131.550 135.900"), [136.975], "VDL2 lives at 136 MHz")
    equal(f("vdl2", receiver.DEFAULTS["VDL2_FREQUENCIES"]), [136.975, 136.65, 136.7, 136.8], "the VDL2 default")

    g = receiver.datalink_gain
    equal((g("40"), g("49.6"), g("0"), g(" auto "), g("AUTO"), g("60"), g("-3"), g("loud"), g("")),
          (40.0, 49.6, 0.0, None, None, 40.0, 40.0, 40.0, 40.0), "gains: dB, auto, and 40 for anything else")

    t = receiver.tuning_arguments
    equal(t("vdl2", receiver.DEFAULTS), ["--gain", "40", "136975000", "136650000", "136700000", "136800000"],
          "dumpvdl2's arguments: --gain and Hz")
    equal(t("acars", dict(receiver.DEFAULTS, ACARS_GAIN="auto", ACARS_FREQUENCIES="131.550")), ["-g", "-10", "131.550"],
          "acarsdec's automatic gain is -10")
    equal(t("vdl2", dict(receiver.DEFAULTS, VDL2_GAIN="auto", VDL2_FREQUENCIES="136.975")), ["136975000"],
          "dumpvdl2's automatic gain is no --gain")
    equal(t("acars", dict(receiver.DEFAULTS, ACARS_GAIN="28.0")), ["-g", "28", "130.025", "130.450", "131.125",
                                                                  "131.550", "131.725"], "a gain")
    equal(receiver.frequencies_text([136.975]), "136.975 MHz", "one channel in words")
    equal(receiver.frequencies_text([136.975, 136.65, 136.7]), "136.975, 136.650 and 136.700 MHz", "three in words")


# MARK: - Forwarding

def test_message_lines():
    m = datalink.message_line
    equal(m(ACARSDEC_LINE.encode()), ACARSDEC_LINE, "an acarsdec line passes as it is")
    equal(m((DUMPVDL2_LINE + "\n").encode()), DUMPVDL2_LINE, "a dumpvdl2 line, its newline trimmed")
    equal(m(b"  {}  "), "{}", "spaces around")
    for bad in (b"", b"{", b"}", b"[1,2]", b"hello", b'{"a":1}\n{"b":2}', b'{"a":"x\r"}\r\n{"b":2}', b"\xff\xfe"):
        equal(m(bad), None, f"not one JSON object: {bad!r}")


def test_forwarding():
    logged = []
    saved_log = datalink.log
    datalink.log = logged.append
    # (every port its own, as it bound them: port 0, whichever the kernel gave)
    service = datalink.Datalink(ports={"acars": 0, "vdl2": 0}, udp_ports={"acars": 0, "vdl2": 0})
    ports = {name: link.server.listener.getsockname()[1] for name, link in service.links.items()}
    udp = {name: link.socket.getsockname()[1] for name, link in service.links.items()}

    clients = {name: [socket.create_connection(("127.0.0.1", port)) for _ in range(2)] for name, port in ports.items()}
    # (the line servers accept on threads)
    wait_until(lambda: all(len(link.server.clients) == 2 for link in service.links.values()))

    acars_lines = fixture_lines("acarsdec.jsonl") or [ACARSDEC_LINE] * 5
    vdl2_lines = fixture_lines("dumpvdl2.jsonl") or [DUMPVDL2_LINE] * 5
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sent = {"acars": 0, "vdl2": 0}
    for name, lines in (("acars", acars_lines), ("vdl2", vdl2_lines)):
        for line in lines:
            sender.sendto(line.encode(), ("127.0.0.1", udp[name]))
            sent[name] += 1
            service.step(timeout=0.5)
    for junk in (b"garbage", b'{"half":', b"[]"):
        sender.sendto(junk, ("127.0.0.1", udp["vdl2"]))
        service.step(timeout=0.5)
    for _ in range(5):
        service.step(timeout=0.05)

    def received(conn, expected):
        conn.settimeout(2)
        data = b""
        while data.count(b"\n") < expected:
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        return data.decode().split("\n")[:-1]

    for name, lines in (("acars", acars_lines), ("vdl2", vdl2_lines)):
        for n, conn in enumerate(clients[name]):
            got = received(conn, len(lines))
            equal(got, lines, f"{name} client {n + 1} gets every message, in order, as the decoder wrote it")
            check(all(json.loads(line) is not None for line in got), f"{name} client {n + 1}: every line is JSON")

    now = time.time()
    status = service.status(now)
    equal(status["links"]["acars"]["minute"], sent["acars"], "ACARS messages in the last minute")
    equal(status["links"]["vdl2"]["total"], sent["vdl2"], "VDL2 messages passed on")
    equal(status["links"]["vdl2"]["malformed"], 3, "three datagrams that aren't one JSON object, counted")
    equal(status["links"]["acars"]["malformed"], 0, "none on ACARS")
    equal(len([line for line in logged if "dropped" in line]), 1, "and logged once")
    equal(status["links"]["acars"]["clients"], 2, "two clients each")
    later = service.status(now + 120)
    equal((later["links"]["acars"]["minute"], later["links"]["acars"]["total"]), (0, sent["acars"]),
          "two minutes later, nothing in the last minute; the total stays")
    check(later["links"]["acars"]["last"] is not None, "when the last message came")

    for conns in clients.values():
        for conn in conns:
            conn.close()
    wait_until(lambda: service.status(now)["links"]["vdl2"]["clients"] == 0)
    equal(service.status(now)["links"]["vdl2"]["clients"], 0, "clients that hang up are forgotten")
    sender.close()
    datalink.log = saved_log


# MARK: - Status

def test_status():
    config = dict(receiver.DEFAULTS)
    d = receiver.datalink_detail
    equal(d("acars", None, config), "on 130.025, 130.450, 131.125, 131.550 and 131.725 MHz", "no status file yet")
    status = {"time": 1000, "links": {"acars": {"minute": 14, "total": 900, "last": 998, "malformed": 0},
                                      "vdl2": {"minute": 1, "total": 2, "last": 990, "malformed": 2}}}
    equal(d("acars", status, config), "on 130.025, 130.450, 131.125, 131.550 and 131.725 MHz, 14 messages in the "
          "last minute", "messages in the last minute")
    equal(d("vdl2", status, config), "on 136.975, 136.650, 136.700 and 136.800 MHz, 1 message in the last minute "
          "(2 unreadable)", "one message, and the unreadable ones")
    quiet = {"time": 4000, "links": {"acars": {"minute": 0, "total": 900, "last": 1000}, "vdl2": {"minute": 0}}}
    equal(d("acars", quiet, config, now=4000), "on 130.025, 130.450, 131.125, 131.550 and 131.725 MHz, last message "
          "50 min ago", "when the last message came")
    equal(d("vdl2", quiet, config, now=4000), "on 136.975, 136.650, 136.700 and 136.800 MHz, nothing heard yet",
          "nothing heard yet")
    equal((receiver.age_text(45), receiver.age_text(720), receiver.age_text(7300)), ("45 s", "12 min", "2 h"), "ages")

    # the whole status, with atc-pi2's dongles and the lent APRS dongle on VDL2
    D = receiver.Dongle
    pi = [D(0, "Generic RTL2832U OEM", "RTLADSB1"), D(1, "Generic RTL2832U OEM", "RTLAPRS1")]
    files = {receiver.ROLES_PATH: {"roles": {"RTLAPRS1": "adsb", "RTLADSB1": "aprs"}, "how": "detected"},
             receiver.DATALINK_STATUS_PATH: dict(status, time=time.time())}
    states = {}
    saved = (receiver.list_dongles, receiver.service_state, receiver.client_count, receiver.read_json,
             receiver.read_config, receiver.addresses)
    try:
        receiver.list_dongles = lambda: pi
        receiver.service_state = lambda unit: states.get(unit, "active")
        receiver.client_count = lambda port: 1 if port == 15555 else 0
        receiver.read_json = lambda path: files.get(path)
        receiver.addresses = lambda: ["10.0.0.2"]
        receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS, APRS_DONGLE="none",
                                                                      VDL2_DONGLE="RTLADSB1")
        lines = receiver.status_lines()
        acars = next(line for line in lines if " ACARS " in line)
        vdl2 = next(line for line in lines if " VDL2 " in line)
        equal(acars.split("port 15550")[1].strip(), "waiting for a dongle", "ACARS waits for a dongle")
        equal(vdl2.split("port 15555")[1], ", 1 client  dongle RTLADSB1 (detected), on 136.975, 136.650, 136.700 and 136.800 MHz, "
              "1 message in the last minute (2 unreadable)", "VDL2 on the lent dongle, with a client")
        order = [line.split()[1] for line in lines if line.startswith("  ") and len(line.split()) > 2]
        equal(order, ["ADS-B", "APRS", "AIS", "ACARS", "VDL2", "UAT", "Sonde", "DMR", "Spectrum",
                      "Remote", "GPS", "Bluetooth", "Admin", "History"],
              "the feeds' order")
        states["airbear-datalink"] = "failed"
        vdl2 = next(line for line in receiver.status_lines() if " VDL2 " in line)
        check(vdl2.endswith("(but airbear-datalink, which serves port 15555, is failed)"),
              f"a stopped datalink server is named: {vdl2}")
    finally:
        (receiver.list_dongles, receiver.service_state, receiver.client_count, receiver.read_json,
         receiver.read_config, receiver.addresses) = saved


# MARK: - Launchers

def run_launcher(name, dongle, config_tuning, ppm="0"):
    """Runs a launcher with a stand-in airbear command and decoder, and returns what the decoder was given."""
    with tempfile.TemporaryDirectory() as tmp:
        bin_dir = os.path.join(tmp, "bin")
        os.makedirs(bin_dir)

        def script(path, body):
            with open(path, "w") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

        role = "acars" if name == "airbear-acars" else "vdl2"
        script(os.path.join(bin_dir, "airbear"),
               f'case "$1 $2 $3" in\n  "dongle {role} index") echo {dongle} ;;\n  "tuning {role} ") echo "{config_tuning}" ;;\n'
               f'  "correction {role} ") echo {ppm} ;;\n'
               '  *) echo "unexpected: $*" >&2; exit 2 ;;\nesac\n')
        script(os.path.join(bin_dir, "hostname"), "echo atc-pi2\n")
        script(os.path.join(bin_dir, "sleep"), 'echo "slept $*"\n')
        decoder = os.path.join(tmp, "decoder")
        script(decoder, 'for a in "$@"; do printf "%s\\n" "$a"; done\n')
        with open(os.path.join(LIB, name)) as f:
            text = f.read().replace(f"/usr/lib/airbear/{'acarsdec' if role == 'acars' else 'dumpvdl2'}", decoder)
        launcher = os.path.join(tmp, name)
        script(launcher, text.split("\n", 1)[1])
        out = subprocess.run([launcher], capture_output=True, text=True, env={"PATH": f"{bin_dir}:/usr/bin:/bin"})
        return out.returncode, out.stdout.splitlines(), out.stderr


def test_launchers():
    code, args, err = run_launcher("airbear-acars", "1", "-g 40 130.025 131.550")
    equal(code, 0, f"airbear-acars runs ({err})")
    equal(args[1:], ["-i", "atc-pi2", "--output", "json:udp:host=127.0.0.1,port=15550", "--rtlsdr", "1", "-g", "40",
                     "130.025", "131.550"], "acarsdec's command line")
    equal(args[0], "Decoding ACARS from dongle 1: -g 40 130.025 131.550", "and what it logs")
    code, args, err = run_launcher("airbear-vdl2", "0", "--gain 40 136975000 136650000")
    equal(code, 0, f"airbear-vdl2 runs ({err})")
    equal(args[1:], ["--station-id", "atc-pi2", "--output", "decoded:json:udp:address=127.0.0.1,port=15555",
                     "--rtlsdr", "0", "--gain", "40", "136975000", "136650000"], "dumpvdl2's command line")
    code, args, _ = run_launcher("airbear-vdl2", "0", "136975000")
    equal(args[1:], ["--station-id", "atc-pi2", "--output", "decoded:json:udp:address=127.0.0.1,port=15555",
                     "--rtlsdr", "0", "136975000"], "automatic gain: no --gain")
    code, args, err = run_launcher("airbear-acars", "1", "-g 40 131.550", ppm="50")
    equal(args, ["Decoding ACARS from dongle 1: -g 40 131.550 (correcting 50 ppm)", "-i", "atc-pi2", "--output",
                 "json:udp:host=127.0.0.1,port=15550", "--rtlsdr", "1", "-p", "50", "-g", "40", "131.550"],
          f"acarsdec corrected for a dongle 50 ppm off ({err})")
    code, args, err = run_launcher("airbear-vdl2", "0", "--gain 40 136975000", ppm="-12")
    equal(args, ["Decoding VDL2 from dongle 0: --gain 40 136975000 (correcting -12 ppm)", "--station-id", "atc-pi2",
                 "--output", "decoded:json:udp:address=127.0.0.1,port=15555", "--rtlsdr", "0", "--correction", "-12",
                 "--gain", "40", "136975000"], f"dumpvdl2 corrected for one 12 ppm the other way ({err})")
    for name, role in (("airbear-acars", "ACARS"), ("airbear-vdl2", "VDL2")):
        code, args, _ = run_launcher(name, "none", "")
        equal(args, [f"{role} is switched off ({role}_DONGLE=none in /etc/airbear/airbear.conf)", "slept infinity"],
              f"{name} sleeps when switched off")
    # each decoder's own syntax, read from its source: acarsdec's UDP output takes host and port, dumpvdl2's address
    # and port; dumpvdl2 takes frequencies in Hz (or with a k, M or G), acarsdec in MHz


# MARK: - Roles

def test_roles():
    equal(receiver.ROLES, ("adsb", "aprs", "ais", "acars", "vdl2", "uat", "sonde", "dmr", "spectrum"),
          "ACARS and VDL2 after AIS, before UAT, Sonde, DMR and Spectrum")
    equal(receiver.PREVIOUS_ROLES, ("adsb", "aprs", "ais", "uat", "sonde"), "the order before 1.7.0")
    equal([r for r, _ in receiver.ROLE_MENU], list(receiver.ROLES), "setup's menu in the same order")
    equal((receiver.role_name("acars"), receiver.role_name("vdl2")), ("ACARS", "VDL2"), "their names")
    equal([f for f in receiver.FEEDS if f[1] in ("acars", "vdl2")], [("ACARS", "acars", 15550), ("VDL2", "vdl2", 15555)],
          "the feeds and ports")
    for serial, role in (("ACARS1", "acars"), ("RTL131", "acars"), ("VDL2A", "vdl2"), ("AIRBEAR136", "vdl2"),
                         ("00000136", None), ("00000131", None), ("ADSB1090", "adsb"), ("UAT978", "uat"),
                         ("RTLAPRS1", "aprs"), ("RTLADSB1", "adsb"), ("AIS162", "ais"), ("SONDE1", "sonde"),
                         ("AIRBEAR3", None)):
        equal(receiver.hinted_role(serial), role, f"the hint in {serial}")

    D = receiver.Dongle
    five = [D(0, "x", "ADSB1"), D(1, "x", "APRS1"), D(2, "x", "AIS1"), D(3, "x", "UAT1"), D(4, "x", "SPARE")]
    assigned, needs = receiver.assign_roles(dict(receiver.DEFAULTS), five, remembered={})
    equal((assigned["acars"].serial, assigned["sonde"], needs), ("SPARE", None, False),
          "a spare dongle goes to ACARS now, before sondes")
    assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS, ACARS_DONGLE="none", VDL2_DONGLE="none"), five,
                                        remembered={})
    equal(assigned["sonde"].serial, "SPARE", "with ACARS and VDL2 switched off, the one left goes to sondes, last")
    pi = [D(0, "Generic RTL2832U OEM", "RTLADSB1"), D(1, "Generic RTL2832U OEM", "RTLAPRS1")]
    assigned, needs = receiver.assign_roles(dict(receiver.DEFAULTS), pi,
                                            remembered={"RTLAPRS1": "adsb", "RTLADSB1": "aprs"})
    equal((assigned["adsb"].serial, assigned["aprs"].serial, assigned["acars"], assigned["vdl2"], needs),
          ("RTLAPRS1", "RTLADSB1", None, None, False), "atc-pi2's dongles keep their roles; ACARS and VDL2 wait")
    assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS, APRS_DONGLE="none", VDL2_DONGLE="RTLADSB1"), pi,
                                        remembered={"RTLAPRS1": "adsb", "RTLADSB1": "aprs"})
    equal((assigned["vdl2"].serial, assigned["aprs"], assigned["adsb"].serial), ("RTLADSB1", "none", "RTLAPRS1"),
          "lending the APRS dongle to VDL2, ADS-B untouched")


def test_keep_spare_roles():
    D = receiver.Dongle
    saved = (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.read_config)
    with tempfile.TemporaryDirectory() as state:
        try:
            receiver.STATE_DIR = state
            receiver.ROLES_PATH = os.path.join(state, "dongles.json")
            receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS)

            # atc-pi2: both remembered, so nothing changes and the file isn't touched
            pi = [D(0, "Generic RTL2832U OEM", "RTLADSB1"), D(1, "Generic RTL2832U OEM", "RTLAPRS1")]
            original = b'{\n "roles": {\n  "RTLAPRS1": "adsb",\n  "RTLADSB1": "aprs"\n },\n "how": "detected"}'
            with open(receiver.ROLES_PATH, "wb") as f:
                f.write(original)
            equal(receiver.keep_spare_roles(dongles=pi), {}, "atc-pi2 keeps everything as it was")
            with open(receiver.ROLES_PATH, "rb") as f:
                equal(f.read(), original, "and dongles.json is byte for byte the same")

            # three remembered and a fourth left over: it was UAT's, and stays UAT's
            four = [D(0, "x", "00000001"), D(1, "x", "00000002"), D(2, "x", "00000003"), D(3, "x", "00000004")]
            receiver.remember_roles({"00000001": "adsb", "00000002": "aprs", "00000003": "ais"}, "chosen", replace=True)
            assigned, _ = receiver.assign_roles(receiver.read_config(), four)
            equal(assigned["acars"].serial, "00000004", "without keeping it, the new order would give it to ACARS")
            equal(receiver.keep_spare_roles(dongles=four), {"00000004": "uat"}, "it keeps UAT")
            roles = receiver.read_json(receiver.ROLES_PATH)
            equal(roles["roles"], {"00000001": "adsb", "00000002": "aprs", "00000003": "ais", "00000004": "uat"},
                  "remembered with the others")
            equal(roles["how"], "chosen", "as they were chosen")
            assigned, _ = receiver.assign_roles(receiver.read_config(), four)
            equal((assigned["uat"].serial, assigned["acars"]), ("00000004", None), "and UAT has it from now on")
            equal(receiver.keep_spare_roles(dongles=four), {}, "running it again keeps nothing more")

            # four remembered (UAT among them) and a fifth left over for sondes
            five = four + [D(4, "x", "00000005")]
            equal(receiver.keep_spare_roles(dongles=five), {"00000005": "sonde"}, "the fifth keeps Sonde")

            # a spare that airbear.conf switches off elsewhere: two free dongles need listening, which is remembered
            receiver.remember_roles({"00000001": "adsb"}, "chosen", replace=True)
            equal(receiver.keep_spare_roles(dongles=four[:3]), {}, "two unexplained dongles are left to listening")
        finally:
            receiver.ROLES_PATH, receiver.STATE_DIR, receiver.read_config = saved


def test_detection():
    D = receiver.Dongle
    saved = (receiver.count_adsb_messages, receiver.count_uat_messages, receiver.count_ais_messages,
             receiver.count_vdl2_messages, receiver.count_acars_messages, receiver.remember_roles, receiver.read_config)
    heard = {}

    def counter(role):
        return lambda d, *rest, **kw: heard.get(d.serial, {}).get(role, 0)

    remembered = []
    try:
        receiver.count_adsb_messages = counter("adsb")
        receiver.count_uat_messages = counter("uat")
        receiver.count_ais_messages = counter("ais")
        receiver.count_vdl2_messages = counter("vdl2")
        receiver.count_acars_messages = counter("acars")
        receiver.remember_roles = lambda roles, how, counts=None, replace=False: remembered.append((roles, how))
        receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS)
        quiet = lambda *a: None  # noqa: E731

        # Atlanta: 1090, 2 m, and two airband antennas that both hear VDL2 and ACARS
        atl = [D(0, "x", "A"), D(1, "x", "B"), D(2, "x", "C"), D(3, "x", "D")]
        heard.update({"A": {"adsb": 900, "uat": 30}, "B": {"adsb": 2}, "C": {"vdl2": 40, "acars": 20},
                      "D": {"vdl2": 31, "acars": 25}})
        result = receiver.detect_roles(atl, progress=quiet, everything=True)
        equal(result["roles"], {"A": "adsb", "C": "vdl2", "D": "acars", "B": "aprs"},
              "two airband antennas: VDL2 the one that hears it best, ACARS the other, APRS the rest")
        equal(sorted(result["heard"]), ["acars", "adsb", "vdl2"], "all three heard")

        # one airband antenna: VDL2 by its squitters; the last dongle to APRS
        heard.clear()
        heard.update({"A": {"adsb": 900}, "B": {"vdl2": 12, "acars": 9}, "C": {}})
        result = receiver.detect_roles(atl[:3], progress=quiet, everything=True)
        equal(result["roles"], {"A": "adsb", "B": "vdl2", "C": "aprs"}, "one airband antenna is VDL2's")
        check(result["confident"], "and that's sure")

        # VDL2 heard on neither, ACARS clearly on one
        heard.clear()
        heard.update({"A": {"adsb": 900}, "B": {"acars": 8}, "C": {}, "D": {}})
        result = receiver.detect_roles(atl, progress=quiet, everything=True)
        equal(result["roles"]["B"], "acars", "ACARS by listening at 131.550 and 130.025 MHz")

        # outside the United States, no airband antenna: as before 1.7.0, APRS and AIS keep their dongles
        heard.clear()
        heard.update({"A": {"adsb": 500}, "B": {}, "C": {"ais": 12}})
        result = receiver.detect_roles(atl[:3], progress=quiet, everything=True)
        equal(result["roles"], {"A": "adsb", "C": "ais", "B": "aprs"}, "UAT, VDL2 and ACARS take no dongle unheard")

        # nothing heard anywhere: guesses in librtlsdr's order, and says so
        heard.clear()
        result = receiver.detect_roles(atl[:3], progress=quiet, everything=True)
        equal(result["roles"], {"A": "adsb", "B": "ais", "C": "aprs"}, "a guess, as before")
        check(not result["confident"], "a guess isn't sure")
    finally:
        (receiver.count_adsb_messages, receiver.count_uat_messages, receiver.count_ais_messages,
         receiver.count_vdl2_messages, receiver.count_acars_messages, receiver.remember_roles,
         receiver.read_config) = saved


def test_listen_commands():
    D = receiver.Dongle
    calls = []

    class Done:
        def __init__(self, code, out):
            self.returncode, self.stdout, self.stderr = code, out, ""

    saved = receiver.subprocess.run
    try:
        receiver.subprocess.run = lambda args, **kw: (calls.append(args), Done(124, '{"vdl2":{}}\n{"vdl2":{}}\nnoise\n'))[1]
        equal(receiver.count_vdl2_messages(D(2, "x", "VDL2A"), seconds=20), 2, "VDL2 frames counted")
        equal(calls[-1], ["timeout", "20", receiver.DUMPVDL2, "--rtlsdr", "2", "--gain", "40", "--output",
                          "decoded:json:file:path=-", "136.975M"], "dumpvdl2's listen")
        receiver.subprocess.run = lambda args, **kw: (calls.append(args), Done(124, '{"label":"H1"}\n{"label":"_d"}\n'
                                                                                   '{"label":"Q0"}\n'))[1]
        equal(receiver.count_acars_messages(D(3, "x", "ACARS1"), seconds=20), 3, "ACARS messages counted")
        equal(calls[-1], ["timeout", "20", receiver.ACARSDEC, "--output", "json:file:path=-", "-g", "40", "--rtlsdr",
                          "3", "131.550", "130.025"], "acarsdec's listen")
        receiver.subprocess.run = lambda args, **kw: Done(1, "")
        equal((receiver.count_vdl2_messages(D(2, "x", "V")), receiver.count_acars_messages(D(3, "x", "A"))), (-1, -1),
              "a dongle that can't be opened")
        receiver.subprocess.run = lambda args, **kw: Done(0, '{"vdl2":{}}\n')
        equal(receiver.count_vdl2_messages(D(2, "x", "V")), -1, "a decoder that stopped by itself didn't listen")
    finally:
        receiver.subprocess.run = saved


# MARK: - Setup

def test_setup_question():
    written = []
    answers = []
    saved = (receiver.ask, receiver.write_config_values, builtins.print)
    try:
        receiver.ask = lambda question, default="": answers.pop(0) if answers else default
        receiver.write_config_values = lambda values, path=receiver.CONFIG_PATH: written.append(values)
        builtins.print = lambda *a, **k: None
        config = dict(receiver.DEFAULTS)

        answers[:] = [""]
        receiver.choose_datalink_frequencies(config, acars=True, vdl2=True)
        equal(written[-1], {"ACARS_FREQUENCIES": receiver.DATALINK_REGIONS[0][1],
                            "VDL2_FREQUENCIES": receiver.DATALINK_REGIONS[0][2]}, "Return keeps North America")
        answers[:] = ["2"]
        receiver.choose_datalink_frequencies(config, acars=False, vdl2=True)
        equal(written[-1], {"VDL2_FREQUENCIES": "136.975 136.725 136.775 136.875"},
              "Europe, for a VDL2 dongle only: ACARS left as it is")
        answers[:] = ["4", "131.725, 131.525"]
        receiver.choose_datalink_frequencies(config, acars=True, vdl2=False)
        equal(written[-1], {"ACARS_FREQUENCIES": "131.725 131.525"}, "frequencies typed in")
        answers[:] = ["4", "nonsense"]
        receiver.choose_datalink_frequencies(config, acars=True, vdl2=False)
        equal(written[-1], {"ACARS_FREQUENCIES": "130.025 130.450 131.125 131.550 131.725"},
              "nonsense typed in keeps the default")
    finally:
        receiver.ask, receiver.write_config_values, builtins.print = saved


# MARK: - The package's other files

def test_package():
    def read(*parts):
        with open(os.path.join(RECEIVER, *parts)) as f:
            return f.read()

    units = os.path.join("root", "usr", "lib", "systemd", "system")
    for name, port in (("airbear-acars", "15550"), ("airbear-vdl2", "15555"), ("airbear-datalink", "15550 and 15555")):
        unit = read(units, f"{name}.service")
        check(f"ExecStart=/usr/lib/airbear/{name}\n" in unit and "User=airbear" in unit and port in unit and
              "NoNewPrivileges=yes" in unit, f"{name}.service")
        check(name in read(units, "airbear.target"), f"airbear.target wants {name}")
        check(name in read("debian", "prerm"), f"prerm stops {name}")
    for name in ("airbear-acars", "airbear-vdl2"):
        check("After=network.target airbear-datalink.service" in read(units, f"{name}.service"),
              f"{name} starts after the server")
    bridge = read("root", "usr", "lib", "airbear", "airbear-bridge")
    check("    15550,  # airbear-datalink" in bridge and "    15555,  # airbear-datalink" in bridge, "the bridge allows both")
    check("MAX_STREAMS_PER_DEVICE = 20" in bridge, "and twenty streams, one for each of the app's feeds and some to "
          "spare")
    avahi = read("root", "etc", "avahi", "services", "airbear.service")
    check("<txt-record>acars=15550</txt-record>" in avahi and "<txt-record>vdl2=15555</txt-record>" in avahi, "Bonjour")
    check("airbear keep-spare-roles" in read("debian", "postinst"), "postinst keeps spare dongles' roles")
    build = read("build.py")
    for text in ('("acarsdec", "acarsdec", "build-acarsdec.sh"', '("dumpvdl2", "dumpvdl2", "build-dumpvdl2.sh"',
                 '("libacars", "build-libacars.sh"', "libglib2.0-0t64 | libglib2.0-0, libcjson1, libjansson4"):
        check(text in build, f"build.py: {text}")
    for script in ("build-libacars.sh", "build-acarsdec.sh", "build-dumpvdl2.sh"):
        text = read("decoder", script)
        check("GIT_DIR=/nonexistent" in text and "\nVERSION=" in text and "\nSHA256=" in text, f"{script}")
    for placeholder in ("@ACARSDEC_VERSION@", "@DUMPVDL2_VERSION@", "@LIBACARS_VERSION@"):
        check(placeholder in read("root", "usr", "share", "doc", "airbear-receiver", "copyright"), f"copyright {placeholder}")
    check(changelog_version() >= (1, 7, 0), "the changelog's top entry is 1.7.0 or later")


def main():
    test_settings()
    test_message_lines()
    test_forwarding()
    test_status()
    test_launchers()
    test_roles()
    test_keep_spare_roles()
    test_detection()
    test_listen_commands()
    test_setup_question()
    test_package()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
