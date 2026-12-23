"""LightBurn's UDP remote (lightburn_udp.py) against a real socket on this computer and a fake one."""
import socket
import threading

from lhp_pkg.lightburn_udp import LightBurnUdp


class FakeSocket(object):
    def __init__(self, replies):
        self.replies, self.sent, self.bound, self.closed = list(replies), [], None, False

    def bind(self, addr):
        self.bound = addr

    def settimeout(self, t):
        self.timeout = t

    def sendto(self, data, addr):
        self.sent.append((data, addr))

    def recvfrom(self, n):
        if not self.replies:
            raise socket.timeout()
        return self.replies.pop(0)

    def close(self):
        self.closed = True


def test_a_command_goes_to_lightburns_port_and_the_reply_comes_back_as_text():
    sock = FakeSocket([(b"OK\n", ("192.0.2.7", 19840))])
    lb = LightBurnUdp("192.0.2.7", make_socket=lambda: sock)
    assert lb.ask("LOADFILE:/jobs/a b.lbrn2") == "OK"
    assert sock.sent == [(b"LOADFILE:/jobs/a b.lbrn2", ("192.0.2.7", 19840))]
    assert sock.bound == ("", 19841) and sock.closed


def test_silence_is_none_and_a_packet_from_another_address_is_not_the_answer():
    sock = FakeSocket([])
    assert LightBurnUdp("192.0.2.7", make_socket=lambda: sock).ask("PING", 0.1) is None and sock.closed
    sock = FakeSocket([(b"OK", ("192.0.2.99", 19840)), (b"!", ("192.0.2.7", 19840))])
    assert LightBurnUdp("192.0.2.7", make_socket=lambda: sock).ask("STATUS") == "!"


def test_the_helpers():
    def lb(reply):
        return LightBurnUdp("192.0.2.7", make_socket=lambda: FakeSocket([(reply, ("192.0.2.7", 19840))] if reply else []))
    assert lb(b"OK").ping() is True and lb(b"!").ping() is False and lb(None).ping(0.05) is False
    assert lb(b"!").status() == "!" and lb(b"OK").load("/x.lbrn2") == "OK" and lb(b"OK").start() == "OK"


def test_over_a_real_socket_pair():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.settimeout(5.0)
    seen = []

    def serve():
        data, addr = server.recvfrom(1024)
        seen.append(data)
        server.sendto(b"OK", addr)
    thread = threading.Thread(target=serve)
    thread.start()
    lb = LightBurnUdp("127.0.0.1", port=port, reply_port=0, timeout=5.0)
    try:
        assert lb.ask("PING") == "OK"
    finally:
        thread.join()
        server.close()
    assert seen == [b"PING"]


def test_lightburns_computer_may_be_given_by_name(monkeypatch):
    from lhp_pkg import lightburn_udp
    monkeypatch.setattr(lightburn_udp.socket, "gethostbyname", lambda name: {"laser-mac.test": "192.0.2.7"}[name])
    sock = FakeSocket([(b"OK", ("192.0.2.7", 19840))])
    assert LightBurnUdp("laser-mac.test", make_socket=lambda: sock).ping()
    assert sock.sent == [(b"PING", ("192.0.2.7", 19840))]
