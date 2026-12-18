"""Searches by mobile number never reach a request log (project rule "No personal data in URLs or logs").

`GET /service-requests/?q=9876543210` (and the same `q` on `/users/`, `/admin/contacts/`, `/admin/contact-messages/`)
puts a phone number in the address. Every place that writes request lines drops the query string:
runserver on qa (the django.server logger, grama/logfilters.py), Gunicorn in production (no access log) and our own
Nginx template (`gc_noquery`, `$uri`).
"""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path

from django.core.servers.basehttp import WSGIRequestHandler

from grama.logfilters import strip_query

ROOT = Path(__file__).resolve().parents[2]
NUMBER = "9876543210"


def test_runserver_request_lines_lose_the_query_string():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("django.server")
    logger.addHandler(handler)
    try:
        # What runserver writes for each request (WSGIRequestHandler.log_message).
        fake = WSGIRequestHandler.__new__(WSGIRequestHandler)
        fake.request = None
        fake.requestline = f"GET /api/v1/service-requests/?q={NUMBER}&page=2 HTTP/1.1"
        fake.client_address = ("127.0.0.1", 50000)
        fake.log_message('"%s" %s %s', fake.requestline, "200", "512")
    finally:
        logger.removeHandler(handler)
    written = stream.getvalue()
    assert "/api/v1/service-requests/" in written and "200" in written
    assert NUMBER not in written and "q=" not in written


def test_strip_query_keeps_the_rest_of_the_line():
    assert strip_query(f'"GET /api/v1/users/?q={NUMBER} HTTP/1.1" 200 12') == '"GET /api/v1/users/ HTTP/1.1" 200 12'
    assert strip_query('"GET /api/v1/users/ HTTP/1.1" 200 12') == '"GET /api/v1/users/ HTTP/1.1" 200 12'


def test_production_gunicorn_writes_no_access_log():
    start = (ROOT / "deploy/qa/BVT-start.sh").read_text(encoding="utf-8")
    gunicorn = start[start.index("grama.wsgi:application"):]
    gunicorn = gunicorn[: gunicorn.index("else")]
    assert "--access-logfile" not in gunicorn and "access-logformat" not in gunicorn


def test_our_nginx_logs_the_path_without_the_query():
    for name in ("nginx-site-http.conf", "nginx-site-https.conf"):
        conf = (ROOT / "deploy/templates" / name).read_text(encoding="utf-8")
        fmt = re.search(r"log_format gc_noquery (.*?);", conf, re.S).group(1)
        assert "$uri" in fmt and "$request_uri" not in fmt and "$request " not in fmt and "$args" not in fmt
        for line in re.findall(r"^\s*access_log\s+([^;]+);", conf, re.M):
            assert line.strip() == "off" or line.strip().endswith("gc_noquery"), (name, line)
