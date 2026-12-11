import json
import sys

import httpx
import pytest
from scripts import prepare_demo_v13 as demo


@pytest.fixture
def jar(monkeypatch, tmp_path):
    path = tmp_path / "session.json"
    monkeypatch.setenv("FULFILLFLOW_SESSION_FILE", str(path))
    monkeypatch.setattr(sys, "argv", ["prepare_demo_v13.py"])
    return path


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "private{",
        "[]",
        '{"origin":42}',
        "{}",
        '{"origin":"http://localhost:8000","cookie":"private","csrf_token":null}',
        '{"origin":"http://localhost:8000","cookie":"private; extra","csrf_token":"valid"}',
    ],
)
def test_invalid_session_stops_before_http(jar, contents, capsys):
    if contents is not None:
        jar.write_text(contents, encoding="utf-8")
    assert demo.main() == 1
    output = capsys.readouterr()
    assert not output.out
    assert "FULFILLFLOW_SESSION_FILE" in output.err
    assert "private" not in output.err


@pytest.mark.parametrize(
    "failure,diagnostic",
    [(401, "login_operator.py"), (403, "CSRF"), (503, "uncertain"), ("lost", "uncertain")],
)
def test_failed_write_stops_without_replay_or_leaks(jar, monkeypatch, capsys, failure, diagnostic):
    jar.write_text(
        json.dumps(
            {
                "origin": "http://localhost:8000",
                "cookie": "private-cookie",
                "csrf_token": "private-csrf",
            }
        ),
        encoding="utf-8",
    )
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"items": []})
        assert request.headers["Cookie"] == "fulfillflow_session=private-cookie"
        assert request.headers["X-CSRF-Token"] == "private-csrf"
        if failure == "lost":
            raise httpx.ReadTimeout("private-details", request=request)
        return httpx.Response(failure, text="private-body")

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    assert demo.main() == 1
    assert methods == ["GET", "POST"]
    output = capsys.readouterr()
    assert not output.out
    assert diagnostic in output.err
    assert "private" not in output.err
