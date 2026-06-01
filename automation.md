# iPhone Automation via WebDriverAgent (WDA) — Patterns Reference

This document extracts only the **WDA automation patterns** from `main.py` — session management, screenshots, and touch gestures — stripped of game-specific logic. An AI can use this to implement iOS automation for any app.

---

## WDA Setup

```
iproxy 8100 8100
# WDA available at http://localhost:8100
```

## Session Management

```python
import requests
import time
import base64

WDA_URL = "http://localhost:8100"

_http = requests.Session()
_http.headers.update({"Content-Type": "application/json"})
_session_id = None

def get_session() -> str:
    global _session_id
    if _session_id:
        return _session_id
    try:
        r = _http.get(f"{WDA_URL}/status", timeout=8)
        sid = r.json().get("sessionId") or r.json().get("value", {}).get("sessionId")
        if sid:
            _session_id = sid
            return _session_id
    except Exception:
        pass
    _session_id = _create_session()
    return _session_id

def _create_session() -> str:
    r = _http.post(f"{WDA_URL}/session", json={"capabilities": {"alwaysMatch": {}}}, timeout=30)
    r.raise_for_status()
    sid = r.json().get("sessionId") or r.json().get("value", {}).get("sessionId")
    return sid
```

**Pattern**: Session lives for the entire bot lifetime. On 404, invalidate and recreate.

---

## Screenshot Capture

```python
from PIL import Image
from io import BytesIO

def take_screenshot(retries: int = 3) -> Image.Image:
    global _session_id
    for attempt in range(retries):
        try:
            r = _http.get(f"{WDA_URL}/session/{_session_id}/screenshot", timeout=10)
            if r.status_code == 404:
                _session_id = None
                get_session()
                continue
            r.raise_for_status()
            raw = r.json().get("value", "")
            if isinstance(raw, dict):
                raw = raw.get("value", "")
            return Image.open(BytesIO(base64.b64decode(raw)))
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.2)
    raise RuntimeError("Screenshot failed.")
```

**Response shape**: `{"value": "<base64-PNG>"}` — WDA sometimes nests it as `{"value": {"value": "<base64>"}}`.

### Prefetch Pattern

Use a background thread to grab the next screenshot while processing the current one, reducing idle time:

```python
_next_screenshot: list = [None]
_prefetch_thread: list = [None]

def _prefetch_fn(wait: float):
    time.sleep(wait)
    try:
        _next_screenshot[0] = take_screenshot()
    except Exception:
        _next_screenshot[0] = None

def _start_prefetch(wait: float):
    t = threading.Thread(target=_prefetch_fn, args=(wait,), daemon=True)
    t.start()
    _prefetch_thread[0] = t

def _get_img() -> Image.Image:
    if _prefetch_thread[0] is not None:
        _prefetch_thread[0].join(timeout=2.0)
        _prefetch_thread[0] = None
    if _next_screenshot[0] is not None:
        img = _next_screenshot[0]
        _next_screenshot[0] = None
        return img
    return take_screenshot()
```

---

## Touch Gestures — W3C Pointer Actions

WDA implements the [W3C WebDriver Pointer Actions](https://www.w3.org/TR/webdriver/#pointer-actions) spec.

### Swipe Path

```python
def swipe_path(coords: list[tuple[int, int]]):
    """
    Perform a continuous drag through a list of (x, y) logical-px points.
    coords: ordered list of touch points (at least 2).
    """
    sid = get_session()
    sx, sy = coords[0]

    acts = [
        {"type": "pointerMove", "duration": 0,  "x": int(sx), "y": int(sy)},
        {"type": "pointerDown"},
        {"type": "pause",       "duration": 50},
    ]

    for tx, ty in coords[1:]:
        acts.append({"type": "pointerMove", "duration": 18, "x": int(tx), "y": int(ty)})

    acts.append({"type": "pause",    "duration": 100})
    acts.append({"type": "pointerUp"})

    payload = {
        "actions": [{
            "type": "pointer",
            "id": "finger1",
            "parameters": {"pointerType": "touch"},
            "actions": acts,
        }]
    }

    try:
        r = _http.post(f"{WDA_URL}/session/{sid}/actions", json=payload, timeout=5)
        return r.status_code == 200
    except Exception:
        return False
```

### Action Types Reference

| Action | Fields | Notes |
|---|---|---|
| `pointerMove` | `type`, `duration`, `x`, `y` | Move pointer. `duration=0` = instant jump |
| `pointerDown` | `type` | Press down |
| `pointerUp` | `type` | Release |
| `pause` | `type`, `duration` | Idle for `duration` ms |

### Timing Tips

- **Initial hold** (`50ms`): brief press before dragging — helps games register the starting tile.
- **Move duration** (`18ms`): controls drag speed between consecutive points.
- **Lift delay** (`100ms`): pause before lifting finger — ensures the gesture is recognized.

---

## Coordinate System

- WDA uses **logical points**, not physical pixels (same as iOS point system: iPhone 11 = 414×896 pt, iPhone 14 Pro Max = 430×932 pt, etc.).
- When using coordinates for **touch actions**, pass them directly as logical points.
- When **cropping screenshots** (pixel-level), multiply by the screen's pixel density (point scale factor). On modern iPhones this is typically `3.0`:

```python
COORD_SCALE = 3.0
pixel_x = int(logical_x * COORD_SCALE)
pixel_y = int(logical_y * COORD_SCALE)
```

### Calibrating Coordinates

```
1. take_screenshot() → save Image
2. image.size → (pixel_width, pixel_height)
3. logical_width = pixel_width / COORD_SCALE
4. Identify target UI element pixel positions → divide by COORD_SCALE for touch coords
```

---

## Example: Tapping a Point

```python
def tap(x: int, y: int):
    """
    Simple tap at (x, y) in logical coordinates.
    """
    sid = get_session()
    payload = {
        "actions": [{
            "type": "pointer",
            "id": "finger1",
            "parameters": {"pointerType": "touch"},
            "actions": [
                {"type": "pointerMove", "duration": 0,  "x": x, "y": y},
                {"type": "pointerDown"},
                {"type": "pause",       "duration": 50},
                {"type": "pointerUp"},
            ]
        }]
    }
    _http.post(f"{WDA_URL}/session/{sid}/actions", json=payload, timeout=5)
```

---

## Key Libraries

| Library | Purpose |
|---|---|
| `requests` | HTTP calls to WDA REST API |
| `PIL (Pillow)` | Decode base64 → `Image` object |
| `base64` (stdlib) | Decode screenshot payload |

---

## Endpoint Summary

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/status` | Health check, get existing sessionId |
| POST | `/session` | Create new session |
| GET | `/session/{id}/screenshot` | Capture screen → base64 PNG |
| POST | `/session/{id}/actions` | Execute pointer gesture chain |

**Important**: Always handle 404 on any request as a stale session — recreate it and retry.
