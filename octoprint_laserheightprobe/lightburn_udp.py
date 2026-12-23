# coding=utf-8
"""LightBurn's UDP remote: load a file and press Start from the plugin.

LightBurn listens for short text commands on UDP port 19840 and answers on port 19841 of the
sender's address. The ones used here:

    PING              -> "OK" when LightBurn is running
    STATUS            -> "OK" when it is idle, "!" while it is busy (a job streaming, or a box
                         open on its screen: a modal box blocks every command except PING)
    LOADFILE:<path>   -> "OK" once the file is open (the path is on LightBurn's computer)
    START             -> "OK" when the job has been started

Seen on the bench (2026-11-28 and 29): a START can be answered "OK" and still start nothing, a
LOADFILE can go unanswered while LightBurn is busy, and a box on LightBurn's screen makes STATUS
and START answer "!" for ever. The job runner (jobrunner.py) deals with those; this module only
asks and reports what came back.

The plugin sends only to the computer LightBurn's bridge connection came from, or to the host
named in the settings. Never to an address taken from an API call.
"""
from __future__ import absolute_import

import socket
import threading

PORT = 19840
REPLY_PORT = 19841
OK = "OK"
BUSY = "!"


class LightBurnUdp(object):
    """One LightBurn. ask() returns the reply text, or None when nothing came back in time."""

    def __init__(self, host, port=PORT, reply_port=REPLY_PORT, timeout=10.0, make_socket=None):
        self.host = host
        self.port, self.reply_port, self.timeout = int(port), int(reply_port), float(timeout)
        self._make_socket = make_socket or self._socket
        self._lock = threading.Lock()

    @staticmethod
    def _socket():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return sock

    def ask(self, command, timeout=None):
        """Send one command; the reply as text ("OK", "!", ...), or None on silence.
        Raises OSError when the socket cannot be opened (the reply port in use by another program)."""
        wait = self.timeout if timeout is None else float(timeout)
        with self._lock:
            address = socket.gethostbyname(self.host)          # replies are matched by address: a name needs it too
            sock = self._make_socket()
            try:
                sock.bind(("", self.reply_port))
                sock.settimeout(wait)
                sock.sendto(command.encode("utf-8"), (address, self.port))
                while True:
                    try:
                        data, addr = sock.recvfrom(1024)
                    except socket.timeout:
                        return None
                    if addr[0] == address:               # a stray packet from elsewhere is not the answer
                        return data.decode("utf-8", "replace").strip()
            finally:
                sock.close()

    def ping(self, timeout=5.0):
        return self.ask("PING", timeout) == OK

    def status(self, timeout=5.0):
        """"OK" (idle), "!" (busy or behind a box), or None (no answer)."""
        return self.ask("STATUS", timeout)

    def load(self, path, timeout=30.0):
        return self.ask("LOADFILE:" + path, timeout)

    def start(self, timeout=15.0):
        return self.ask("START", timeout)
