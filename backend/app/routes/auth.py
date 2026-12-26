import ipaddress
import threading
import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request, Response

from .. import auth

router = APIRouter(prefix="/auth", tags=["auth"])

_LOGIN_MAX_FAILURES = 5
_LOGIN_WINDOW_SECONDS = 60
_MAX_TRACKED_IPS = 1000
_login_failures: dict[str, deque[float]] = {}
_login_lock = threading.Lock()


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_trusted_proxy(request: Request) -> bool:
    if not request.client or not request.client.host:
        return True
    host = request.client.host
    if host == "testclient":
        return True
    try:
        addr = ipaddress.ip_address(host)
        return any(addr in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def _client_ip(request: Request) -> str:
    if _is_trusted_proxy(request):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return real_ip
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if _is_trusted_proxy(request):
        forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return forwarded_proto == "https"
    return False


def _prune_failures(attempts: deque[float], now: float) -> None:
    cutoff = now - _LOGIN_WINDOW_SECONDS
    while attempts and attempts[0] <= cutoff:
        attempts.popleft()


def _prune_all_failures(now: float) -> None:
    stale_ips = []
    for tracked_ip, attempts in _login_failures.items():
        _prune_failures(attempts, now)
        if not attempts:
            stale_ips.append(tracked_ip)
    for tracked_ip in stale_ips:
        del _login_failures[tracked_ip]
    while len(_login_failures) >= _MAX_TRACKED_IPS:
        oldest_ip = next(iter(_login_failures))
        del _login_failures[oldest_ip]


@router.get("/status")
def status(request: Request):
    token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    return {
        "auth_required": auth.AUTH_ENABLED,
        "authenticated": (not auth.AUTH_ENABLED) or auth.verify_session_token(token),
    }


@router.post("/login")
def login(payload: dict, request: Request, response: Response):
    password = str(payload.get("password") or "")
    if not auth.AUTH_ENABLED:
        return {"ok": True}

    ip = _client_ip(request)
    now = time.monotonic()
    with _login_lock:
        attempts = _login_failures.get(ip)
        if attempts is not None:
            _prune_failures(attempts, now)
            if not attempts:
                _login_failures.pop(ip, None)
            elif len(attempts) >= _LOGIN_MAX_FAILURES:
                retry_after = max(1, int(_LOGIN_WINDOW_SECONDS - (now - attempts[0])) + 1)
                raise HTTPException(
                    status_code=429,
                    detail="Too many login attempts. Please wait a minute and try again.",
                    headers={"Retry-After": str(retry_after)},
                )

    if not auth.check_password(password):
        with _login_lock:
            if ip not in _login_failures and len(_login_failures) >= _MAX_TRACKED_IPS:
                _prune_all_failures(now)
            attempts = _login_failures.setdefault(ip, deque())
            _prune_failures(attempts, now)
            attempts.append(now)
        raise HTTPException(status_code=401, detail="Incorrect password")

    with _login_lock:
        _login_failures.pop(ip, None)

    token = auth.create_session_token()
    response.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=token,
        max_age=auth.SESSION_MAX_AGE_SECONDS,
        expires=auth.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        # Set Secure on HTTPS (e.g. Tailscale Funnel) while keeping plain HTTP LAN/preview working.
        secure=_is_https_request(request),
        path="/",
    )
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response):
    response.delete_cookie(
        auth.SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
    )
    return {"ok": True}
