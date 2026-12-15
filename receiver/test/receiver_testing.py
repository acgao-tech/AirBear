#
# What the receiver's tests (test/test-airbear-*.py) share, standard library only, on a Mac as well as a Pi: the checks
# and their counts, the paths, loading a service's script as a module, free ports, waiting for something to happen,
# starting a service in a process of its own and waiting for its ports, accept() and json made to fail as they do on
# a Pi, a sysfs with dongles in it, and airbear apply with a stand-in systemctl. Each test used to have its own copy of
# most of this, some copies a little different from the others.
#
# A test imports it after putting its own directory on the path, which python3 -I leaves off:
#
#   sys.dont_write_bytecode = True
#   sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
#   from receiver_testing import check, equal, receiver, ...  # noqa: E402
#
# Ports. A test that picks a free port by binding port 0, closing the socket and handing the number on races every
# other program on the machine: once the socket is closed the kernel can give the port to anything, and the service
# then can't have it (tcp_listener waits for it, ten seconds at a time; dsd-neo's stand-in fails). It happened: a
# port picked on 127.0.0.1 alone, which Xcode's CoreDevice had over IPv6, left the line server that binds both waiting
# for good. So, in order of preference: a server in the test's own process binds port 0 itself and says which port it
# got (LineServer(0), VoiceServer(0, ...), Datalink's, Forwarder's); a port that has to be known before its server
# exists (accept() made to fail on it, dsd-neo's API port on a Pi) comes from free_port(), which picks one free on IPv4
# and IPv6 both, as the services bind them; and a service in a process of its own that's told its ports is started by
# start_process(), which picks them that way, waits until every one of them is open, and starts it again on others if
# one was taken in between.
#
import contextlib
import errno
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RECEIVER = os.path.normpath(os.path.join(HERE, ".."))
LIB = os.path.join(RECEIVER, "root", "usr", "lib", "airbear")
CONF = os.path.join(RECEIVER, "root", "etc", "airbear", "airbear.conf")
sys.dont_write_bytecode = True
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import airbear_receiver as receiver  # noqa: E402


def load(script: str, name: str | None = None):
    """A service's script (airbear-dmr, say: they have no .py, so no import finds them) loaded as a module, from
    root/usr/lib/airbear unless `script` is a path, its main() not run. `name` is the module's (airbear_dmr)."""
    path = script if os.sep in script else os.path.join(LIB, script)
    name = name or os.path.basename(path).replace("-", "_")
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


# MARK: - Fixtures

class MissingFixture(Exception):
    """A recording this copy of the receiver doesn't have. run() skips the test that needs it."""


def existing_fixture(*paths) -> str:
    """The first of `paths` that exists."""
    for path in paths:
        if os.path.exists(path):
            return os.path.normpath(path)
    raise MissingFixture(os.path.basename(paths[0]))


def feed_fixture(feed: str, name: str) -> str:
    """A recorded feed. AirBear's own repository keeps them with the app's tests, in Tests/<feed>/Fixtures. The public
    copy of the receiver has the ones that can be shared, in test/feed-fixtures/<feed> (Scripts/publish-receiver.py)."""
    return existing_fixture(os.path.join(HERE, "feed-fixtures", feed, name),
                            os.path.join(RECEIVER, "..", "..", "Tests", feed, "Fixtures", name))


# MARK: - Checks

checks = 0
failures = 0
skipped = 0


def check(condition, what):
    global checks, failures
    checks += 1
    if not condition:
        failures += 1
        print(f"FAIL: {what}")


def equal(a, b, what):
    check(a == b, f"{what}: {a!r} != {b!r}")


def run(*tests):
    """Runs each test, and skips one whose recording isn't in this copy, saying so."""
    global skipped
    for test in tests:
        try:
            test()
        except MissingFixture as missing:
            skipped += 1
            print(f"SKIP: {test.__name__} needs {missing}, which this copy doesn't have")


def finish() -> int:
    """Says how many checks there were and how many failed; the exit status (1 if any failed)."""
    print(f"{checks} checks, {failures} failed" + (f", {skipped} tests skipped" if skipped else ""))
    return 1 if failures else 0


def changelog_version() -> tuple:
    """The version of debian/changelog's top entry, (1, 10, 0) say, or () if it can't be read: for checks that it's
    at least the release that brought what they check, which still pass after the next release."""
    try:
        with open(os.path.join(RECEIVER, "debian", "changelog")) as f:
            top = f.readline()
    except OSError:
        return ()
    words = top.split("(", 1)[1].split(")", 1)[0].split(".") if "(" in top else []
    return tuple(int(word) for word in words) if words and all(word.isdigit() for word in words) else ()


# MARK: - Waiting

def wait_until(condition, timeout: float = 5.0, every: float = 0.02) -> bool:
    """Whether `condition()` holds within `timeout` seconds, looked at every `every` (on the monotonic clock, so a test
    that sets the receiver's clock doesn't change it)."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return bool(condition())
        time.sleep(every)
    return True


# MARK: - Ports

def free_ports(count: int = 1, kind: int = socket.SOCK_STREAM) -> list:
    """`count` different ports free now: TCP ones free on IPv4 and IPv6 both (a dual-stack socket on ::, as
    tcp_listener binds them: one free on 127.0.0.1 alone may be another program's over IPv6), UDP ones on 127.0.0.1,
    where the services take their datagrams. Each is held until all are picked, so none comes twice. Free now, that
    is: see the top for what to prefer."""
    held = []
    try:
        for _ in range(count):
            if kind == socket.SOCK_STREAM:
                s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                s.bind(("::", 0))
            else:
                s = socket.socket(socket.AF_INET, kind)
                s.bind(("127.0.0.1", 0))
            held.append(s)
        return [s.getsockname()[1] for s in held]
    finally:
        for s in held:
            s.close()


def free_port() -> int:
    return free_ports(1)[0]


def free_udp_port() -> int:
    return free_ports(1, socket.SOCK_DGRAM)[0]


def port_open(port: int, greets: bool = False) -> bool:
    """Whether something accepts connections on 127.0.0.1's `port`, and if it `greets`, sends a line of JSON first, as
    the services do (a program that took the port says nothing of the kind, so isn't taken for the service)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as conn:
            data = b""
            while greets and b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            return not greets or data.startswith(b"{")
    except OSError:  # (refused, or no greeting within the time-out)
        return False


# MARK: - A service in a process of its own

def output_of(path: str) -> str:
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def stop_process(process: subprocess.Popen, signal_number=None, timeout: float = 15):
    """Stops `process` (SIGTERM, or `signal_number`), killing it if it hasn't gone in `timeout` seconds."""
    if process.poll() is None:
        process.send_signal(signal_number or signal.SIGTERM)
    try:
        process.wait(timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def start_process(command, count: int, log: str, opens=None, greets: bool = False, env=None,
                  what: str = "the service", attempts: int = 3, timeout: float = 10) -> tuple:
    """Starts a service under test in a process of its own on `count` TCP ports picked for it (free_ports):
    `command(ports)` is its command line. Its output, both streams, goes to the file `log` (output_of() reads it), not
    to a pipe that would fill while no one read it. It's started once each port in `opens(ports)` (every one, unless
    some open only later: dsd-neo's API, say, which a service waiting for its dongle doesn't start) accepts a connection
    on 127.0.0.1, and it's still running: waiting for only the first of them let tests connect to another before it was
    open. With `greets`, each must send a line of JSON as it connects, as every port of airbear-dmr's and airbear-admin's
    does, so that a port another program took isn't mistaken for the service's. Should a port be taken between being
    picked and the service binding it (see the top), the service waits for it or fails: then it's stopped, said so,
    and started again on other ports, up to `attempts` times. Each try waits up to `timeout` seconds, but a port that
    tcp_listener says is in use ends it at once. (process, ports)."""
    output = ""
    for attempt in range(attempts):
        ports = free_ports(count)
        with open(log, "w") as out:
            process = subprocess.Popen(command(ports), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=subprocess.STDOUT)
        waiting = list(opens(ports) if opens else ports)
        taken = [f"TCP port {port} yet" for port in ports]  # (tcp_listener: "Can't serve on TCP port 4410 yet (...)")
        deadline = time.monotonic() + timeout
        while waiting and process.poll() is None and time.monotonic() < deadline:
            if port_open(waiting[0], greets):
                waiting.pop(0)
            elif any(text in output_of(log) for text in taken):
                break
            else:
                time.sleep(0.05)
        if not waiting and process.poll() is None:
            return process, ports
        stop_process(process, timeout=5)
        output = output_of(log)
        if attempt + 1 < attempts:
            print(f"({what} didn't start on ports {ports}, so again on others: {output.strip()[-300:]!r})")
    raise RuntimeError(f"{what} didn't start: {output[-1500:]}")


# MARK: - What fails on a Pi but not here

@contextlib.contextmanager
def failing_accept(port: int, times: int):
    """accept() on the listener on `port` failing `times` times with EMFILE, as a service out of file descriptors
    (a burst of connections) sees it, then working again. (Made to fail, since a Mac's descriptors are many.) What's
    left of `times` is the context's value, a list."""
    real, left = socket.socket.accept, [times]

    def accept(sock):
        if left[0] and sock.fileno() >= 0 and sock.getsockname()[1] == port:
            left[0] -= 1
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        return real(sock)

    socket.socket.accept = accept
    try:
        yield left
    finally:
        socket.socket.accept = real


@contextlib.contextmanager
def nested_too_deep():
    """json.loads raising RecursionError for a line (or a datagram) of nested arrays, as Python 3.11's (Pi OS 12's)
    does past a thousand or so. (Made to, since Python 3.12 and later read far deeper.)"""
    real = json.loads

    def loads(text, *args, **kwargs):
        if text[:4] in (b"[[[[", "[[[["):
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")
        return real(text, *args, **kwargs)

    json.loads = loads
    try:
        yield
    finally:
        json.loads = real


# MARK: - Dongles

def fake_sysfs(root: str, devices) -> str:
    """A sysfs under `root` with these USB devices, as receiver.usb_dongles and DongleWatch read /sys/bus/usb/devices:
    each (name, vendor, product, serial, bus, device, its path under /sys/devices). Its bus directory, the links to
    them, which is what the code is given. Called again with a device of the same name, it changes that device; one
    taken out with unplug() is gone."""
    bus = os.path.join(root, "bus")
    os.makedirs(bus, exist_ok=True)
    for name, vendor, product, serial, bus_number, device, path in devices:
        real = os.path.join(root, "devices", path)
        os.makedirs(real, exist_ok=True)
        for attribute, value in (("idVendor", vendor), ("idProduct", product), ("serial", serial),
                                 ("busnum", bus_number), ("devnum", device)):
            with open(os.path.join(real, attribute), "w") as f:
                f.write(value + "\n")
        link = os.path.join(bus, name)
        if not os.path.lexists(link):
            os.symlink(real, link)
    return bus


def unplug(bus: str, name: str):
    """The device `name` gone from fake_sysfs()'s bus directory `bus`."""
    os.remove(os.path.join(bus, name))


# MARK: - airbear apply

class Apply:
    """airbear apply (receiver.apply) on a copy of the shipped airbear.conf, in a temporary directory with a stand-in
    systemctl that records what it's asked (and runs `also`, more of its shell script, after); while it's in use (a
    context manager) receiver.SYSTEMCTL is that stand-in and receiver.log says nothing. run() hands it a request;
    calls() is what systemctl was asked since the last look."""

    STAND_IN = ("#!/bin/sh\n"
                "# systemctl, for the test: says what it was asked\n"
                "printf '%s\\n' \"$*\" >> \"$(dirname \"$0\")/calls\"\n")

    def __init__(self, also: str = ""):
        self.also = also

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="apply-")
        self.conf = self.path("airbear.conf")
        shutil.copy(CONF, self.conf)
        self.systemctl = self.path("systemctl")
        with open(self.systemctl, "w") as f:
            f.write(self.STAND_IN + self.also)
        os.chmod(self.systemctl, 0o755)
        self.request_path, self.result_path = self.path("apply.json"), self.path("apply-result.json")
        self.saved = receiver.SYSTEMCTL, receiver.log
        receiver.SYSTEMCTL, receiver.log = self.systemctl, lambda message: None
        return self

    def __exit__(self, *exception):
        receiver.SYSTEMCTL, receiver.log = self.saved
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def run(self, request, raw: str | None = None) -> tuple:
        """airbear apply on `request` (or the text `raw`), as written to its request file: (its exit status, the result
        it wrote). The request file is gone after, so it's done once (checked)."""
        with open(self.request_path, "w") as f:
            f.write(raw if raw is not None else json.dumps(request))
        code = receiver.apply(self.request_path, self.result_path, self.conf)
        check(not os.path.lexists(self.request_path), "the request is removed, so it's done once")
        return code, receiver.read_json(self.result_path)

    def calls(self) -> list:
        path = self.path("calls")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            said = f.read().splitlines()
        os.remove(path)
        return said
