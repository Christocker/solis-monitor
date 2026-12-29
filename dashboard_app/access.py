"""
LAN access gate: MAC allowlist with a password fallback.

The dashboard is served on the local network, so most clients already appear
in the kernel's ARP table and can be identified by MAC. Devices that are not
on the allowlist (VPN, another subnet, a phone using a randomised Wi-Fi
address, a browser with no ARP entry) get the password form instead.

Deliberately conservative:
  * Internet visitors (Tailscale Funnel) reach this app through a program on
    this machine, so their address looks local. They are recognised by the
    headers the proxy adds and by the public host name, and always need the
    password. X-Forwarded-For never grants access; it only tells visitors
    apart when counting wrong passwords.
  * Unresolvable MAC => "not allowed", never "allowed".
  * Loopback and this machine's own addresses are always allowed, so the
    local service and its own health checks never lock themselves out.
  * A MAC allowlist is a convenience filter, not real security (MACs can be
    spoofed). The password is what actually keeps people out.
  * Requests that change something are refused when another website sent them.
    Allowlisted devices need no login, so without this any page open in their
    browser could switch the relay.
"""

import hmac
import ipaddress
import os
import re
import subprocess
import threading
import time
from datetime import timedelta
from urllib.parse import urlsplit

from flask import (
    jsonify, redirect, render_template, request, session, url_for,
)

from flask.sessions import SecureCookieSessionInterface

from .config import (
    DASHBOARD_ALLOWED_MACS,
    DASHBOARD_LOGIN_MAX_TRIES,
    DASHBOARD_LOGIN_WINDOW_S,
    DASHBOARD_PASSWORD,
    DASHBOARD_SESSION_DAYS,
)

_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

_ALLOWED_MACS = set()
for _part in (DASHBOARD_ALLOWED_MACS or "").replace(";", ",").split(","):
    _mac = _part.strip().lower().replace("-", ":")
    if _MAC_RE.match(_mac):
        _ALLOWED_MACS.add(_mac)

_arp_lock = threading.Lock()
_arp_cache = {"t": 0.0, "table": {}}
_local_lock = threading.Lock()
_local_cache = {"t": 0.0, "ips": set()}

_fail_lock = threading.Lock()
_failures = {}          # ip -> [timestamps]
_PUBLIC = "all internet visitors"       # shared counter, see _rate_ok()
# A 4-digit PIN has 10,000 combinations. 20 wrong tries a day for the whole
# internet means well over a year to go through them all.
_PUBLIC_MAX_TRIES = 20
_PUBLIC_WINDOW_S = 86400.0


# ----------------------------------------------------------------------
# Network helpers
# ----------------------------------------------------------------------
def _refresh_arp():
    table = {}
    try:
        out = subprocess.run(
            ["ip", "neigh", "show"], capture_output=True, text=True, timeout=2,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and "lladdr" in parts:
                idx = parts.index("lladdr")
                if idx + 1 < len(parts):
                    table[parts[0]] = parts[idx + 1].lower()
    except (OSError, subprocess.SubprocessError):
        pass
    if not table:
        try:
            with open("/proc/net/arp", encoding="ascii", errors="ignore") as fh:
                next(fh, None)
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 4 and parts[3] != "00:00:00:00:00:00":
                        table[parts[0]] = parts[3].lower()
        except OSError:
            pass
    return table


def mac_for_ip(ip):
    """Best-effort MAC lookup with a short cache (ARP entries change)."""
    if not ip:
        return None
    now = time.time()
    with _arp_lock:
        if now - _arp_cache["t"] > 5.0 or ip not in _arp_cache["table"]:
            _arp_cache["table"] = _refresh_arp()
            _arp_cache["t"] = now
        return _arp_cache["table"].get(ip)


def _refresh_local_ips():
    ips = {"127.0.0.1", "::1"}
    try:
        out = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"],
            capture_output=True, text=True, timeout=2,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet":
                ips.add(parts[3].split("/")[0])
    except (OSError, subprocess.SubprocessError):
        pass
    return ips


def _is_local(ip):
    now = time.time()
    with _local_lock:
        if now - _local_cache["t"] > 60.0 or not _local_cache["ips"]:
            _local_cache["ips"] = _refresh_local_ips()
            _local_cache["t"] = now
        return ip in _local_cache["ips"]


def _is_proxied():
    """True for requests passed on by a proxy, such as Tailscale Funnel.

    Two independent signs, so one missing header cannot open the door: the
    headers a proxy adds, and a host name that is not this machine's own.
    """
    for name in request.headers.keys():
        name = name.lower()
        if name.startswith(("x-forwarded-", "tailscale-")) or name == "forwarded":
            return True
    try:
        host = (urlsplit("//" + request.host).hostname or "").lower()
        if host == "localhost":
            return False
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def _trusted_local():
    return _is_local(request.remote_addr or "") and not _is_proxied()


def _client_ip():
    """Address used for counting wrong passwords and shown on the login page."""
    ip = request.remote_addr or ""
    if _is_local(ip) and _is_proxied():
        # The last entry is the one written by our own proxy.
        return request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or ip
    return ip


class _SessionInterface(SecureCookieSessionInterface):
    """Send the sign-in cookie over HTTPS only when it was made over HTTPS."""

    def get_cookie_secure(self, app):
        return _is_proxied() and request.headers.get("X-Forwarded-Proto") == "https"


# ----------------------------------------------------------------------
# Brute-force limiting
# ----------------------------------------------------------------------
def _rate_ok(ip, public=False):
    """False after too many wrong passwords from this address.

    Internet visitors also share one limit: an attacker with many addresses
    must not get more guesses.
    """
    now = time.time()
    with _fail_lock:
        for key in list(_failures):
            window = _PUBLIC_WINDOW_S if key == _PUBLIC else DASHBOARD_LOGIN_WINDOW_S
            _failures[key] = [t for t in _failures[key] if now - t < window]
            if not _failures[key]:
                del _failures[key]
        return (len(_failures.get(ip, ())) < DASHBOARD_LOGIN_MAX_TRIES
                and not (public and _public_locked()))


def _public_locked():
    """Sign-in from the internet is closed for now. Call with _fail_lock held."""
    return len(_failures.get(_PUBLIC, ())) >= _PUBLIC_MAX_TRIES


def _note_failure(ip, public=False):
    with _fail_lock:
        for key in (ip, _PUBLIC) if public else (ip,):
            _failures.setdefault(key, []).append(time.time())


# ----------------------------------------------------------------------
# Session secret
# ----------------------------------------------------------------------
def _secret_key(app):
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    try:
        os.makedirs(app.instance_path, exist_ok=True)
        path = os.path.join(app.instance_path, "secret_key")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                key = fh.read().strip()
            if key:
                return key
        key = os.urandom(32).hex()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return key
    except OSError:
        # Last resort: a per-process key (sessions end on restart).
        return os.urandom(32).hex()


def _safe_next(target):
    if not target:
        return "/"
    if (not target.startswith("/") or target.startswith("//")
            or "\\" in target or any(ord(c) < 32 for c in target)):
        return "/"
    return target


def _is_cross_site():
    """True when a browser sent this request from a different website.

    Browsers add Origin to every cross-site POST and pages cannot forge it.
    Tools such as curl send neither header; they are not the threat here.
    """
    origin = request.headers.get("Origin")
    if origin is not None:
        try:
            return urlsplit(origin).netloc.lower() != request.host.lower()
        except ValueError:
            return True
    site = request.headers.get("Sec-Fetch-Site")
    return site is not None and site not in ("same-origin", "none")


# ----------------------------------------------------------------------
# Flask wiring
# ----------------------------------------------------------------------
def init_app(app):
    app.secret_key = _secret_key(app)
    app.permanent_session_lifetime = timedelta(days=DASHBOARD_SESSION_DAYS)
    app.session_interface = _SessionInterface()
    # Browsers share cookies between ports of one host name, and the public
    # address also serves another app: use a name of our own.
    app.config["SESSION_COOKIE_NAME"] = "solis_session"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    @app.before_request
    def _block_cross_site():
        # Runs before the gate: local and allowlisted devices are not exempt.
        if request.method in ("GET", "HEAD", "OPTIONS") or not _is_cross_site():
            return None
        return jsonify({
            "error": "cross_site_request",
            "detail": "This request came from another website.",
        }), 403

    @app.after_request
    def _harden(resp):
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        return resp

    @app.before_request
    def _gate():
        path = request.path
        if path == "/login" or path == "/logout" or path.startswith("/static/"):
            return None

        if _trusted_local():
            return None

        if not _is_proxied():
            mac = mac_for_ip(request.remote_addr or "")
            if mac and mac in _ALLOWED_MACS:
                return None

        if session.get("access_granted"):
            return None

        if path.startswith("/api/"):
            return jsonify({
                "error": "auth_required",
                "detail": "Sign in, or add this device's MAC to the allowlist.",
            }), 401
        return redirect(url_for("login", next=path))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        public = _is_proxied()
        ip = _client_ip()
        mac = None if public else mac_for_ip(ip)
        nxt = _safe_next(request.values.get("next") or "/")
        secret = "PIN" if DASHBOARD_PASSWORD.isdigit() else "password"
        error = None

        if request.method == "POST":
            if not DASHBOARD_PASSWORD:
                error = "No dashboard PIN is configured on the server."
            elif not _rate_ok(ip, public):
                with _fail_lock:
                    locked = public and _public_locked()
                error = ("Too many wrong tries from the internet today. Sign in "
                         "on the home network, or try again tomorrow." if locked
                         else "Too many attempts. Wait a few minutes and try again.")
            elif hmac.compare_digest(
                    request.form.get("password", "").encode("utf-8"),
                    DASHBOARD_PASSWORD.encode("utf-8")):
                session.permanent = True
                session["access_granted"] = True
                return redirect(nxt)
            else:
                _note_failure(ip, public)
                error = f"Wrong {secret}."

        return render_template(
            "login.html",
            error=error,
            ip=ip,
            mac=mac,
            public=public,
            secret=secret,
            next=nxt,
            has_password=bool(DASHBOARD_PASSWORD),
            allowlist_size=len(_ALLOWED_MACS),
        )

    @app.route("/logout")
    def logout():
        session.pop("access_granted", None)
        return redirect(url_for("login"))
