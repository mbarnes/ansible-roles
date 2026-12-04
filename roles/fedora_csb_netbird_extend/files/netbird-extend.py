#!/usr/bin/env python3
"""Headless "browser" for `netbird login --extend`.

netbird launches $BROWSER with the IdP authorization URL and then waits for
an authorization code to arrive on its loopback callback (the redirect_uri in
that URL, normally http://localhost:53000/). This script stands in for a real
browser: it follows the authorization redirect chain with GSSAPI/Kerberos, so
the Red Hat SSO step authenticates non-interactively, and the chain terminates
by delivering the code to netbird's callback.

The chain is:

    wgvpn.redhat.com/oauth2/auth
      -> /oauth2/auth/redhat-sso            (Dex connector)
      -> auth.redhat.com/.../openid-connect/auth   <- SPNEGO 401 answered here
      -> wgvpn.redhat.com/oauth2/callback
      -> http://localhost:53000/?code=...&state=...

Kerberos only engages in response to a 401 Negotiate challenge, which
auth.redhat.com issues partway through. Passing auth= on the initial request
is what lets requests_gssapi answer it; there is no need to establish a
session beforehand.

IMPORTANT: netbird launches this with exec(...).Start() and never waits on it,
so netbird itself cannot observe a failure here -- it just blocks for its full
300s PKCE timeout. Everything this script reports goes to the journal, and the
exit status is what makes a failure visible to systemd. Never exit 0 without
having actually reached the callback.
"""

import socket
import sys
import time
from urllib.parse import urlparse, parse_qs

import requests
from requests_gssapi import HTTPKerberosAuth, OPTIONAL

# Seconds to wait for netbird's loopback callback listener to come up. netbird
# launches $BROWSER *before* it starts listening (the server is created inside
# the daemon's WaitToken), so on a fast chain we can arrive first.
LISTENER_TIMEOUT = 30.0

# Per-request network timeout for the redirect chain.
REQUEST_TIMEOUT = 30.0


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def callback_endpoint(url):
    """Extract (host, port) of the redirect_uri netbird expects to be called."""
    values = parse_qs(urlparse(url).query).get("redirect_uri")
    if not values:
        raise ValueError("authorization URL has no redirect_uri parameter")
    parsed = urlparse(values[0])
    if not parsed.hostname:
        raise ValueError(f"redirect_uri is not an absolute URL: {values[0]!r}")
    return parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def wait_for_listener(host, port, timeout):
    """Block until host:port accepts connections, or the deadline passes."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)


def main():
    if len(sys.argv) != 2:
        log(f"usage: {sys.argv[0]} <authorization-url>")
        return 2

    url = sys.argv[1]

    try:
        host, port = callback_endpoint(url)
    except ValueError as e:
        log(f"cannot determine netbird's callback endpoint: {e}")
        return 1

    if not wait_for_listener(host, port, LISTENER_TIMEOUT):
        log(
            f"netbird's callback listener at {host}:{port} never came up within "
            f"{LISTENER_TIMEOUT:g}s; giving up without consuming the one-time code"
        )
        return 1

    auth = HTTPKerberosAuth(mutual_authentication=OPTIONAL)

    try:
        resp = requests.get(
            url, auth=auth, allow_redirects=True, timeout=REQUEST_TIMEOUT
        )
    except requests.RequestException as e:
        log(f"authorization chain failed: {type(e).__name__}: {e}")
        return 1

    # A 200 is NOT success on its own: an unauthenticated IdP answers an
    # interactive login *page* with 200, which raise_for_status() happily
    # accepts. The only thing that proves the flow completed is landing on
    # netbird's own loopback callback.
    landed = urlparse(resp.url)
    if (landed.hostname, landed.port) != (host, port):
        log(
            f"authorization chain did not reach netbird's callback at "
            f"{host}:{port}; stranded at {resp.url} (HTTP {resp.status_code})"
        )
        if resp.status_code == 401:
            log("  got 401 -- Kerberos credentials are probably unavailable here")
            log("  check: systemd-run --user --wait --pipe klist")
        return 1

    if resp.status_code != 200:
        log(f"netbird's callback returned HTTP {resp.status_code}")
        return 1

    if "code" not in parse_qs(landed.query):
        log(f"reached netbird's callback without an authorization code: {resp.url}")
        return 1

    log(f"session extended: delivered authorization code to {host}:{port}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
