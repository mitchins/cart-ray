"""Optional operator-only HTTPS transport to an independently pinned origin."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException

from cloud import CloudError, NoRedirect

from cartray.operator_metadata import MAX_RESPONSE_BYTES
from cartray.source_provenance import unique_keys

READBACK_PATH = '/api/commerce/operator-readback'
TIMEOUT_SECONDS = 15
MAX_REQUEST_BYTES = 4096


def validate_origin(value):
    if not isinstance(value, str):
        raise ValueError('operator readback requires a canonical HTTPS origin')
    try:
        parsed = urllib.parse.urlsplit(value)
        valid = (parsed.scheme == 'https' and parsed.hostname
                 and re.fullmatch(r'[a-z0-9]+(?:[.-][a-z0-9]+)*', parsed.hostname)
                 and not parsed.username and not parsed.password and not parsed.port
                 and not parsed.path and not parsed.query and not parsed.fragment
                 and value == 'https://' + parsed.hostname)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('operator readback requires a canonical HTTPS origin')
    return value


def reject_constant(_value):
    raise ValueError('non-JSON numeric constant')


def decode_response(response, url):
    headers = response.headers
    if response.status != 200 or response.geturl() != url:
        raise CloudError('operator HTTPS readback response destination/status differs')
    if (any(len(headers.get_all(name, [])) > 1
            for name in ('Content-Type', 'Content-Length', 'Content-Encoding', 'Cache-Control'))
            or headers.get_content_type() != 'application/json'
            or headers.get('Content-Encoding', 'identity').strip().lower() != 'identity'
            or headers.get('Cache-Control', '').strip().lower() != 'no-store'):
        raise CloudError('operator HTTPS readback response headers differ')
    length = headers.get('Content-Length')
    if length is not None and (not re.fullmatch(r'[0-9]{1,10}', length) or int(length) > MAX_RESPONSE_BYTES):
        raise CloudError('operator HTTPS readback response length exceeds bounds')
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES or (length is not None and len(raw) != int(length)):
        raise CloudError('operator HTTPS readback response length differs')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_keys, parse_constant=reject_constant)


def read_https(origin, payload, token):
    url = validate_origin(origin) + READBACK_PATH
    if not isinstance(token, str) or not re.fullmatch(r'[!-~]{32,512}', token):
        raise ValueError('operator readback authentication is unavailable')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(body) > MAX_REQUEST_BYTES:
        raise ValueError('operator readback request exceeds bounds')
    request = urllib.request.Request(url, data=body, method='POST', headers={
        'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
        'Content-Length': str(len(body)),
        'Accept': 'application/json', 'Accept-Encoding': 'identity',
        'Cache-Control': 'no-store',
        'User-Agent': 'CartRay-Operator/1.0',
    })
    # Never route credentials through ambient proxies or follow redirects.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return decode_response(response, url)
    except urllib.error.HTTPError as error:
        error.close()
        raise CloudError(f'operator HTTPS readback HTTP {error.code}') from None
    except (urllib.error.URLError, OSError, HTTPException):
        raise CloudError('operator HTTPS readback unavailable') from None
    except (ValueError, UnicodeError):
        raise CloudError('operator HTTPS readback malformed response') from None
