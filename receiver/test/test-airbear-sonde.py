#!/usr/bin/env python3
#
# Checks airbear-sonde and the radiosonde parts of airbear_receiver.py without a dongle or a balloon: on a Mac as well
# as a Pi, with the standard library only.
#
#   python3 -I test/test-airbear-sonde.py
#
# The station.cfg airbear-sonde writes for radiosonde_auto_rx, from the template in the package and the settings in
# airbear.conf (and, where auto_rx's own Python packages are installed, as on a Pi with the package, read back by
# auto_rx's own config reader); the forwarding of frames from auto_rx's UDP exporter to the app's TCP clients (one
# that can't be read logged and dropped, never an end to the service); auto_rx's task list, whatever its web page
# answers; the status file and line; the serial number rule and setup's renaming, with simulated dongles (nothing is
# written to a dongle); the frequency question; the role order and hints.
#
import builtins
import http.client
import json
import os
import re
import socket
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # (python3 -I leaves the test's directory off the path)
from receiver_testing import (CONF, LIB, RECEIVER, check, equal, finish, load, nested_too_deep, receiver,  # noqa: E402
                              wait_until)

AUTORX = os.path.join(RECEIVER, "decoder", "out", "arm64", "auto_rx")

sonde = load("airbear-sonde")


def template():
    with open(os.path.join(LIB, "station.cfg.in")) as f:
        return f.read()


def parse_cfg(text):
    import configparser
    parser = configparser.RawConfigParser()
    parser.read_string(text)
    return parser


# MARK: - Settings

def test_settings():
    defaults = receiver.read_config(CONF)
    for key in ("SONDE_DONGLE", "SONDE_FREQUENCIES", "SONDE_BAND", "SONDEHUB_CALLSIGN", "SONDE_LOGS", "SONDE_BIAS_TEE"):
        equal(defaults.get(key), receiver.DEFAULTS[key], f"airbear.conf ships {key} at its default")
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
        f.write("ADSB_DONGLE=auto\nAPRS_FREQUENCY=144.39M\n")  # an airbear.conf from before 1.6.0
    old = receiver.read_config(f.name)
    os.remove(f.name)
    equal((old["SONDE_DONGLE"], old["SONDE_FREQUENCIES"], old["SONDE_BAND"], old["SONDEHUB_CALLSIGN"]),
          ("auto", "scan", "400.05-406.0", ""), "an old airbear.conf gets the sonde defaults")

    equal(receiver.sonde_band("400.05-406.0"), (400.05, 406.0), "the default band")
    equal(receiver.sonde_band("401 to 403"), (401.0, 403.0), "a band written with 'to'")
    for bad in ("", "junk", "406-400", "390-410", "403"):
        equal(receiver.sonde_band(bad), receiver.SONDE_BAND, f"an unreadable band ({bad!r}) is the whole band")
    equal(receiver.sonde_frequencies("scan"), [], "scan")
    equal(receiver.sonde_frequencies(""), [], "empty is scan")
    equal(receiver.sonde_frequencies("403.01"), [403.01], "one frequency")
    equal(receiver.sonde_frequencies("403.01, 404.5;405.1M 403.01"), [403.01, 404.5, 405.1], "a list, without repeats")
    equal(receiver.sonde_frequencies("1680,144.39,abc"), [], "frequencies outside the band are left out")
    equal(receiver.sonde_mode_text([], (400.05, 406.0)), "scanning 400.05 to 406 MHz", "scanning text")
    equal(receiver.sonde_mode_text([403.01], None), "watching 403.010 MHz", "watching one")
    equal(receiver.sonde_mode_text([403.01, 404.5], None), "watching 403.010 and 404.500 MHz", "watching two")
    equal(receiver.sonde_mode_text([403.01, 404.5, 405.1], None), "watching 403.010, 404.500 and 405.100 MHz",
          "watching three")
    equal(receiver.sondehub_callsign(""), None, "no callsign shares nothing")
    equal(receiver.sondehub_callsign(" KD4ABC-9 "), "KD4ABC-9", "a callsign")
    equal(receiver.sondehub_callsign("x\ny"), None, "a callsign can't carry another line into station.cfg")
    equal(receiver.sondehub_callsign("AB"), None, "too short")


def test_station_config():
    text = template()
    placeholders = set(re.findall(r"@[A-Z_]+@", text)) - {"@PLACEHOLDERS@"}
    equal(placeholders, {"@DEVICE@", "@BIAS_TEE@", "@MIN_FREQ@", "@MAX_FREQ@", "@ONLY_SCAN@", "@LATITUDE@",
                         "@LONGITUDE@", "@CALLSIGN@", "@SONDEHUB@", "@SONDE_LOGS@", "@UDP_PORT@", "@PPM@"},
          "the template's placeholders")

    config = dict(receiver.DEFAULTS)
    cfg = sonde.station_config(text, config, "AIRBEAR3", None)
    equal(set(re.findall(r"@[A-Z_]+@", cfg)) - {"@PLACEHOLDERS@"}, set(), "every placeholder is filled")
    parsed = parse_cfg(cfg)
    equal(parsed.get("sdr", "sdr_type"), "RTLSDR", "an RTL-SDR")
    equal(parsed.get("sdr_1", "ppm"), "0", "no frequency correction unless there's one to give")
    equal(parse_cfg(sonde.station_config(text, config, "AIRBEAR3", None, -23)).get("sdr_1", "ppm"), "-23",
          "the dongle's frequency correction")
    equal(parsed.get("sdr", "sdr_quantity"), "1", "one dongle")
    equal(parsed.get("sdr_1", "device_idx"), "AIRBEAR3", "the dongle by serial")
    equal(parsed.get("sdr_1", "bias"), "False", "no bias tee")
    equal(parsed.get("sdr_1", "gain"), "-1", "the tuner's own gain control")
    equal(parsed.get("sdr_1", "ppm"), "0", "no frequency correction")
    equal((parsed.get("search_params", "min_freq"), parsed.get("search_params", "max_freq")), ("400.05", "406.0"),
          "the band")
    equal(json.loads(parsed.get("search_params", "only_scan")), [], "scanning")
    equal(parsed.get("search_params", "rx_timeout"), "180", "upstream's timeout")
    equal((parsed.get("location", "station_lat"), parsed.get("location", "station_lon")), ("0.00000", "0.00000"),
          "no location: auto_rx skips its distance filter")
    equal(parsed.get("sondehub", "sondehub_enabled"), "False", "nothing to SondeHub without a callsign")
    equal(parsed.get("habitat", "upload_listener_position"), "False", "no position to SondeHub without a callsign")
    equal(parsed.get("aprs", "aprs_enabled"), "False", "no APRS")
    equal(parsed.get("email", "email_enabled"), "False", "no email")
    equal(parsed.get("oziplotter", "payload_summary_enabled"), "False", "no payload summary broadcast")
    equal(parsed.get("web", "web_host"), "127.0.0.1", "the web page on this Pi only")
    equal(parsed.get("web", "web_control"), "False", "no control from the web page")
    equal(parsed.get("logging", "per_sonde_log"), "False", "no logs kept by default")
    equal(parsed.get("airbear", "udp_port"), "4031", "every frame to airbear-sonde")
    equal(parsed.get("debugging", "save_decode_iq"), "False", "no IQ saved")

    config.update({"SONDE_FREQUENCIES": "403.01,404.5", "SONDE_BAND": "401-404", "SONDEHUB_CALLSIGN": "KD4ABC-9",
                   "SONDE_LOGS": "yes", "SONDE_BIAS_TEE": "yes"})
    parsed = parse_cfg(sonde.station_config(text, config, "SONDE1", (33.64071, -84.4277)))
    equal(json.loads(parsed.get("search_params", "only_scan")), [403.01, 404.5], "watching two frequencies")
    equal((parsed.get("search_params", "min_freq"), parsed.get("search_params", "max_freq")), ("401.0", "404.0"),
          "SONDE_BAND")
    equal(parsed.get("sdr_1", "bias"), "True", "the bias tee")
    equal((parsed.get("location", "station_lat"), parsed.get("location", "station_lon")), ("33.64071", "-84.42770"),
          "the location")
    equal((parsed.get("sondehub", "sondehub_enabled"), parsed.get("habitat", "uploader_callsign"),
           parsed.get("habitat", "upload_listener_position")), ("True", "KD4ABC-9", "True"), "sharing with a callsign")
    equal(parsed.get("logging", "per_sonde_log"), "True", "logs kept")

    config["SONDEHUB_CALLSIGN"] = "not a callsign"
    parsed = parse_cfg(sonde.station_config(text, config, "SONDE1", None))
    equal(parsed.get("sondehub", "sondehub_enabled"), "False", "a callsign SondeHub wouldn't take shares nothing")

    # auto_rx's own reader, where its packages are installed (a Pi with the package); not on a Mac
    try:
        sys.path.insert(0, AUTORX)
        import autorx.config as autorx_config  # noqa: E402
    except Exception as e:  # noqa: BLE001 (requests, semver and numpy come from Debian)
        print(f"(auto_rx's config reader not tried here: {e})")
        return
    finally:
        if sys.path[0] == AUTORX:
            sys.path.pop(0)
    with tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False) as f:
        f.write(sonde.station_config(text, dict(receiver.DEFAULTS, SONDE_FREQUENCIES="403.01"), "AIRBEAR3", None))
    read = autorx_config.read_auto_rx_config(f.name, no_sdr_test=True)
    os.remove(f.name)
    check(read is not None, "auto_rx reads the station.cfg")
    if read:
        equal(read["airbear_port"], 4031, "auto_rx reads [airbear] udp_port (the patch)")
        equal(read["only_scan"], [403.01], "auto_rx watches 403.01")
        equal((read["sondehub_enabled"], read["aprs_enabled"], read["email_enabled"], read["payload_summary_enabled"]),
              (False, False, False, False), "auto_rx shares nothing")
        equal(read["web_host"], "127.0.0.1", "auto_rx's web page on 127.0.0.1")
        equal(read["per_sonde_log"], False, "auto_rx keeps no per-sonde logs")


# MARK: - Frames

def test_frames():
    line, frame = sonde.frame_line(b'{"id":"DFM-26041559","type":"DFM17","alt":9033.6,"snr":NaN,"fest":[1.5,-2.5]}',
                                   1792654182.4086)
    data = json.loads(line)
    equal(data["received"], "2026-10-22T07:29:42.408Z", "received, in UTC to the millisecond")
    equal(data["snr"], None, "NaN, which isn't JSON, becomes null")
    equal(data["fest"], [1.5, -2.5], "arrays pass through")
    check(line.isascii() and "\n" not in line, "one ASCII line")
    line, _ = sonde.frame_line('{"id":"X","type":"RS41","aux":"é"}'.encode(), 0)
    check(line.isascii() and json.loads(line)["aux"] == "é", "anything else is escaped")
    for bad in (b"", b"garbage", b"[1,2]", b'"text"', b"\xff\xfe"):
        equal(sonde.frame_line(bad, 0), None, f"not an object: {bad!r}")

    equal(sonde.number(-9999.0), None, "-9999 is none")
    equal(sonde.number(-273.0), None, "-273 is none")
    equal(sonde.number(-1), None, "-1 is none")
    equal(sonde.number(True), None, "a boolean isn't a number")
    equal(sonde.number(5.3), 5.3, "a number")

    heard = sonde.Heard()
    heard.add({"id": "DFM-1", "type": "DFM17", "subtype": "DFM17", "freq_float": 403.01, "alt": 24600.0,
               "vel_v": 5.3}, 1000)
    heard.add({"id": "DFM-1", "type": "DFM17", "freq_float": 403.01, "alt": 24605.0, "vel_v": -9999.0}, 1001)
    heard.add({"id": "V1234567", "type": "RS41-SGP", "alt": 500.0}, 1002)
    heard.add({"type": "RS41"}, 1003)
    recent = heard.recent(1005)
    equal([s["id"] for s in recent], ["V1234567", "DFM-1"], "the sondes heard, latest first")
    equal((recent[1]["frames"], recent[1]["altitude"], recent[1]["climb"]), (2, 24605.0, None),
          "frames counted, the latest altitude, a sentinel climb as none")
    equal(heard.recent(1002 + sonde.HEARD_SECONDS + 1), [], "forgotten after ten minutes")

    equal(sonde.decoder_task({"AIRBEAR3": {"task": "Scanning", "freq": 0}}, "AIRBEAR3"), ("scanning", None), "scanning")
    equal(sonde.decoder_task({"AIRBEAR3": {"task": "Decoding (403.010 MHz)", "freq": 403010000, "type": "DFM"}},
                             "AIRBEAR3"), ("decoding", {"type": "DFM", "frequency": 403.01}), "decoding")
    equal(sonde.decoder_task({"AIRBEAR3": {"task": "Not Tasked", "freq": 0}}, "AIRBEAR3"), ("idle", None), "idle")
    equal(sonde.decoder_task(None, "AIRBEAR3"), (None, None), "the web page not up yet")
    equal(sonde.decoder_task({"OTHER": {}}, "AIRBEAR3"), (None, None), "another dongle")

    # auto_rx's task list from its web page: anything but a JSON answer is none, never an end to the service (an
    # answer that isn't HTTP, or JSON nested too deep, used to be)
    class Answer:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return self.body

    def answering(answer):
        def urlopen(url, timeout=None):
            if isinstance(answer, Exception):
                raise answer
            return Answer(answer)
        return urlopen

    real = sonde.urllib.request.urlopen
    try:
        for answer, want, what in ((b'{"AIRBEAR3":{"task":"Scanning"}}', {"AIRBEAR3": {"task": "Scanning"}}, "read"),
                                   (ConnectionRefusedError(61, "refused"), None, "not up yet: none"),
                                   (http.client.BadStatusLine("garbage"), None, "an answer that isn't HTTP: none"),
                                   (b"not json", None, "one that isn't JSON: none"),
                                   (b"[" * 2000 + b"]" * 2000, None, "JSON nested too deep: none")):
            sonde.urllib.request.urlopen = answering(answer)
            with nested_too_deep():
                equal(sonde.task_list(), want, f"auto_rx's task list: {what}")
    finally:
        sonde.urllib.request.urlopen = real


def test_forwarding():
    """auto_rx's exporter sends a datagram a frame; every client gets each as a line, in order. A datagram that can't
    be read (a frame nested too deep for json, whose RecursionError used to end the service, and auto_rx with it) is
    logged and dropped, and the rest still come."""
    # (both ports the forwarder's own, as it bound them: port 0, whichever the kernel gave)
    forwarder = sonde.Forwarder(receiver.LineServer(0), "AIRBEAR3", [403.01], receiver.SONDE_BAND, None, udp_port=0)
    port, udp_port = forwarder.server.listener.getsockname()[1], forwarder.frames.getsockname()[1]
    clients = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(2)]
    wait_until(lambda: len(forwarder.server.clients) == 2)

    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    frames = [{"frame": 11000 + i, "id": "DFM-26041559", "type": "DFM17", "alt": 1000.0 + 5 * i, "vel_v": 5.0,
               "freq_float": 403.01} for i in range(50)]
    big = dict(frames[0], frame=10999, rs41_subframe="AB" * 816)  # the size of an RS41's calibration frame
    for frame in [big] + frames[:25]:
        sender.sendto(json.dumps(frame).encode(), ("127.0.0.1", udp_port))
    sender.sendto(b"[" * 2000 + b"]" * 2000, ("127.0.0.1", udp_port))
    for frame in frames[25:]:
        sender.sendto(json.dumps(frame).encode(), ("127.0.0.1", udp_port))
    sender.sendto(b"not json", ("127.0.0.1", udp_port))
    saved, logged = sonde.log, []
    sonde.log = logged.append
    try:
        with nested_too_deep():
            for _ in range(60):
                forwarder.step(0.2)
    finally:
        sonde.log = saved
    equal(forwarder.forwarded, 51, "every frame forwarded, the garbage and the frame nested too deep not")
    equal(len(logged), 1, f"the one nested too deep logged: {logged}")
    check(logged[:1] and logged[0].startswith("Dropped a datagram from auto_rx that couldn't be read: RecursionError"),
          f"saying so: {logged}")

    for client in clients:
        stream = client.makefile("rb")
        lines = [json.loads(stream.readline()) for _ in range(51)]
        equal([line["frame"] for line in lines], [10999] + [f["frame"] for f in frames], "every line, in order")
        check(all("received" in line for line in lines), "each with received")
        equal(len(lines[0]["rs41_subframe"]), 1632, "the calibration block whole")
        client.close()

    status = forwarder.status({"AIRBEAR3": {"task": "Decoding (403.010 MHz)", "freq": 403010000, "type": "DFM"}},
                              time.time())
    equal((status["dongle"], status["mode"], status["task"], status["sondes"][0]["id"], status["sondes"][0]["frames"]),
          ("AIRBEAR3", "watching 403.010 MHz", "decoding", "DFM-26041559", 51), "the status file")
    equal(receiver.sonde_detail(status), "DFM17 26041559 at 403.010 MHz, 1.2 km, climbing 5.0 m/s",
          "the status line from it")
    forwarder.frames.close()
    sender.close()


# MARK: - Dongles

def test_roles():
    equal(receiver.ROLES, ("adsb", "aprs", "ais", "acars", "vdl2", "uat", "sonde", "dmr", "spectrum"),
          "sondes come last but for DMR and Spectrum")
    equal(receiver.ROLE_MENU[list(receiver.ROLES).index("sonde")],
          ("sonde", "Radiosondes (weather balloons), 400 to 406 MHz"), "setup's menu")
    equal(receiver.role_name("sonde"), "Sonde", "its name")
    equal([f for f in receiver.FEEDS if f[1] == "sonde"], [("Sonde", "sonde", 4030)], "the feed and port")
    for serial, role in (("SONDE1", "sonde"), ("BALLOON", "sonde"), ("RTL403", "sonde"), ("AIRBEAR400", "sonde"),
                         ("00000403", None), ("00000400", None), ("ADSB1090", "adsb"), ("UAT978", "uat"),
                         ("RTLAPRS1", "aprs"), ("AIS162", "ais"), ("AIRBEAR3", None)):
        equal(receiver.hinted_role(serial), role, f"the hint in {serial}")

    D = receiver.Dongle
    five = [D(i, "Generic RTL2832U", f"AIRBEAR{i + 1}") for i in range(5)]
    # (from 1.7.0 ACARS and VDL2 come before sondes, so they're switched off here)
    assigned, needs = receiver.assign_roles(dict(receiver.DEFAULTS, ACARS_DONGLE="none", VDL2_DONGLE="none"),
                                            [D(0, "x", "ADSB1"), D(1, "x", "APRS1"), D(2, "x", "AIS1"), D(3, "x", "UAT1"),
                                             D(4, "x", "SPARE")], remembered={})
    equal((assigned["sonde"].serial, needs), ("SPARE", False), "the one dongle left goes to sondes, last")
    assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS, SONDE_DONGLE="none"), five, remembered={})
    equal(assigned["sonde"], "none", "SONDE_DONGLE=none")
    assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS, SONDE_DONGLE="AIRBEAR5", ADSB_DONGLE="AIRBEAR1"), five,
                                        remembered={})
    equal(assigned["sonde"].serial, "AIRBEAR5", "SONDE_DONGLE names one")
    # atc-pi2 as it is: two dongles remembered for ADS-B and APRS; sondes wait
    pi = [D(0, "Generic RTL2832U OEM", "RTLADSB1"), D(1, "Generic RTL2832U OEM", "RTLAPRS1")]
    assigned, needs = receiver.assign_roles(dict(receiver.DEFAULTS), pi,
                                            remembered={"RTLAPRS1": "adsb", "RTLADSB1": "aprs"})
    equal((assigned["adsb"].serial, assigned["aprs"].serial, assigned["sonde"], needs), ("RTLAPRS1", "RTLADSB1", None,
          False), "atc-pi2's dongles keep their roles; sondes wait for one")
    assigned, _ = receiver.assign_roles(dict(receiver.DEFAULTS, ADSB_DONGLE="none", SONDE_DONGLE="RTLAPRS1"), pi,
                                        remembered={"RTLAPRS1": "adsb", "RTLADSB1": "aprs"})
    equal((assigned["sonde"].serial, assigned["adsb"]), ("RTLAPRS1", "none"), "lending the ADS-B dongle to sondes")


def test_serials():
    D = receiver.Dongle
    dongles = [D(0, "x", "RTLAPRS1"), D(1, "x", "00000001"), D(2, "x", "00000001"), D(3, "x", ""), D(4, "x", "00000005"),
               D(5, "x", "0x1A"), D(6, "x", "SONDE1")]
    problems = [receiver.sonde_serial_problem(d, dongles) for d in dongles]
    equal(problems[0], None, "a serial of its own")
    equal(problems[1], "another dongle has the same serial number, 00000001", "a shared serial")
    equal(problems[3], "it has no serial number", "no serial")
    equal(problems[4], "its serial number, 00000005, is a number", "a serial rtl_fm would take for a dongle's number")
    equal(problems[5], "its serial number, 0x1A, is a number", "hex is a number to rtl_fm too")
    equal(problems[6], None, "SONDE1")

    # the service waits, saying why, until setup has given the dongle a serial of its own
    saved = (receiver.read_config, receiver.list_dongles, receiver.time.sleep, receiver.log)
    logged, sleeps = [], []
    rounds = [[D(0, "x", "RTLADSB1"), D(1, "x", "00000002")], [D(0, "x", "RTLADSB1"), D(1, "x", "AIRBEAR2")]]
    try:
        receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS, ADSB_DONGLE="RTLADSB1",
                                                                      SONDE_DONGLE="auto", APRS_DONGLE="none",
                                                                      AIS_DONGLE="none", UAT_DONGLE="none",
                                                                      ACARS_DONGLE="none", VDL2_DONGLE="none")
        receiver.list_dongles = lambda: rounds[min(len(sleeps), 1)]
        receiver.time.sleep = lambda seconds: sleeps.append(seconds)
        receiver.log = logged.append
        equal(receiver.wait_for_dongle("sonde", as_serial=True), "AIRBEAR2", "the serial, once it's its own")
        equal(len(sleeps), 1, "it waited once")
        check(len(logged) == 1 and "00000002, is a number" in logged[0] and "sudo airbear setup" in logged[0],
              f"and said why, pointing at setup: {logged}")
        # what a service hands on, to DongleWatch and correction_for, from the one listing of the dongles that found it
        listed = []
        receiver.list_dongles = lambda: listed.append(True) or rounds[1]
        equal((receiver.wait_for_role_dongle("sonde", own_serial=True), len(listed)), ((rounds[1][1], rounds[1]), 1),
              "the dongle and the dongles it's among, from one listing")
        sleeps.clear()
        receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS, SONDE_DONGLE="none")
        equal(receiver.wait_for_dongle("sonde", as_serial=True), "none", "switched off")
        equal(receiver.wait_for_role_dongle("sonde", own_serial=True), ("none", rounds[1]),
              "switched off, as it's found")
    finally:
        receiver.read_config, receiver.list_dongles, receiver.time.sleep, receiver.log = saved


def test_setup():
    """fix_sonde_serial and choose_sonde_frequencies with simulated dongles, answers and files; nothing is written to
    a dongle (write_serial is replaced)."""
    D = receiver.Dongle
    saved = (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.write_config_values, receiver.write_serial,
             builtins.input, builtins.print)
    written, answers = [], []
    with tempfile.TemporaryDirectory() as state:
        try:
            receiver.STATE_DIR = state
            receiver.ROLES_PATH = os.path.join(state, "dongles.json")
            receiver.write_serial = lambda dongle, serial: written.append((dongle.index, serial))
            builtins.input = lambda prompt="": answers.pop(0) if answers else ""
            builtins.print = lambda *args, **kwargs: None

            dongles = [D(0, "x", "AIRBEAR1"), D(1, "x", "00000001"), D(2, "x", "AIRBEAR2")]
            receiver.remember_roles({"AIRBEAR1": "adsb", "00000001": "sonde", "AIRBEAR2": "aprs"}, "chosen", replace=True)
            answers[:] = ["y"]
            receiver.fix_sonde_serial(dongles)
            equal(written, [(1, "AIRBEAR3")], "the sonde dongle gets the first free AIRBEARn")
            roles = receiver.read_json(receiver.ROLES_PATH)["roles"]
            equal(roles, {"AIRBEAR1": "adsb", "AIRBEAR2": "aprs", "AIRBEAR3": "sonde"},
                  "its role moves to the new serial, which it reports once replugged")

            written.clear()
            receiver.remember_roles({"AIRBEAR1": "adsb", "00000001": "sonde"}, "chosen", replace=True)
            answers[:] = ["n"]
            receiver.fix_sonde_serial(dongles)
            equal(written, [], "declined: nothing written")

            written.clear()
            receiver.remember_roles({"AIRBEAR1": "sonde"}, "chosen", replace=True)
            receiver.fix_sonde_serial(dongles)
            equal(written, [], "a serial of its own needs nothing")

            written.clear()
            twins = [D(0, "x", "00000001"), D(1, "x", "00000001")]
            receiver.remember_roles({"#1": "sonde", "#0": "adsb"}, "chosen", replace=True)
            answers[:] = [""]
            receiver.fix_sonde_serial(twins)
            equal(written, [(1, "AIRBEAR1")], "a duplicate serial: the sonde dongle, by its index")
            roles_file = receiver.read_json(receiver.ROLES_PATH)
            equal(roles_file["roles"], {"00000001": "adsb", "AIRBEAR1": "sonde"},
                  "remembered under the new serial, and its twin, whose serial is now its own, under that")
            equal(roles_file.get("renamed"), {"#0": "00000001", "#1": "AIRBEAR1"},
                  "until they're replugged (nothing here can reset them), the old keys keep their roles")
            equal(receiver.remembered_roles(roles_file),
                  {"00000001": "adsb", "AIRBEAR1": "sonde", "#0": "adsb", "#1": "sonde"}, "as remembered_roles has it")

            conf = os.path.join(state, "airbear.conf")
            with open(CONF) as f, open(conf, "w") as out:
                out.write(f.read())
            write_config_values = saved[2]
            receiver.write_config_values = lambda values, path=conf: write_config_values(values, path)
            for answer, expected in (("2", "403.01"), ("403.01, 404.5", "403.01,404.5"), ("", "403.01,404.5"),
                                     ("1", "scan"), ("nonsense", "scan"), ("404.1", "404.1")):
                answers[:] = [answer]
                receiver.choose_sonde_frequencies(receiver.read_config(conf))
                equal(receiver.read_config(conf)["SONDE_FREQUENCIES"], expected, f"answering {answer!r}")
            with open(conf) as f:
                check("# Radiosondes (weather balloons)" in f.read(), "the comments stay")
        finally:
            (receiver.ROLES_PATH, receiver.STATE_DIR, receiver.write_config_values, receiver.write_serial,
             builtins.input, builtins.print) = saved


def test_status():
    D = receiver.Dongle
    saved = (receiver.read_config, receiver.list_dongles, receiver.service_state, receiver.client_count,
             receiver.addresses, receiver.read_json)
    files = {}
    try:
        receiver.list_dongles = lambda: [D(0, "x", "RTLADSB1"), D(1, "x", "AIRBEAR2")]
        receiver.service_state = lambda unit: "active"
        receiver.client_count = lambda port: 0
        receiver.addresses = lambda: []
        receiver.read_json = lambda path: files.get(path)
        files[receiver.ROLES_PATH] = {"roles": {"RTLADSB1": "adsb", "AIRBEAR2": "sonde"}, "how": "chosen"}

        def sonde_line():
            return next(line for line in receiver.status_lines() if " Sonde " in line)

        receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS)
        check(sonde_line().endswith("port 4030  dongle AIRBEAR2 (chosen), starting"), sonde_line())
        files[receiver.SONDE_STATUS_PATH] = {"mode": "scanning 400.05 to 406 MHz", "sondes": [], "time": time.time()}
        check(sonde_line().endswith("dongle AIRBEAR2 (chosen), scanning 400.05 to 406 MHz"), sonde_line())
        files[receiver.SONDE_STATUS_PATH] = {"mode": "watching 403.010 MHz", "decoding": {"type": "DFM", "frequency": 403.01},
                                             "sondes": [], "time": time.time()}
        check(sonde_line().endswith("decoding DFM at 403.010 MHz"), sonde_line())
        now = time.time()
        files[receiver.SONDE_STATUS_PATH] = {"mode": "watching 403.010 MHz", "sondehub": "KD4ABC-9", "time": now,
                                             "sondes": [{"id": "DFM-26038231", "type": "DFM17", "subtype": "DFM17",
                                                         "frequency": 403.01, "altitude": 24612.0, "climb": -18.25,
                                                         "last": now - 2},
                                                        {"id": "V1234567", "type": "RS41-SGP", "last": now - 30}]}
        check(sonde_line().endswith("DFM17 26038231 at 403.010 MHz, 24.6 km, descending 18.2 m/s, and 1 other, "
                                    "sharing with SondeHub as KD4ABC-9"), sonde_line())
        receiver.list_dongles = lambda: [D(0, "x", "RTLADSB1"), D(1, "x", "00000001")]
        files[receiver.ROLES_PATH] = {"roles": {"RTLADSB1": "adsb", "00000001": "sonde"}, "how": "chosen"}
        check(sonde_line().endswith("dongle 00000001 (chosen): its serial number, 00000001, is a number, so it needs one "
                                    "of its own (sudo airbear setup)"), sonde_line())
        receiver.read_config = lambda path=receiver.CONFIG_PATH: dict(receiver.DEFAULTS, SONDE_DONGLE="none")
        check(sonde_line().endswith("switched off in airbear.conf"), sonde_line())
    finally:
        (receiver.read_config, receiver.list_dongles, receiver.service_state, receiver.client_count,
         receiver.addresses, receiver.read_json) = saved

    for sonde_id, sonde_type, serial in (("DFM-26038231", "DFM17", "26038231"), ("V1234567", "RS41-SGP", "V1234567"),
                                         ("M20-123456789", "M20", "123456789"), ("M10-9-12345", "M10", "9-12345"),
                                         ("MRZ-5667-39155", "MRZ", "5667-39155"), ("IMET-1A2B3C4D", "IMET", "1A2B3C4D"),
                                         ("LMS6-123456", "LMS6", "123456"), ("IMS100-12345", "IMS100", "12345")):
        equal(receiver.sonde_serial(sonde_id, sonde_type), serial, f"SondeHub's serial for {sonde_id}")


def test_package():
    """The pieces of the package that name the feed."""
    with open(os.path.join(LIB, "airbear-bridge")) as f:
        check("    4030,   # airbear-sonde JSON lines (radiosondes)" in f.read(), "the bridge reaches 4030")
    with open(os.path.join(RECEIVER, "root", "etc", "avahi", "services", "airbear.service")) as f:
        check("<txt-record>sonde=4030</txt-record>" in f.read(), "Bonjour advertises sonde=4030")
    with open(os.path.join(RECEIVER, "root", "usr", "lib", "systemd", "system", "airbear.target")) as f:
        check("airbear-sonde.service" in f.read(), "the target starts it")
    with open(os.path.join(RECEIVER, "debian", "prerm")) as f:
        check("airbear-sonde.service" in f.read(), "prerm stops it")


def main():
    test_settings()
    test_station_config()
    test_frames()
    test_forwarding()
    test_roles()
    test_serials()
    test_setup()
    test_status()
    test_package()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
