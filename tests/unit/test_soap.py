import pytest

from wowswarm.gm.soap import GMCommandError, GMError, build_request, parse_response

OK = b"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/"
  xmlns:ns1="urn:MaNGOS"><SOAP-ENV:Body><ns1:executeCommandResponse>
<result>Players online: 0 (max: 0)\r\nServer uptime: 1 minute(s) 2 second(s).\r\n</result>
</ns1:executeCommandResponse></SOAP-ENV:Body></SOAP-ENV:Envelope>"""

FAULT = b"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/">
<SOAP-ENV:Body><SOAP-ENV:Fault><faultcode>SOAP-ENV:Client</faultcode>
<faultstring>Account with this name already exist!</faultstring>
</SOAP-ENV:Fault></SOAP-ENV:Body></SOAP-ENV:Envelope>"""


def test_request_escapes_the_command():
    body = build_request("announce <b> & co").decode()
    assert "<command>announce &lt;b&gt; &amp; co</command>" in body


def test_result_text_is_returned():
    assert "Server uptime" in parse_response("server info", OK)


def test_fault_raises_with_server_text():
    with pytest.raises(GMCommandError) as info:
        parse_response("account create X y", FAULT)
    assert "already exist" in info.value.output


def test_garbage_raises():
    with pytest.raises(GMError):
        parse_response("x", b"not xml")
