#!/usr/bin/env python3
"""Context: Test the real admin and remote daemons without radios or an account."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parents[1]


def stop(process):
    process.terminate()
    try:
        process.wait(8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise AssertionError("The service did not stop")


with tempfile.TemporaryDirectory(prefix="airbear-remote-test-") as directory:
    work = Path(directory)
    binary = work / "airbear-remote"
    env = dict(os.environ, CGO_ENABLED="0")
    subprocess.run(["go", "build", "-mod=readonly", "-o", str(binary), "."], cwd=HERE / "remote", env=env, check=True)
    with socket.socket() as temporary:
        temporary.bind(("127.0.0.1", 0))
        port = temporary.getsockname()[1]
    with (work / "admin.log").open("w") as admin_log:
        admin = subprocess.Popen([sys.executable, str(HERE / "root/usr/lib/airbear/airbear-admin"),
                                  "--simulate", str(HERE / "test/admin-scenarios/atc-pi2.json"),
                                  "--state-dir", directory, "--port", str(port)], stdout=admin_log, stderr=admin_log)
        try:
            for _ in range(100):
                try:
                    connection = socket.create_connection(("127.0.0.1", port), timeout=2)
                    break
                except OSError:
                    if admin.poll() is not None:
                        raise AssertionError("The admin failed to start")
                    time.sleep(0.1)
            else:
                raise AssertionError("The admin did not listen")
            connection.settimeout(10)
            with connection, connection.makefile("rb") as stream:
                hello = json.loads(stream.readline())
                assert hello["event"] == "hello"
                sequence = 0

                def request(op, **arguments):
                    global sequence
                    sequence += 1
                    connection.sendall((json.dumps(dict(arguments, op=op, id=sequence)) + "\n").encode())
                    while True:
                        answer = json.loads(stream.readline())
                        if answer.get("id") == sequence:
                            return answer

                assert request("remote", action="status")["error"] == "unauthorized"
                assert request("claim", device="Remote integration test")["ok"]
                assert request("remote", action="invalid")["error"] == "invalid"

                control_socket = work / "remote.sock"
                args = [str(binary), "--receiver", str(work / "admin.json"), "--state-dir", str(work / "remote"),
                        "--socket", str(control_socket), "--staging"]
                with (work / "remote.log").open("w") as remote_log:
                    remote = subprocess.Popen(args, stdout=remote_log, stderr=remote_log)
                    try:
                        for _ in range(100):
                            if control_socket.exists():
                                break
                            if remote.poll() is not None:
                                raise AssertionError("The remote service failed to start")
                            time.sleep(0.05)
                        assert control_socket.stat().st_mode & 0o777 == 0o600
                        assert (work / "remote").stat().st_mode & 0o777 == 0o700
                        reply = request("remote", action="status")
                        assert reply["ok"] and reply["remote"]["signedIn"] is False
                        assert reply["remote"]["receiverID"] == hello["receiver"]["id"]
                        assert request("remote", action="complete", state="invalid", ticket="test-ticket-must-not-be-logged")["error"] == "remote"
                        duplicate = subprocess.run(args, capture_output=True, timeout=8)
                        assert duplicate.returncode != 0
                        assert request("remote", action="status")["ok"]
                    finally:
                        stop(remote)
                assert request("remote", action="status")["error"] == "unavailable"
        finally:
            stop(admin)
    assert "test-ticket-must-not-be-logged" not in (work / "admin.log").read_text()

print("PASS: authorized admin control, private socket and state, stable receiver identity, expired sign-in, process lock, service failure, credential log protection")
