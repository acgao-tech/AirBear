#!/usr/bin/env python
#
#   radiosonde_auto_rx - AirBear Exporter
#
#   Added by AirBear (https://acgao.com/airbear-setup/). Released under GNU GPL v3 or later, as auto_rx is.
#
#   Sends each telemetry dictionary, complete, as one line of JSON in a UDP datagram to a local port, where the
#   AirBear receiver's airbear-sonde service passes it on to the app. The payload summary output (ozimux.py) carries
#   only a fixed set of fields; this carries every one the decoder and auto_rx produced.
#

import json
import logging
import socket


class AirBearExporter(object):
    """ Push every field of each telemetry frame to a local UDP port, as one line of JSON. """

    def __init__(self, port, host="127.0.0.1"):
        self.address = (host, int(port))
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        logging.info("AirBear - Sending telemetry to UDP %s:%d" % self.address)

    def add(self, telemetry):
        """ Send one frame. datetime_dt is the same instant as datetime, as a Python datetime, so it's left out;
        anything else JSON can't hold is sent as text. """
        _line = json.dumps(
            {k: v for k, v in telemetry.items() if k != "datetime_dt"}, default=str
        )
        try:
            self.socket.sendto(_line.encode("utf-8"), self.address)
        except Exception as e:
            logging.debug("AirBear - Could not send telemetry: %s" % str(e))

    def update_station_position(self, lat, lon, alt):
        """ Called when the station's GPS position changes; not needed here. """
        pass

    def close(self):
        try:
            self.socket.close()
        except Exception:
            pass
