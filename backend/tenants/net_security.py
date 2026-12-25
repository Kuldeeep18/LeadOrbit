"""Shared outbound webhook destination validation and pinned transport."""
import ipaddress
import socket
import urllib.parse
from dataclasses import dataclass

import requests
import urllib3
from requests.adapters import HTTPAdapter

@dataclass(frozen=True)
class WebhookTarget:
    hostname: str
    ip: str
    port: int
    scheme: str

def is_global_ip_address(raw_ip):
    try:
        address = ipaddress.ip_address(raw_ip)
        address = getattr(address, 'ipv4_mapped', None) or address
        return address.is_global and not address.is_multicast and not address.is_reserved
    except ValueError:
        return False

def resolve_webhook_target(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = (parsed.hostname or '').lower()
        if (parsed.scheme not in {'http', 'https'} or not hostname
                or parsed.username is not None or parsed.password is not None
                or '%' in hostname or hostname.rstrip('.') == 'localhost'
                or hostname.rstrip('.').endswith(('.localhost', '.local'))):
            return None
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == 'https' else 80)
        if not port:
            return None
        try:
            addresses = [str(ipaddress.ip_address(hostname))]
        except ValueError:
            hostname = hostname.encode('idna').decode('ascii')
            addresses = [entry[4][0] for entry in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)]
        if not addresses or not all(is_global_ip_address(ip) for ip in addresses):
            return None
        return WebhookTarget(hostname, str(ipaddress.ip_address(addresses[0])), port, parsed.scheme)
    except (TypeError, ValueError, OSError, IndexError):
        return None

def is_safe_outgoing_webhook_url(url):
    return resolve_webhook_target(url) is not None

class PinnedWebhookAdapter(HTTPAdapter):
    """Use a per-request pool with numeric destination and original TLS identity."""
    def __init__(self, target):
        self.target = target
        super().__init__(max_retries=0)

    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        target = self.target
        if target.scheme == 'https':
            kwargs.update(server_hostname=target.hostname, assert_hostname=target.hostname)
        super().init_poolmanager(connections, maxsize, block=block, **kwargs)

def post_pinned_webhook(url, target, *, data, headers, timeout, allow_redirects=False):
    parsed = urllib.parse.urlsplit(url)
    ip = '[' + target.ip + ']' if ':' in target.ip else target.ip
    host = '[' + target.hostname + ']' if ':' in target.hostname else target.hostname
    if target.port != (443 if target.scheme == 'https' else 80):
        host += ':' + str(target.port)
    pinned_url = urllib.parse.urlunsplit((target.scheme, ip + ':' + str(target.port), parsed.path, parsed.query, ''))
    with requests.Session() as session:
        session.trust_env = False
        session.mount(target.scheme + '://', PinnedWebhookAdapter(target))
        return session.post(pinned_url, data=data, headers={**headers, 'Host': host},
                            timeout=timeout, allow_redirects=False, verify=True)
