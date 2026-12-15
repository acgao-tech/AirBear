# Where the ACARS and VDL2 fixtures come from

Every line in these files is JSON as acarsdec or dumpvdl2 writes it, one message a line. None was heard by atc-pi2:
borrowing its 2 m antenna for 25 minutes on VDL2 and 25 on ACARS on 22 October 2026 decoded nothing (see
`Docs/ACARS-VDL2.md`, Implementation notes), so no captured free text needed editing. No line names a person.

## acarsdec.jsonl (31 lines)

Written by acarsdec 4.6 with libacars 2.2.1, built by `ServerStuff/receiver/decoder/build-acarsdec.sh` (the shipped
build, with libsndfile input added so it can read sound files; nothing else differs), on atc-pi2:

- Lines 1 to 7: acarsdec decoding `test.wav`, the four-channel recording in acarsdec's own source tarball
  (`decoder/out/acarsdec-4.6.tar.gz`; https://github.com/f00b4r0/acarsdec, GPL-2.0-only). They are transmissions from
  aircraft over Europe (KLM, Norwegian, Air France, British Airways) that acarsdec's authors recorded and publish as
  test data; the messages themselves are machine reports and link tests. `freq` is 0.000 because a sound file has no
  frequency.
- Lines 8 to 31: acarsdec decoding audio made by `Tools/acarsmod.py` from `Tools/blocks.txt`, ACARS blocks written for
  these tests. The ADS-C, CPDLC, media advisory and MIAM texts in them are libacars' own examples
  (`examples/decode_acars_apps.c` in https://github.com/szpajder/libacars, MIT licence, Copyright (c) 2018-2023 Tomasz
  Lemiech), except the ADS-C report from N856DN, which `Tools/adsc.py` made. The registrations are real aircraft's,
  the flights and texts made up; the free text is AirBear's own.

## dumpvdl2.jsonl (9 lines)

Written by dumpvdl2 2.7.0 with libacars 2.2.1, built as `ServerStuff/receiver/decoder/build-dumpvdl2.sh` builds it, on
atc-pi2:

- Lines 1 and 2: the shipped binary decoding `test/vdl2_model_16b_1050kHz.wav`, the modelled VDL2 signal in dumpvdl2's
  own source tarball (`decoder/out/dumpvdl2-2.7.0.tar.gz`; https://github.com/szpajder/dumpvdl2, GPL-3.0-or-later), with
  `--iq-file`. The model carries weather text in X.25 frames dumpvdl2 doesn't recognise.
- Lines 3 to 9: a build with dumpvdl2's binary frame format (`-DRAW_BINARY_FORMAT=ON`, which the shipped build leaves
  out) decoding the AVLC frames `Tools/vdl2frames.py` makes, with `--raw-frames-file`: a ground station information
  frame (XID), a Receive Ready, and ACARS over AVLC from and to aircraft. The ACARS in them is made as for acarsdec
  above. Frames read this way carry no station name.

## dumpvdl2-crafted.jsonl (3 lines)

Written by hand in dumpvdl2's shape, from its source (`fmtr-json.c`, `avlc.c`, `x25.c`, `clnp.c` and the ICAO
application formatters), for what neither recording nor the frame maker produces: ATN (X.25 carrying CLNP, and a
CPDLC uplink inside COTP, session and presentation layers, with the CPDLC element as libacars writes FANS-1/A's), and an
address annotated from dumpvdl2's aircraft and ground station databases, which the receiver doesn't use.
