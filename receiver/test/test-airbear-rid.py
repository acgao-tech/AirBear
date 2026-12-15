#!/usr/bin/env python3
#
# Checks airbear-rid's parsing and feed, and the Remote ID parts of airbear_receiver.py, without radios: on a Mac as
# well as a Pi, with the standard library only.
#
#   python3 -I test/test-airbear-rid.py
#
# The frames come from the app's Remote ID fixtures (Tests/RemoteID/Fixtures/flight.jsonl, a receiver's feed of a
# three-minute flight): each Bluetooth line becomes the property dictionaries BlueZ delivers for it, each beacon line
# a captured 802.11 beacon behind a radiotap header, and some packs NAN service discovery frames, and what comes out
# must be the line again. The rest are hand-made: radiotap headers with every field before the signal, extended
# present words and FCS flags, frames that aren't Remote ID, the repeat rule, the drone count, the status line in each
# state, the setup question's candidates, the settings and the line server.
#
import io
import json
import os
import socket
import struct
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # (python3 -I leaves the test's directory off the path)
from receiver_testing import CONF, RECEIVER, check, equal, finish, load, receiver, wait_until  # noqa: E402

FLIGHT = os.path.join(RECEIVER, "..", "..", "Tests", "RemoteID", "Fixtures", "flight.jsonl")

rid = load("airbear-rid")


# MARK: - Building frames

def radiotap(fields=(), signal=None, frequency=None, flags=None, extra_words=0, fcs=False, bad_fcs=False):
    """A radiotap header with the fields asked for (TSFT, flags, rate, channel, FHSS, antenna signal) and as many
    extra present words as asked, laid out with the alignment rules."""
    present = 0
    body = []  # (bit, align, bytes)
    if "tsft" in fields:
        present |= 1 << 0
        body.append((8, struct.pack("<Q", 123456789)))
    if flags is not None or fcs or bad_fcs:
        present |= 1 << 1
        f = (flags or 0) | (0x10 if fcs else 0) | (0x40 if bad_fcs else 0)
        body.append((1, bytes([f])))
    if "rate" in fields:
        present |= 1 << 2
        body.append((1, bytes([2])))
    if frequency is not None:
        present |= 1 << 3
        body.append((2, struct.pack("<HH", frequency, 0x00A0)))
    if "fhss" in fields:
        present |= 1 << 4
        body.append((1, bytes([1, 2])))
    if signal is not None:
        present |= 1 << 5
        body.append((1, struct.pack("<b", signal)))
    if "noise" in fields:
        present |= 1 << 6
        body.append((1, struct.pack("<b", -95)))
    words = [present | (0x80000000 if extra_words else 0)]
    for n in range(extra_words):
        words.append((0x20000000 | (0x80000000 if n < extra_words - 1 else 0)) | 0x20)  # radiotap namespace again
    header = bytearray(8 + 4 * (len(words) - 1))
    header[0] = 0
    struct.pack_into("<I", header, 4, words[0])
    for i, w in enumerate(words[1:]):
        struct.pack_into("<I", header, 8 + 4 * i, w)
    for align, data in body:
        while len(header) % align:
            header.append(0)
        header += data
    if extra_words:
        header += bytes([0xC5, 0xC6])  # the extra words' own antenna signals, which come after
    struct.pack_into("<H", header, 2, len(header))
    return bytes(header)


def mac(text):
    return bytes.fromhex(text.replace(":", ""))


def beacon(bssid, ssid, counter, pack, order=False, extra_elements=b""):
    fc = bytes([0x80, 0x80 if order else 0x00])
    header = fc + b"\x00\x00" + b"\xff" * 6 + mac(bssid) + mac(bssid) + b"\x10\x00"
    if order:
        header += b"\x00\x00\x00\x00"
    body = struct.pack("<QHH", 1, 100, 0x0421)
    s = ssid.encode()
    body += bytes([0, len(s)]) + s + bytes.fromhex("010882848b960c121824") + bytes([3, 1, 6]) + extra_elements
    vendor = bytes.fromhex("fa0bbc0d") + bytes([counter]) + pack
    body += bytes([0xDD, len(vendor)]) + vendor
    return header + body


def nan(source, counter, pack, control=0x10, binding=False, matching=b"", srf=b"", before=b"", service=rid.NAN_SERVICE_ID):
    header = bytes([0xD0, 0x00, 0, 0]) + mac("51:6F:9A:01:00:00") + mac(source) + mac("50:6F:9A:01:00:FF") + b"\x20\x00"
    body = bytes.fromhex("0409506f9a13") + before
    sda = service + bytes([0x01, 0x00, control])
    if binding:
        sda += b"\x01\x00"
    if control & 0x04:
        sda += bytes([len(matching)]) + matching
    if control & 0x08:
        sda += bytes([len(srf)]) + srf
    info = bytes([counter]) + pack
    if control & 0x10:
        sda += bytes([len(info)]) + info
    body += bytes([0x03]) + struct.pack("<H", len(sda)) + sda
    return header + body


def flight_lines():
    with open(FLIGHT) as f:
        return [json.loads(line) for line in f if line.strip()]


# MARK: - Bluetooth

def test_bluetooth():
    lines = [l for l in flight_lines() if l.get("src") in ("bt4", "bt5")]
    check(len(lines) > 1000, "the flight has Bluetooth frames")
    frames = []
    source = rid.BluetoothSource("auto", frames.append, lambda: None, bus=object())
    source.adapter, source.name = "/org/bluez/hci0", "hci0"
    seen = set()
    for l in lines:
        path = "/org/bluez/hci0/dev_" + l["mac"].replace(":", "_")
        service_data = {rid.SERVICE_DATA_UUID: list(bytes([0x0D, l["ctr"]]) + bytes.fromhex(l["data"]))}
        if path not in seen:
            # as InterfacesAdded brings a new device: every property, the address type only here
            seen.add(path)
            source.interfaces_added(path, {"org.freedesktop.DBus.Introspectable": {}, "org.bluez.Device1": {
                "Address": l["mac"], "AddressType": l["addr"], "Alias": l["mac"].replace(":", "-"), "Paired": False,
                "RSSI": l["rssi"], "Connected": False, "UUIDs": [], "Adapter": "/org/bluez/hci0",
                "ServiceData": service_data, "ServicesResolved": False}})
        else:
            # as PropertiesChanged brings each later advertisement: the RSSI and the service data
            source.properties_changed("org.bluez.Device1", {"RSSI": l["rssi"], "ServiceData": service_data}, [], path=path)
    equal(len(frames), len(lines), "every Bluetooth line is a frame")
    for frame, l in zip(frames, lines):
        for key in ("src", "if", "mac", "addr", "rssi", "ctr", "data"):
            if frame.get(key) != l.get(key):
                equal(frame.get(key), l.get(key), f"{key} of {l['data'][:20]}")
                break
        else:
            check(True, "frame as sent")

    # what isn't a Remote ID frame
    frames.clear()
    path = "/org/bluez/hci0/dev_11_22_33_44_55_66"
    source.properties_changed("org.bluez.Device1", {"RSSI": -70, "ManufacturerData": {76: [0x10, 0x06]}}, [], path=path)
    source.properties_changed("org.bluez.Device1", {"RSSI": -70}, [], path=path)
    source.properties_changed("org.bluez.Device1", {"ServiceData": {"0000fe2c-0000-1000-8000-00805f9b34fb": [0x0D] * 27}}, [], path=path)
    source.properties_changed("org.bluez.Device1", {"ServiceData": {rid.SERVICE_DATA_UUID: [0x0C, 1] + [0x12] * 25}}, [], path=path)
    source.properties_changed("org.bluez.Device1", {"ServiceData": {rid.SERVICE_DATA_UUID: [0x0D, 1] + [0x12] * 24}}, [], path=path)
    source.properties_changed("org.bluez.Adapter1", {"Discovering": True}, [], path="/org/bluez/hci0")
    source.properties_changed("org.bluez.Device1", {"ServiceData": {rid.SERVICE_DATA_UUID: [0x0D, 1] + [0x12] * 25}}, [],
                              path="/org/bluez/hci1/dev_11_22_33_44_55_66")
    equal(frames, [], "no frame from other advertisements, other adapters, short or foreign service data")

    # a device BlueZ knew before: the address from the path, no type until it says, RSSI as it changes
    source.properties_changed("org.bluez.Device1", {"ServiceData": {rid.SERVICE_DATA_UUID: [0x0D, 7] + [0x12] * 25}}, [], path=path)
    equal(frames[-1]["mac"], "11:22:33:44:55:66", "address from the object path")
    equal(frames[-1]["rssi"], -70, "the last RSSI it reported")
    equal(frames[-1]["addr"], None, "no address type it hasn't reported")
    equal(frames[-1]["src"], "bt4", "one message is Bluetooth 4")
    source.properties_changed("org.bluez.Device1", {"ServiceData": {rid.SERVICE_DATA_UUID: bytes([0x0D, 8, 0xF2, 25, 1]) + bytes(25)}}, [], path=path)
    equal(frames[-1]["src"], "bt5", "a pack is Bluetooth 5")
    equal(frames[-1]["ctr"], 8, "counter")
    source.interfaces_removed(path, ["org.bluez.Device1"])
    check(path not in source.devices, "a removed device is forgotten")

    # no adapter: nothing
    frames.clear()
    source.adapter = None
    source.properties_changed("org.bluez.Device1", {"ServiceData": {rid.SERVICE_DATA_UUID: [0x0D, 9] + [0x12] * 25}}, [], path=path)
    equal(frames, [], "nothing without an adapter")

    equal(rid.bluetooth_frame(bytes([0x0D, 3]) + bytes([0x12]) + bytes(24)), ("bt4", 3, bytes([0x12]) + bytes(24)), "bluetooth_frame")
    equal(rid.bluetooth_frame(b""), None, "empty service data")


# MARK: - Radiotap

def test_radiotap():
    frame = beacon("60:60:1F:AB:CD:EF", "X", 1, bytes(28))
    for fields, kwargs in [((), {}),
                           ((), {"signal": -55}),
                           (("tsft",), {"signal": -42, "frequency": 2437, "flags": 0}),
                           (("tsft", "rate", "fhss"), {"signal": -61, "frequency": 2437, "flags": 0x02}),
                           (("rate",), {"signal": -70, "frequency": 5745}),
                           (("tsft", "noise"), {"signal": -33, "frequency": 2412, "extra_words": 1}),
                           (("tsft",), {"signal": -48, "frequency": 2462, "extra_words": 2, "flags": 0}),
                           (("rate",), {"signal": -50, "frequency": 2437, "fcs": True})]:
        header = radiotap(fields, **kwargs)
        packet = header + frame + (b"\xde\xad\xbe\xef" if kwargs.get("fcs") else b"")
        got = rid.radiotap(packet)
        check(got is not None, f"radiotap {fields} {kwargs}")
        if got:
            equal(got[0], frame, f"frame after radiotap {fields} {kwargs}")
            equal(got[1], kwargs.get("signal"), f"signal {fields} {kwargs}")
            equal(got[2], kwargs.get("frequency"), f"frequency {fields} {kwargs}")
    equal(rid.radiotap(radiotap((), signal=-50, bad_fcs=True) + frame), None, "bad FCS dropped")
    equal(rid.radiotap(b"\x00\x00\x40\x00\x00\x00\x00\x00" + frame[:10]), None, "length past the packet")
    equal(rid.radiotap(b"\x01\x00\x08\x00\x00\x00\x00\x00" + frame), None, "unknown radiotap version")
    equal(rid.radiotap(b"\x00\x00\x08\x00\x00\x00\x00\x80"), None, "extended present word cut off")
    equal(rid.radiotap(b""), None, "empty")
    equal([rid.channel_number(f) for f in (2412, 2437, 2462, 2484, 5180, 5745, 5825, None, 900)],
          [1, 6, 11, 14, 36, 149, 165, None, None], "channel numbers")


# MARK: - Wi-Fi frames

def test_wifi():
    lines = [l for l in flight_lines() if l.get("src") == "beacon"]
    check(len(lines) > 100, "the flight has beacons")
    got = []
    source = rid.WifiSource("wlan1", [6], got.append, lambda: None)
    source.channel = 6
    for n, l in enumerate(lines):
        frame = beacon(l["mac"], l["ssid"], l["ctr"], bytes.fromhex(l["data"]), order=n % 7 == 0,
                       extra_elements=bytes([0xDD, 7]) + bytes.fromhex("0050f2020101") + b"\x00" if n % 3 == 0 else b"")
        source._packet(radiotap(("tsft", "rate"), signal=l["rssi"], frequency=2437, flags=0) + frame)
    equal(len(got), len(lines), "every beacon line is a frame")
    for frame, l in zip(got, lines):
        expected = {k: l[k] for k in ("src", "ch", "mac", "ssid", "rssi", "ctr", "data")}
        expected["if"] = "airbear0"
        equal(frame, expected, f"beacon {l['ctr']}")

    # NAN, from the flight's packs, with the optional fields before the service info
    packs = [l for l in flight_lines() if l.get("src") in ("beacon", "bt5")][:40]
    got.clear()
    variants = [dict(), dict(control=0x14, matching=b"\x01\x02"), dict(control=0x18, srf=b"\x03\x04\x05"),
                dict(control=0x50, binding=True), dict(control=0x5C, binding=True, matching=b"\x09", srf=b""),
                dict(before=bytes([0x00]) + struct.pack("<H", 2) + b"\x80\x01")]
    for n, l in enumerate(packs):
        frame = nan("02:11:22:33:44:55", l["ctr"], bytes.fromhex(l["data"]), **variants[n % len(variants)])
        source._packet(radiotap(("tsft",), signal=-66, frequency=2437, flags=0) + frame)
    equal(len(got), len(packs), "every NAN frame is a frame")
    for frame, l in zip(got, packs):
        equal(frame, {"src": "nan", "if": "airbear0", "ch": 6, "mac": "02:11:22:33:44:55", "ssid": None, "rssi": -66,
                      "ctr": l["ctr"], "data": l["data"]}, f"NAN {l['ctr']}")

    # not Remote ID
    pack = bytes.fromhex(lines[0]["data"])
    other = beacon("00:11:22:33:44:55", "Home", 1, pack).replace(bytes.fromhex("fa0bbc0d"), bytes.fromhex("0050f204"))
    equal(rid.wifi_frame(other), None, "a beacon with another vendor element")
    equal(rid.wifi_frame(beacon("00:11:22:33:44:55", "Short", 1, pack[:20])), None, "a Remote ID element too short")
    protected = bytearray(beacon("00:11:22:33:44:55", "P", 1, pack))
    protected[1] |= 0x40
    equal(rid.wifi_frame(bytes(protected)), None, "a protected frame")
    data_frame = bytes([0x08, 0x01]) + bytes(30)
    equal(rid.wifi_frame(data_frame), None, "a data frame")
    probe = bytearray(beacon("00:11:22:33:44:55", "Probe", 1, pack))
    probe[0] = 0x50
    equal(rid.wifi_frame(bytes(probe)), None, "a probe response isn't looked at")
    equal(rid.wifi_frame(nan("02:00:00:00:00:01", 1, pack, service=bytes.fromhex("010203040506"))), None, "another NAN service")
    equal(rid.wifi_frame(nan("02:00:00:00:00:01", 1, pack, control=0x00)), None, "NAN without service info")
    other_action = bytearray(nan("02:00:00:00:00:01", 1, pack))
    other_action[24] = 0x05
    equal(rid.wifi_frame(bytes(other_action)), None, "another action category")
    truncated = nan("02:00:00:00:00:01", 1, pack)[:-10]
    equal(rid.wifi_frame(truncated), None, "a truncated NAN frame")
    equal(rid.wifi_frame(b"\x80\x00" + bytes(10)), None, "a frame shorter than its header")
    equal(list(rid.information_elements(bytes([0, 3, 65, 66]))), [], "an element running past the end")
    equal(rid.mac_text(bytes([0x60, 0x60, 0x1F, 0xAB, 0xCD, 0xEF])), "60:60:1F:AB:CD:EF", "addresses upper case")

    # BPF program: eleven instructions, jumps inside it
    equal(len(rid.BPF_PROGRAM), 11, "filter length")
    for i, (code, jt, jf, k) in enumerate(rid.BPF_PROGRAM):
        if code & 0x07 == 0x05:
            check(i + 1 + jt < len(rid.BPF_PROGRAM) and i + 1 + jf < len(rid.BPF_PROGRAM), f"jump {i} lands inside")
    check(rid.BPF_PROGRAM[-1][0] == 0x06 and rid.BPF_PROGRAM[-2][0] == 0x06, "ends in two returns")


def run_bpf(packet):
    """Runs the filter on a packet, as the kernel would."""
    a = x = 0
    pc = 0
    program = rid.BPF_PROGRAM
    while True:
        code, jt, jf, k = program[pc]
        pc += 1
        if code == 0x30:
            if k >= len(packet):
                return 0
            a = packet[k]
        elif code == 0x50:
            if x + k >= len(packet):
                return 0
            a = packet[x + k]
        elif code == 0x64:
            a = (a << k) & 0xFFFFFFFF
        elif code == 0x4C:
            a |= x
        elif code == 0x07:
            x = a
        elif code == 0x15:
            pc += jt if a == k else jf
        elif code == 0x06:
            return k
        else:
            raise ValueError(code)


def test_filter():
    pack = bytes([0xF2, 25, 1]) + bytes(25)
    for header in (radiotap(()), radiotap(("tsft", "rate"), signal=-50, frequency=2437, flags=0),
                   radiotap(("tsft",), signal=-40, frequency=2437, extra_words=2)):
        check(run_bpf(header + beacon("02:00:00:00:00:01", "A", 1, pack)) > 0, "beacons pass the filter")
        check(run_bpf(header + nan("02:00:00:00:00:01", 1, pack)) > 0, "action frames pass the filter")
        equal(run_bpf(header + bytes([0x08, 0x01]) + bytes(30)), 0, "data frames don't")
        equal(run_bpf(header + bytes([0x40, 0x00]) + bytes(30)), 0, "probe requests don't")
        equal(run_bpf(header + bytes([0xD4, 0x00]) + bytes(8)), 0, "acks don't")
    equal(run_bpf(b"\x00\x00\x40"), 0, "a packet cut short doesn't")


# MARK: - Feed

def test_feed():
    now = [1000.0]
    out = []
    feed = rid.Feed(out.append, clock=lambda: now[0], monotonic=lambda: now[0])
    f = {"src": "bt4", "if": "hci0", "mac": "D2:1A:7C:55:0E:91", "addr": "random", "rssi": -60, "ctr": 41,
         "data": "12" + "00" * 24}
    check(feed.add(dict(f)), "first sent")
    now[0] += 0.1
    check(not feed.add(dict(f, rssi=-61)), "a repeat 100 ms later isn't")
    now[0] += 1.85
    check(not feed.add(dict(f)), "nor 1.95 s after the first")
    now[0] += 0.1
    check(feed.add(dict(f)), "but 2.05 s after it is")
    check(feed.add(dict(f, ctr=42)), "a new counter is")
    check(feed.add(dict(f, data="12" + "01" * 24)), "new bytes under the same counter are")
    check(feed.add(dict(f, src="bt5")), "the same bytes over another transport are")
    check(feed.add(dict(f, mac="D2:1A:7C:55:0E:92")), "from another transmitter they are")
    equal(feed.repeats, 2, "repeats counted")
    equal(feed.frames["bt4"], 5, "frames counted by transport")
    equal(len(out), 6, "lines sent")

    # a counter that never moves: once every two seconds
    out.clear()
    g = dict(f, mac="AA:00:00:00:00:01", ctr=0)
    for _ in range(50):
        feed.add(dict(g))
        now[0] += 0.1
    equal(len(out), 3, "a frozen counter repeated for 5 s goes out 3 times")

    # the receiver's clock set a day back, then forward (NTP on a Pi, which has no clock of its own): repeats two
    # seconds apart and drones a minute, by the monotonic clock, and the lines at the receiver's time
    out.clear()
    wall, tick = [1792681110.0], [50.0]
    stepped = rid.Feed(out.append, clock=lambda: wall[0], monotonic=lambda: tick[0])
    h = dict(f, mac="AA:00:00:00:00:02", ctr=0)
    check(stepped.add(dict(h)), "sent")
    wall[0], tick[0] = wall[0] - 86400 + 0.5, tick[0] + 0.5
    check(not stepped.add(dict(h)), "the clock set back a day: a repeat 0.5 s later isn't sent")
    wall[0], tick[0] = wall[0] + 1.6, tick[0] + 1.6
    check(stepped.add(dict(h)), "one 2.1 s after the first is (by the receiver's clock, a day early, it was dropped)")
    equal(json.loads(out[-1])["t"], wall[0], "at the receiver's time")
    wall[0], tick[0] = wall[0] + 2 * 86400 + 0.5, tick[0] + 0.5
    check(not stepped.add(dict(h)), "the clock set forward two days: a repeat 0.5 s later still isn't sent")
    equal(stepped.drones(), 1, "and the drone was heard in the last minute")
    tick[0] += 61
    equal(stepped.drones(), 0, "and not a minute later")

    # the line: keys in order, as the app reads them
    out.clear()
    now[0] = 1792681110.0
    feed.add({"src": "beacon", "if": "airbear0", "ch": 6, "mac": "60:60:1F:AB:CD:EF", "ssid": "TEST-RID-A",
              "rssi": -55, "ctr": 9, "data": "f219" + "00" * 26, "addr": None})
    equal(list(json.loads(out[0]).keys()), ["v", "t", "src", "if", "ch", "mac", "ssid", "rssi", "ctr", "data"], "beacon line keys")
    check(" " not in out[0], "compact")
    feed.add({"src": "bt4", "if": "hci0", "mac": "D2:1A:7C:55:0E:93", "addr": "random", "rssi": None, "ctr": 1, "data": "12" + "00" * 24})
    equal(list(json.loads(out[1]).keys()), ["v", "t", "src", "if", "mac", "addr", "ctr", "data"], "no rssi key when unknown")
    equal(json.loads(rid.hello_line("hci0", None)), {"v": 1, "hello": {"receiver": receiver.VERSION, "bt": "hci0", "wifi": None}}, "hello")

    # the flight through the feed at its own times: one line per distinct frame in each 2 s, all of them valid lines
    lines = [l for l in flight_lines() if "data" in l]
    now[0] = lines[0]["t"]
    out.clear()
    flight = rid.Feed(out.append, clock=lambda: now[0], monotonic=lambda: now[0])
    middle = None
    for l in lines:
        if middle is None and l["t"] > lines[-1]["t"] - 95:
            # 95 s before the end: drone A over Bluetooth 4, Bluetooth 5 and Wi-Fi, and B, which sends no Basic ID
            middle = (flight.drones(), len([m for m, t in flight.addresses.items() if now[0] - t < 60]))
        now[0] = l["t"]
        flight.add({k: l.get(k) for k in ("src", "if", "ch", "mac", "addr", "ssid", "rssi", "ctr", "data")})
    sent = [json.loads(o) for o in out]
    equal(len(sent) + flight.repeats, len(lines), "every frame sent or a repeat")
    check(flight.repeats > 500, f"the flight's repeats dropped ({flight.repeats})")
    check(all(s["v"] == 1 and s["mac"] and s["data"] for s in sent), "sent lines are frames")
    by_key = {}
    for s in sent:
        key = (s["src"], s["mac"], s["ctr"], s["data"])
        if key in by_key:
            check(s["t"] - by_key[key] >= 2, f"a frame sent again only after 2 s: {key[:3]}")
        by_key[key] = s["t"]

    # the drone count: drone A over Bluetooth 4, Bluetooth 5 and Wi-Fi once, by its serial; B by its address; C by
    # its session ID once it sends one; nothing after a minute
    equal(middle, (2, 4), "two drones from four addresses in the middle of the flight")
    now[0] = lines[-1]["t"]
    equal(flight.drones(), 2, "A and C at the end (B went quiet 90 s before)")
    equal(sorted(set(i[1] for i in flight.ids.values())), [b"AB12ATEST000001", b"\xe1TESTSESSION0001"], "IDs")
    now[0] += 61
    equal(flight.drones(), 0, "none a minute later")
    flight.prune()
    equal((flight.addresses, flight.ids, flight.sent), ({}, {}, {}), "pruned")


def test_messages():
    single = bytes([0x12]) + bytes(24)
    equal(rid.messages(single), [single], "one message")
    pack = bytes([0xF2, 25, 2]) + bytes([0x02]) + bytes(24) + bytes([0x12]) + bytes(24)
    equal(len(rid.messages(pack)), 2, "a pack's messages")
    equal(rid.messages(bytes([0xF2, 24, 2]) + bytes(50)), [], "a pack with another message size")
    equal(len(rid.messages(bytes([0xF2, 25, 3]) + bytes(50))), 2, "only the messages that are there")


# MARK: - Receiver: settings, radios, status

def test_settings():
    path = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"airbear-rid-test-{os.getpid()}.conf")
    with open(path, "w") as f:
        f.write("ADSB_DONGLE=auto\nGPS_DEVICE=auto\n")
    config = receiver.read_config(path)
    equal((config["RID_BLUETOOTH"], config["RID_WIFI_DEVICE"], config["RID_WIFI_CHANNELS"]), ("auto", "auto", "6"),
          "an old airbear.conf gets the defaults")
    receiver.write_config_values({"RID_WIFI_DEVICE": "wlan1"}, path)
    equal(receiver.read_config(path)["RID_WIFI_DEVICE"], "wlan1", "setup's answer written")
    os.remove(path)

    shipped = receiver.read_config(CONF)
    equal({k: shipped[k] for k in ("RID_BLUETOOTH", "RID_WIFI_DEVICE", "RID_WIFI_CHANNELS")},
          {"RID_BLUETOOTH": "auto", "RID_WIFI_DEVICE": "auto", "RID_WIFI_CHANNELS": "6"}, "the shipped airbear.conf")
    equal(shipped, receiver.DEFAULTS, "the shipped airbear.conf says what the defaults say")

    for setting, channels in [("6", [6]), ("6,149", [6, 149]), ("1, 6, 11", [1, 6, 11]), ("", [6]), ("x", [6]),
                              ("6 6", [6]), ("0,300", [6])]:
        equal(receiver.remote_id_channels(setting), channels, f"RID_WIFI_CHANNELS={setting!r}")
    equal([receiver.channels_text(c) for c in ([6], [6, 149], [1, 6, 11])],
          ["channel 6", "channels 6 and 149", "channels 1, 6 and 11"], "channels in words")
    equal(("Remote ID", "rid", 3411) in receiver.FEEDS, True, "the feed")
    equal(rid.PORT, 3411, "its port")


BRCMFMAC = """\tAvailable Antennas: TX 0 RX 0
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * P2P-client
\t\t * P2P-GO
\t\t * P2P-device
\tBand 1:
\tsoftware interface modes (can always be added):
\t\t * monitor
"""
HWSIM = """\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * AP/VLAN
\t\t * monitor
\t\t * mesh point
\tBand 1:
"""


def test_radios():
    equal(receiver.supports_monitor(BRCMFMAC), False, "the Pi's own radio (from atc-pi2) can't do monitor mode")
    equal(receiver.supports_monitor(HWSIM), True, "mac80211_hwsim (from atc-pi2) can")
    equal(receiver.supports_monitor(""), False, "nothing said")

    saved = (rid.wireless_interfaces, rid.network_interfaces, rid.has_address, rid.monitor_capable)
    try:
        rid.wireless_interfaces = lambda: {"wlan0": "phy0", "wlan1": "phy1", "wlan2": "phy2", "wlan3": "phy3"}
        rid.network_interfaces = lambda: {"wlan0"}
        rid.has_address = lambda i: i == "wlan1"
        rid.monitor_capable = lambda p: p in ("phy0", "phy1", "phy3")
        equal(rid.choose_wifi_adapter("auto"), ("wlan3", "phy3", None), "auto: idle and monitor-capable")
        equal(rid.choose_wifi_adapter("wlan1"), ("wlan1", "phy1", None), "named: taken even with an address")
        equal(rid.choose_wifi_adapter("wlan0"), (None, None, "wlan0 carries the network connection"), "never the network")
        equal(rid.choose_wifi_adapter("wlan2"), (None, None, "wlan2 can't listen in monitor mode"), "not capable")
        equal(rid.choose_wifi_adapter("wlan9"), (None, None, "no Wi-Fi adapter wlan9"), "not there")
        equal(rid.choose_wifi_adapter("airbear0"), (None, None, "no Wi-Fi adapter airbear0"), "not its own")
        rid.monitor_capable = lambda p: p == "phy0"
        equal(rid.choose_wifi_adapter("auto"), (None, None, "no monitor-mode Wi-Fi adapter"), "auto: none")
    finally:
        rid.wireless_interfaces, rid.network_interfaces, rid.has_address, rid.monitor_capable = saved


def test_setup():
    import builtins
    tmp = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"airbear-rid-nm-{os.getpid()}")
    saved = (receiver.NETWORKMANAGER_CONF, receiver.remote_id_wifi_candidates, receiver.write_config_values,
             receiver.interface_mac, builtins.input)
    written = {}
    answers = []
    try:
        receiver.NETWORKMANAGER_CONF = os.path.join(tmp, "NetworkManager", "conf.d", "airbear-rid.conf")
        receiver.remote_id_wifi_candidates = lambda: [receiver.WifiAdapter("wlan1", "phy1", "MediaTek MT7612U, mt76x2u")]
        receiver.write_config_values = lambda values, path=None: written.update(values)
        receiver.interface_mac = lambda interface: "00:c0:ca:12:34:56"
        builtins.input = lambda prompt="": (answers.append(prompt), "")[1]
        out = io.StringIO()
        saved_stdout, sys.stdout = sys.stdout, out

        # no NetworkManager: the answer is written, and nothing else
        receiver.choose_remote_id_wifi({"RID_WIFI_DEVICE": "auto"})
        equal(written, {"RID_WIFI_DEVICE": "wlan1"}, "Return takes the adapter")
        check(answers and answers[-1].startswith("Use wlan1 (MediaTek MT7612U, mt76x2u) for drones broadcasting over Wi-Fi? [Y/n]"),
              f"the question: {answers[-1:]!r}")
        check(not os.path.exists(receiver.NETWORKMANAGER_CONF), "no NetworkManager, no file")

        # with NetworkManager: that one adapter, by its MAC address
        os.makedirs(os.path.join(tmp, "NetworkManager"))
        receiver.choose_remote_id_wifi({"RID_WIFI_DEVICE": "auto"})
        with open(receiver.NETWORKMANAGER_CONF) as f:
            text = f.read()
        check("[keyfile]\nunmanaged-devices+=mac:00:c0:ca:12:34:56\n" in text, "the adapter unmanaged by its MAC address")
        equal([l for l in text.splitlines() if l and not l.startswith("#")],
              ["[keyfile]", "unmanaged-devices+=mac:00:c0:ca:12:34:56"], "and nothing else")

        # answering no: none, and the file goes
        builtins.input = lambda prompt="": "n"
        receiver.choose_remote_id_wifi({"RID_WIFI_DEVICE": "wlan1"})
        equal(written, {"RID_WIFI_DEVICE": "none"}, "no is none")
        check(not os.path.exists(receiver.NETWORKMANAGER_CONF), "and the file is removed")

        # nothing that can: no question, nothing changed
        written.clear()
        receiver.remote_id_wifi_candidates = lambda: []
        receiver.choose_remote_id_wifi({"RID_WIFI_DEVICE": "auto"})
        equal(written, {}, "no candidate, no question")
        sys.stdout = saved_stdout
    finally:
        sys.stdout = sys.__stdout__
        (receiver.NETWORKMANAGER_CONF, receiver.remote_id_wifi_candidates, receiver.write_config_values,
         receiver.interface_mac, builtins.input) = saved
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_status():
    auto = dict(receiver.DEFAULTS)
    both = {"bluetooth": "hci0", "wifi": "wlan1", "channels": [6], "drones": 2}
    cases = [
        (both, auto, "Bluetooth hci0, Wi-Fi wlan1 on channel 6, 2 drones in the last minute"),
        (dict(both, drones=1, channels=[1, 6, 11]), auto, "Bluetooth hci0, Wi-Fi wlan1 on channels 1, 6 and 11, 1 drone in the last minute"),
        ({"bluetooth": "hci0", "wifi_problem": "no monitor-mode Wi-Fi adapter", "drones": 0}, auto,
         "Bluetooth hci0 only (no monitor-mode Wi-Fi adapter)"),
        ({"bluetooth": "hci0", "wifi_problem": "Wi-Fi switched off in airbear.conf"}, dict(auto, RID_WIFI_DEVICE="none"),
         "Bluetooth hci0 only (Wi-Fi switched off in airbear.conf)"),
        ({"bluetooth": "hci0", "wifi_problem": "wlan1: blocked (rfkill)"}, auto, "Bluetooth hci0 only (wlan1: blocked (rfkill))"),
        ({"wifi": "wlan1", "channels": [6], "bluetooth_problem": "no Bluetooth adapter", "drones": 3}, auto,
         "Wi-Fi wlan1 on channel 6 only (no Bluetooth adapter), 3 drones in the last minute"),
        ({"wifi": "wlan1", "channels": [6], "bluetooth_problem": "Bluetooth switched off in airbear.conf"},
         dict(auto, RID_BLUETOOTH="none"), "Wi-Fi wlan1 on channel 6 only (Bluetooth switched off in airbear.conf)"),
        ({"bluetooth_problem": "no Bluetooth adapter", "wifi_problem": "no monitor-mode Wi-Fi adapter"}, auto,
         "waiting for a Bluetooth adapter (no monitor-mode Wi-Fi adapter)"),
        ({"bluetooth_problem": "no Bluetooth adapter hci1", "wifi_problem": "no Wi-Fi adapter wlan1"}, auto,
         "waiting for Bluetooth adapter hci1 (no Wi-Fi adapter wlan1)"),
        ({"bluetooth_problem": "Bluetooth switched off in airbear.conf", "wifi_problem": "no monitor-mode Wi-Fi adapter"},
         dict(auto, RID_BLUETOOTH="none"), "waiting for a monitor-mode Wi-Fi adapter (Bluetooth switched off in airbear.conf)"),
        ({"bluetooth_problem": "Bluetooth can't discover on hci0", "wifi_problem": "Wi-Fi switched off in airbear.conf"},
         dict(auto, RID_WIFI_DEVICE="none"), "Bluetooth can't discover on hci0 (Wi-Fi switched off in airbear.conf)"),
        (None, auto, "starting"),
        (None, dict(auto, RID_BLUETOOTH="none", RID_WIFI_DEVICE="none"), "switched off in airbear.conf"),
    ]
    for status, config, text in cases:
        equal(receiver.remote_id_detail(status, config), text, f"status line {text!r}")


# MARK: - Line server

def test_line_server():
    hello = ['{"v":1,"hello":{}}']
    server = receiver.LineServer(0, greeting=lambda: hello[0])
    port = server.listener.getsockname()[1]
    a = socket.create_connection(("127.0.0.1", port), timeout=5)
    b = socket.create_connection(("::1", port), timeout=5)
    wait_until(lambda: len(server.clients) == 2)
    equal(len(server.clients), 2, "IPv4 and IPv6 clients")
    hello[0] = '{"v":1,"hello":{"bt":"hci0"}}'
    server.send('{"v":1,"data":"12"}')
    for client in (a, b):
        with client.makefile("rb") as stream:
            equal(stream.readline(), b'{"v":1,"hello":{}}\n', "the greeting first")
            equal(stream.readline(), b'{"v":1,"data":"12"}\n', "then the line")
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    with c.makefile("rb") as stream:
        equal(stream.readline(), b'{"v":1,"hello":{"bt":"hci0"}}\n', "a later client gets the greeting as it is then")

    # a client that stops reading is dropped once it can't take a whole line, and the others carry on
    c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    big = "x" * 60000
    for _ in range(200):
        server.send(big)
        if len(server.clients) < 3:
            break
        a.recv(1 << 20)
        b.recv(1 << 20)
    check(len(server.clients) == 2, "the client that stopped reading is dropped")
    for s in (a, b, c):
        s.close()

    # clients that hang up are forgotten without a line being sent
    e = socket.create_connection(("127.0.0.1", port), timeout=5)
    f = socket.create_connection(("127.0.0.1", port), timeout=5)
    wait_until(lambda: len(server.clients) == 4)
    e.close()
    wait_until(lambda: server.prune() or len(server.clients) <= 1)
    equal(len(server.clients), 1, "a client that hung up is pruned, one still connected is kept")
    f.close()

    nmea = receiver.LineServer(0, ending="\r\n")
    d = socket.create_connection(("127.0.0.1", nmea.listener.getsockname()[1]), timeout=5)
    wait_until(lambda: nmea.clients)
    nmea.send("$GPGGA,1*00")
    with d.makefile("rb") as stream:
        equal(stream.readline(), b"$GPGGA,1*00\r\n", "GPS lines end in CRLF, as before")
    d.close()


def main():
    test_bluetooth()
    test_radiotap()
    test_wifi()
    test_filter()
    test_feed()
    test_messages()
    test_settings()
    test_radios()
    test_setup()
    test_status()
    test_line_server()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
