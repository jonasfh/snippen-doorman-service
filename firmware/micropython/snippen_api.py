"""MicroPython REST API client for Snippen Doorman WordPress endpoints (Issue #107).

Communicates with:
- GET  /wp-json/snippen/v1/door/bookings?lock_id=<id>
- PATCH /wp-json/snippen/v1/door/bookings/<id>/code
- POST /wp-json/snippen/v1/door/status
"""

try:
    import ujson as json
except ImportError:
    import json

try:
    import gc
except ImportError:
    gc = None

try:
    import urequests as requests
except ImportError:
    try:
        import requests
    except ImportError:
        requests = None

try:
    from mdns_resolve import resolve_url_host
except ImportError:

    def resolve_url_host(url: str, headers: dict[str, str] | None = None) -> str:
        return url


class SnippenApiClient:
    """HTTP client communicating with Snippen Booking Doorman REST API."""

    def __init__(
        self,
        base_url: str = "https://vestreholmensameie.no/wp-json/snippen/v1/door",
        api_token: str = "",
        timeout_sec: int = 20,
    ) -> None:
        raw_url = base_url.rstrip("/")
        if not raw_url.endswith("/door"):
            if raw_url.endswith("/snippen/v1"):
                raw_url = f"{raw_url}/door"
            elif raw_url.endswith("/wp-json"):
                raw_url = f"{raw_url}/snippen/v1/door"
        self.base_url = raw_url
        self.api_token = api_token.strip()
        self.timeout_sec = timeout_sec
        self.consecutive_errors = 0

    def _build_url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _get_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
            headers["X-API-Key"] = self.api_token
        return headers

    def _gc(self) -> None:
        if gc is not None:
            try:
                gc.collect()
            except Exception:  # noqa: BLE001, S110
                pass

    def fetch_bookings(
        self, lock_id: str | None = None, include_expired_days: int = 0
    ) -> list[dict] | None:
        """Fetch active bookings from WordPress. Returns None on network/HTTP error."""
        if requests is None:
            print("[snippen_api] Error: urequests unavailable.")
            return None

        params = []
        if lock_id:
            params.append(f"lock_id={lock_id}")
        if include_expired_days > 0:
            params.append(f"include_expired_days={int(include_expired_days)}")
        path = "bookings" + (f"?{'&'.join(params)}" if params else "")
        url = self._build_url(path)
        headers = self._get_headers()
        url = resolve_url_host(url, headers)

        res = None
        self._gc()
        try:
            res = requests.get(url, headers=headers)
            if res.status_code == 200:
                self.consecutive_errors = 0
                data = res.json()
                if isinstance(data, dict) and isinstance(data.get("bookings"), list):
                    return data["bookings"]
                if isinstance(data, list):
                    return data
                return []
            print(f"[snippen_api] fetch_bookings HTTP {res.status_code} from {url}")
            self.consecutive_errors += 1
            return None
        except Exception as exc:  # noqa: BLE001
            self.consecutive_errors += 1
            print(f"[snippen_api] fetch_bookings error: {exc}")
            return None
        finally:
            if res is not None and hasattr(res, "close"):
                try:
                    res.close()
                except Exception:  # noqa: BLE001, S110
                    pass
            self._gc()

    def update_booking_code(self, booking_id: str, door_code: str | None) -> bool:
        """PATCH /door/bookings/<id>/code with generated or cleared PIN."""
        if requests is None:
            return False

        url = self._build_url(f"bookings/{booking_id}/code")
        headers = self._get_headers()
        url = resolve_url_host(url, headers)
        payload = json.dumps({"door_code": door_code})

        res = None
        self._gc()
        try:
            if hasattr(requests, "patch"):
                res = requests.patch(url, headers=headers, data=payload)
            elif hasattr(requests, "request"):
                res = requests.request("PATCH", url, headers=headers, data=payload)
            else:
                res = requests.post(url, headers=headers, data=payload)
            if res.status_code in (200, 201):
                self.consecutive_errors = 0
                return True
            print(f"[snippen_api] update_booking_code HTTP {res.status_code}")
            self.consecutive_errors += 1
            return False
        except Exception as exc:  # noqa: BLE001
            self.consecutive_errors += 1
            print(f"[snippen_api] update_booking_code error: {exc}")
            return False
        finally:
            if res is not None and hasattr(res, "close"):
                try:
                    res.close()
                except Exception:  # noqa: BLE001, S110
                    pass
            self._gc()

    def push_door_status(self, status_payload: dict) -> bool:
        """POST /door/status with lock telemetry and provisioned reservations."""
        if requests is None:
            return False

        url = self._build_url("status")
        headers = self._get_headers()
        url = resolve_url_host(url, headers)
        payload = json.dumps(status_payload)

        res = None
        self._gc()
        try:
            res = requests.post(url, headers=headers, data=payload)
            if res.status_code in (200, 201):
                self.consecutive_errors = 0
                return True
            print(f"[snippen_api] push_door_status HTTP {res.status_code}")
            self.consecutive_errors += 1
            return False
        except Exception as exc:  # noqa: BLE001
            self.consecutive_errors += 1
            print(f"[snippen_api] push_door_status error: {exc}")
            return False
        finally:
            if res is not None and hasattr(res, "close"):
                try:
                    res.close()
                except Exception:  # noqa: BLE001, S110
                    pass
            self._gc()
