"""Keep query strings out of the request log (project rule "No personal data in URLs or logs").

Officials search lists by a citizen's mobile number (`GET /service-requests/?q=98…`, `/users/`, `/admin/contacts/`,
`/admin/contact-messages/`), so the address can carry a phone number. Production runs Gunicorn without an access log
and our own Nginx template logs `$uri` (`gc_noquery`); `runserver` on qa logs every request line through
`django.server`, so this filter cuts the `?…` off that line before any handler sees it.
"""

from __future__ import annotations

import logging
import re

# "GET /api/v1/users/?q=9876543210 HTTP/1.1" -> "GET /api/v1/users/ HTTP/1.1"
_QUERY = re.compile(r"\?[^\s\"]*")


def strip_query(text: str) -> str:
    return _QUERY.sub("", text)


class NoQueryString(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            record.args = tuple(strip_query(a) if isinstance(a, str) else a for a in args)
        if isinstance(record.msg, str) and not record.args:
            record.msg = strip_query(record.msg)
        return True
