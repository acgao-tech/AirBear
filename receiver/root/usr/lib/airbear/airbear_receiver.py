#
# AirBear receiver: settings, dongles, status and the line server, shared by the airbear command and the services.
#
# Nothing here needs more than the Python standard library, the rtl-sdr tools, and iw for the Wi-Fi adapter that
# Remote ID can use. (The radiosonde decoder, radiosonde_auto_rx, brings its own Python packages from Debian, and the
# DMR decoder, dsd-neo, its vocoder library linked in.)
#
from __future__ import annotations

import datetime
import errno
import fcntl
import glob
import json
import os
import re
import secrets
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass

VERSION = "@VERSION@"

CONFIG_PATH = "/etc/airbear/airbear.conf"
STATE_DIR = "/var/lib/airbear"
RUN_DIR = "/run/airbear"
ROLES_PATH = f"{STATE_DIR}/dongles.json"
GPS_STATUS_PATH = f"{RUN_DIR}/gps.json"
BLUETOOTH_STATUS_PATH = f"{RUN_DIR}/bluetooth.json"
RID_STATUS_PATH = f"{RUN_DIR}/rid.json"
SONDE_STATUS_PATH = f"{RUN_DIR}/sonde.json"
DATALINK_STATUS_PATH = f"{RUN_DIR}/datalink.json"
APRS_STATUS_PATH = f"{RUN_DIR}/aprs.json"
DMR_STATUS_PATH = f"{RUN_DIR}/dmr.json"
SPECTRUM_STATUS_PATH = f"{RUN_DIR}/spectrum.json"
READSB = "/usr/lib/airbear/readsb"
AISCATCHER = "/usr/lib/airbear/AIS-catcher"
DUMP978 = "/usr/lib/airbear/dump978-fa"
ACARSDEC = "/usr/lib/airbear/acarsdec"
DUMPVDL2 = "/usr/lib/airbear/dumpvdl2"
DIREWOLF_CONF = "/usr/lib/airbear/direwolf.conf"
DSDNEO = "/usr/lib/airbear/dsd-neo"

DEFAULTS = {
    "ADSB_DONGLE": "auto",
    "APRS_DONGLE": "auto",
    "AIS_DONGLE": "auto",
    "ACARS_DONGLE": "auto",
    "VDL2_DONGLE": "auto",
    "UAT_DONGLE": "auto",
    "SONDE_DONGLE": "auto",
    "DMR_DONGLE": "auto",
    "ADSB_JSON_INTERVAL": "1",
    "APRS_FREQUENCY": "144.39M",
    "LATITUDE": "",
    "LONGITUDE": "",
    "GPS_DEVICE": "auto",
    "BLUETOOTH_NAME": "AirBear Receiver",
    "ALLOW_SHUTDOWN": "yes",
    "RID_BLUETOOTH": "auto",
    "RID_WIFI_DEVICE": "auto",
    "RID_WIFI_CHANNELS": "6",
    "SONDE_FREQUENCIES": "scan",
    "SONDE_BAND": "400.05-406.0",
    "SONDEHUB_CALLSIGN": "",
    "SONDE_LOGS": "no",
    "SONDE_BIAS_TEE": "no",
    "ACARS_FREQUENCIES": "130.025 130.450 131.125 131.550 131.725",
    "VDL2_FREQUENCIES": "136.975 136.650 136.700 136.800",
    "ACARS_GAIN": "40",
    "VDL2_GAIN": "40",
    "DMR_FREQUENCY": "441.000M",
    "DMR_GAIN": "auto",
    "DMR_AUTO_PPM": "no",
    "DMR_VOICE": "yes",
    "SPECTRUM_DONGLE": "auto",
    "SPECTRUM_CENTER": "98.500M",
    "SPECTRUM_RATE": "2.048M",
    "SPECTRUM_GAIN": "auto",
    "SPECTRUM_MODE": "wfm",
    "SPECTRUM_VFO": "98.500M",
    "SPECTRUM_BANDWIDTH": "200000",
    "SPECTRUM_DEEMPH": "75",
    "FREQUENCY_CORRECTION": "auto",
}

# The feeds, their TCP ports (which the app expects) and their services. ADS-B also serves SBS on SBS_PORT, for older
# versions of the app and other software; UAT also serves dump978's raw frames on UAT_RAW_PORT, uplinks included,
# which the app reads for FIS-B (weather, TFRs and NOTAMs) and other tools can read too. ACARS and VDL2 are the
# messages aircraft exchange with their airlines and air traffic control, each from a dongle of its own (acarsdec and
# dumpvdl2), served by airbear-datalink. Sonde is radiosondes, the weather balloons, from radiosonde_auto_rx. DMR is
# DMR radios (Digital Mobile Radio) on one frequency, from dsd-neo: their positions, calls and messages. Spectrum is
# one dongle's open window, levels on 4420 and audio on 4421, from airbear-spectrum. Remote ID (drones) takes no
# dongle: airbear-rid listens with the Pi's Bluetooth and, when there is one, a Wi-Fi adapter in monitor mode.
FEEDS = [
    ("ADS-B", "adsb", 30047),
    ("APRS", "aprs", 8001),
    ("AIS", "ais", 5010),
    ("ACARS", "acars", 15550),
    ("VDL2", "vdl2", 15555),
    ("UAT", "uat", 30979),
    ("Sonde", "sonde", 4030),
    ("DMR", "dmr", 4410),
    ("Spectrum", "spectrum", 4420),
    ("Remote ID", "rid", 3411),
    ("GPS", "gps", 10110),
]

SBS_PORT = 30003
UAT_RAW_PORT = 30978

# The feeds that each take an RTL-SDR dongle, in the order a spare dongle is offered to them: the ones heard everywhere
# before the ones heard only in places. ACARS and VDL2 are heard wherever aircraft fly (near an airport, all the time),
# UAT only in the United States, sondes only a few hours a day and with a 400 MHz antenna, and DMR and Spectrum, last,
# only when someone chooses them (a DMR radio is heard only while it transmits, and a spectrum window has nothing to
# listen for), so a spare dongle goes everywhere else first. Listening overrides the order when two or more dongles are
# unexplained (except for sondes, DMR and Spectrum, which there's usually nothing to listen for: those dongles come
# from a choice in the app or setup, a serial number or airbear.conf). Before 1.7.0 the order was PREVIOUS_ROLES; an
# upgrade keeps a spare dongle's role from then (keep_spare_roles). DMR and Spectrum, added at the end, change no
# assignment. hinted_role does not infer Spectrum from a serial.
ROLES = ("adsb", "aprs", "ais", "acars", "vdl2", "uat", "sonde", "dmr", "spectrum")
PREVIOUS_ROLES = ("adsb", "aprs", "ais", "uat", "sonde")

# Seconds each dongle listens when working out which does what. A UAT ground station in range sends an uplink every
# second, aircraft or not, so ten seconds is plenty at 978 MHz.
DETECT_SECONDS = 20
UAT_DETECT_SECONDS = 10

# The channels the datalink listens use: VDL2 ground stations squitter on 136.975 MHz every few seconds everywhere, and
# 131.550 MHz is ACARS's primary channel worldwide (with 130.025, its second in North America, beside it).
VDL2_DETECT_FREQUENCY = "136.975"
ACARS_DETECT_FREQUENCIES = ("131.550", "130.025")


def log(message: str):
    print(message, file=sys.stderr, flush=True)


def sleep_forever(message: str):
    """For a service whose job is switched off (<ROLE>_DONGLE=none): says so, then runs doing nothing, rather than
    exiting for systemd to start it again."""
    log(message)
    while True:
        time.sleep(3600)


def receiver_time(now: float) -> str:
    """The receiver's clock (`now`) as the services' lines give it, as "received": ISO 8601 in UTC, to the millisecond,
    2026-10-30T19:44:52.731Z."""
    moment = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def changelog_version():
    """The version at the top of the changelog beside the source (debian/changelog), or None where there's none (as
    installed): VERSION is filled in only when the package is built."""
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "..", "debian", "changelog")
    try:
        with open(path) as f:
            return f.readline().split("(")[1].split(")")[0]
    except (OSError, IndexError):
        return None


def package_version() -> str:
    """The package's version: VERSION as built, or the changelog's when running from the source, or ""."""
    return VERSION if not VERSION.startswith("@") else changelog_version() or ""


#
# MARK: - Settings
#
def read_config(path: str = CONFIG_PATH) -> dict:
    """KEY=value lines, as a shell would read them, over the defaults."""
    config = dict(DEFAULTS)
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.split(" #", 1)[0].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                config[key.strip()] = value
    except FileNotFoundError:
        pass
    return config


def write_config_values(values: dict, path: str = CONFIG_PATH):
    """Sets KEY=value lines in place, keeping the comments, and appends keys that aren't there."""
    with open(path) as f:
        lines = f.read().splitlines()

    remaining = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if not line.lstrip().startswith("#") and "=" in line and key in remaining:
            lines[i] = f"{key}={quote(remaining.pop(key))}"
    lines += [f"{key}={quote(value)}" for key, value in remaining.items()]

    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def quote(value: str) -> str:
    return f'"{value}"' if re.search(r"[\s#\"']", value) else value


def is_yes(value: str) -> bool:
    return value.strip().lower() in ("yes", "true", "1", "on")


def read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path: str, value, mode: int = 0o644):
    """Replaces a file with `value` as JSON, all at once. The new file has a name no one else can have made (root
    writes into directories the airbear user owns: dongles.json, apply-result.json, admin.json), and it's readable by
    anyone unless `mode` says otherwise."""
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), mode)
            json.dump(value, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


#
# MARK: - Serving lines
#
# TCP keepalive on each client's connection: a phone or Mac that went away without a word (asleep, out of range, a VPN
# that dropped) is let go of after about two minutes, even on a feed that's quiet for hours, where no write would ever
# find it out.
KEEPALIVE_IDLE = 60
KEEPALIVE_INTERVAL = 10
KEEPALIVE_COUNT = 6


def keep_alive(conn: socket.socket):
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # (TCP_KEEPIDLE is Linux's name; a Mac, where the tests run too, calls it TCP_KEEPALIVE)
    for name, value in (("TCP_KEEPIDLE", KEEPALIVE_IDLE), ("TCP_KEEPALIVE", KEEPALIVE_IDLE),
                        ("TCP_KEEPINTVL", KEEPALIVE_INTERVAL), ("TCP_KEEPCNT", KEEPALIVE_COUNT)):
        option = getattr(socket, name, None)
        if option is not None:
            try:
                conn.setsockopt(socket.IPPROTO_TCP, option, value)
            except OSError:
                pass


def send_line(conn: socket.socket, data: bytes, timeout: float):
    """Send a complete line within one monotonic deadline, without blocking its reader."""
    view = memoryview(data)
    deadline = time.monotonic() + timeout
    while view:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([], [conn], [], left)[1]:
            raise TimeoutError(f"the client did not take a line in {timeout:g} seconds")
        try:
            sent = conn.send(view, socket.MSG_DONTWAIT)
        except BlockingIOError:
            continue
        if sent <= 0:
            raise ConnectionError("the client closed while a line was being sent")
        view = view[sent:]


# accept() can fail while the listener itself is fine: the service, or the whole system, out of file descriptors or
# kernel memory for a moment (a burst of connections), or a new connection that failed before it was taken (Linux hands
# its network errors on from accept(), to be retried). Each of these used to end the thread that accepts, leaving the
# port open, the kernel still completing every handshake, but no client ever greeted again while systemd said the
# service was running. Now accepting goes on after a short pause (so that being out of descriptors isn't a busy loop).
ACCEPT_RETRY_SECONDS = 0.1


def accept_connections(listener: socket.socket, take):
    """Accepts connections on `listener` until it's closed, handing each to `take(conn, address)` on this thread.
    A failure to accept is logged once, and again when it's over. A connection that `take` fails on is closed (and
    the failure logged, unless it was an OSError: the connection gone before it could be set up), so `take` must only
    keep a client once nothing more can fail, or let it go itself."""
    port = listener.getsockname()[1]
    failing = False
    while True:
        try:
            conn, address = listener.accept()
        except OSError as e:
            if listener.fileno() < 0:  # closed: the server is stopping
                return
            if not failing:
                log(f"Can't accept connections on TCP port {port} ({e.strerror or e}); trying again")
                failing = True
            time.sleep(ACCEPT_RETRY_SECONDS)
            continue
        if failing:
            log(f"Accepting connections on TCP port {port} again")
            failing = False
        try:
            take(conn, address)
        except OSError:
            conn.close()
        except Exception as e:  # a bug here mustn't stop the port greeting anyone else
            log(f"Couldn't take a connection on TCP port {port}: {e!r}")
            conn.close()


def tcp_listener(port: int, what: str = "serve", retry_seconds: float = 10) -> socket.socket:
    """A socket listening on TCP port `port`, IPv4 and IPv6, for LineServer and airbear-dmr's voice port. Another
    program (ser2net, say) may have the port: then this says so once ("Can't serve on TCP port 8001 yet", or whatever
    `what` the server does there) and waits for it, trying again every `retry_seconds`, rather than failing over and
    over."""
    listener = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    announced = False
    while True:
        try:
            listener.bind(("::", port))
            break
        except OSError as e:
            if not announced:
                log(f"Can't {what} on TCP port {port} yet ({e.strerror}); is another program using it?")
                announced = True
            time.sleep(retry_seconds)
    listener.listen(16)
    return listener


def request_lines(conn: socket.socket, longest: int):
    """The lines a client sends on `conn`, as they come, without their newlines and leaving out blank ones: a generator,
    for a server's thread that reads a client's requests (airbear-admin's, airbear-dmr's voice port's). It ends when the
    client hangs up, or sends a line longer than `longest` bytes (or that much without a newline), and when the
    server lets the client go, which shuts the socket down or closes it (recv() then gives nothing, or OSError, which
    the caller catches)."""
    buffer = b""
    while True:
        data = conn.recv(4096)
        if not data:
            return
        buffer += data
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if len(line) > longest:
                return
            if line.strip():
                yield line
        if len(buffer) > longest:
            return


class LineServer:
    """Serves lines of text on a TCP port, IPv4 and IPv6, to every client that connects: airbear-gps's NMEA and
    airbear-rid's JSON (and, with send_data(), airbear-aprs's KISS frames). send() hands a line to every client without
    waiting, from any thread; a client too far behind to take a whole line is dropped, and reconnects. `ending` ends
    each line. `greeting`, if given, is called as each client connects and returns a line to send it first, or None.
    While another program has the port, it waits for it (tcp_listener), trying every `retry_seconds`."""

    def __init__(self, port: int, ending: str = "\n", greeting=None, retry_seconds: int = 10):
        self.port = port
        self.ending = ending
        self.greeting = greeting
        self.clients = set()
        self.lock = threading.Lock()
        self.listener = tcp_listener(port, retry_seconds=retry_seconds)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        accept_connections(self.listener, self._take)

    def _take(self, conn: socket.socket, address):
        keep_alive(conn)
        conn.setblocking(False)
        with self.lock:
            # (the greeting made before the client is kept, so that one that fails leaves no client behind; under the
            # lock, so that no line goes out ahead of it)
            line = self.greeting() if self.greeting else None
            greeting = self._encode(line) if line is not None else None
            self.clients.add(conn)
            if greeting is not None:
                self._send(conn, greeting)

    def send(self, line: str):
        self.send_data(self._encode(line))

    def send_data(self, data: bytes):
        """Hands `data` to every client in one piece, as send() does a line: a whole KISS frame, say."""
        with self.lock:
            for conn in list(self.clients):
                self._send(conn, data)

    def prune(self):
        """Forgets clients that have hung up. send() finds them out too, but a feed that's often quiet (Remote ID
        with no drones about) would otherwise keep their sockets until the next line."""
        with self.lock:
            for conn in list(self.clients):
                try:
                    if conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) != b"":
                        continue
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    pass
                self.clients.discard(conn)
                conn.close()

    def _encode(self, line: str) -> bytes:
        return (line + self.ending).encode("ascii", "replace")

    def _send(self, conn: socket.socket, data: bytes):
        try:
            if conn.send(data) == len(data):
                return
        except OSError:
            pass
        # gone, or too far behind to take a whole line
        self.clients.discard(conn)
        conn.close()


#
# MARK: - Dongles
#
@dataclass
class Dongle:
    index: int
    name: str
    serial: str


def list_dongles() -> list[Dongle]:
    """The RTL-SDR dongles, in librtlsdr's order. Asking for a device that doesn't exist makes rtl_test list
    them all without opening any, so this works while they're in use."""
    try:
        out = subprocess.run(["rtl_test", "-d", "999"], capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return []
    dongles = []
    for line in (out.stdout + out.stderr).splitlines():
        m = re.match(r"^\s*(\d+):\s+(.*?),\s*SN:\s*(.*?)\s*$", line)
        if m:
            # names it couldn't read (no permission, say) come out as junk
            name, serial = (m.group(2).strip(), m.group(3)) if line.isprintable() else ("unknown", "")
            dongles.append(Dongle(int(m.group(1)), name, serial))
    return dongles


def device_spec(dongle: Dongle, dongles: list[Dongle]) -> str:
    """What to pass to -d: the serial number, unless another dongle shares it."""
    if sum(1 for d in dongles if d.serial == dongle.serial) == 1:
        return dongle.serial
    return str(dongle.index)


def soapy_device(dongle: Dongle, dongles: list[Dongle]) -> str:
    """The same choice as device_spec, the way SoapySDR's RTL-SDR module takes it (for dump978-fa): by serial
    number, or by librtlsdr's index when the serial isn't unique. A numeric serial such as 00000001 can't be told
    from an index later, so the choice is made here."""
    if dongle.serial and device_spec(dongle, dongles) == dongle.serial:
        return f"driver=rtlsdr,serial={dongle.serial}"
    return f"driver=rtlsdr,rtl={dongle.index}"


def has_duplicate_serials(dongles: list[Dongle]) -> bool:
    serials = [d.serial for d in dongles if d.serial]
    return len(set(serials)) != len(serials)


def hinted_role(serial: str):
    """Serial numbers people set themselves often say what the dongle is for."""
    s = serial.upper()
    if "UAT" in s or "978" in s:
        return "uat"
    if "ADSB" in s or "ADS-B" in s or "1090" in s:
        return "adsb"
    # (136 and 131, like 403 below, only in a serial with letters: a factory serial of digits says nothing)
    if "VDL" in s or ("136" in s and not s.isdigit()):
        return "vdl2"
    if "ACARS" in s or ("131" in s and not s.isdigit()):
        return "acars"
    if "AIS" in s or "162" in s:
        return "ais"
    if "APRS" in s or "144" in s:
        return "aprs"
    # (a factory serial of digits can't be a sonde dongle's, so 400 and 403 count only in one of letters too)
    if "SONDE" in s or "BALLOON" in s or (("403" in s or "400" in s) and not s.isdigit()):
        return "sonde"
    if "DMR" in s or (("441" in s or "440" in s) and not s.isdigit()):
        return "dmr"
    return None


def sonde_serial_problem(dongle: Dongle, dongles: list[Dongle]):
    """Why the sonde dongle can't be used, or None. radiosonde_auto_rx takes its dongle by serial number, so the serial
    has to be the dongle's own; and rtl_fm and rtl_power take a serial that reads as a number (00000001, say) for a
    dongle's position in USB order (librtlsdr's verbose_device_search tries the number first), which would be another
    dongle when there are two or more. "sudo airbear setup" gives the dongle a serial of its own."""
    if not dongle.serial:
        return "it has no serial number"
    if sum(1 for d in dongles if d.serial == dongle.serial) > 1:
        return f"another dongle has the same serial number, {dongle.serial}"
    if re.fullmatch(r"[+-]?(0[xX][0-9a-fA-F]+|[0-9]+)", dongle.serial.strip()):
        return f"its serial number, {dongle.serial}, is a number"
    return None


def dongle_key(dongle: Dongle, dongles: list[Dongle]) -> str:
    """How the roles file remembers a dongle: by serial, or by index when serials repeat."""
    return dongle.serial if device_spec(dongle, dongles) == dongle.serial else f"#{dongle.index}"


def remembered_roles(roles_file: dict | None = None) -> dict:
    """The roles dongles.json remembers, {dongle key: role or "none"}. A dongle given a new serial number that hasn't
    been replugged yet still reports its old one, so until it does, its old key keeps the role remembered under the
    new one ("renamed")."""
    roles_file = roles_file if roles_file is not None else (read_json(ROLES_PATH) or {})
    roles = dict(roles_file.get("roles") or {})
    for old, new in (roles_file.get("renamed") or {}).items():
        if new in roles and old not in roles:
            roles[old] = roles[new]
    return roles


def assign_roles(config: dict, dongles: list[Dongle], remembered: dict | None = None, order: tuple = ROLES):
    """Which dongle each role uses: {role: Dongle, None (waiting) or "none" (switched off)}, plus whether the
    choice needs detect_roles() to tell two or more unexplained dongles apart. A dongle serves one role; with fewer
    dongles than roles, the roles come in `order` (ROLES) and the rest wait."""
    result, needs_detection, _ = _assign(config, dongles, remembered, order)
    return result, needs_detection


def explain_roles(config: dict, dongles: list[Dongle], roles_file: dict | None = None) -> dict:
    """assign_roles' companion: the role each dongle has and why, {dongle key: (role or None, how)}. `how` is "conf"
    (airbear.conf names it), what dongles.json says of it ("chosen", "detected", "guessed", "kept"), "none" (chosen
    to be a spare, so it stays idle), "serial" (its serial number says so) or "leftover" (the one dongle left), or None
    for a dongle with no role."""
    roles_file = roles_file if roles_file is not None else (read_json(ROLES_PATH) or {})
    remembered = remembered_roles(roles_file)
    _, _, reasons = _assign(config, dongles, remembered)
    hows = roles_file.get("hows") or {}
    renamed = roles_file.get("renamed") or {}
    explained = {}
    for d in dongles:
        key = dongle_key(d, dongles)
        role, how = reasons.get(d.index, (None, None))
        if how == "remembered":
            how = "none" if role == "none" else \
                hows.get(key) or hows.get(renamed.get(key, "")) or roles_file.get("how") or "chosen"
        explained[key] = (role, how)
    return explained


def _assign(config: dict, dongles: list[Dongle], remembered: dict | None, order: tuple = ROLES):
    """assign_roles, with the reason for each dongle's role: {dongle index: (role, "conf", "remembered", "serial" or
    "leftover")}."""
    remembered = remembered if remembered is not None else remembered_roles()
    result = {}
    reasons = {}
    taken = set()

    # set in airbear.conf
    for role in order:
        setting = config.get(f"{role.upper()}_DONGLE", "auto").strip()
        if setting.lower() == "none":
            result[role] = "none"
        elif setting.lower() != "auto":
            match = next((d for d in dongles if d.serial == setting or str(d.index) == setting), None)
            result[role] = match
            if match:
                taken.add(match.index)
                reasons[match.index] = (role, "conf")

    # a dongle chosen to be a spare stays idle, rather than going to the first open role as the one left over
    for d in dongles:
        if d.index not in taken and remembered.get(dongle_key(d, dongles)) == "none":
            taken.add(d.index)
            reasons[d.index] = ("none", "remembered")

    free = [d for d in dongles if d.index not in taken]
    open_roles = [r for r in order if r not in result]

    # remembered from setup or detection, then hinted by the serial number
    for how, pick in (("remembered", lambda d: remembered.get(dongle_key(d, dongles))),
                      ("serial", lambda d: hinted_role(d.serial))):
        for d in list(free):
            role = pick(d)
            if role in open_roles:
                result[role] = d
                reasons[d.index] = (role, how)
                open_roles.remove(role)
                free.remove(d)

    # one dongle left: the first open role takes it
    needs_detection = False
    if open_roles and len(free) == 1:
        d = free.pop()
        result[open_roles[0]] = d
        reasons[d.index] = (open_roles.pop(0), "leftover")
    elif len(open_roles) >= 2 and len(free) >= 2:
        needs_detection = True

    for role in open_roles:
        result.setdefault(role, None)
    return result, needs_detection, reasons


def keep_spare_roles(previous: tuple = PREVIOUS_ROLES, dongles: list[Dongle] | None = None) -> dict:
    """On an upgrade that changed ROLES, remembers the role a spare dongle had by the order before (`previous`), so it
    keeps it: assign_roles gives the one dongle nothing else explains to the first open role without remembering it,
    and the first open role may now be another (ACARS rather than UAT, say). Dongles that airbear.conf, a serial
    number or dongles.json already place are left as they are. Returns what was remembered."""
    dongles = list_dongles() if dongles is None else dongles
    config = read_config()
    remembered = (read_json(ROLES_PATH) or {}).get("roles", {})
    before, _ = assign_roles(config, dongles, remembered, order=previous)
    now, _ = assign_roles(config, dongles, remembered, order=ROLES)
    kept = {}
    for role, choice in before.items():
        if isinstance(choice, Dongle) and now.get(role) != choice and dongle_key(choice, dongles) not in remembered \
                and hinted_role(choice.serial) is None:
            kept[dongle_key(choice, dongles)] = role
    if kept:
        previous_file = read_json(ROLES_PATH) or {}
        remember_roles(kept, previous_file.get("how") or "kept", previous_file.get("counts"),
                       hows={key: "kept" for key in kept})
    return kept


def count_adsb_messages(dongle: Dongle, dongles: list[Dongle], seconds: int = DETECT_SECONDS) -> int:
    """Valid ADS-B messages a dongle hears at 1090 MHz in a few seconds, or -1 if it couldn't be opened. Only the
    one with a 1090 MHz antenna hears many. The decoder checks each message's CRC, so noise doesn't count.

    The count is aircraft.json's "messages", readsb's running total, written every second. stats.json's totals move
    in ten-second buckets that line up with the clock, so a run of ten seconds or so saw anything from a second's
    messages to all of them there: listening on atc-pi2 counted 85 where its feed was taking 695."""
    os.makedirs(RUN_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="detect-", dir=RUN_DIR) as json_dir:
        try:
            proc = subprocess.run(
                ["timeout", str(seconds), READSB, "--quiet", "--device-type", "rtlsdr",
                 "--device", device_spec(dongle, dongles), "--write-json", json_dir, "--write-json-every", "1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            return -1
        if proc.returncode != 124:  # it should still be listening when timeout stops it
            return -1
        messages = (read_json(f"{json_dir}/aircraft.json") or {}).get("messages")
        if isinstance(messages, int):
            return messages
        total = (read_json(f"{json_dir}/stats.json") or {}).get("total", {})
        return int(total.get("messages_valid", total.get("messages", 0)))


def count_ais_messages(dongle: Dongle, seconds: int = DETECT_SECONDS, ppm: int = 0) -> int:
    """AIS messages a dongle hears at 162 MHz in a few seconds, or -1 if it couldn't be opened, corrected for its
    frequency error (`ppm`). Only one with a marine VHF antenna, near water, hears any. The decoder checks each
    message's CRC, so noise doesn't count."""
    try:
        proc = subprocess.run(
            ["timeout", str(seconds), AISCATCHER, f"-d:{dongle.index}"] + (["-p", str(ppm)] if ppm else []) +
            ["-o", "1", "-X", "off", "-gr", "tuner", "auto", "rtlagc", "on"],
            capture_output=True, text=True, errors="replace",
        )
    except OSError:
        return -1
    if proc.returncode not in (0, 124):  # it stops cleanly when timeout asks, or is stopped
        return -1
    return sum(1 for line in proc.stdout.splitlines() if line.startswith("!AIVD"))


def count_uat_messages(dongle: Dongle, dongles: list[Dongle], seconds: int = UAT_DETECT_SECONDS) -> int:
    """UAT messages a dongle hears at 978 MHz in a few seconds, or -1 if it couldn't be opened. A ground station in
    range sends an uplink every second, so in the United States the dongle with a 978 MHz antenna hears plenty
    (one with a 1090 MHz antenna hears some too, which is why ADS-B is worked out first). The decoder corrects
    each message with its Reed-Solomon code, so noise doesn't count."""
    try:
        proc = subprocess.run(
            ["timeout", str(seconds), DUMP978, "--sdr", soapy_device(dongle, dongles), "--format", "CS8", "--raw-stdout"],
            capture_output=True, text=True, errors="replace",
        )
    except OSError:
        return -1
    if proc.returncode != 124:  # it should still be listening when timeout stops it
        return -1
    return sum(1 for line in proc.stdout.splitlines() if line.startswith(("+", "-")))


def count_vdl2_messages(dongle: Dongle, seconds: int = DETECT_SECONDS, ppm: int = 0) -> int:
    """VDL2 frames a dongle hears at 136.975 MHz in a few seconds, or -1 if it couldn't be opened. Ground stations send
    a squitter there every few seconds, so near any airport the dongle with an airband antenna hears several. Each
    frame's CRC is checked, so noise doesn't count."""
    try:
        proc = subprocess.run(
            ["timeout", str(seconds), DUMPVDL2, "--rtlsdr", str(dongle.index), "--gain", "40"] +
            (["--correction", str(ppm)] if ppm else []) +
            ["--output", "decoded:json:file:path=-", f"{VDL2_DETECT_FREQUENCY}M"],
            capture_output=True, text=True, errors="replace",
        )
    except OSError:
        return -1
    if proc.returncode != 124:  # it should still be listening when timeout stops it
        return -1
    return sum(1 for line in proc.stdout.splitlines() if line.startswith('{"vdl2"'))


def count_acars_messages(dongle: Dongle, seconds: int = DETECT_SECONDS, ppm: int = 0) -> int:
    """ACARS messages a dongle hears at 131.550 and 130.025 MHz in a few seconds, or -1 if it couldn't be opened. Near
    an airport those channels are never quiet. Each message's CRC is checked, so noise doesn't count."""
    try:
        proc = subprocess.run(
            ["timeout", str(seconds), ACARSDEC, "--output", "json:file:path=-", "-g", "40"] +
            (["-p", str(ppm)] if ppm else []) + ["--rtlsdr", str(dongle.index), *ACARS_DETECT_FREQUENCIES],
            capture_output=True, text=True, errors="replace",
        )
    except OSError:
        return -1
    if proc.returncode != 124:  # it should still be listening when timeout stops it
        return -1
    return sum(1 for line in proc.stdout.splitlines() if line.startswith("{"))


def count_aprs_packets(dongle: Dongle, dongles: list[Dongle], seconds: int = 60, frequency: str | None = None,
                       ppm: int = 0) -> int:
    """APRS packets a dongle hears in a minute or so, or -1 if it couldn't be opened: rtl_fm on APRS_FREQUENCY,
    corrected for the dongle's frequency error (`ppm`), into Direwolf, which prints a line with each packet's audio
    level. Digipeaters near a receiver are heard every minute or
    so, and only a dongle with a 2 m antenna hears any. Direwolf checks each frame's CRC, so noise doesn't count."""
    frequency = frequency or read_config().get("APRS_FREQUENCY", "").strip() or DEFAULTS["APRS_FREQUENCY"]
    try:
        tuner = subprocess.Popen(["rtl_fm", "-d", device_spec(dongle, dongles)] + (["-p", str(ppm)] if ppm else []) +
                                 ["-f", frequency, "-"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return -1
    try:
        # (direwolf.conf serves nothing on the network: KISSPORT 0, AGWPORT 0)
        decoder = subprocess.Popen(["direwolf", "-c", DIREWOLF_CONF, "-t", "0", "-r", "24000", "-D", "1", "-"],
                                   stdin=tuner.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError:
        tuner.kill()
        tuner.wait()
        return -1
    tuner.stdout.close()  # Direwolf's now

    heard = [0]

    def read():
        for line in decoder.stdout:
            if b"audio level" in line:
                heard[0] += 1

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        # rtl_fm stops at once when it can't open the dongle (or when listening is cancelled)
        tuner.wait(seconds)
        opened = False
    except subprocess.TimeoutExpired:
        opened = True
    for process in (tuner, decoder):
        process.terminate()
    for process in (tuner, decoder):
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    reader.join(5)
    return heard[0] if opened else -1


# The bands listen_on() listens to, in order, and for how long: about 2 1/3 minutes in all, whatever the number of
# dongles, since every dongle listens at once. APRS takes a minute, since a digipeater near a receiver is heard every
# minute or so; sondes and DMR aren't listened for at all (a balloon is up a few hours a day, and a DMR radio is heard
# only while someone transmits).
LISTEN_BANDS = (("adsb", 10), ("uat", 10), ("vdl2", 20), ("acars", 20), ("ais", 20), ("aprs", 60))

# What a dongle has to hear to be suggested for a role, as detect_roles takes it, and to be said to hear the band.
LISTEN_THRESHOLDS = {"adsb": 10, "uat": 5, "ais": 5, "vdl2": 3, "acars": 3, "aprs": 1}
LISTEN_WORDS = {"adsb": "aircraft at 1090 MHz", "uat": "UAT at 978 MHz", "vdl2": "VDL2 at 136.975 MHz",
                "acars": "ACARS at 131 MHz", "ais": "ships at 162 MHz", "aprs": "APRS at 144 MHz"}


def listen_on(band: str, chosen: list[Dongle], dongles: list[Dongle], seconds: int, config: dict | None = None,
              reported=None, cancelled=None) -> dict:
    """Listens for one band on several dongles at once, {dongle key: count, or -1 if it couldn't be opened}, with the
    decoders the services use, each dongle corrected for its frequency error when it's been measured (a dongle 50 ppm
    off hears no APRS at all without). A dongle that couldn't be opened gets a second try, alone, once the others are
    done (unless listening was `cancelled`, a threading.Event, which stops the decoders the same way): on atc-pi2 one
    of two dump978-fa started together failed to open its dongle. `reported(key, count)` is called as each count comes
    in. The radio services must be stopped first, since they hold the dongles."""
    config = config or read_config()

    def ppm(d: Dongle) -> int:
        return applied_correction(d, dongles, config) or 0

    counters = {
        "adsb": lambda d: count_adsb_messages(d, dongles, seconds),
        "uat": lambda d: count_uat_messages(d, dongles, seconds),
        "vdl2": lambda d: count_vdl2_messages(d, seconds, ppm(d)),
        "acars": lambda d: count_acars_messages(d, seconds, ppm(d)),
        "ais": lambda d: count_ais_messages(d, seconds, ppm(d)),
        "aprs": lambda d: count_aprs_packets(d, dongles, seconds, config.get("APRS_FREQUENCY"), ppm(d)),
    }
    counts = {}
    lock = threading.Lock()

    def count(d: Dongle) -> int:
        try:
            return counters[band](d)
        except Exception as e:  # (one dongle's trouble shouldn't lose the others' counts)
            log(f"Listening for {role_name(band)} on dongle {d.index} failed: {e}")
            return -1

    def listen(d: Dongle, delay: float):
        time.sleep(delay)
        heard = count(d)
        if heard < 0 and len(chosen) > 1:
            return  # (tried again below, so it's reported once)
        with lock:
            counts[dongle_key(d, dongles)] = heard
        if reported:
            reported(dongle_key(d, dongles), heard)

    # SoapySDR, which dump978-fa opens its dongle through, opens every other free dongle for a moment while it looks
    # for its own, so the UAT listeners start a second apart (airbear-uat waits for the same reason)
    threads = [threading.Thread(target=listen, args=(d, n * 1.0 if band == "uat" else 0), daemon=True)
               for n, d in enumerate(chosen)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for d in chosen:
        if dongle_key(d, dongles) not in counts:
            counts[dongle_key(d, dongles)] = heard = -1 if cancelled and cancelled.is_set() else count(d)
            if reported:
                reported(dongle_key(d, dongles), heard)
    return counts


def stop_listening():
    """Stops the decoders listen_on() started (when listening is cancelled): this process's children, which `timeout`
    passes the signal on from. Linux only; there's nothing to stop elsewhere."""
    me = os.getpid()
    for path in glob.glob("/proc/[0-9]*/stat"):
        try:
            with open(path) as f:
                fields = f.read().rsplit(")", 1)[1].split()
            if int(fields[1]) == me:
                os.kill(int(path.split("/")[2]), 15)
        except (OSError, ValueError, IndexError):
            pass


def listing(words: list) -> str:
    """"a", "a and b", "a, b and c"."""
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + f" and {words[-1]}"


def suggest_roles(results: dict, current: dict | None = None):
    """From what each dongle heard, {key: {band: count}}, the role to suggest for each and what it hears:
    (suggested, verdicts). Each role goes to the dongle that hears it best when that's clear (detect_roles'
    thresholds, and at least four times the next dongle), in the order of ROLES, a dongle at most one role; two dongles
    that both hear VDL2 have airband antennas, so VDL2 takes the one that hears it best and ACARS the other, as in
    detect_roles. A dongle that hears next to nothing (nothing anywhere, or only a faint copy of what another hears
    far better) is suggested as a spare, unless it's the sonde, DMR or spectrum dongle (`current`, {key: role}): none of
    those is listened for. Listening never changes roles; the person applies the suggestion."""
    current = current or {}

    def count(key, band):
        return max(results[key].get(band, 0), 0)

    def ranked(band, keys):
        return sorted(keys, key=lambda k: count(k, band), reverse=True)

    def clear_winner(band, keys):
        order = ranked(band, keys)
        if not order:
            return None
        best = count(order[0], band)
        runner_up = count(order[1], band) if len(order) > 1 else 0
        return order[0] if best >= LISTEN_THRESHOLDS[band] and best >= 4 * runner_up and best > runner_up else None

    listened = {band for counts in results.values() for band in counts}
    suggested = {}
    free = list(results)
    for role in ROLES:
        if role not in listened or role in suggested.values():
            continue
        if role in ("acars", "vdl2") and {"acars", "vdl2"} <= listened:
            airband = [k for k in ranked("vdl2", free) if count(k, "vdl2") >= LISTEN_THRESHOLDS["vdl2"]]
            if len(airband) >= 2:
                for key, airband_role in zip(airband, ("vdl2", "acars")):
                    suggested[key] = airband_role
                    free.remove(key)
                continue
        winner = clear_winner(role, free)
        if winner:
            suggested[winner] = role
            free.remove(winner)

    verdicts = {}
    for key, counts in results.items():
        if counts and all(c < 0 for c in counts.values()):
            verdicts[key] = "couldn't be opened"
            continue
        heard = [LISTEN_WORDS[band] for band, _ in LISTEN_BANDS if band in counts and
                 count(key, band) >= LISTEN_THRESHOLDS[band] and
                 4 * count(key, band) >= max(count(k, band) for k in results)]
        verdicts[key] = "hears " + listing(heard) if heard else "hears next to nothing"
        if not heard and key not in suggested:
            if current.get(key) == "sonde":
                suggested[key] = "sonde"
                verdicts[key] += " (sondes aren't listened for)"
            elif current.get(key) == "dmr":
                suggested[key] = "dmr"
                verdicts[key] += " (DMR isn't listened for)"
            elif current.get(key) == "spectrum":
                suggested[key] = "spectrum"
                verdicts[key] += " (Spectrum isn't listened for)"
            else:
                suggested[key] = "none"
    return suggested, verdicts


def detect_roles(dongles: list[Dongle], progress=log, everything: bool = False):
    """Listens on the dongles to work out which does what, and remembers the answer: ADS-B goes to the one that
    hears aircraft at 1090 MHz; when UAT still wants a dongle and two or more are left, UAT goes to the one that
    hears ground stations and aircraft at 978 MHz; likewise VDL2 to the one that hears ground stations' squitters at
    136.975 MHz, and ACARS to the one that hears messages at 131.550 and 130.025 MHz; when APRS and AIS both still
    want a dongle and two or more are left, AIS goes to the one that hears ships at 162 MHz; the rest follow ROLES
    (ADS-B, APRS, AIS, ACARS, VDL2, UAT, Sonde, DMR, Spectrum). UAT, VDL2 and ACARS take a dongle by listening only when
    one clearly hears them, since there's nothing to hear without the antenna for it (or, for UAT, outside the United
    States). Sondes, DMR and Spectrum aren't listened for: a balloon is up only a few hours a day, a DMR radio is heard
    only while someone transmits, and a spectrum window has nothing to recognize, so their dongles come from setup, a
    serial number or airbear.conf, or are the last left.
    With four or five roles to tell apart this takes a few minutes. Dongles that airbear.conf or a serial number
    already places keep their roles, unless `everything` (setup, where the person confirms each). Returns what was
    decided, or None if a dongle couldn't be opened."""
    if everything:
        candidates, open_roles = sorted(dongles, key=lambda d: d.index), list(ROLES)
    else:
        assigned, _ = assign_roles(read_config(), dongles, remembered={})
        placed = {d.index for d in assigned.values() if isinstance(d, Dongle)}
        # a dongle chosen to be a spare isn't one to work out
        remembered = remembered_roles()
        placed |= {d.index for d in dongles if remembered.get(dongle_key(d, dongles)) == "none"}
        candidates = sorted((d for d in dongles if d.index not in placed), key=lambda d: d.index)
        open_roles = [r for r in ROLES if not isinstance(assigned.get(r), Dongle) and assigned.get(r) != "none"]

    counts = {d.index: {} for d in candidates}
    roles = {}
    heard = []  # the roles a dongle clearly won
    confident = True

    # `guess`: with no clear winner, the role takes the first dongle anyway. UAT, VDL2 and ACARS don't: outside the
    # United States nothing is heard at 978 MHz, nothing is heard on airband without an airband antenna, and they
    # shouldn't take a dongle that APRS or AIS would have had.
    def listen(role, what, count, enough, seconds=DETECT_SECONDS, guess=True):
        nonlocal confident
        for d in candidates:
            progress(f"Listening for {what} on dongle {d.index} ({d.serial or 'no serial'}) for {seconds} seconds...")
            counts[d.index][role] = count(d)
            if counts[d.index][role] < 0:
                progress(f"  couldn't open dongle {d.index}; is another program using it?")
                return False
            progress(f"  heard {counts[d.index][role]} {role_name(role)} messages")
        ranked = sorted(candidates, key=lambda d: counts[d.index][role], reverse=True)
        best, runner_up = counts[ranked[0].index][role], counts[ranked[1].index][role]
        sure = best >= enough and best >= 4 * max(runner_up, 1)
        if not sure and not guess:
            return True
        # no clear winner (nothing in range, or no antennas yet): keep librtlsdr's order
        pick = ranked[0] if sure else candidates[0]
        confident = confident and sure
        if sure:
            heard.append(role)
        roles[dongle_key(pick, dongles)] = role
        candidates.remove(pick)
        open_roles.remove(role)
        return True

    if "adsb" in open_roles and len(candidates) >= 2:
        if not listen("adsb", "aircraft", lambda d: count_adsb_messages(d, dongles), enough=10):
            return None
    if "uat" in open_roles and len(candidates) >= 2:
        if not listen("uat", "UAT ground stations and aircraft", lambda d: count_uat_messages(d, dongles), enough=5,
                      seconds=UAT_DETECT_SECONDS, guess=False):
            return None
    # VDL2 first: its ground stations' squitters are the surest tell, and an airband antenna hears ACARS too
    if "vdl2" in open_roles and len(candidates) >= 2:
        if not listen("vdl2", "VDL2 ground stations and aircraft", count_vdl2_messages, enough=3, guess=False):
            return None
        # two airband antennas both hear it: they hear ACARS as well, so VDL2 takes the one that hears it best and
        # ACARS the other
        ranked = sorted(candidates, key=lambda d: counts[d.index]["vdl2"], reverse=True)
        if "vdl2" in open_roles and "acars" in open_roles and len(ranked) >= 2 and \
                counts[ranked[1].index]["vdl2"] >= 3:
            for role, d in (("vdl2", ranked[0]), ("acars", ranked[1])):
                roles[dongle_key(d, dongles)] = role
                heard.append(role)
                candidates.remove(d)
                open_roles.remove(role)
    if "acars" in open_roles and len(candidates) >= 2:
        if not listen("acars", "ACARS messages", count_acars_messages, enough=3, guess=False):
            return None
    if "aprs" in open_roles and "ais" in open_roles and len(candidates) >= 2:
        if not listen("ais", "ships", count_ais_messages, enough=5):
            return None
    for role, d in zip(open_roles, candidates):
        roles[dongle_key(d, dongles)] = role

    remember_roles(roles, "detected" if confident else "guessed", counts)
    return {"roles": roles, "confident": confident, "heard": heard, "counts": counts}


def remember_roles(roles: dict, how: str, counts: dict | None = None, replace: bool = False,
                   hows: dict | None = None):
    """Keeps what was decided, by dongle: {key: role, or "none" for a spare that stays idle}. Other dongles' entries
    stay unless they claim a role decided here, so working out some of the dongles doesn't forget the rest; `replace`
    starts over (setup). `how` is why ("chosen", "detected", "guessed"), kept for each dongle in "hows" and for the
    file as a whole, which "airbear status" before 1.8.0 read; `hows` gives some of them another reason."""
    os.makedirs(STATE_DIR, exist_ok=True)
    previous = {} if replace else (read_json(ROLES_PATH) or {})
    old_roles = previous.get("roles") or {}
    old_hows = previous.get("hows") or {k: previous["how"] for k in old_roles if previous.get("how")}
    kept = {k: v for k, v in old_roles.items() if k not in roles and (v == "none" or v not in roles.values())}
    new_hows = {k: old_hows[k] for k in kept if k in old_hows} | {k: (hows or {}).get(k, how) for k in roles}
    value = {"roles": {**kept, **roles}, "how": how, "hows": new_hows, "counts": counts or {}, "time": int(time.time())}
    # dongles given a serial number and not yet replugged (write_serials)
    renamed = {old: new for old, new in (previous.get("renamed") or {}).items() if new in value["roles"]}
    if renamed:
        value["renamed"] = renamed
    write_json(ROLES_PATH, value)


#
# MARK: - Serial numbers
#
# Roles are remembered by serial number, so dongles that share one (most come with 00000001) can only be told apart by
# USB order, which changes when they're replugged; and the sonde dongle needs a serial that isn't a number. A serial
# number lives in the dongle's EEPROM, which it reads when it's plugged in, or when its USB device is reset.
#
USB_DEVICES = "/sys/bus/usb/devices"
USBDEVFS_RESET = 0x5514  # _IO('U', 20), from linux/usbdevice_fs.h
SERIAL_PATTERN = r"[A-Za-z0-9_-]{1,16}"

# The USB vendor and product ids librtlsdr takes for RTL-SDR dongles (its known_devices), as sysfs writes them.
RTLSDR_USB_IDS = {
    ("0bda", "2832"), ("0bda", "2838"), ("0413", "6680"), ("0413", "6f0f"), ("0458", "707f"), ("0ccd", "00a9"),
    ("0ccd", "00b3"), ("0ccd", "00b4"), ("0ccd", "00b5"), ("0ccd", "00b7"), ("0ccd", "00b8"), ("0ccd", "00b9"),
    ("0ccd", "00c0"), ("0ccd", "00c6"), ("0ccd", "00d3"), ("0ccd", "00d7"), ("0ccd", "00e0"), ("1554", "5020"),
    ("15f4", "0131"), ("15f4", "0133"), ("185b", "0620"), ("185b", "0650"), ("185b", "0680"), ("1b80", "d393"),
    ("1b80", "d394"), ("1b80", "d395"), ("1b80", "d397"), ("1b80", "d398"), ("1b80", "d39d"), ("1b80", "d3a4"),
    ("1b80", "d3a8"), ("1b80", "d3af"), ("1b80", "d3b0"), ("1d19", "1101"), ("1d19", "1102"), ("1d19", "1103"),
    ("1d19", "1104"), ("1f4d", "a803"), ("1f4d", "b803"), ("1f4d", "c803"), ("1f4d", "d286"), ("1f4d", "d803"),
}


def usb_dongles(root: str = USB_DEVICES) -> list[dict]:
    """The RTL-SDR dongles on USB as sysfs sees them, [{"port": "1-1", "serial", "bus", "device", "path"}], in the
    order librtlsdr numbers them: libusb finds devices in udev's order, which is by sysfs path, and lists the last
    found first, so the order is the paths' reversed (on atc-pi2, the dongle on 3-1 is dongle 0 and 1-1's is 1)."""
    found = []
    for path in glob.glob(f"{root}/*"):
        if ":" in os.path.basename(path):  # an interface, not a device
            continue

        def attribute(name):
            try:
                with open(f"{path}/{name}") as f:
                    return f.read().strip()
            except OSError:
                return ""

        if (attribute("idVendor"), attribute("idProduct")) in RTLSDR_USB_IDS:
            found.append({"port": os.path.basename(path), "serial": attribute("serial"), "bus": attribute("busnum"),
                          "device": attribute("devnum"), "path": os.path.realpath(path)})
    return sorted(found, key=lambda u: u["path"], reverse=True)


def usb_path(dongle: Dongle, dongles: list[Dongle], usb: list[dict] | None = None):
    """Where a dongle is on USB, {"port": "1-1", "node": "/dev/bus/usb/001/002"}, or None if that can't be told: by
    its serial number when it's its own, or, for dongles that share one, by the order librtlsdr lists them in, when
    sysfs lists the same serials in the same order."""
    usb = usb_dongles() if usb is None else usb
    found = None
    if dongle.serial and device_spec(dongle, dongles) == dongle.serial:
        matches = [u for u in usb if u["serial"] == dongle.serial]
        found = matches[0] if len(matches) == 1 else None
    else:
        ordered = sorted(dongles, key=lambda d: d.index)
        if [u["serial"] for u in usb] == [d.serial for d in ordered]:
            found = usb[ordered.index(dongle)]
    if not found or not found["bus"].isdigit() or not found["device"].isdigit():
        return None
    return {"port": found["port"], "node": f"/dev/bus/usb/{int(found['bus']):03d}/{int(found['device']):03d}"}


def reset_usb(node: str) -> bool:
    """Resets a dongle's USB device, as replugging it would, so that it reads its EEPROM (and a new serial number)
    again. The device node needs to be writable, which the rtl-sdr package's udev rule makes it for plugdev. A dongle
    that comes back with a new serial is a new device to the kernel, so the reset may say the old one has gone."""
    try:
        fd = os.open(node, os.O_WRONLY)
    except OSError:
        return False
    try:
        fcntl.ioctl(fd, USBDEVFS_RESET, 0)
    except OSError as e:
        return e.errno == errno.ENODEV
    finally:
        os.close(fd)
    return True


class DongleWatch:
    """Notices a dongle being unplugged, which rtl_fm doesn't: when its dongle goes, it logs "cb transfer status: 5,
    canceling..." and hangs, so a service that waits for it to exit never picks up the dongle plugged in instead (on
    atc-pi2, APRS went on holding a dongle that had been swapped out until it was restarted). Watches the dongle's USB
    device node, which goes when it's unplugged (one plugged in again gets a new one), or, when its node can't be told
    (dongles sharing a serial number in an order sysfs doesn't match), whether any dongle still has its serial."""

    def __init__(self, dongle: Dongle, dongles: list[Dongle], usb: list[dict] | None = None, root: str | None = None):
        self.root = root or USB_DEVICES
        usb = usb_dongles(self.root) if usb is None else usb
        path = usb_path(dongle, dongles, usb)
        self.node = path["node"] if path else None
        self.serial = dongle.serial

    def present(self) -> bool:
        if self.node:
            return os.path.exists(self.node)
        return any(u["serial"] == self.serial for u in usb_dongles(self.root))


def write_serials(serials: dict, dongles: list[Dongle], wait_seconds: float = 15):
    """Gives dongles new serial numbers, {dongle index: serial}: writes each to the dongle's EEPROM, resets its USB
    device so it reads it without being replugged, waits for them to come back, and moves each dongle's remembered
    role from its old key to its new one (dongle_key: a dongle whose twin was renamed changes key too). The radio
    services must be stopped, since they hold the dongles. Returns (replug, problems): whether some dongle has to be
    unplugged and plugged in again (its reset failed, or it came back with its old serial), and why a serial couldn't
    be written, for each one that couldn't."""
    usb = usb_dongles()
    by_index = {d.index: d for d in dongles}
    problems = []
    written = {}
    for index, serial in serials.items():
        problem = write_serial(by_index[index], serial)
        if problem:
            problems.append(f"dongle {index}: {problem}")
        else:
            written[index] = serial

    moves = serial_moves(written, dongles)
    reset = [index for index in written
             if (path := usb_path(by_index[index], dongles, usb)) and reset_usb(path["node"])]
    replug = len(reset) < len(written)
    if reset:
        wanted = {written[index] for index in reset}
        deadline = time.monotonic() + wait_seconds
        while not wanted <= {d.serial for d in list_dongles()}:
            if time.monotonic() > deadline:
                replug = True
                break
            time.sleep(1)
    if moves:
        move_remembered_roles(moves, pending=replug)
    return replug, problems


def serial_moves(serials: dict, dongles: list[Dongle]) -> dict:
    """How dongles' keys change when some get new serial numbers, {dongle index: serial}: {old key: new key}."""
    after = [Dongle(d.index, d.name, serials.get(d.index, d.serial)) for d in dongles]
    return {dongle_key(d, dongles): dongle_key(a, after) for d, a in zip(dongles, after)
            if dongle_key(d, dongles) != dongle_key(a, after)}


def move_remembered_roles(moves: dict, pending: bool = False):
    """Moves remembered roles from dongles' old keys to their new ones, {old: new}. `pending`: the dongles haven't been
    replugged yet, so they still report their old serials, and their old keys keep the roles too until they are
    (remembered_roles)."""
    roles_file = read_json(ROLES_PATH)
    if not roles_file:
        return
    new_keys = set(moves.values())

    def moved(entries):
        # an old entry under a key a dongle now takes is out of date
        return {moves.get(k, k): v for k, v in entries.items() if k in moves or k not in new_keys}

    roles_file["roles"] = moved(roles_file.get("roles") or {})
    if roles_file.get("hows"):
        roles_file["hows"] = moved(roles_file["hows"])
    renamed = {old: new for old, new in (roles_file.get("renamed") or {}).items() if old not in moves}
    if pending:
        renamed.update(moves)
    roles_file["renamed"] = renamed
    if not renamed:
        del roles_file["renamed"]
    write_json(ROLES_PATH, roles_file)
    move_corrections(moves, pending=pending)


#
# MARK: - Frequency correction
#
# A dongle's crystal is a few parts per million off, or 50 and more in one without a temperature-compensated crystal
# (atc-pi2's RTLADSB1), and the dongle tunes that far from the frequency it's asked for. That's nothing to ADS-B's and
# UAT's signals, which are a megahertz wide, but at 144 MHz it's 7 kHz, which kept atc-pi2 from decoding a single APRS
# packet in half an hour (and four in three minutes once corrected); AIS, ACARS, VDL2 and sondes, on narrow channels
# too, suffer the same way. So the services for those measure each dongle's error the first time they use it (rtl_test
# -p, which times the dongle's samples against the Pi's clock, so only while the clock is synchronized), remember it by
# dongle in corrections.json, and give it to their decoders. FREQUENCY_CORRECTION=off in airbear.conf corrects nothing.
CORRECTIONS_PATH = f"{STATE_DIR}/corrections.json"
CORRECTION_ROLES = ("aprs", "ais", "acars", "vdl2", "sonde", "dmr", "spectrum")
CORRECTION_SECONDS = 75
CORRECTION_READINGS = 4  # rtl_test -p reports every ten seconds; fewer than this is too short to trust
CORRECTION_LIMIT = 200  # ppm: more than any crystal is off, so a measurement that went wrong

# Dongles with a temperature-compensated crystal (TCXO), by the product rtl_test names: within a ppm or two, which
# nothing AirBear decodes minds, so they're neither measured nor corrected. rtl_test -p can't tell them apart from a
# fraction of a ppm anyway: on atc-pi2 it put a 0.5 ppm Nooelec SMArt v5 at 12 ppm over four minutes (7 over the usual
# 75 seconds), its ten-second readings wandering from -20 to +33, so "correcting" one only detunes it.
TCXO_DONGLES = ("NESDR SMArt", "NESDR SMArTee", "Blog V3", "Blog V4")


def has_tcxo(dongle: Dongle) -> bool:
    """Whether a dongle is one of TCXO_DONGLES ("Nooelec, NESDR SMArt v5", "RTLSDRBlog, Blog V3")."""
    return any(product.lower() in dongle.name.lower() for product in TCXO_DONGLES)


def clock_synchronized() -> bool:
    """Whether the Pi's clock is kept right (NTP), which rtl_test -p measures against."""
    try:
        out = subprocess.run(["timedatectl", "show", "--property=NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.stdout.strip() == "yes"


def correction_reading(output: str):
    """The error, in ppm, that rtl_test -p arrived at ("real sample rate: 2048107 current PPM: 52 cumulative PPM: 50"
    every ten seconds), or None if it didn't run long enough or the result can't be right."""
    readings = re.findall(r"cumulative PPM:\s*(-?\d+)", output)
    if len(readings) < CORRECTION_READINGS:
        return None
    ppm = int(readings[-1])
    return ppm if abs(ppm) <= CORRECTION_LIMIT else None


def measure_correction(dongle: Dongle, seconds: int = CORRECTION_SECONDS):
    """A dongle's frequency error in ppm, measured now (no decoder may have it open), or None."""
    try:
        proc = subprocess.run(["timeout", "-s", "INT", str(seconds), "rtl_test", "-d", str(dongle.index), "-p"],
                              capture_output=True, text=True, errors="replace", timeout=seconds + 15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return correction_reading(proc.stdout + proc.stderr)


def corrections(path: str | None = None) -> dict:
    """{dongle key: {"ppm": n, "measured": time}}, for the dongles measured so far."""
    value = read_json(path or CORRECTIONS_PATH)
    return value if isinstance(value, dict) else {}


def known_correction(key: str, path: str | None = None):
    """A dongle's remembered error in ppm, or None."""
    entry = corrections(path).get(key)
    return entry["ppm"] if isinstance(entry, dict) and isinstance(entry.get("ppm"), int) else None


def remember_correction(key: str, ppm: int, now: float | None = None, path: str | None = None):
    path = path or CORRECTIONS_PATH
    # (two services may each have measured their own dongle at the same moment)
    with open(f"{path}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = corrections(path)
        value[key] = {"ppm": int(ppm), "measured": int(now if now is not None else time.time())}
        write_json(path, value)


def move_corrections(moves: dict, pending: bool = False, path: str | None = None):
    """Moves remembered errors from dongles' old keys to their new ones, {old: new}, as their roles move: the error is
    the dongle's crystal's, whatever it's called. `pending`: the dongles still report their old serials until they're
    replugged, so the old keys keep theirs too."""
    path = path or CORRECTIONS_PATH
    value = corrections(path)
    moved = {new: value[old] for old, new in moves.items() if old in value}
    if not moved:
        return
    if not pending:
        value = {k: v for k, v in value.items() if k not in moves}
    write_json(path, {**value, **moved})


def corrects_frequencies(config: dict) -> bool:
    """Whether the services correct their dongles' frequency errors: anything but FREQUENCY_CORRECTION=off."""
    return config.get("FREQUENCY_CORRECTION", "auto").strip().lower() != "off"


def applied_correction(dongle: Dongle, dongles: list[Dongle], config: dict | None = None, path: str | None = None):
    """The correction in ppm a dongle's decoders are given: 0 for one with a TCXO, the remembered measurement for one
    without, or None when there's none: FREQUENCY_CORRECTION=off, or the dongle hasn't been measured yet."""
    config = config or read_config()
    if not corrects_frequencies(config):
        return None
    if has_tcxo(dongle):
        return 0
    return known_correction(dongle_key(dongle, dongles), path)


def role_dongle(role: str, config: dict | None = None):
    """The dongle a role has now, and the dongles it's among: (Dongle or None, dongles)."""
    dongles = list_dongles()
    choice = assign_roles(config or read_config(), dongles)[0].get(role)
    return (choice if isinstance(choice, Dongle) else None), dongles


def correction_for(role: str, config: dict | None = None, measure=measure_correction, now: float | None = None,
                   found: tuple | None = None) -> int:
    """The correction in ppm for the dongle a role has: remembered, or measured now and remembered (once a dongle, as
    its service starts, before its decoder opens the dongle), or 0 when there's none to give: the role doesn't need
    one, FREQUENCY_CORRECTION=off, the dongle has a TCXO, or it can't be measured yet (the clock isn't synchronized,
    or the dongle couldn't be opened; the next start tries again). `found` is the role's dongle and the dongles it's
    among, as wait_for_role_dongle gave them, from a service that has them already; otherwise this looks (role_dongle),
    which runs rtl_test."""
    config = config or read_config()
    if role not in CORRECTION_ROLES or not corrects_frequencies(config):
        return 0
    choice, dongles = found or role_dongle(role, config)
    if not isinstance(choice, Dongle):
        return 0
    ppm = applied_correction(choice, dongles, config)
    if ppm is not None:
        return ppm
    key = dongle_key(choice, dongles)
    name = choice.serial or f"#{choice.index}"
    if not clock_synchronized():
        log(f"Not measuring dongle {name}'s frequency error yet: the clock isn't synchronized")
        return 0
    log(f"Measuring dongle {name}'s frequency error ({CORRECTION_SECONDS} seconds, the first time only)")
    ppm = measure(choice)
    if ppm is None:
        log("Couldn't measure it; trying again next time")
        return 0
    remember_correction(key, ppm, now)
    log(f"Dongle {name} is {ppm} ppm off; correcting for that from now on")
    return ppm


def wait_for_dongle(role: str, as_index: bool = False, as_soapy: bool = False, as_serial: bool = False) -> str:
    """The -d argument for a role's dongle (its serial number, or its index with `as_index`, or SoapySDR's device
    string with `as_soapy`), or "none", once wait_for_role_dongle has it. `as_serial` (the sonde dongle) waits too
    while the dongle has no serial number of its own, and gives that."""
    choice, dongles = wait_for_role_dongle(role, own_serial=as_serial)
    if choice == "none":
        return "none"
    if as_serial:
        return choice.serial
    if as_soapy:
        return soapy_device(choice, dongles)
    return str(choice.index) if as_index else device_spec(choice, dongles)


def wait_for_role_dongle(role: str, own_serial: bool = False) -> tuple:
    """The dongle a role has and the dongles it's among, (Dongle, dongles), or ("none", dongles) when the role is
    switched off. Waits until the dongle is plugged in, and when two or more unexplained dongles appear, works out
    which is which (one service at a time). `own_serial` (the sonde dongle) waits too while the dongle has no serial
    number of its own (sonde_serial_problem). A service hands what this found on, to DongleWatch and correction_for,
    rather than each looking again: every look runs rtl_test, and airbear-aprs and airbear-dmr looked three times as
    they started."""
    announced = False
    refused = None
    while True:
        config = read_config()
        dongles = list_dongles()
        assigned, needs_detection = assign_roles(config, dongles)

        if needs_detection:
            os.makedirs(RUN_DIR, exist_ok=True)
            with open(f"{RUN_DIR}/dongles.lock", "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                # the other service may have just done it
                assigned, needs_detection = assign_roles(read_config(), dongles)
                if needs_detection and detect_roles(dongles) is None:
                    time.sleep(30)
            continue

        choice = assigned.get(role)
        if choice == "none":
            return "none", dongles
        if isinstance(choice, Dongle):
            problem = sonde_serial_problem(choice, dongles) if own_serial else None
            if problem is None:
                return choice, dongles
            if problem != refused:
                log(f"Can't use dongle {choice.index} for {role_name(role)}: {problem}. "
                    "Run: sudo airbear setup   to give it a serial number of its own.")
                refused = problem
            time.sleep(10)
            continue

        if not announced:
            log(f"Waiting for the {role_name(role)} dongle (see: airbear status)")
            announced = True
        time.sleep(10)


def role_name(role: str) -> str:
    return {"adsb": "ADS-B", "aprs": "APRS", "ais": "AIS", "acars": "ACARS", "vdl2": "VDL2", "uat": "UAT",
            "sonde": "Sonde", "dmr": "DMR", "spectrum": "Spectrum"}.get(role, role)


#
# MARK: - Location
#
def station_location(config: dict | None = None):
    """(latitude, longitude) from airbear.conf, or from the GPS when it has a fix, or None."""
    config = config or read_config()
    try:
        return float(config["LATITUDE"]), float(config["LONGITUDE"])
    except (KeyError, ValueError):
        pass
    gps = read_json(GPS_STATUS_PATH) or {}
    if gps.get("fix") and gps.get("latitude") is not None:
        return gps["latitude"], gps["longitude"]
    return None


#
# MARK: - Remote ID radios
#
# Remote ID takes no dongle. airbear-rid listens with the Pi's Bluetooth adapter (shared with the bridge) and with a
# Wi-Fi adapter that can listen in monitor mode, for the drones that broadcast over Wi-Fi. The Pi's own Wi-Fi can't
# (and usually carries its network connection), so that's a USB adapter.
#
MONITOR_INTERFACE = "airbear0"  # the monitor interface airbear-rid adds on the adapter's radio
ARPHRD_IEEE80211_RADIOTAP = 803  # /sys/class/net/<interface>/type of a monitor interface
NETWORKMANAGER_CONF = "/etc/NetworkManager/conf.d/airbear-rid.conf"


@dataclass
class WifiAdapter:
    interface: str  # wlan1
    phy: str  # phy1
    description: str  # "MediaTek MT7612U, mt76x2u"


def iw() -> str:
    return shutil.which("iw") or "/usr/sbin/iw"


def wireless_interfaces() -> dict:
    """The wireless network interfaces and their radios, {"wlan0": "phy0", ...}, leaving out monitor interfaces."""
    found = {}
    for path in sorted(glob.glob("/sys/class/net/*/phy80211")):
        interface = path.split("/")[4]
        try:
            with open(f"/sys/class/net/{interface}/type") as f:
                if int(f.read()) == ARPHRD_IEEE80211_RADIOTAP:
                    continue
        except (OSError, ValueError):
            continue
        found[interface] = os.path.basename(os.path.realpath(path))
    return found


def supports_monitor(phy_info: str) -> bool:
    """Whether `iw phy <phy> info` lists monitor among the supported interface modes."""
    modes = False
    for line in phy_info.splitlines():
        text = line.strip()
        if text == "Supported interface modes:":
            modes = True
        elif modes:
            if not text.startswith("* "):
                return False
            if text[2:].strip() == "monitor":
                return True
    return False


def monitor_capable(phy: str) -> bool:
    try:
        out = subprocess.run([iw(), "phy", phy, "info"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return supports_monitor(out.stdout)


def network_interfaces() -> set:
    """The interfaces carrying the Pi's default routes, IPv4 and IPv6: its network connection."""
    found = set()
    for family in ("-4", "-6"):
        try:
            out = subprocess.run(["ip", "-j", family, "route", "show", "default"], capture_output=True, text=True,
                                 timeout=5)
            found.update(route["dev"] for route in json.loads(out.stdout or "[]") if route.get("dev"))
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            pass
    return found


def has_address(interface: str) -> bool:
    """Whether an interface has an IPv4 address or a global IPv6 one: it's connected to some network."""
    try:
        out = subprocess.run(["ip", "-j", "addr", "show", "dev", interface], capture_output=True, text=True, timeout=5)
        links = json.loads(out.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return any(a.get("family") == "inet" or (a.get("family") == "inet6" and a.get("scope") == "global")
               for link in links for a in link.get("addr_info", []))


def wifi_adapter_description(interface: str) -> str:
    """What the adapter is: the USB product name and the driver, as far as the kernel knows them."""
    device = os.path.realpath(f"/sys/class/net/{interface}/device")
    driver = os.path.basename(os.path.realpath(f"{device}/driver")) if os.path.exists(f"{device}/driver") else ""
    names = []
    for part in ("manufacturer", "product"):
        try:
            # the network device hangs off the USB interface, whose parent is the USB device
            with open(f"{os.path.dirname(device)}/{part}") as f:
                names.append(f.read().strip())
        except OSError:
            pass
    name = " ".join(n for n in names if n)
    return ", ".join(part for part in (name, driver) if part) or "Wi-Fi adapter"


def remote_id_wifi_candidates() -> list:
    """The Wi-Fi adapters Remote ID could listen with: their radio can do monitor mode, and they're idle (not
    carrying the Pi's network connection, nor connected to any other network)."""
    network = network_interfaces()
    return [WifiAdapter(interface, phy, wifi_adapter_description(interface))
            for interface, phy in wireless_interfaces().items()
            if interface not in network and not has_address(interface) and monitor_capable(phy)]


def networkmanager_conf(interface: str, mac: str) -> str:
    return (f"# Written by \"airbear setup\": NetworkManager leaves alone the Wi-Fi adapter AirBear listens for drones\n"
            f"# with ({interface}), and no other. Setup removes it when it no longer uses the adapter, and so does\n"
            f"# purging AirBear.\n"
            f"[keyfile]\n"
            f"unmanaged-devices+=mac:{mac}\n")


def interface_mac(interface: str) -> str:
    with open(f"/sys/class/net/{interface}/address") as f:
        return f.read().strip().lower()


def leave_adapter_to_airbear(interface: str | None):
    """Has NetworkManager leave alone the Wi-Fi adapter Remote ID listens with (None: no adapter, so no file).
    NetworkManager doesn't touch the monitor interface, nor bring the adapter's own interface back up once it's down,
    but on Pi OS 13 it keeps a Wi-Fi P2P device on every adapter it manages, through wpa_supplicant, and while that's
    there the radio can't be tuned. So a file in NetworkManager's conf.d marks that one adapter unmanaged, by its MAC
    address. It's the one file AirBear writes outside its own; purging the package removes it."""
    if not os.path.isdir(os.path.dirname(os.path.dirname(NETWORKMANAGER_CONF))):
        return  # no NetworkManager
    try:
        if interface:
            mac = interface_mac(interface)
            os.makedirs(os.path.dirname(NETWORKMANAGER_CONF), exist_ok=True)
            tmp = f"{NETWORKMANAGER_CONF}.tmp"
            with open(tmp, "w") as f:
                f.write(networkmanager_conf(interface, mac))
            os.chmod(tmp, 0o644)
            os.replace(tmp, NETWORKMANAGER_CONF)
        elif os.path.exists(NETWORKMANAGER_CONF):
            os.remove(NETWORKMANAGER_CONF)
        else:
            return
    except OSError as e:
        print(f"(Couldn't update {NETWORKMANAGER_CONF}: {e.strerror})")
        return
    try:
        subprocess.run(["nmcli", "general", "reload", "conf"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def remote_id_channels(setting: str) -> list:
    """RID_WIFI_CHANNELS: "6", or a list such as "6,149" or "1,6,11". Anything unreadable is 6, the channel the
    standard names."""
    channels = []
    for part in re.split(r"[\s,]+", setting.strip()):
        if part.isdigit() and 1 <= int(part) <= 196 and int(part) not in channels:
            channels.append(int(part))
    return channels or [6]


def channels_text(channels: list) -> str:
    """The channels in words: "channel 6", "channels 6 and 149", "channels 1, 6 and 11"."""
    if len(channels) == 1:
        return f"channel {channels[0]}"
    return "channels " + ", ".join(str(c) for c in channels[:-1]) + f" and {channels[-1]}"


#
# MARK: - Radiosondes
#
# airbear-sonde runs radiosonde_auto_rx on the sonde dongle, scanning SONDE_BAND or watching SONDE_FREQUENCIES.
#
SONDE_BAND = (400.05, 406.0)  # the meteorological aids band, as auto_rx's scanner takes it
SONDE_LIMITS = (400.0, 406.1)  # what a setting may ask for


def sonde_band(setting: str) -> tuple:
    """SONDE_BAND: "400.05-406.0", the scan's limits in MHz. Anything unreadable, or outside 400 to 406 MHz, is the
    whole band."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:-|to|,)\s*(\d+(?:\.\d+)?)\s*", setting or "")
    if m:
        low, high = float(m.group(1)), float(m.group(2))
        if SONDE_LIMITS[0] <= low < high <= SONDE_LIMITS[1]:
            return low, high
    return SONDE_BAND


def sonde_frequencies(setting: str) -> list:
    """SONDE_FREQUENCIES: "scan" (an empty list), or the frequencies to watch in MHz, such as "403.01" or
    "403.01,404.5". Anything that isn't a frequency in the band is left out, and nothing left means scan."""
    frequencies = []
    for part in re.split(r"[\s,;]+", (setting or "").strip()):
        try:
            value = round(float(part.rstrip("Mm")), 4)
        except ValueError:
            continue
        if SONDE_LIMITS[0] <= value <= SONDE_LIMITS[1] and value not in frequencies:
            frequencies.append(value)
    return frequencies


def megahertz(value: float) -> str:
    """A band edge in MHz as people write it: 400.05, 406."""
    return f"{value:.3f}".rstrip("0").rstrip(".")


def sonde_mode_text(frequencies: list, band: tuple) -> str:
    """"scanning 400.05 to 406 MHz", "watching 403.010 MHz", "watching 403.010 and 404.500 MHz"."""
    if not frequencies:
        return f"scanning {megahertz(band[0])} to {megahertz(band[1])} MHz"
    texts = [f"{f:.3f}" for f in frequencies]
    if len(texts) == 1:
        return f"watching {texts[0]} MHz"
    return "watching " + ", ".join(texts[:-1]) + f" and {texts[-1]} MHz"


def sondehub_callsign(setting: str):
    """SONDEHUB_CALLSIGN, if it's one SondeHub would take (letters, digits, -, _ and /), or None: share nothing."""
    value = (setting or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9/_-]{3,20}", value) else None


def sonde_serial(sonde_id: str, sonde_type: str = "") -> str:
    """The serial SondeHub knows a sonde by, from auto_rx's id and type, as auto_rx's SondeHub uploader works it out
    (autorx/sondehub.py): an RS41's or RS92's id is its serial, M10, M20 and MRZ lose their first four characters
    (M20-123456789 is 123456789), and the rest lose their type prefix (DFM-26038231 is 26038231)."""
    kind = (sonde_type or "").upper()
    if kind.startswith(("RS41", "RS92", "RD94", "RD41", "CF6", "GTH", "SRSC50")) or "-" not in sonde_id:
        return sonde_id
    if kind.startswith(("M10", "M20", "MRZ")) or sonde_id.startswith(("M10-", "M20-", "MRZ-")):
        return sonde_id[4:]
    return sonde_id.split("-")[1]


def sonde_detail(status: dict | None) -> str:
    """The Sonde line's detail, from airbear-sonde's status file: the sonde it's hearing, with its height and climb,
    or what it's decoding, or what it's scanning or watching."""
    if not status:
        return "starting"
    now = status.get("time") or time.time()
    heard = sorted((s for s in status.get("sondes", []) if now - s.get("last", 0) <= 60),
                   key=lambda s: s.get("last", 0), reverse=True)
    if heard:
        s = heard[0]
        detail = f"{s.get('subtype') or s.get('type') or 'sonde'} {sonde_serial(s.get('id', ''), s.get('type', ''))}"
        if s.get("frequency"):
            detail += f" at {s['frequency']:.3f} MHz"
        if s.get("altitude") is not None:
            detail += f", {s['altitude'] / 1000:.1f} km"
        climb = s.get("climb")
        if climb is not None and climb >= 0.5:
            detail += f", climbing {climb:.1f} m/s"
        elif climb is not None and climb <= -0.5:
            detail += f", descending {-climb:.1f} m/s"
        if len(heard) > 1:
            detail += f", and {len(heard) - 1} other{'s' if len(heard) > 2 else ''}"
    elif status.get("decoding"):
        decoding = status["decoding"]
        detail = f"decoding {decoding.get('type') or 'a sonde'} at {decoding.get('frequency', 0):.3f} MHz"
    else:
        detail = status.get("mode") or "starting"
    if status.get("sondehub"):
        detail += f", sharing with SondeHub as {status['sondehub']}"
    return detail


#
# MARK: - ACARS and VDL2
#
# airbear-acars runs acarsdec on the ACARS dongle and airbear-vdl2 runs dumpvdl2 on the VDL2 dongle; each sends its
# JSON to airbear-datalink over UDP on 127.0.0.1, which serves it on TCP ports 15550 (ACARS) and 15555 (VDL2).
#
ACARS_PORT = 15550
VDL2_PORT = 15555
DATALINK_PORTS = {"acars": ACARS_PORT, "vdl2": VDL2_PORT}

# The channels each region's aircraft use, as the community lists them: ACARS's must lie within about 1.7 MHz of each
# other for one dongle, and VDL2's within about 1 MHz.
DATALINK_REGIONS = [
    ("North America", "130.025 130.450 131.125 131.550 131.725", "136.975 136.650 136.700 136.800"),
    ("Europe", "131.525 131.550 131.725 131.825 131.850", "136.975 136.725 136.775 136.875"),
    ("Japan", "131.450", "136.975"),
]
DATALINK_LIMITS = {"acars": (118.0, 137.0, 1.7), "vdl2": (136.0, 137.0, 1.0)}


def datalink_frequencies(role: str, setting: str) -> list:
    """ACARS_FREQUENCIES or VDL2_FREQUENCIES: frequencies in MHz, separated by spaces or commas, such as "131.550
    130.025". Anything outside the band, or too far from the first frequency for one dongle to cover, is left out;
    nothing left means the default list."""
    low, high, span = DATALINK_LIMITS[role]
    frequencies = []
    for part in re.split(r"[\s,;]+", (setting or "").strip()):
        try:
            value = round(float(part.rstrip("Mm")), 3)
        except ValueError:
            continue
        if low <= value <= high and value not in frequencies and \
                all(abs(value - f) <= span for f in frequencies):
            frequencies.append(value)
    if not frequencies and setting != DEFAULTS[f"{role.upper()}_FREQUENCIES"]:
        return datalink_frequencies(role, DEFAULTS[f"{role.upper()}_FREQUENCIES"])
    return frequencies


def datalink_gain(setting: str):
    """ACARS_GAIN or VDL2_GAIN: dB from 0 to 49.6, or None for the tuner's automatic gain ("auto"). Anything else is 40,
    the default: automatic gain near a busy airport overloads the dongle."""
    value = (setting or "").strip().lower()
    if value == "auto":
        return None
    try:
        gain = float(value)
    except ValueError:
        return 40.0
    return gain if 0 <= gain <= 49.6 else 40.0


def tuning_arguments(role: str, config: dict) -> list:
    """The gain and frequency arguments for a datalink decoder, from airbear.conf: acarsdec takes "-g" and MHz (and
    "-g -10" for automatic gain); dumpvdl2 takes "--gain" (left out for automatic gain) and Hz."""
    frequencies = datalink_frequencies(role, config.get(f"{role.upper()}_FREQUENCIES", ""))
    gain = datalink_gain(config.get(f"{role.upper()}_GAIN", "40"))
    if role == "acars":
        return ["-g", "-10" if gain is None else f"{gain:g}"] + [f"{f:.3f}" for f in frequencies]
    return ([] if gain is None else ["--gain", f"{gain:g}"]) + [str(int(round(f * 1e6))) for f in frequencies]


def frequencies_text(frequencies: list) -> str:
    """"131.550 MHz", "136.975, 136.650 and 136.700 MHz"."""
    texts = [f"{f:.3f}" for f in frequencies]
    if len(texts) <= 1:
        return f"{''.join(texts)} MHz"
    return ", ".join(texts[:-1]) + f" and {texts[-1]} MHz"


def datalink_detail(role: str, status: dict | None, config: dict, now: float | None = None) -> str:
    """The ACARS or VDL2 line's detail, after the dongle: the channels, then the messages in the last minute, or when
    the last one came, from airbear-datalink's status file."""
    frequencies = datalink_frequencies(role, config.get(f"{role.upper()}_FREQUENCIES", ""))
    detail = f"on {frequencies_text(frequencies)}"
    link = ((status or {}).get("links") or {}).get(role)
    if not status or not link:
        return detail
    now = now if now is not None else (status.get("time") or time.time())
    minute = link.get("minute") or 0
    last = link.get("last")
    if minute:
        detail += f", {minute} message{'s' if minute != 1 else ''} in the last minute"
    elif last:
        detail += f", last message {age_text(now - last)} ago"
    else:
        detail += ", nothing heard yet"
    if link.get("malformed"):
        detail += f" ({link['malformed']} unreadable)"
    return detail


def age_text(seconds: float) -> str:
    """"45 s", "12 min", "3 h"."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 2 * 86400:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} days"


#
# MARK: - DMR
#
# airbear-dmr runs dsd-neo on the DMR dongle, tuned to DMR_FREQUENCY, and serves the DMR radios it hears (positions,
# calls, text messages) on TCP port 4410, and their calls' voice on 4411. DMR decodes only within about 2 kHz of its
# channel, 4.5 ppm at 441 MHz, so it wants a dongle with a TCXO: rtl_test -p can't measure a generic dongle's error that
# closely (Docs/DMR.md, 2.5).
#
DMR_PORT = 4410
DMR_VOICE_PORT = 4411  # the calls' voice, which airbear-dmr keeps in memory for an hour (DMR_VOICE=no turns it off)
DMR_BANDS = ((136.0, 174.0), (400.0, 480.0))  # MHz: a DMR handheld's two bands, well within an RTL-SDR's range
# dB: dsd-neo's rtl input takes 0 to 49, and 0 may mean the tuner's own AGC there. A whole number, as the gains
# airbear-dmr puts on dsd-neo's command line are (its clip guard keeps them at least this)
DMR_LEAST_GAIN = 1
DMR_RECENT_CLIP = 600  # seconds the status line mentions clipping for
DMR_FAR_CARRIER = 1500  # Hz: radios' carriers this far off, on average, say the dongle is off

# The channels setup and the app offer for DMR_FREQUENCY ([title, value]), which a later version can grow by region,
# and what the app offers for DMR_GAIN and DMR_VOICE.
DMR_CHANNELS = [
    ("US national simplex calling channel", "441.000M"),
]
DMR_GAIN_CHOICES = [
    ("Automatic (lowers itself if the signal overloads the dongle)", "auto"),
    ("3 dB: a radio nearby", "3"),
    ("10 dB", "10"),
    ("20 dB", "20"),
    ("30 dB: distant radios", "30"),
    ("40 dB", "40"),
]
DMR_VOICE_CHOICES = [
    ("On (the last hour of calls kept in memory, never written to a file)", "yes"),
    ("Off (calls and positions without their voice)", "no"),
]


# With DMR_GAIN=auto, the gain each dongle settled at, and its clip guard's ceiling (the gain it last stepped down from,
# when it may go back up to it, and the back-off that holds it there), {dongle key: {"gain": dB, "time": when,
# "ceiling": dB, "until": when, "backoff": seconds}}, so a restart starts there rather than overloading the dongle
# again. airbear apply forgets it whenever the app sets DMR_GAIN, once airbear-dmr has stopped, so choosing "auto"
# again starts over from 20 dB.
DMR_GAIN_PATH = f"{STATE_DIR}/dmr.json"


def _dmr_memory(key: str, path: str | None) -> dict:
    value = read_json(path or DMR_GAIN_PATH)
    entry = value.get(key) if isinstance(value, dict) else None
    return entry if isinstance(entry, dict) else {}


def _a_number(value) -> bool:
    """A JSON number that's finite (json.loads takes NaN and Infinity; math.isfinite raises on an integer too long for a
    float)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and \
        abs(value) != float("inf")


def remembered_dmr_gain(key: str, path: str | None = None):
    """The gain a dongle last settled at with DMR_GAIN=auto, or None."""
    gain = _dmr_memory(key, path).get("gain")
    return gain if _a_number(gain) else None


def remembered_dmr_ceiling(key: str, path: str | None = None):
    """The ceiling a dongle's clip guard remembered with its gain, {"ceiling": dB, "until": when, "backoff": seconds},
    or None."""
    entry = _dmr_memory(key, path)
    ceiling = {name: entry.get(name) for name in ("ceiling", "until", "backoff")}
    return ceiling if all(_a_number(value) for value in ceiling.values()) else None


def remember_dmr_gain(key: str, gain: float, now: float | None = None, path: str | None = None,
                      ceiling: dict | None = None):
    """The gain a dongle's clip guard changed to, and its ceiling (ClipGuard.memory()), if it has one."""
    path = path or DMR_GAIN_PATH
    value = read_json(path)
    value = value if isinstance(value, dict) else {}
    value[key] = {"gain": gain, "time": int(now if now is not None else time.time())} | (ceiling or {})
    write_json(path, value)


def forget_dmr_gains(path: str | None = None):
    try:
        os.remove(path or DMR_GAIN_PATH)
    except OSError:
        pass


def dmr_frequency(setting: str):
    """DMR_FREQUENCY in Hz ("441.000M" is 441000000), or None if it isn't one the app could set: MHz with up to five
    decimals and an M, in one of DMR_BANDS."""
    value = (setting or "").strip()
    if not re.fullmatch(SETTINGS["DMR_FREQUENCY"][0], value):
        return None
    megahertz_ = float(value[:-1])
    if not any(low <= megahertz_ <= high for low, high in DMR_BANDS):
        return None
    return int(round(megahertz_ * 1e6))


def dmr_frequency_text(hertz: int) -> str:
    """"441.000 MHz", "440.7125 MHz": three decimals at least, and as many more as it has."""
    text = f"{hertz / 1e6:.5f}".rstrip("0")
    whole, _, decimals = text.partition(".")
    return f"{whole}.{decimals.ljust(3, '0')} MHz"


def dmr_detail(status: dict | None, config: dict, now: float | None = None) -> str:
    """The DMR line's detail, after the dongle: the frequency and the gain, then what was heard in the last hour and
    from how many radios, or when the last thing was, from airbear-dmr's status file; and a word when the dongle
    clipped lately (a radio nearby, too strong for the gain), or the radios' carriers came in well off the channel (a
    dongle without a TCXO)."""
    frequency = (status or {}).get("frequency") or dmr_frequency(config.get("DMR_FREQUENCY", ""))
    detail = f"on {dmr_frequency_text(frequency)}" if frequency else \
        f"on {config.get('DMR_FREQUENCY', DEFAULTS['DMR_FREQUENCY']).strip()}"
    if not status:
        return detail
    now = now if now is not None else (status.get("time") or time.time())
    auto = status.get("gain") == "auto"
    if isinstance(status.get("gainNow"), (int, float)):
        detail += f", gain {status['gainNow']:g} dB" + (" (auto)" if auto else "")

    counts = [(status.get("positionsHour") or 0, "position"), (status.get("callsHour") or 0, "call"),
              (status.get("textsHour") or 0, "text"), (status.get("dataHour") or 0, "data packet")]
    heard = [f"{n} {word}{'s' if n != 1 else ''}" for n, word in counts if n]
    radios = sum(1 for radio in (status.get("radios") or {}).values()
                 if isinstance(radio, dict) and now - (radio.get("last") or 0) <= 3600)
    if heard:
        detail += f", {listing(heard)} in the last hour"
        if radios:
            detail += f", from {radios} radio{'s' if radios != 1 else ''}"
    else:
        detail += quiet_text(status, now, "last heard")

    clipping = status.get("clipping") or {}
    if isinstance(clipping.get("last"), (int, float)) and now - clipping["last"] <= DMR_RECENT_CLIP:
        # (with "auto" the service lowers the gain itself, if the clipping keeps it from decoding)
        detail += f", clipping {age_text(now - clipping['last'])} ago" + ("" if auto else ": lower DMR_GAIN")
    cfo = status.get("cfo")
    if isinstance(cfo, (int, float)) and abs(cfo) > DMR_FAR_CARRIER:
        detail += f", carrier {abs(cfo) / 1000:.1f} kHz off: a dongle without a TCXO?"
    return detail


def dmr_voice_detail(status: dict | None, config: dict) -> str:
    """The DMR line's word on voice, after the rest: "voice off" (DMR_VOICE=no), or "voice on 4411", with its clients,
    how many listen live, and the calls whose voice is kept in memory, from airbear-dmr's status file while it runs."""
    if config.get("DMR_VOICE", DEFAULTS["DMR_VOICE"]).strip().lower() == "no":
        return "voice off"
    detail = f"voice on {DMR_VOICE_PORT}"
    voice = (status or {}).get("voice")
    if not isinstance(voice, dict):
        return detail
    clients, live, calls = voice.get("clients") or 0, voice.get("live") or 0, voice.get("calls") or 0
    if clients:
        detail += f", {clients} client{'s' if clients != 1 else ''}" + (f" ({live} listening live)" if live else "")
    if calls:
        detail += f", {calls} call{'s' if calls != 1 else ''} kept ({age_text(voice.get('seconds') or 0)} of speech)"
    return detail


#
# MARK: - Spectrum
#
# airbear-spectrum keeps one dongle for a window about 2 MHz wide and serves the levels (dBFS) on 4420 and, when an
# app asks, the audio on 4421. The center is 98.500 MHz until someone moves it. Nothing is listened for: the role is
# chosen, like DMR. The clip guard's last gain is /var/lib/airbear/spectrum.json; airbear apply deletes it when the
# gain is set, once airbear-spectrum has stopped, so "auto" starts fresh at 29 dB (Docs/Spectrum.md section 4.6).
#
SPECTRUM_PORT = 4420
SPECTRUM_AUDIO_PORT = 4421
SPECTRUM_GAIN_PATH = f"{STATE_DIR}/spectrum.json"
SPECTRUM_SETTINGS_PATH = f"{STATE_DIR}/spectrum-settings.json"
SPECTRUM_RUNTIME_KEYS = ("SPECTRUM_CENTER", "SPECTRUM_VFO", "SPECTRUM_RATE", "SPECTRUM_GAIN",
                         "SPECTRUM_MODE", "SPECTRUM_BANDWIDTH", "SPECTRUM_DEEMPH")
SPECTRUM_RATE_HZ = {
    "1.024M": 1024000,
    "1.536M": 1536000,
    "1.920M": 1920000,
    "2.048M": 2048000,
    "2.400M": 2400000,
}
SPECTRUM_MODES = ("wfm", "nfm", "am", "usb", "lsb", "cw", "dmr", "dstar", "ysf", "p25", "nxdn", "m17", "auto", "off")
SPECTRUM_MODE_LABELS = {
    "wfm": "WFM", "nfm": "NFM", "am": "AM", "usb": "USB", "lsb": "LSB", "cw": "CW", "dmr": "DMR",
    "dstar": "D-STAR", "ysf": "YSF", "p25": "P25", "nxdn": "NXDN", "m17": "M17", "auto": "auto", "off": "off",
}
# Until airbear-pan has reported the open dongle's range. 24–1766 MHz is the RTL-SDR's usual window.
SPECTRUM_HZ = (24_000_000, 1_766_000_000)


def spectrum_hertz(setting: str):
    """A spectrum center or VFO in Hz ("98.500M" is 98500000), or None. Megahertz, up to six decimals, suffix M,
    between 24 and 1766 until a dongle has reported a tighter range."""
    value = (setting or "").strip()
    if not re.fullmatch(r"\d{1,4}(\.\d{1,6})?M", value):
        return None
    megahertz_ = float(value[:-1])
    if not 24 <= megahertz_ <= 1766:
        return None
    return int(round(megahertz_ * 1e6))


def spectrum_hz_text(hertz: int) -> str:
    """"98.500M", airbear.conf's form: three decimals at least, trailing zeros of a finer fraction kept up to six."""
    text = f"{hertz / 1e6:.6f}".rstrip("0")
    whole, _, decimals = text.partition(".")
    return f"{whole}.{(decimals or '0').ljust(3, '0')}M"


def spectrum_rate_text(rate: int) -> str:
    """2048000 as "2.048M", or "" if it isn't one of the five rates."""
    for text, hz in SPECTRUM_RATE_HZ.items():
        if hz == rate:
            return text
    return ""


def _spectrum_place(status: dict | None, config: dict) -> tuple:
    """(center Hz, rate Hz, mode, vfo Hz) from the status file, or airbear.conf where it hasn't said."""
    status = status or {}
    center = status.get("center")
    if isinstance(center, bool) or not isinstance(center, int):
        center = spectrum_hertz(config.get("SPECTRUM_CENTER", "")) or 98_500_000
    rate = status.get("rate")
    if isinstance(rate, bool) or not isinstance(rate, int):
        rate = SPECTRUM_RATE_HZ.get(str(config.get("SPECTRUM_RATE", "")).strip(), 2_048_000)
    mode = str(status.get("mode") or config.get("SPECTRUM_MODE", "wfm")).strip().lower()
    vfo = status.get("vfo")
    if isinstance(vfo, bool) or not isinstance(vfo, int):
        vfo = spectrum_hertz(config.get("SPECTRUM_VFO", "")) or center
    return center, rate, mode, vfo


def spectrum_band(config: dict, status: dict | None = None) -> str:
    """The role's band line: the center and the span, in place of "the open window"."""
    center, rate, _, _ = _spectrum_place(status, config)
    return f"{dmr_frequency_text(center)}, {rate / 1e6:.3f} MHz"


def spectrum_detail(status: dict | None, config: dict) -> str:
    """The spectrum line's detail, after the dongle: the center, the span, the mode, the VFO, whether the squelch is
    open, the gain, and the clip fraction when it isn't zero. From airbear-spectrum's status file while it runs, and
    from airbear.conf before that."""
    center, rate, mode, vfo = _spectrum_place(status, config)
    status = status or {}
    parts = [f"{dmr_frequency_text(center)}, span {rate / 1e6:.3f} MHz"]
    if mode == "off":
        parts.append("demod off")
    else:
        parts.append(SPECTRUM_MODE_LABELS.get(mode, mode))
        parts.append(f"VFO {dmr_frequency_text(vfo)}")
        if "open" in status:
            parts.append("squelch open" if status.get("open") else "squelch closed")
    gain_now = status.get("gainNow")
    gain = status.get("gain") if "gain" in status else config.get("SPECTRUM_GAIN", "auto")
    if isinstance(gain_now, (int, float)) and not isinstance(gain_now, bool):
        parts.append(f"gain {gain_now:g} dB" + (" (auto)" if gain == "auto" else ""))
    elif gain:
        parts.append(f"gain {gain}")
    clip = status.get("clip") or 0
    if isinstance(clip, (int, float)) and not isinstance(clip, bool) and clip > 0:
        parts.append(f"clip {clip * 100:.1f}%")
    return ", ".join(parts)


def forget_spectrum_gains(path: str | None = None):
    try:
        os.remove(path or SPECTRUM_GAIN_PATH)
    except OSError:
        pass


def forget_spectrum_runtime(path: str | None = None):
    """An explicit administrator setting also overrides an identical saved base value."""
    try:
        os.remove(path or SPECTRUM_SETTINGS_PATH)
    except FileNotFoundError:
        pass


def aprs_detail(status: dict | None, config: dict, now: float | None = None) -> str:
    """The APRS line's detail, after the dongle: the frequency, then the packets heard in the last hour, or when the
    last one came, from airbear-aprs's status file. A receiver near a digipeater hears several a minute, so an hour of
    nothing says the antenna isn't hearing (or the dongle isn't the one with the 2 m antenna)."""
    frequency = config.get("APRS_FREQUENCY", DEFAULTS["APRS_FREQUENCY"]).strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)M", frequency)
    detail = f"on {frequencies_text([float(match.group(1))])}" if match else f"on {frequency}"
    if not status:
        return detail
    now = now if now is not None else (status.get("time") or time.time())
    hour = status.get("hour") or 0
    if hour:
        detail += f", {hour} packet{'s' if hour != 1 else ''} in the last hour"
    else:
        detail += quiet_text(status, now, "last packet")
    return detail


def quiet_text(status: dict, now: float, last_words: str) -> str:
    """What the APRS or DMR line says after an hour of nothing, from the service's status file ("last" and "started"):
    when the last thing came (", last packet 12 min ago", with `last_words`), or, when nothing has since the service
    started, for how long (", nothing heard in 3 h"). A minute of nothing is no news, though: ", nothing heard in 6 s"
    just after a restart only read as alarming, so it's ", nothing heard yet"."""
    last, started = status.get("last"), status.get("started")
    if last:
        return f", {last_words} {age_text(now - last)} ago"
    if started and now - started < 60:
        return ", nothing heard yet"
    if started:
        return f", nothing heard in {age_text(now - started)}"
    return ""


#
# MARK: - Status
#
def service_state(unit: str) -> str:
    out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
    return out.stdout.strip() or "unknown"


def client_count(port: int) -> int:
    try:
        out = subprocess.run(["ss", "-Htn", "state", "established", f"( sport = :{port} )"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return len([line for line in out.stdout.splitlines() if line.strip()])


def addresses() -> list[str]:
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5)
        return out.stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return []


def remote_id_detail(status: dict | None, config: dict) -> str:
    """The Remote ID line's detail, from airbear-rid's status file: the radios it's listening with, and why one is
    missing, or what it's waiting for; then the drones it heard in the last minute."""
    bt_off = config.get("RID_BLUETOOTH", "auto").strip().lower() == "none"
    wifi_off = config.get("RID_WIFI_DEVICE", "auto").strip().lower() == "none"
    if bt_off and wifi_off:
        return "switched off in airbear.conf"
    if not status:
        return "starting"

    bt, wifi = status.get("bluetooth"), status.get("wifi")
    bt_problem = status.get("bluetooth_problem") or ("Bluetooth switched off in airbear.conf" if bt_off else None)
    wifi_problem = status.get("wifi_problem") or ("Wi-Fi switched off in airbear.conf" if wifi_off else None)
    bt_text = f"Bluetooth {bt}"
    wifi_text = f"Wi-Fi {wifi} on {channels_text(status.get('channels') or [6])}"

    def waiting(problem):
        # "no Bluetooth adapter" -> "waiting for a Bluetooth adapter", "no Wi-Fi adapter wlan1" -> "waiting for
        # Wi-Fi adapter wlan1"; anything else as it is
        if problem.startswith("no "):
            rest = problem[3:]
            return "waiting for " + ("a " if rest.endswith("adapter") else "") + rest
        return problem

    if bt and wifi:
        detail = f"{bt_text}, {wifi_text}"
    elif bt:
        detail = f"{bt_text} only ({wifi_problem or 'no Wi-Fi adapter'})"
    elif wifi:
        detail = f"{wifi_text} only ({bt_problem or 'no Bluetooth adapter'})"
    else:
        first, second = (wifi_problem, bt_problem) if bt_off else (bt_problem, wifi_problem)
        detail = waiting(first or "no Bluetooth adapter") + (f" ({second})" if second else "")
        return detail

    drones = status.get("drones") or 0
    if drones:
        detail += f", {drones} drone{'s' if drones != 1 else ''} in the last minute"
    return detail


def status_lines() -> list[str]:
    config = read_config()
    dongles = list_dongles()
    assigned, needs_detection = assign_roles(config, dongles)
    remembered = read_json(ROLES_PATH) or {}
    lines = []

    host = socket.gethostname()
    ips = [ip for ip in addresses() if ":" not in ip]
    lines.append(f"AirBear receiver {VERSION} on {host}" + (f" ({', '.join(ips)})" if ips else ""))
    lines.append("")

    def dot(state):
        return {"active": "●", "activating": "◐"}.get(state, "○")

    datalink_state = None
    dmr_status = None

    for title, key, port in FEEDS:
        state = service_state(f"airbear-{key}")
        clients = client_count(port)
        detail = ""
        if key in ROLES:
            choice = assigned.get(key)
            if choice == "none":
                detail = "switched off in airbear.conf"
            elif isinstance(choice, Dongle):
                key_ = dongle_key(choice, dongles)
                how = (remembered.get("hows") or {}).get(key_, remembered.get("how")) \
                    if key_ in remembered_roles(remembered) else None
                detail = f"dongle {choice.serial}" + (f" ({how})" if how else "")
                ppm = applied_correction(choice, dongles, config) if key in CORRECTION_ROLES else None
                if ppm:
                    detail += f", corrected {ppm} ppm"
                if key == "sonde":
                    problem = sonde_serial_problem(choice, dongles)
                    if problem:
                        detail += f": {problem}, so it needs one of its own (sudo airbear setup)"
                    elif state == "active":
                        detail += ", " + sonde_detail(read_json(SONDE_STATUS_PATH))
                elif key == "aprs" and state == "active":
                    detail += ", " + aprs_detail(read_json(APRS_STATUS_PATH), config)
                elif key == "dmr":
                    if state == "active":
                        dmr_status = read_json(DMR_STATUS_PATH)
                        detail += ", " + dmr_detail(dmr_status, config)
                    if not has_tcxo(choice):
                        detail += ", needs a TCXO dongle; this one may not decode"
                elif key == "spectrum" and state == "active":
                    detail += ", " + spectrum_detail(read_json(SPECTRUM_STATUS_PATH), config)
                elif key in DATALINK_PORTS and state == "active":
                    if datalink_state is None:
                        datalink_state = service_state("airbear-datalink")
                    detail += ", " + datalink_detail(key, read_json(DATALINK_STATUS_PATH), config)
                    if datalink_state != "active":
                        detail += f" (but airbear-datalink, which serves port {port}, is {datalink_state})"
            elif needs_detection:
                detail = "two dongles found; working out which is which"
            else:
                detail = "waiting for a dongle"
            if key == "adsb":
                detail += f", SBS on {SBS_PORT}"
            elif key == "uat":
                detail += f", raw and FIS-B on {UAT_RAW_PORT}"
            elif key == "dmr" and choice != "none":
                detail += ", " + dmr_voice_detail(dmr_status, config)
        elif key == "rid":
            detail = remote_id_detail(read_json(RID_STATUS_PATH) if state == "active" else None, config)
            if state != "active" and detail == "starting":
                detail = ""
        else:
            gps = read_json(GPS_STATUS_PATH) or {}
            if gps.get("device"):
                detail = gps["device"]
                if gps.get("fix"):
                    detail += f", fix {gps['latitude']:.5f}, {gps['longitude']:.5f}"
                    if gps.get("satellites"):
                        detail += f", {gps['satellites']} satellites"
                else:
                    detail += ", no fix yet"
            else:
                detail = "no GPS found" if config.get("GPS_DEVICE", "auto") != "none" else "switched off in airbear.conf"
        clients_text = f", {clients} client{'s' if clients != 1 else ''}" if clients else ""
        lines.append(f"  {dot(state)} {title:<10} {state:<11} port {port}{clients_text}  {detail}")

    bt_state = service_state("airbear-bridge")
    bt = read_json(BLUETOOTH_STATUS_PATH) or {}
    if bt_state == "active" and bt.get("advertising"):
        detail = f"advertising as \"{bt.get('name', '')}\""
    elif bt_state == "active":
        detail = bt.get("problem") or "starting"
    else:
        detail = "not running"
    phones = bt.get("connected", 0)
    phones_text = f", {phones} phone{'s' if phones != 1 else ''} connected" if phones else ""
    lines.append(f"  {dot(bt_state)} {'Bluetooth':<10} {bt_state:<11} {detail}{phones_text}")

    admin_state = service_state("airbear-admin")
    admin = read_json(ADMIN_STATUS_PATH) or {}
    clients = client_count(ADMIN_PORT)
    clients_text = f", {clients} client{'s' if clients != 1 else ''}" if clients else ""
    if admin_state != "active":
        detail = ""
    elif admin.get("claimed"):
        detail = "claimed" + (f" by {admin['claimedBy']}" if admin.get("claimedBy") else "") + \
            " (sudo airbear code shows the code)"
    else:
        detail = "not claimed yet: the first app to manage this receiver claims it"
    lines.append(f"  {dot(admin_state)} {'Admin':<10} {admin_state:<11} port {ADMIN_PORT}{clients_text}  {detail}".rstrip())

    history_state = service_state("airbear-history")
    history = read_json(HISTORY_STATUS_PATH) or {}
    clients = client_count(HISTORY_PORT)
    clients_text = f", {clients} client{'s' if clients != 1 else ''}" if clients else ""
    if history_state != "active":
        detail = ""
    elif history.get("state") == "paused":
        detail = "recording is off; the last six hours are kept"
    else:
        sightings = history.get("sightings")
        reports = history.get("reports")
        detail = "recording"
        if isinstance(sightings, int) and isinstance(reports, int):
            detail += f", {sightings} sightings, {reports} reports"
    lines.append(f"  {dot(history_state)} {'History':<10} {history_state:<11} port {HISTORY_PORT}{clients_text}  {detail}".rstrip())

    if any(not d.serial for d in dongles):
        lines += ["", "  AirBear can't read the dongles' details; it needs to be in the plugdev group (reinstalling fixes that)."]
    elif has_duplicate_serials(dongles):
        lines += ["", "  Two dongles share a serial number, so AirBear tells them apart by USB order, which can change.",
                  "  Run: sudo airbear setup   to give them their own serial numbers."]
    if remembered.get("how") == "guessed":
        lines += ["", "  AirBear couldn't tell the dongles apart by listening, so it guessed which is which.",
                  "  Run: sudo airbear setup   to check again or choose."]
    return lines


#
# MARK: - Managing from the app
#
# airbear-admin serves the app on ADMIN_PORT, as the airbear user: it can list dongles, listen with the decoders, write
# serial numbers and reset a dongle's USB device. What needs root (airbear.conf, the services, rebooting) it asks of
# "airbear apply" by writing APPLY_PATH, which airbear-apply.path sees; that checks every part of the request against
# the fixed lists here and writes APPLY_RESULT_PATH. See Docs/Receiver-Management.md.
#
ADMIN_PORT = 30100
# airbear-history keeps what this receiver hears after the app has gone, and serves it to the app's History window.
HISTORY_PORT = 30200
HISTORY_STATUS_PATH = f"{RUN_DIR}/history.json"
ADMIN_PATH = f"{STATE_DIR}/admin.json"  # the code, the receiver's id, whether it's claimed (0600, airbear)
ADMIN_STATUS_PATH = f"{RUN_DIR}/admin-status.json"  # whether it's claimed and its clients, for "airbear status"
LISTEN_PATH = f"{STATE_DIR}/listen.json"  # the last listen's results
APPLY_PATH = f"{RUN_DIR}/apply.json"
APPLY_RESULT_PATH = f"{RUN_DIR}/apply-result.json"
RADIO_UNITS = tuple(f"airbear-{role}" for role in ROLES)
APPLY_UNITS = RADIO_UNITS + ("airbear.target",)
APPLY_POWER = ("reboot", "poweroff")
APPLY_LONGEST = 65536
SYSTEMCTL = "systemctl"  # (the tests and airbear-admin --simulate give airbear apply a stand-in)

# The airbear.conf settings the app may change, each with the pattern its value must match, and the services each
# one needs restarted. The <ROLE>_DONGLE keys can only be set back to "auto" (assign's unpin).
SETTINGS = {
    "APRS_FREQUENCY": (r"14[4-8](\.\d{1,4})?M", ("airbear-aprs",)),
    "ACARS_FREQUENCIES": (r"1[23]\d\.\d{1,3}( 1[23]\d\.\d{1,3}){0,7}", ("airbear-acars",)),
    "VDL2_FREQUENCIES": (r"13[67]\.\d{1,3}( 13[67]\.\d{1,3}){0,7}", ("airbear-vdl2",)),
    "ACARS_GAIN": (r"auto|\d{1,2}(\.\d)?", ("airbear-acars",)),
    "VDL2_GAIN": (r"auto|\d{1,2}(\.\d)?", ("airbear-vdl2",)),
    "SONDE_FREQUENCIES": (r"scan|40[0-6](\.\d{1,4})?(,40[0-6](\.\d{1,4})?){0,9}", ("airbear-sonde",)),
    "DMR_FREQUENCY": (r"(1[3-7]\d|4[0-7]\d|480)(\.\d{1,5})?M", ("airbear-dmr",)),
    "DMR_GAIN": (r"auto|\d{1,2}(\.\d)?", ("airbear-dmr",)),
    "DMR_VOICE": (r"yes|no", ("airbear-dmr",)),
    "SPECTRUM_CENTER": (r"\d{1,4}(\.\d{1,6})?M", ("airbear-spectrum",)),
    "SPECTRUM_RATE": (r"1\.024M|1\.536M|1\.920M|2\.048M|2\.400M", ("airbear-spectrum",)),
    "SPECTRUM_GAIN": (r"auto|[0-9]|[1-4][0-9]", ("airbear-spectrum",)),
    "SPECTRUM_MODE": (r"wfm|nfm|am|usb|lsb|cw|dmr|dstar|ysf|p25|nxdn|m17|auto|off", ("airbear-spectrum",)),
    "SPECTRUM_VFO": (r"\d{1,4}(\.\d{1,6})?M", ("airbear-spectrum",)),
    "SPECTRUM_BANDWIDTH": (r"\d{2,6}", ("airbear-spectrum",)),
    "SPECTRUM_DEEMPH": (r"75|50", ("airbear-spectrum",)),
    "LATITUDE": (r"(-?\d{1,2}(\.\d{1,7})?)?", ("airbear-adsb", "airbear-sonde")),
    "LONGITUDE": (r"(-?\d{1,3}(\.\d{1,7})?)?", ("airbear-adsb", "airbear-sonde")),
}
APPLY_SETTINGS = {**{key: pattern for key, (pattern, _) in SETTINGS.items()},
                  **{f"{role.upper()}_DONGLE": "auto" for role in ROLES}}


def setting_problem(key: str, value) -> str | None:
    """Why `value` can't be airbear.conf's `key` from the app, or None: the key is one of APPLY_SETTINGS and the value
    matches its pattern and makes sense (a latitude within 90 degrees, channels one dongle can cover, a gain the tuner
    has, a DMR frequency in a DMR band)."""
    if key not in APPLY_SETTINGS:
        return f"{key} isn't a setting the app can change."
    if not isinstance(value, str) or not re.fullmatch(APPLY_SETTINGS[key], value):
        return f"{value!r} isn't a value {key} can have."
    if key in ("LATITUDE", "LONGITUDE") and value and abs(float(value)) > (90 if key == "LATITUDE" else 180):
        return f"{value} is out of range for {key}."
    if key.endswith("_GAIN") and value != "auto" and float(value) > 49.6:
        return f"{key} is at most 49.6 dB."
    if key == "DMR_GAIN" and value != "auto" and float(value) < DMR_LEAST_GAIN:
        return f"DMR_GAIN is at least {DMR_LEAST_GAIN:g} dB, or auto."
    if key == "DMR_FREQUENCY" and dmr_frequency(value) is None:
        return "The DMR frequency must lie between 136 and 174 MHz or between 400 and 480 MHz."
    if key in ("SPECTRUM_CENTER", "SPECTRUM_VFO") and spectrum_hertz(value) is None:
        return "The spectrum frequency must lie between 24 and 1766 MHz."
    if key == "SPECTRUM_BANDWIDTH" and not 50 <= int(value) <= 250_000:
        return "SPECTRUM_BANDWIDTH is outside the modes' range (50 Hz to 250 kHz)."
    if key == "SPECTRUM_GAIN" and value != "auto" and (float(value) > 49 or float(value) < 0):
        return "SPECTRUM_GAIN is from 0 to 49 dB, or auto."
    if key.endswith("_FREQUENCIES") and key != "SONDE_FREQUENCIES":
        role = key.split("_")[0].lower()
        given = list(dict.fromkeys(round(float(f), 3) for f in value.split()))
        if datalink_frequencies(role, value) != given:
            low, high, span = DATALINK_LIMITS[role]
            return f"{role_name(role)} channels must lie between {low:g} and {high:g} MHz, within {span:g} MHz of " \
                   "each other."
    if key == "SONDE_FREQUENCIES" and value != "scan" and len(sonde_frequencies(value)) != len(value.split(",")):
        return "Sonde frequencies must lie between 400 and 406.1 MHz."
    return None


def apply_problem(request, config: dict) -> str | None:
    """Why airbear apply won't do `request`, or None. Everything in it has to be on the fixed lists."""
    if not isinstance(request, dict) or not isinstance(request.get("seq"), int):
        return "The request isn't one."
    unknown = set(request) - {"seq", "config", "stop", "start", "restart", "power"}
    if unknown:
        return f"Unknown parts: {', '.join(sorted(unknown))}."
    values = request.get("config", {})
    if not isinstance(values, dict):
        return "config isn't a list of settings."
    for key, value in values.items():
        problem = setting_problem(key, value)
        if problem:
            return problem
    for action in ("stop", "start", "restart"):
        units = request.get(action, [])
        if not isinstance(units, list) or any(unit not in APPLY_UNITS for unit in units) or \
                len(set(units)) != len(units):
            return f"{action} names a unit that isn't one of AirBear's radio services."
    power = request.get("power")
    if power is not None and power not in APPLY_POWER:
        return f"power is {', '.join(APPLY_POWER)} or nothing."
    if power and not is_yes(config.get("ALLOW_SHUTDOWN", "yes")):
        return "Shutting down from the app is switched off on this receiver (ALLOW_SHUTDOWN=no)."
    return None


def read_request(path: str):
    """The request in `path`, if it's a small regular file of JSON (never a link to some other file), or None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > APPLY_LONGEST:
            return None
        return json.loads(os.read(fd, APPLY_LONGEST).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def apply(request_path: str = APPLY_PATH, result_path: str = APPLY_RESULT_PATH, config_path: str = CONFIG_PATH) -> int:
    """airbear apply, as root, when airbear-apply.path sees a request from airbear-admin: checks every part of it
    (apply_problem), then sets the airbear.conf values, stops the services named (waiting for them, and for
    airbear-dmr when the request sets DMR_GAIN and restarts it, so that its remembered gains are forgotten in between),
    starts and restarts the others (without waiting), writes the result, {"seq": n, "ok": true} or {"seq": n,
    "ok": false, "error": "..."}, and reboots or powers off if asked. The request is removed first, so it's done once.
    Nothing in it is ever passed to a shell; systemctl is given unit names from APPLY_UNITS only."""
    request = read_request(request_path)
    try:
        os.remove(request_path)
    except OSError:
        pass
    if request is None:
        return 0
    seq = request.get("seq") if isinstance(request, dict) else None
    problem = apply_problem(request, read_config(config_path))

    def answer(ok: bool, error: str | None = None):
        write_json(result_path, {"seq": seq, "ok": ok} | ({"error": error} if error else {}))

    if problem:
        log(f"airbear apply: refused request {seq}: {problem}")
        answer(False, problem)
        return 1

    def systemctl(action: str, units: list, wait: bool):
        if units:
            out = subprocess.run([SYSTEMCTL] + ([] if wait else ["--no-block"]) + [action] + units,
                                 capture_output=True, text=True, errors="replace", timeout=120)
            if out.returncode != 0:
                raise OSError(out.stderr.strip() or f"systemctl {action} failed")

    resume = []
    try:
        config = request.get("config") or {}
        if config:
            write_config_values(config, config_path)
        stop = list(request.get("stop") or [])
        # The app chose the gain: "auto" starts over from 20 dB, not where the clip guard last left it. The gains are
        # forgotten once airbear-dmr has stopped (waited for here, though its restart isn't) and before it starts
        # again: forgotten while it still ran, it could remember one again in the moment before it stopped.
        forget = "DMR_GAIN" in config
        forget_spectrum = "SPECTRUM_GAIN" in config
        forget_spectrum_state = any(key in config for key in SPECTRUM_RUNTIME_KEYS)
        for flag, unit in ((forget, "airbear-dmr"), (forget_spectrum_state, "airbear-spectrum")):
            if flag and unit in (request.get("start") or []) + (request.get("restart") or []) and unit not in stop:
                stop.append(unit)
        # A failed stop can still stop some units. Record recovery before issuing it, and leave stop-only units
        # alone. A later cleanup or restart failure must not strand the radios this request intended to run.
        resume = [unit for unit in stop if unit in (request.get("start") or []) + (request.get("restart") or [])]
        systemctl("stop", stop, True)
        if forget:
            forget_dmr_gains()
        if forget_spectrum:
            forget_spectrum_gains()
        if forget_spectrum_state:
            forget_spectrum_runtime()
        systemctl("start", request.get("start"), False)
        systemctl("restart", request.get("restart"), False)
    except (OSError, subprocess.TimeoutExpired) as e:
        error = str(e)
        log(f"airbear apply: request {seq} failed: {error}")
        for unit in resume:
            try:
                systemctl("start", [unit], False)
            except (OSError, subprocess.TimeoutExpired) as recovery:
                message = f"Could not restart {unit}: {recovery}"
                log(f"airbear apply: {message}")
                error += f"; {message}"
        answer(False, error)
        return 1
    answer(True)
    if request.get("power"):
        log(f"airbear apply: {request['power']}, as the app asked")
        subprocess.run([SYSTEMCTL, "--no-block", request["power"]], check=False)
    return 0


_apply_seq = [0]


def request_apply(request: dict, timeout: float = 150, request_path: str | None = None,
                  result_path: str | None = None) -> dict:
    """Asks airbear apply (root) for something airbear-admin can't do itself, and waits for the answer: {"seq": n,
    "ok": true}, or "ok": false with the "error". One request at a time (airbear-admin keeps to that)."""
    request_path = request_path or APPLY_PATH
    result_path = result_path or APPLY_RESULT_PATH
    _apply_seq[0] = max(_apply_seq[0] + 1, int(time.time() * 1000))
    seq = _apply_seq[0]
    write_json(request_path, dict(request, seq=seq))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = read_json(result_path)
        if isinstance(result, dict) and result.get("seq") == seq:
            return result
        time.sleep(0.2)
    return {"seq": seq, "ok": False, "error": "airbear-apply didn't answer (sudo systemctl status airbear-apply.path)"}


# Crockford's base 32, which leaves out I, L, O and U, so a code read aloud or copied by hand can't be misread.
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_admin_code() -> str:
    """Eight characters, shown as K7QF-M2XD: 40 bits."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{code[:4]}-{code[4:]}"


def normal_code(text) -> str:
    """A code as typed, the way it's kept: capitals, without the dash or spaces, and O, I and L read as 0, 1 and 1."""
    text = str(text or "").upper().replace("-", "").replace(" ", "")
    return text.translate(str.maketrans("OIL", "011"))


def admin_identity(path: str | None = None, create: bool = True):
    """The receiver's admin code, id (a UUID) and whether it's been claimed, from admin.json, made the first time:
    {"id", "code", "claimed", "claimedBy", "claimedAt"}. None if there's none and `create` is false."""
    path = path or ADMIN_PATH
    identity = read_json(path)
    if isinstance(identity, dict) and identity.get("id") and identity.get("code"):
        return identity
    if not create:
        return None
    identity = {"id": str(uuid.uuid4()), "code": new_admin_code(), "claimed": False, "created": int(time.time())}
    save_admin_identity(identity, path)
    return identity


def save_admin_identity(identity: dict, path: str | None = None):
    """admin.json, readable by its owner only; root ("airbear code --reset") gives it to the airbear user."""
    path = path or ADMIN_PATH
    write_json(path, identity, mode=0o600)
    if os.geteuid() == 0:
        try:
            import pwd
            user = pwd.getpwnam("airbear")
            os.chown(path, user.pw_uid, user.pw_gid)
        except (KeyError, OSError):
            pass


def admin_code(reset: bool = False) -> int:
    """airbear code [--reset]: prints the admin code the app asks for, or makes a new one and unclaims the receiver,
    so every app has to claim it again or be given the new code."""
    if os.geteuid() != 0:
        log("Run it with sudo: sudo airbear code" + (" --reset" if reset else ""))
        return 1
    identity = admin_identity()
    if reset:
        identity.update(code=new_admin_code(), claimed=False)
        for key in ("claimedBy", "claimedAt"):
            identity.pop(key, None)
        save_admin_identity(identity)
        print(f"New admin code: {identity['code']}")
        print("The receiver isn't claimed now: the first app to manage it claims it, and others need this code.")
        return 0
    print(identity["code"])
    if not identity.get("claimed"):
        print("(Not claimed yet: the first app to manage this receiver claims it.)", file=sys.stderr)
    return 0


# Each role's names and band for the app, and the feeds it serves: {name: port}.
ROLE_INFO = {
    "adsb": ("ADS-B", "Aircraft", "1090 MHz", {"adsb": 30047, "sbs": SBS_PORT}),
    "aprs": ("APRS", "APRS stations", "144 MHz", {"aprs": 8001}),
    "ais": ("AIS", "Ships", "162 MHz", {"ais": 5010}),
    "acars": ("ACARS", "Aircraft messages", "129–132 MHz", {"acars": ACARS_PORT}),
    "vdl2": ("VDL2", "Aircraft messages", "136 MHz", {"vdl2": VDL2_PORT}),
    "uat": ("UAT", "Aircraft", "978 MHz", {"uat": 30979, "fisb": UAT_RAW_PORT}),
    "sonde": ("Sonde", "Weather balloons", "400–406 MHz", {"sonde": 4030}),
    "dmr": ("DMR", "DMR radios", "441 MHz", {"dmr": DMR_PORT, "dmrvoice": DMR_VOICE_PORT}),
    "spectrum": ("Spectrum", "Spectrum", "the open window",
                 {"spectrum": SPECTRUM_PORT, "spectrumaudio": SPECTRUM_AUDIO_PORT}),
}
NUMBER_WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"]


class Probe:
    """What receiver_state() reads the receiver from: this Pi's dongles, services and status files.
    airbear-admin --simulate has its own, with the hardware from a scenario."""

    def config(self) -> dict:
        return read_config()

    def dongles(self) -> list[Dongle]:
        return list_dongles()

    def usb(self) -> list[dict]:
        return usb_dongles()

    def services(self, units: list[str]) -> dict:
        """{unit: "active", "inactive", "failed", ...}, from one systemctl."""
        try:
            out = subprocess.run(["systemctl", "is-active"] + list(units), capture_output=True, text=True, timeout=10)
            states = out.stdout.split()
        except (OSError, subprocess.TimeoutExpired):
            states = []
        return {unit: states[n] if n < len(states) else "unknown" for n, unit in enumerate(units)}

    def clients(self, port: int) -> int:
        return client_count(port)

    def read(self, path: str):
        return read_json(path)

    def hostname(self) -> str:
        return socket.gethostname()

    def addresses(self) -> list[str]:
        return [ip for ip in addresses() if ":" not in ip]


def receiver_state(probe: Probe, identity: dict, busy=None, last_listen=None) -> dict:
    """The receiver as the app sees it ("state" in Docs/Receiver-Management.md): its dongles, each with its role and
    why it has it, each role with its dongle, service and how it's doing, the problems to fix, the settings and the
    choices for them, the location, and the last listen. Everything but "authorized", which is each client's own."""
    config = probe.config()
    dongles = probe.dongles()
    roles_file = probe.read(ROLES_PATH) or {}
    explained = explain_roles(config, dongles, roles_file)
    assigned, needs_detection = assign_roles(config, dongles, remembered_roles(roles_file))
    usb = probe.usb()
    services = probe.services(list(RADIO_UNITS) + ["airbear-datalink"])
    keys = {d.index: dongle_key(d, dongles) for d in dongles}
    verdicts = (last_listen or {}).get("verdicts") or {}

    dongle_items = []
    for d in dongles:
        role, how = explained[keys[d.index]]
        path = usb_path(d, dongles, usb)
        # (rtl_test says "Realtek, RTL2838UHIDIR": the maker and the product)
        dongle_items.append({"key": keys[d.index], "index": d.index, "serial": d.serial,
                             "name": d.name.replace(", ", " "), "usb": path["port"] if path else None, "role": role,
                             "how": how, "ppm": applied_correction(d, dongles, config), "problems": []})

    role_items = []
    for role in ROLES:
        title, job, band, feeds = ROLE_INFO[role]
        choice = assigned.get(role)
        pinned = config.get(f"{role.upper()}_DONGLE", "auto").strip()
        service = services.get(f"airbear-{role}", "unknown")
        item = {"role": role, "title": title, "job": job, "band": band, "feeds": feeds,
                "dongle": keys[choice.index] if isinstance(choice, Dongle) else None,
                "pinned": None if pinned.lower() == "auto" else pinned, "service": service,
                "clients": sum(probe.clients(port) for port in feeds.values()), "detail": ""}
        if role == "aprs":
            match = re.fullmatch(r"(\d+(?:\.\d+)?)M", config.get("APRS_FREQUENCY", "").strip())
            item["band"] = frequencies_text([float(match.group(1))]) if match else item["band"]
        elif role == "dmr":
            frequency = dmr_frequency(config.get("DMR_FREQUENCY", ""))
            item["band"] = dmr_frequency_text(frequency) if frequency else item["band"]
        elif role == "spectrum":
            item["band"] = spectrum_band(config)
        if choice == "none":
            item["detail"] = "switched off in airbear.conf"
        elif choice is None:
            item["detail"] = "two dongles found; working out which is which" if needs_detection else \
                "waiting for a dongle"
        elif role == "sonde" and sonde_serial_problem(choice, dongles):
            item["detail"] = f"{sonde_serial_problem(choice, dongles)}, so it needs one of its own"
        elif service == "active" and role == "sonde":
            item["detail"] = sonde_detail(probe.read(SONDE_STATUS_PATH))
        elif service == "active" and role in ("aprs", "dmr"):
            # (the two whose status files have "hour", "last" and "started", which the app shows as "heard")
            path, details = {"aprs": (APRS_STATUS_PATH, aprs_detail), "dmr": (DMR_STATUS_PATH, dmr_detail)}[role]
            status = probe.read(path)
            item["detail"] = details(status, config)
            if status:
                item["heard"] = {k: status.get(k) for k in ("hour", "last", "started")}
        elif service == "active" and role == "spectrum":
            item["detail"] = spectrum_detail(probe.read(SPECTRUM_STATUS_PATH), config)
        elif service == "active" and role in DATALINK_PORTS:
            status = probe.read(DATALINK_STATUS_PATH)
            item["detail"] = datalink_detail(role, status, config)
            if services.get("airbear-datalink") != "active":
                item["detail"] += f" (but airbear-datalink, which serves port {DATALINK_PORTS[role]}, is " \
                                  f"{services.get('airbear-datalink')})"
            link = ((status or {}).get("links") or {}).get(role)
            if link:
                item["heard"] = {k: link.get(k) for k in ("minute", "last")}
        role_items.append(item)

    problems = []

    def problem(code: str, keys_: list, message: str):
        problems.append({"code": code, "dongles": keys_, "message": message})
        for item in dongle_items:
            if item["key"] in keys_:
                item["problems"].append(code)

    if not dongles:
        problem("no-dongles", [], "No RTL-SDR dongles found. Plug them in: they appear here as they're found.")
    unreadable = [keys[d.index] for d in dongles if not d.serial]
    if unreadable:
        problem("no-access", unreadable, "AirBear can't read the dongles' details: it needs to be in the plugdev "
                                         "group, which reinstalling the receiver fixes.")
    shared = [d for d in dongles if d.serial and sum(1 for e in dongles if e.serial == d.serial) > 1]
    if shared:
        count = sum(1 for d in shared if d.serial == shared[0].serial)
        problem("duplicate-serials", [keys[d.index] for d in shared],
                f"{NUMBER_WORDS[min(count, 9)] if count < 10 else count} dongles share serial number "
                f"{shared[0].serial}, so AirBear can only tell them apart by USB order, which changes when they're "
                "replugged. Give them serial numbers of their own.")
    sonde = assigned.get("sonde")
    if isinstance(sonde, Dongle) and sonde_serial_needs_fixing(sonde, dongles):
        problem("numeric-serial", [keys[sonde.index]],
                f"The sonde decoder finds its dongle by serial number, and {sonde_serial_problem(sonde, dongles)}. "
                "Give it a serial number of its own.")
    dmr = assigned.get("dmr")
    if isinstance(dmr, Dongle) and not has_tcxo(dmr):
        problem("needs-tcxo", [keys[dmr.index]],
                "DMR needs a dongle with a TCXO (Nooelec SMArt, RTL-SDR Blog V3 or V4) to stay within 2 kHz of the "
                "channel; this one may not decode.")
    guessed = [item["key"] for item in dongle_items if item["how"] == "guessed"]
    if guessed:
        problem("guessed", guessed,
                "AirBear couldn't tell the dongles apart by listening, so it guessed which is which.")
    unset = [item["key"] for item in dongle_items if item["how"] not in ("chosen", "none", "conf")]
    if unset:
        problem("not-set-up", unset, "AirBear chose what these dongles do. Set up the dongles to listen for which "
                                     "antenna is on which, and choose.")
    unheard = [item["key"] for item in dongle_items if verdicts.get(item["key"]) == "hears next to nothing"]
    if unheard:
        problem("unheard", unheard, f"{'This dongle' if len(unheard) == 1 else 'These dongles'} heard next to "
                                    "nothing on any band when AirBear last listened: check the antenna and its cable.")

    location = None
    try:
        location = {"latitude": float(config["LATITUDE"]), "longitude": float(config["LONGITUDE"]), "from": "conf"}
    except (KeyError, ValueError):
        gps = probe.read(GPS_STATUS_PATH) or {}
        if gps.get("fix") and gps.get("latitude") is not None:
            location = {"latitude": gps["latitude"], "longitude": gps["longitude"], "from": "gps"}

    return {
        "receiver": {"id": identity.get("id"), "name": probe.hostname(), "version": VERSION,
                     "addresses": probe.addresses()},
        "busy": busy,
        "dongles": dongle_items,
        "roles": role_items,
        "problems": problems,
        "settings": {key: config.get(key, DEFAULTS.get(key, "")) for key in SETTINGS},
        "choices": {"aprs": [list(choice) for choice in APRS_REGIONS],
                    "datalink": [list(choice) for choice in DATALINK_REGIONS],
                    "sonde": [list(choice) for choice in SONDE_SITES],
                    "dmr": [list(choice) for choice in DMR_CHANNELS],
                    "dmrGain": [list(choice) for choice in DMR_GAIN_CHOICES],
                    "dmrVoice": [list(choice) for choice in DMR_VOICE_CHOICES]},
        "location": location,
        "allowShutdown": is_yes(config.get("ALLOW_SHUTDOWN", "yes")),
        "lastListen": last_listen,
    }


def sonde_serial_needs_fixing(dongle: Dongle, dongles: list[Dongle]) -> bool:
    """Whether the sonde dongle's serial number is a problem of its own, not one duplicate-serials already names."""
    return bool(dongle.serial) and sonde_serial_problem(dongle, dongles) is not None and \
        sum(1 for d in dongles if d.serial == dongle.serial) == 1


#
# MARK: - Setup
#
def ask(question: str, default: str = "") -> str:
    try:
        answer = input(f"{question} " + (f"[{default}] " if default else ""))
    except EOFError:
        answer = ""
    return answer.strip() or default


def ask_yes(question: str, default: bool = True) -> bool:
    answer = ask(question + (" [Y/n]" if default else " [y/N]")).lower()
    return default if not answer else answer.startswith("y")


def stop_radio_services():
    subprocess.run(["systemctl", "stop"] + [f"airbear-{role}" for role in ROLES], check=False)


def setup() -> int:
    if os.geteuid() != 0:
        log("Run setup with sudo: sudo airbear setup")
        return 1

    config = read_config()
    print("AirBear receiver setup\n")

    stop_radio_services()
    try:
        dongles = list_dongles()
        if not dongles:
            print("No RTL-SDR dongles found. Plug them in, then run: sudo airbear setup")
        else:
            print("RTL-SDR dongles:")
            for d in dongles:
                print(f"  {d.index}: {d.name}, serial {d.serial}")
            print()
            if has_duplicate_serials(dongles):
                if not fix_duplicate_serials(dongles):
                    return 0
                dongles = list_dongles()
            choose_roles(dongles)
            chosen = (read_json(ROLES_PATH) or {}).get("roles", {}).values()
            if "aprs" in chosen:
                choose_aprs_frequency(config)
            if "acars" in chosen or "vdl2" in chosen:
                choose_datalink_frequencies(config, "acars" in chosen, "vdl2" in chosen)
            if "sonde" in chosen:
                fix_sonde_serial(dongles)
                choose_sonde_frequencies(config)
            if "dmr" in chosen:
                choose_dmr_frequency(config)
        choose_remote_id_wifi(config)
        choose_location(config)
    finally:
        subprocess.run(["systemctl", "restart", "airbear.target"], check=False)

    print("\nDone. In the AirBear app: Sources, Add Receiver.\n")
    time.sleep(3)
    print("\n".join(status_lines()))
    return 0


def fix_duplicate_serials(dongles: list[Dongle]) -> bool:
    print("Some dongles share a serial number, so AirBear can only tell them apart by USB order, which can")
    print("change when they're replugged. AirBear can store a serial number of its own in each one.")
    if not ask_yes("Give each dongle its own serial number?"):
        print()
        return True
    serials = {d.index: f"AIRBEAR{n}" for n, d in enumerate(dongles, start=1)}
    for index, serial in serials.items():
        print(f"  dongle {index}: {serial}")
    replug, problems = write_serials(serials, dongles)
    for problem in problems:
        print(f"  (couldn't write {problem})")
    if replug or problems:
        print("\nUnplug the dongles and plug them back in (or reboot), then run: sudo airbear setup")
        return False
    print()
    return True


def write_serial(dongle: Dongle, serial: str):
    """Stores a serial number in a dongle's EEPROM, which it reports from when it's next plugged in (or its USB device
    is reset). Returns why it couldn't, or None."""
    try:
        out = subprocess.run(["rtl_eeprom", "-d", str(dongle.index), "-s", serial], input="y\n", text=True,
                             capture_output=True, errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"rtl_eeprom didn't run ({e})"
    if out.returncode != 0:
        said = [line.strip() for line in (out.stderr + out.stdout).splitlines() if line.strip()]
        return said[-1] if said else f"rtl_eeprom failed (exit status {out.returncode})"
    return None


def fix_sonde_serial(dongles: list[Dongle]):
    """radiosonde_auto_rx needs the sonde dongle to have a serial number of its own that doesn't read as a number
    (sonde_serial_problem). If it hasn't, offers to store one (AIRBEARn, the first one free) and moves its role to the
    new serial, which it reports once it's unplugged and plugged back in."""
    roles = (read_json(ROLES_PATH) or {}).get("roles", {})
    dongle = next((d for d in dongles if roles.get(dongle_key(d, dongles)) == "sonde"), None)
    problem = sonde_serial_problem(dongle, dongles) if dongle else None
    if not problem:
        return
    taken = {d.serial for d in dongles}
    serial = next(f"AIRBEAR{n}" for n in range(1, 100) if f"AIRBEAR{n}" not in taken)
    print(f"The radiosonde decoder finds its dongle by serial number, and dongle {dongle.index} can't be found that")
    print(f"way: {problem}.")
    if not ask_yes(f"Give dongle {dongle.index} the serial number {serial}?"):
        print("Then the Sonde feed waits until it has one of its own.\n")
        return
    replug, problems = write_serials({dongle.index: serial}, dongles)
    if problems:
        print(f"  Couldn't write it ({problems[0]}).\n")
    elif replug:
        print(f"  dongle {dongle.index}: {serial}. Unplug it and plug it back in (or reboot) for the new serial "
              "number.\n")
    else:
        print(f"  dongle {dongle.index}: {serial}.\n")


ROLE_MENU = [("adsb", "ADS-B aircraft, 1090 MHz"), ("aprs", "APRS stations, 144 MHz"), ("ais", "AIS ships, 162 MHz"),
             ("acars", "ACARS messages from aircraft, 131 MHz"),
             ("vdl2", "VDL Mode 2 messages from aircraft, 136.975 MHz"),
             ("uat", "UAT aircraft, 978 MHz (United States)"),
             ("sonde", "Radiosondes (weather balloons), 400 to 406 MHz"),
             ("dmr", "DMR radios (positions and calls), 441 MHz or another frequency"),
             ("spectrum", "Spectrum (one dongle's open window), a center you choose")]


def choose_roles(dongles: list[Dongle]):
    """Pairs each dongle with a feed: listens to suggest, then asks about each dongle in turn."""
    config = read_config()
    explicit = [r for r in ROLES if config.get(f"{r.upper()}_DONGLE", "auto").lower() != "auto"]
    if explicit:
        print(f"airbear.conf chooses the dongle for {', '.join(role_name(r) for r in explicit)}.")
        if not ask_yes("Let AirBear choose instead?"):
            print()
            return
        write_config_values({f"{r.upper()}_DONGLE": "auto" for r in ROLES})

    # with one dongle there's nothing to tell apart
    suggested = {}
    if len(dongles) >= 2:
        result = detect_roles(dongles, progress=print, everything=True)
        print()
        heard = [f"dongle {d.index} ({d.serial or 'no serial'}) hears {role_name(r)}"
                 for d in dongles for r in (result or {}).get("heard", []) if result["roles"].get(dongle_key(d, dongles)) == r]
        if heard:
            print("From listening: " + ", ".join(heard) + ".")
        if result and result["confident"]:
            contradicted = [d for d in dongles if hinted_role(d.serial) and result["roles"].get(dongle_key(d, dongles)) not in (None, hinted_role(d.serial))]
            if contradicted:
                print(f"(Dongle {contradicted[0].serial}'s serial number says otherwise. If that's right, its antenna may be")
                print(" on another dongle: swap the antenna cables, or choose below.)")
        elif result:
            print(f"Listening couldn't tell {'the other' if heard else 'the'} dongles apart (nothing in range, or no antennas yet).")
        suggested = (result or {}).get("roles", {})

    print("What is each dongle for?")
    for n, (_, title) in enumerate(ROLE_MENU, start=1):
        print(f"  {n}: {title}")
    print(f"  {len(ROLE_MENU) + 1}: nothing")

    roles = {}
    spare = list(ROLES)
    for d in dongles:
        key = dongle_key(d, dongles)
        guess = suggested.get(key) or hinted_role(d.serial)
        if guess not in spare:
            guess = spare[0] if spare else None
        default = str(ROLES.index(guess) + 1) if guess else str(len(ROLE_MENU) + 1)
        answer = ask(f"Dongle {d.index} (serial {d.serial or 'none'}):", default)
        role = ROLES[int(answer) - 1] if answer.isdigit() and 1 <= int(answer) <= len(ROLES) else None
        if role:
            # a feed takes one dongle; the latest answer wins
            roles = {k: v for k, v in roles.items() if v != role}
            roles[key] = role
            if role in spare:
                spare.remove(role)
        else:
            # remembered as a spare, so it stays idle rather than going to the first feed without a dongle
            roles[key] = "none"
    remember_roles(roles, "chosen", replace=True, hows={k: "none" for k, v in roles.items() if v == "none"})

    print()
    for d in dongles:
        role = roles.get(dongle_key(d, dongles))
        print(f"  dongle {d.index} ({d.serial or 'no serial'}): {role_name(role) if role != 'none' else 'nothing'}")
    for role in ROLES:
        if role not in roles.values():
            print(f"  {role_name(role)}: no dongle, so that feed waits until one is plugged in and set up")
    print()


APRS_REGIONS = [
    ("North America", "144.39M"),
    ("Europe and Africa", "144.8M"),
    ("Australia", "145.175M"),
    ("Japan", "144.66M"),
    ("New Zealand", "144.575M"),
]


def choose_aprs_frequency(config: dict):
    current = config.get("APRS_FREQUENCY", DEFAULTS["APRS_FREQUENCY"])
    print("APRS frequency:")
    for n, (region, freq) in enumerate(APRS_REGIONS, start=1):
        print(f"  {n}: {region}, {freq[:-1]} MHz" + ("  (current)" if freq == current else ""))
    default = next((str(n) for n, (_, f) in enumerate(APRS_REGIONS, start=1) if f == current), current)
    answer = ask("Region number, or a frequency such as 144.39M:", default)
    if answer.isdigit() and 1 <= int(answer) <= len(APRS_REGIONS):
        freq = APRS_REGIONS[int(answer) - 1][1]
    elif re.fullmatch(r"\d+(\.\d+)?M", answer):
        freq = answer
    else:
        freq = current
    write_config_values({"APRS_FREQUENCY": freq})
    print()


# Radiosonde frequencies setup offers besides scanning: the person's own launch site, when it's one of these.
# sondehub.org shows every site and what it launches on.
SONDE_SITES = [
    ("Peachtree City, Georgia", "403.01"),
]


def choose_sonde_frequencies(config: dict):
    """Asks whether to scan the band for radiosondes or watch known frequencies, and writes SONDE_FREQUENCIES."""
    current = config.get("SONDE_FREQUENCIES", DEFAULTS["SONDE_FREQUENCIES"]).strip()
    band = sonde_band(config.get("SONDE_BAND", DEFAULTS["SONDE_BAND"]))
    watching = sonde_frequencies(current)
    print("Radiosonde frequencies (weather services launch them twice a day; sondehub.org shows the nearest site):")
    options = [("scan", f"scan the band ({megahertz(band[0])} to {megahertz(band[1])} MHz) for any sonde")]
    options += [(freq, f"{float(freq):.3f} MHz ({site})") for site, freq in SONDE_SITES]
    default = "1"
    for n, (value, title) in enumerate(options, start=1):
        is_current = (value == "scan" and not watching) or (value != "scan" and watching == [float(value)])
        print(f"  {n}: {title}" + ("  (current)" if is_current else ""))
        if is_current:
            default = str(n)
    if watching and default == "1":
        default = ",".join(f"{f:g}" for f in watching)
    answer = ask("Number, or one or more frequencies in MHz such as 403.01,404.5:", default)
    if answer.isdigit() and 1 <= int(answer) <= len(options):
        value = options[int(answer) - 1][0]
    elif sonde_frequencies(answer):
        value = ",".join(f"{f:g}" for f in sonde_frequencies(answer))
    else:
        value = current or "scan"
    write_config_values({"SONDE_FREQUENCIES": value})
    print()


def choose_dmr_frequency(config: dict):
    """Asks which frequency DMR listens on, one of DMR_CHANNELS or one typed in (a repeater's output, say), and writes
    DMR_FREQUENCY. The gain stays as it is ("auto" unless changed)."""
    current = config.get("DMR_FREQUENCY", DEFAULTS["DMR_FREQUENCY"]).strip()
    print("DMR frequency (DMR is heard on one frequency; a TCXO dongle and a 70 cm antenna hear it best):")
    for n, (title, value) in enumerate(DMR_CHANNELS, start=1):
        print(f"  {n}: {dmr_frequency_text(dmr_frequency(value))} ({title})" +
              ("  (current)" if value == current else ""))
    default = next((str(n) for n, (_, value) in enumerate(DMR_CHANNELS, start=1) if value == current),
                   current[:-1] if current.endswith("M") else current)
    answer = ask("Number, or type a frequency such as 440.7125:", default)
    if answer.isdigit() and 1 <= int(answer) <= len(DMR_CHANNELS):
        value = DMR_CHANNELS[int(answer) - 1][1]
    else:
        value = re.sub(r"\s*(MHz|M)?\s*$", "", answer, flags=re.IGNORECASE) + "M"
        if setting_problem("DMR_FREQUENCY", value):
            print(f"  ({answer} isn't a DMR frequency AirBear can listen on: 136 to 174 or 400 to 480 MHz, up to five "
                  "decimals. It stays as it was.)")
            value = current
    write_config_values({"DMR_FREQUENCY": value})
    print()


def choose_datalink_frequencies(config: dict, acars: bool, vdl2: bool):
    """Asks which region's ACARS and VDL2 channels to listen to, or for frequencies typed in, and writes
    ACARS_FREQUENCIES and VDL2_FREQUENCIES (only those for the dongles that have the roles)."""
    current = {role: datalink_frequencies(role, config.get(f"{role.upper()}_FREQUENCIES", ""))
               for role in ("acars", "vdl2")}
    print("Aircraft messages: which region's channels?")
    default = str(len(DATALINK_REGIONS) + 1)
    for n, (region, acars_list, vdl2_list) in enumerate(DATALINK_REGIONS, start=1):
        lists = {"acars": datalink_frequencies("acars", acars_list), "vdl2": datalink_frequencies("vdl2", vdl2_list)}
        is_current = all(lists[role] == current[role] for role, wanted in (("acars", acars), ("vdl2", vdl2)) if wanted)
        shown = [f"ACARS {frequencies_text(lists['acars'])}"] * acars + [f"VDL2 {frequencies_text(lists['vdl2'])}"] * vdl2
        print(f"  {n}: {region} ({'; '.join(shown)})" + ("  (current)" if is_current else ""))
        if is_current and default == str(len(DATALINK_REGIONS) + 1):
            default = str(n)
    print(f"  {len(DATALINK_REGIONS) + 1}: other, typed in")
    answer = ask("Number:", default)
    values = {}
    if answer.isdigit() and 1 <= int(answer) <= len(DATALINK_REGIONS):
        _, acars_list, vdl2_list = DATALINK_REGIONS[int(answer) - 1]
        values = {"ACARS_FREQUENCIES": acars_list, "VDL2_FREQUENCIES": vdl2_list}
    else:
        for role, wanted, example in (("acars", acars, "131.550 130.025"), ("vdl2", vdl2, "136.975 136.725")):
            if not wanted:
                continue
            typed = ask(f"{role_name(role)} frequencies in MHz, such as {example}:",
                        " ".join(f"{f:.3f}" for f in current[role]))
            chosen = datalink_frequencies(role, typed)
            values[f"{role.upper()}_FREQUENCIES"] = " ".join(f"{f:.3f}" for f in chosen)
    values = {key: value for key, value in values.items() if (key.startswith("ACARS") and acars) or
              (key.startswith("VDL2") and vdl2)}
    if values:
        write_config_values(values)
    print()


def choose_remote_id_wifi(config: dict):
    """Asks whether to listen for drones with a Wi-Fi adapter, when there's one that can: its radio does monitor mode
    and it's idle. The answer goes in airbear.conf as RID_WIFI_DEVICE, and NetworkManager is told to leave the adapter
    alone (leave_adapter_to_airbear)."""
    candidates = remote_id_wifi_candidates()
    if not candidates:
        return
    current = config.get("RID_WIFI_DEVICE", DEFAULTS["RID_WIFI_DEVICE"]).strip()
    print("Drones broadcast Remote ID over Bluetooth, which the Pi hears itself, or over Wi-Fi (DJI's do), which")
    print("needs a Wi-Fi adapter that can listen in monitor mode.")
    chosen = None
    for adapter in candidates:
        if ask_yes(f"Use {adapter.interface} ({adapter.description}) for drones broadcasting over Wi-Fi?",
                   default=current.lower() in ("auto", adapter.interface.lower())):
            chosen = adapter.interface
            break
    write_config_values({"RID_WIFI_DEVICE": chosen or "none"})
    leave_adapter_to_airbear(chosen)
    print()


def choose_location(config: dict):
    gps = read_json(GPS_STATUS_PATH) or {}
    if gps.get("fix"):
        print(f"Location: from the GPS ({gps['latitude']:.4f}, {gps['longitude']:.4f}).")
        return
    if config.get("LATITUDE") and config.get("LONGITUDE"):
        print(f"Location: {config['LATITUDE']}, {config['LONGITUDE']} (from airbear.conf).")
        return
    print("Without a GPS, the ADS-B decoder works better knowing roughly where the receiver is.")
    answer = ask("Latitude, longitude (for example 34.07, -84.60), or Enter to skip:")
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)\s*", answer)
    if m and abs(float(m.group(1))) <= 90 and abs(float(m.group(2))) <= 180:
        write_config_values({"LATITUDE": m.group(1), "LONGITUDE": m.group(2)})


#
# MARK: - Command
#
USAGE = """usage: airbear <command>

  status          how the feeds, dongles, GPS, drone radios and Bluetooth are doing
  setup           choose which dongle does what, the APRS, ACARS, VDL2, radiosonde and DMR frequencies, the
                  Wi-Fi adapter for drones and the location (sudo)
  restart         restart the AirBear services (sudo)
  correction ROLE the frequency correction (ppm) for that role's dongle, measured the first time (used by the
                  services; FREQUENCY_CORRECTION in airbear.conf)
  code            the admin code the app asks for when another device has claimed the receiver (sudo);
                  code --reset makes a new one, and the next app to manage the receiver claims it
  logs            follow the AirBear services' logs
  version         the installed version
"""


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "status"

    if command == "status":
        print("\n".join(status_lines()))
        return 0
    if command == "setup":
        return setup()
    if command == "restart":
        return subprocess.run(["systemctl", "restart", "airbear.target"]).returncode
    if command == "logs":
        os.execvp("journalctl", ["journalctl", "-u", "airbear-*", "-f", "-n", "50"])
    if command == "version":
        print(VERSION)
        return 0
    if command == "code" and args[1:] in ([], ["--reset"]):
        return admin_code(reset=args[1:] == ["--reset"])

    # used by the services
    if command == "dongle" and len(args) in (2, 3) and args[1] in ROLES and \
            args[2:] in ([], ["index"], ["soapy"], ["serial"]):
        print(wait_for_dongle(args[1], as_index=args[2:] == ["index"], as_soapy=args[2:] == ["soapy"],
                              as_serial=args[2:] == ["serial"]))
        return 0
    if command == "correction" and len(args) == 2 and args[1] in ROLES:
        print(correction_for(args[1]))
        return 0
    if command == "tuning" and len(args) == 2 and args[1] in DATALINK_PORTS:
        print(" ".join(tuning_arguments(args[1], read_config())))
        return 0
    if command == "keep-spare-roles" and len(args) == 1:
        kept = keep_spare_roles()
        for key, role in kept.items():
            print(f"Dongle {key} keeps {role_name(role)}")
        return 0
    if command == "location":
        location = station_location()
        if location:
            print(f"{location[0]:.5f} {location[1]:.5f}")
        return 0
    if command == "apply" and len(args) == 1:
        return apply()
    if command == "config" and len(args) == 2:
        print(read_config().get(args[1], ""))
        return 0

    print(USAGE, end="", file=sys.stderr if command not in ("help", "-h", "--help") else sys.stdout)
    return 0 if command in ("help", "-h", "--help") else 2
