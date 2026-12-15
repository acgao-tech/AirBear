# Remote ID test fixtures

Both files were generated with opendroneid-core-c, the reference encoder and decoder for ASTM F3411 and EN 4709-002
Remote ID, by `Tests/RemoteID/Tools/odid_vectors.c` built against a clone of the library (not kept in this repository):

    cc -O2 -I$ODID/libopendroneid -o odid_vectors Tools/odid_vectors.c $ODID/libopendroneid/opendroneid.c -lm
    ./odid_vectors vectors > Fixtures/odid-vectors.jsonl
    ./odid_vectors flight  > Fixtures/flight.jsonl

- Source: https://github.com/opendroneid/opendroneid-core-c, commit 849c03adbe0cdd68997a462fafab397edcfe53f3
  (7 October 2026); `libopendroneid/opendroneid.c` SHA-256
  60b0964f5f2a0dc13833eb6a304f7bd3f64bb9c227fae168c7caba53c82927c2, `opendroneid.h`
  a60b9b38c4fa82d7c85437dc11f57f0dea4ebf8bb4b90b3ff3c21c585ccd55f4.
- Licence: the library is Apache License 2.0 (SPDX-License-Identifier: Apache-2.0, Copyright (C) 2019 Intel
  Corporation). No part of it is in these files or in the app: they are the library's output, encoded messages and
  what its decoder made of them. The generator is this repository's own.

## odid-vectors.jsonl

1,306 vectors, one JSON object a line (SHA-256 b5e1bcdcef3cbc7136abae7de67db2016f5602472954ee91d21b24a07928cd2e). Each
has the message as `hex` (the 25 bytes, or a message pack), and what `decodeOpenDroneID` decoded from it, field by field,
with the library's own sentinels (361° for no direction, 255 m/s for no speed, -1000 m for no altitude, 0xFFFF for no
time):

- 256 Basic IDs: every ID type (0 to 15) with every UA type (0 to 15), IDs of every length up to 20 characters without
  a NUL, binary UTM-assigned IDs and session IDs;
- 838 Locations: every status and both height references, every whole degree of direction and the rounding at 359.6°,
  each horizontal speed band (0.25 m/s steps to 63.75, then 0.75 m/s steps to 254.25) and the sentinel, vertical speeds,
  altitudes and heights from the sentinel to 31,767.5 m, positions at the poles, the antimeridian, the equator and no
  fix, every value of each accuracy nibble, timestamps from 0 to 3600 s and the sentinel, and 300 random combinations;
- 31 authentication pages: every type on page 0 with lengths up to 255, and pages 1 to 15;
- 45 Self-IDs and 30 Operator IDs: description and ID types, texts of every length to the full field without a NUL;
- 74 System messages: every operator location type with every classification type, every EU category and class,
  area counts, radii (in 10 m steps), ceilings, floors, operator altitudes and positions, and times;
- 16 copies of one Location with protocol versions 0 to 15;
- 16 packs: one of each size from 1 to 9 messages, which the library accepts, and seven it refuses (two Locations, a pack
  inside a pack, an unknown message type, three Basic IDs, a message size of 24, no messages, ten messages).

## flight.jsonl

A receiver's feed in the wire format of Docs/Remote-ID.md, section 3.7 (SHA-256
81e5f436aafcb2965913eb333943f94580f9536b8d73b6f0d5975813df8a3c75): a `hello` line, then 1,543 frames, each line's `t`
the receiver's clock, from 14:58:30 UTC on 22 October 2026 for just under three minutes, across the top of the hour.
Every message was encoded by the library; the positions are over Atlanta and the IDs and texts say TEST.

- Drone A (serial AB12ATEST000001, a multirotor) waits 10 s on the ground, climbs at 2 m/s to 60 m, flies north at
  8 m/s, turns east, flies east, hovers (still saying east, then saying no direction), descends, lands and goes quiet
  at 170 s. Its operator walks north slowly. Heard over Bluetooth 4 (D2:1A:7C:55:0E:91, each advertisement three
  times 100 ms apart, the Basic ID twice) with its first Basic ID after its first three locations; over a Wi-Fi beacon
  from 40 to 120 s (60:60:1F:AB:CD:EF on channel 6, a pack of five messages a second, each beacon twice); and over
  Bluetooth 5 from 60 to 70 s (E4:5F:01:23:45:67, packs of two).
- Drone B (C4:4F:33:12:34:56) hovers from 20 to 80 s and never sends a Basic ID.
- Drone C (F0:0D:CA:FE:00:01) flies north from 100 to 160 s; its Basic ID, a session ID (type 225, then
  TESTSESSION0001), starts ten seconds after it was first heard.

`Tools/serve_flight.py` serves it on a TCP port at its own pace, for replaying into the app or the test binary's
`--replay` mode.
