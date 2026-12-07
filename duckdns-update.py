#!/usr/bin/env python3
import json
import urllib.parse
import urllib.request
from pathlib import Path

config = json.loads(Path('/etc/defense-duckdns.json').read_text())
url = 'https://www.duckdns.org/update?' + urllib.parse.urlencode({
    'domains': config['domain'], 'token': config['token'], 'ip': config['ip']})
try:
    with urllib.request.urlopen(url, timeout=25) as response:
        result = response.read().decode().strip()
    if result != 'OK':
        raise RuntimeError('DuckDNS rejected update')
    print('DuckDNS IP updated')
except Exception as exc:
    # Do not print the request URL: it contains a credential.
    raise SystemExit('DuckDNS update failed: ' + type(exc).__name__)
