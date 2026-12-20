"""Real HTTPResponse streams, including a peer that keeps the result stream open."""
import http.client
import socket
from email.message import Message
from io import BytesIO

import pytest

from app import mcp_http
from app.errors import UpstreamFailure


@pytest.mark.parametrize('payload', [{'result': {'ok': True}}, {'error': {'code': -1}}])
def test_result_without_eof(payload):
    import json
    left, right = socket.socketpair()
    left.settimeout(.2)
    response = http.client.HTTPResponse(left)
    try:
        right.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n'
                      + ('data: ' + json.dumps({'id': 7, **payload}) + '\n\n').encode())
        response.begin()
        assert mcp_http._decode_response(response, 7) == {'id': 7, **payload}
    finally:
        response.close()
        left.close()
        right.close()


class Pieces:
    def __init__(self, body, width):
        self.body = BytesIO(body)
        self.width = width
        self.headers = Message()
        self.headers['Content-Type'] = 'text/event-stream'
    def read1(self, n):
        return self.body.read(min(n, self.width))
    def read(self, n):
        return self.body.read(n)


@pytest.mark.parametrize('width', [1, 3, 8192])
def test_chunks_multiline_notifications_and_wrong_id(width):
    stream = (b'data: {"method":"notice"}\r\n\r\n'
              b'data: {"id":8,"result":{}}\n\n'
              b'data: {"id":7,\r\ndata: "result":{"text":"'
              + '中文'.encode() + b'"}}\r\n\r\n')
    assert mcp_http._decode_response(Pieces(stream, width), 7)['result']['text'] == '中文'


@pytest.mark.parametrize('body', [b'data: {"id":7,"result":', b'data: {"id":7,"result":{}}\n', b'data: nope\n\n'])
def test_truncated_or_invalid_event(body):
    with pytest.raises(UpstreamFailure):
        mcp_http._decode_response(Pieces(body, 3), 7)


def test_cumulative_limit(monkeypatch):
    monkeypatch.setattr(mcp_http, 'MAX_RESPONSE_BYTES', 50)
    with pytest.raises(UpstreamFailure, match='1 MB'):
        mcp_http._decode_response(Pieces(b': ping\n\n' * 20, 3), 7)


@pytest.mark.parametrize('body,expected', [(b'data: {"id":1,"result":{}}\n\n', {}), (b': waiting\n\n', None)])
def test_post_closes_response_and_connection_on_result_or_timeout(monkeypatch, body, expected):
    left, right = socket.socketpair()
    left.settimeout(.1)
    response = http.client.HTTPResponse(left)
    right.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n' + body)
    response.begin()
    closed = []
    class Connection:
        def request(self, *args, **kwargs): pass
        def getresponse(self): return response
        def close(self): closed.append(True)
    monkeypatch.setattr(mcp_http, '_resolve_public_host', lambda *args: 'synthetic')
    monkeypatch.setattr(mcp_http, '_PinnedHTTPSConnection', lambda *args: Connection())
    try:
        session = mcp_http.McpHttpSession('https://synthetic.invalid')
        if expected is None:
            with pytest.raises(UpstreamFailure, match='超时'):
                session._rpc('test')
        else:
            assert session._rpc('test') == expected
        assert response.isclosed()
        assert closed == [True]
    finally:
        response.close(); left.close(); right.close()
