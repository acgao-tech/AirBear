#
# DMR voice (port 4411) into history's audio table. airbear-dmr keeps the calls of the last hour in memory and
# writes none of them; this is the subscriber that does. The hello and the live / recording lines are the voice
# port's (Docs/DMR.md, section 9.3, and ATCDmrVoiceReader): IMA ADPCM, 8 kHz, blocks of 160 samples, 84 bytes
# each (4-byte header, then the samples two to a byte). That is the blob ATCImaAdpcm.decode(blocks:) accepts.
# History stores it as codec 2, not AAC: there is no encoder on the Pi.
#
from __future__ import annotations

import base64
import datetime
from enum import Enum, auto
import json
import socket
import threading
import time

from .codec import iround
from .recorder import ADPCM_BLOCK, Recorder, _log

HOST = "127.0.0.1"
PORT = 4411
BLOCK_SAMPLES = 160
BLOCK_SECONDS = BLOCK_SAMPLES / 8000
# A call's voice past ten minutes isn't kept (airbear-dmr's LONGEST_CALL_SECONDS).
MAX_BLOCKS = 600 * (1000 // 20)
LIVE_ON = b'{"op":"live","on":true}\n'


def adpcm_ok(audio: bytes) -> bool:
    """Whole blocks with a step index the decoder accepts (0 to 88). Empty is not a voice."""
    if not audio or len(audio) % ADPCM_BLOCK:
        return False
    for offset in range(2, len(audio), ADPCM_BLOCK):
        if audio[offset] > 88:
            return False
    return True


def _radio_id(value) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str) and value.strip().isdigit():
        return str(int(value.strip()))
    return None


def _call_id(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _seq(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > MAX_BLOCKS:
        return None
    return value


def _iso_ms(value) -> int | None:
    if not isinstance(value, str) or len(value) < 19:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return iround(moment.timestamp() * 1000)


def _playable(hello: dict) -> bool:
    """The app's rule (ATCDmrVoiceHello.isPlayable): the voice feed, IMA ADPCM, 8 kHz, blocks of 160.
    A missing codec, rate or block size is the receiver's own. voice false sends nothing."""
    feed = hello.get("feed")
    codec = hello.get("codec")
    if not (isinstance(feed, str) and feed.lower() == "dmrvoice") and codec is None:
        return False
    if codec is None:
        codec = "ima-adpcm"
    if not isinstance(codec, str) or codec.lower() != "ima-adpcm":
        return False
    rate = hello.get("rate", 8000)
    block = hello.get("blockSamples", BLOCK_SAMPLES)
    if isinstance(rate, bool) or not isinstance(rate, int) or rate != 8000:
        return False
    if isinstance(block, bool) or not isinstance(block, int) or block != BLOCK_SAMPLES:
        return False
    return hello.get("voice") is not False


def _blocks_for(duration) -> int | None:
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
        return None
    return int(round(float(duration) / BLOCK_SECONDS))


def _get_request(call: str) -> bytes:
    return (json.dumps({"op": "get", "call": call}, separators=(",", ":")) + "\n").encode("ascii")


def _peer(target: str | None, group: bool) -> str | None:
    if target is None:
        return None
    return f"TG {target}" if group else f"ID {target}"


class _PartPhase(Enum):
    RECEIVING = auto()
    FINISHED = auto()


class _Part:
    """One call's lines, by seq. Whole when they run from 0 with no gap and, when the end says a
    length, hold that many blocks (ATCDmrVoiceStore.Part.isWhole)."""

    def __init__(self):
        self.lines: dict[int, bytes] = {}
        self.phase = _PartPhase.RECEIVING

    def add(self, seq: int, data: bytes) -> None:
        if self.phase is _PartPhase.FINISHED:
            return
        if sum(len(item) for item in self.lines.values()) - len(self.lines.get(seq, b"")) + len(data) > MAX_BLOCKS * ADPCM_BLOCK:
            return
        self.lines[seq] = data

    def finish(self, duration, needs_duration: bool) -> bytes | None:
        self.phase = _PartPhase.FINISHED
        if not self.lines:
            return None
        seqs = sorted(self.lines)
        if seqs != list(range(len(seqs))):
            return None
        blob = b"".join(self.lines[i] for i in seqs)
        if not adpcm_ok(blob):
            return None
        if duration is None:
            return None if needs_duration else blob
        blocks = _blocks_for(duration)
        if blocks is None or len(blob) // ADPCM_BLOCK != blocks:
            return None
        return blob


class VoiceCapture:
    """A call's ADPCM, ready to store. `live` is the copy heard as it was said; a recording is the
    one asked for, and its end names the radio."""

    def __init__(self, call: str, audio: bytes, t: int, live: bool, source: str | None = None,
                 peer: str | None = None, summary: str | None = None, payload: bytes | None = None):
        self.call = call
        self.audio = audio
        self.t = t
        self.live = live
        self.source = source
        self.peer = peer
        self.summary = summary
        self.payload = payload


class VoiceAction:
    def __init__(self, send: bytes | None = None, capture: VoiceCapture | None = None):
        self.send = send
        self.capture = capture


class VoiceSession:
    """One connection's lines. Live audio is asked for after a playable hello. A live copy that isn't
    whole (a dropped line's seq gap, or an end whose length doesn't match) is asked for as a recording,
    which comes whole. A call still wanted is asked for again after the next hello."""

    def __init__(self):
        self.playable = False
        self.live: dict[str, _Part] = {}
        self.recording: dict[str, _Part] = {}
        self.waiting: set[str] = set()
        self.done: set[str] = set()

    def reset_connection(self) -> None:
        self.playable = False
        self.live.clear()
        self.recording.clear()

    def stored(self, call: str) -> None:
        self.done.add(call)
        self.waiting.discard(call)
        self.live.pop(call, None)
        self.recording.pop(call, None)

    def unstored(self, call: str) -> bytes | None:
        """The live copy could not be kept (no call event yet, and a live end names no radio)."""
        if call in self.done or call in self.waiting:
            return None
        self.waiting.add(call)
        return _get_request(call)

    def take(self, line: str, now_ms: int) -> list[VoiceAction]:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(obj, dict):
            return []
        kind = obj.get("type")
        if kind == "hello":
            return self._hello(obj)
        if not self.playable or not isinstance(kind, str):
            return []
        if kind in ("audio", "recording"):
            self._audio(obj, kind == "recording")
            return []
        if kind == "audio-end":
            return self._live_end(obj, now_ms)
        if kind == "recording-end":
            return self._recording_end(obj, now_ms)
        if kind == "recording-missing":
            call = _call_id(obj.get("call"))
            if call:
                self.stored(call)
            return []
        return []

    def _hello(self, hello: dict) -> list[VoiceAction]:
        self.playable = _playable(hello)
        if not self.playable:
            return []
        actions = [VoiceAction(send=LIVE_ON)]
        for call in sorted(self.waiting):
            actions.append(VoiceAction(send=_get_request(call)))
        return actions

    def _part(self, call: str, recording: bool) -> _Part:
        parts = self.recording if recording else self.live
        part = parts.get(call)
        if part is None:
            if len(parts) >= 32:
                parts.pop(next(iter(parts)), None)
            part = _Part()
            parts[call] = part
        return part

    def _audio(self, obj: dict, recording: bool) -> None:
        call = _call_id(obj.get("call"))
        seq = _seq(obj.get("seq"))
        text = obj.get("data")
        if call is None or seq is None or call in self.done or not isinstance(text, str):
            return
        try:
            data = base64.b64decode(text, validate=True)
        except (ValueError, TypeError):
            return
        if not adpcm_ok(data):
            return
        if recording and seq == 0:
            self.recording[call] = _Part()
        part = self._part(call, recording)
        part.add(seq, data)

    def _live_end(self, obj: dict, now_ms: int) -> list[VoiceAction]:
        call = _call_id(obj.get("call"))
        if call is None or call in self.done:
            return []
        part = self.live.get(call)
        if part is None or part.phase is _PartPhase.FINISHED:
            return []
        blob = part.finish(obj.get("duration"), True)
        if blob is None:
            if call not in self.waiting:
                self.waiting.add(call)
                return [VoiceAction(send=_get_request(call))]
            return []
        return [VoiceAction(capture=VoiceCapture(call, blob, now_ms, live=True))]

    def _recording_end(self, obj: dict, now_ms: int) -> list[VoiceAction]:
        call = _call_id(obj.get("call"))
        if call is None or call in self.done:
            return []
        part = self.recording.get(call)
        if part is None or part.phase is _PartPhase.FINISHED:
            return []
        blob = part.finish(obj.get("duration"), False)
        if blob is None:
            return []
        source = _radio_id(obj.get("source"))
        target = _radio_id(obj.get("target"))
        group = obj.get("group") is True
        payload = _call_payload(call, source, target, group, obj.get("start"), obj.get("duration"))
        return [VoiceAction(capture=VoiceCapture(
            call, blob, now_ms, live=False, source=source, peer=_peer(target, group),
            summary="call", payload=payload,
        ))]


def _call_payload(call: str, source: str | None, target: str | None, group: bool, start, duration) -> bytes | None:
    """A call-end line the app can find the call in (`fields["call"]`), when the 4410 line hasn't been kept."""
    if source is None:
        return None
    body: dict = {"type": "call", "state": "end", "call": call, "source": int(source)}
    if target is not None:
        body["target"] = int(target)
        body["group"] = group
    if isinstance(start, str):
        body["start"] = start
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        body["duration"] = duration
    return json.dumps(body, separators=(",", ":")).encode("ascii")


def follow_voice(recorder: Recorder, stop: threading.Event, host: str = HOST, port: int = PORT) -> None:
    """Read port 4411 until `stop`. A bad line is skipped; a dropped connection is tried again."""
    session = VoiceSession()
    while not stop.is_set():
        try:
            sock = socket.create_connection((host, port), timeout=5)
        except OSError:
            recorder.feed_state["dmrvoice"] = "down"
            stop.wait(2)
            continue
        recorder.feed_state["dmrvoice"] = "connected"
        session.reset_connection()
        try:
            sock.settimeout(1)
            pending = b""
            while not stop.is_set():
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                pending += chunk
                if len(pending) > 4_000_000:
                    pending = b""
                    break
                while b"\n" in pending:
                    raw, pending = pending.split(b"\n", 1)
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        actions = session.take(line, iround(time.time() * 1000))
                    except Exception:
                        continue
                    for action in actions:
                        if action.send is not None:
                            sock.sendall(action.send)
                        elif action.capture is not None:
                            _keep(recorder, session, sock, action.capture)
        except Exception:
            pass
        finally:
            recorder.feed_state["dmrvoice"] = "down"
            try:
                sock.close()
            except OSError:
                pass
        stop.wait(2)


def _keep(recorder: Recorder, session: VoiceSession, sock: socket.socket, capture: VoiceCapture) -> None:
    try:
        ok = recorder.store_dmr_voice(
            capture.call, capture.audio, source=capture.source, t=capture.t,
            peer=capture.peer, summary=capture.summary, payload=capture.payload,
        )
    except Exception as error:
        _log(f"history couldn't store DMR call {capture.call}'s voice: {error}")
        return
    if ok:
        session.stored(capture.call)
        return
    if capture.live:
        request = session.unstored(capture.call)
        if request is not None:
            sock.sendall(request)
        return
    session.stored(capture.call)
    _log(f"history kept no voice for DMR call {capture.call}: the call couldn't be identified")


def start_voice(recorder: Recorder, stop: threading.Event, host: str = HOST, port: int = PORT) -> threading.Thread:
    thread = threading.Thread(
        target=follow_voice, args=(recorder, stop, host, port), name="history-dmrvoice", daemon=True,
    )
    thread.start()
    return thread
