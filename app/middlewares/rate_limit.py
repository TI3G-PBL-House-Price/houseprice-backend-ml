import time
import threading
from collections import deque
from functools import wraps
from flask import request, jsonify, current_app, flash, render_template

_LOCK = threading.Lock()
_BUCKETS: dict[str, deque] = {}
_MAX_KEYS = 2048


def reset_rate_limiter() -> None:
    """Mengosongkan seluruh bucket rate limiter in-memory (khusus pengujian)."""
    with _LOCK:
        _BUCKETS.clear()


def _prune_stale_buckets(now: float, window_seconds: int) -> None:
    """Menghapus bucket kosong atau kedaluwarsa saat jumlah IP terlacak melewati batas."""
    stale_keys = [
        k
        for k, dq in _BUCKETS.items()
        if not dq or (now - dq[-1]) >= window_seconds
    ]
    for stale_key in stale_keys:
        _BUCKETS.pop(stale_key, None)


def _consume_token(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    """Memeriksa kuota permintaan sliding-window untuk sebuah key client."""
    now = time.monotonic()
    with _LOCK:
        if len(_BUCKETS) > _MAX_KEYS:
            _prune_stale_buckets(now, window_seconds)
            if len(_BUCKETS) > _MAX_KEYS:
                oldest_key = next(iter(_BUCKETS), None)
                if oldest_key is not None and oldest_key != key:
                    _BUCKETS.pop(oldest_key, None)

        bucket = _BUCKETS.get(key)
        if bucket is None:
            bucket = deque()
            _BUCKETS[key] = bucket

        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= limit:
            retry_after = max(1, int(window_seconds - (now - bucket[0])))
            return False, retry_after

        bucket.append(now)
        return True, 0


def _is_limiter_active() -> bool:
    """Menentukan apakah rate limiting aktif pada konfigurasi aplikasi saat ini."""
    if not current_app.config.get("RATELIMIT_ENABLED", True):
        return False
    if current_app.config.get("TESTING", False):
        return bool(current_app.config.get("FORCE_RATELIMIT_IN_TESTS", False))
    return True


def rate_limit(
    limit: int,
    window_seconds: int,
    key_prefix: str,
    methods: tuple[str, ...] = ("POST",),
    html_template: str | None = None,
):
    """Membatasi frekuensi permintaan per alamat IP dengan penyimpanan in-memory."""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if request.method not in methods or not _is_limiter_active():
                return func(*args, **kwargs)

            client_ip = request.remote_addr or "unknown"
            key = f"{key_prefix}:{client_ip}"
            allowed, retry_after = _consume_token(key, limit, window_seconds)
            if allowed:
                return func(*args, **kwargs)

            if html_template and not request.is_json:
                flash(
                    f"Terlalu banyak percobaan. Silakan coba lagi dalam {retry_after} detik.",
                    "danger",
                )
                return render_template(html_template), 429, {"Retry-After": str(retry_after)}

            return (
                jsonify({
                    "status": "error",
                    "error_code": "RATE_LIMIT_EXCEEDED",
                    "message": f"Terlalu banyak permintaan. Coba lagi dalam {retry_after} detik.",
                }),
                429,
                {"Retry-After": str(retry_after)},
            )

        return wrapper

    return decorator
