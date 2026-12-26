"""Authenticated same-origin JSON requests and atomic provider downloads."""
import json
import os
from pathlib import Path
import shutil
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

from service_access.provider_errors import CapacityRejected, GatewayUnavailable, ResourceWait

def _origin(url):
    parts = urlsplit(url)
    default_port = 443 if parts.scheme == 'https' else 80
    return parts.scheme, parts.hostname, parts.port or default_port


class _SameOriginRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        if _origin(new_url) != _origin(request.full_url):
            raise HTTPError(request.full_url, code, 'Provider redirect leaves its configured origin', headers, fp)
        return super().redirect_request(request, fp, code, message, headers, new_url)


urlopen = build_opener(_SameOriginRedirects()).open


class ProviderTransport:
    def __init__(self, provider, settings):
        self.provider = provider
        self.url = settings['url'].rstrip('/')
        self.model = settings['model']
        self.timeout = settings.get('timeout_seconds', 180)
        self.defaults = settings.get('request_defaults', {})
        self.headers = {}
        if token_env := settings.get('token_env'):
            token = os.environ.get(token_env)
            if not token:
                raise ValueError(f'providers.{provider}.token_env references unset {token_env}')
            self.headers['Authorization'] = f'Bearer {token}'


    def _open(self, path, method, body=None, *, timeout=None, accept=None):
        url = urljoin(self.url + '/', path)
        if _origin(url) != _origin(self.url):
            raise ValueError(f'{self.provider} returned a URL outside its configured origin')
        headers = dict(self.headers)
        if accept:
            headers['Accept'] = accept
        if body is not None:
            headers['Content-Type'] = 'application/json'
            headers, body = self.request_options(path, headers, body)
            body = json.dumps(body).encode('utf-8')
        try:
            return urlopen(Request(url, data=body, headers=headers, method=method), timeout=timeout or self.timeout)
        except HTTPError as exc:
            with exc:
                try:
                    error = json.load(exc)['error']['message']
                except (ValueError, KeyError, TypeError):
                    error = exc.reason
            message = f'{self.provider} {method} {path}: HTTP {exc.code} {str(error)[:300]}'
            if exc.code == 429:
                raise CapacityRejected(message) from None
            if exc.code in (502, 504):
                raise GatewayUnavailable(message) from None
            if exc.code == 503:
                raise ResourceWait(message) from None
            raise RuntimeError(message) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise exc.reason from exc
            raise


    def _json(self, path, method='GET', body=None, *, timeout=None):
        with self._open(path, method, body, timeout=timeout) as response:
            return json.load(response)


    def _download(self, path, output):
        temporary = output.with_suffix(output.suffix + '.part')
        with self._open(path, 'GET') as response, temporary.open('wb') as stream:
            shutil.copyfileobj(response, stream)
            length = response.headers.get('Content-Length')
            received = stream.tell()
            if length is not None and received != int(length):
                raise ConnectionError(f'{self.provider} download ended at {received} of {length} bytes')
        temporary.replace(output)


    def request_options(self, path, headers, body):
        """Provider adapters may add protocol-specific routing headers."""
        return headers, body
