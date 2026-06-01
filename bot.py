"""
Flappy Bird iOS Bot — predict-and-schedule architecture

Architecture (from flappy_bird_bot_context.md):
  Scanner ──→ Detector ──→ Planner ──→ Queue
     ↑                                   │
  MJPEG                              Executor
  Stream                                 │
                                    WDA Tap API

Threads:
  - Main thread: reads MJPEG frames → Scanner → Detector → Planner → Queue
  - Executor thread: pops from Queue → WDA tap at scheduled times
"""

from __future__ import annotations

import argparse
import json
import queue
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import heapq

import cv2
import numpy as np
import requests

# ──────────────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────────────

SCREEN_PIXEL_W = 1320
SCREEN_PIXEL_H = 2868
SCALE = 3  # @3x
WDA_W = SCREEN_PIXEL_W // SCALE  # 440
WDA_H = SCREEN_PIXEL_H // SCALE  # 956

# Fixed bird X (pixel and WDA)
BIRD_X_PX = 228
BIRD_X_WDA = BIRD_X_PX // SCALE  # 76

# Right-edge scan column (2 px from right edge)
RIGHT_SCAN_X_PX = 1314
RIGHT_SCAN_X_WDA = RIGHT_SCAN_X_PX // SCALE  # 438

# Gap (fixed size, calibrated)
GAP_SIZE_PX = 218
GAP_SIZE_WDA = GAP_SIZE_PX // SCALE  # 72
DEAD_ZONE_PX = GAP_SIZE_PX // 2  # 109
DEAD_ZONE_WDA = GAP_SIZE_WDA // 2  # 36

# Tap coordinate (anywhere on screen works in Flappy Bird)
TAP_X = 220
TAP_Y = 478

# Warmup tap interval (ms)
WARMUP_INTERVAL = 0.400

# ── HSV colour ranges (OpenCV: H 0-180, S 0-255, V 0-255) ──────────

# Bird / top-pipe red (red wraps in HSV → two ranges OR'd)
RED1_LOWER = np.array([0, 150, 150], dtype=np.uint8)
RED1_UPPER = np.array([10, 255, 255], dtype=np.uint8)
RED2_LOWER = np.array([160, 150, 150], dtype=np.uint8)
RED2_UPPER = np.array([180, 255, 255], dtype=np.uint8)

# Bottom-pipe navy blue
NAVY_LOWER = np.array([105, 230, 140], dtype=np.uint8)
NAVY_UPPER = np.array([125, 255, 215], dtype=np.uint8)

# Sky (light blue) — used to exclude from detections
SKY_LOWER = np.array([100, 190, 210], dtype=np.uint8)
SKY_UPPER = np.array([104, 210, 225], dtype=np.uint8)


# ──────────────────────────────────────────────────────────────────────
# WDA Client  (patterns from automation.md)
# ──────────────────────────────────────────────────────────────────────

class WDAClient:
    """Thin wrapper over WDA REST API for session management, tap, and
    screenshot capture."""

    def __init__(self, host: str = "localhost", port: int = 8100):
        self.base = f"http://{host}:{port}"
        self._http = requests.Session()
        self._http.headers.update({"Content-Type": "application/json"})
        self._sid: Optional[str] = None

    # ── session management ──────────────────────────────────────────

    def get_session(self) -> str:
        if self._sid:
            return self._sid
        try:
            r = self._http.get(f"{self.base}/status", timeout=8)
            sid = r.json().get("sessionId") or r.json().get("value", {}).get("sessionId")
            if sid:
                self._sid = sid
                return sid
        except Exception:
            pass
        self._sid = self._create_session()
        return self._sid

    def _create_session(self) -> str:
        r = self._http.post(
            f"{self.base}/session",
            json={"capabilities": {"alwaysMatch": {}}},
            timeout=30,
        )
        r.raise_for_status()
        sid = r.json().get("sessionId") or r.json().get("value", {}).get("sessionId")
        return sid

    # ── tap ─────────────────────────────────────────────────────────

    def tap(self, x: int, y: int) -> bool:
        """Fire a press-and-release tap at (x, y) in WDA logical points."""
        sid = self.get_session()
        payload = {
            "actions": [
                {
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                        {"type": "pointerDown"},
                        {"type": "pause", "duration": 50},
                        {"type": "pointerUp"},
                    ],
                }
            ]
        }
        try:
            r = self._http.post(
                f"{self.base}/session/{sid}/actions", json=payload, timeout=5
            )
            return r.status_code == 200
        except Exception:
            return False

    # ── screenshot (used only for calibration) ──────────────────────

    def screenshot(self):
        """Capture a full-screen PNG, return as PIL Image (pixel space)."""
        from io import BytesIO
        from PIL import Image
        import base64

        sid = self.get_session()
        r = self._http.get(f"{self.base}/session/{sid}/screenshot", timeout=10)
        if r.status_code == 404:
            self._sid = None
            sid = self.get_session()
            r = self._http.get(f"{self.base}/session/{sid}/screenshot", timeout=10)
        r.raise_for_status()
        raw = r.json().get("value", "")
        if isinstance(raw, dict):
            raw = raw.get("value", "")
        return Image.open(BytesIO(base64.b64decode(raw)))


# ──────────────────────────────────────────────────────────────────────
# MJPEG Stream Reader
# ──────────────────────────────────────────────────────────────────────

class MJPEGStream:
    """Continuously reads frames from WDA's MJPEG endpoint.
    The latest frame is kept in a thread-safe buffer."""

    def __init__(self, host: str = "localhost", port: int = 8100):
        self.url = f"http://{host}:{port}/mjpeg"
        self._cap: Optional[cv2.VideoCapture] = None
        self._frame: Optional[np.ndarray] = None
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self._cap = cv2.VideoCapture(self.url)
        if not self._cap.isOpened():
            raise RuntimeError(f"Failed to open MJPEG stream at {self.url}")
        self._running = True
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _read_loop(self):
        while self._running:
            ret, frame = self._cap.read()
            if ret:
                with self._lock:
                    self._frame = frame

    def get_frame(self) -> Optional[np.ndarray]:
        """Return the latest frame (BGR, pixel space) or None."""
        with self._lock:
            return self._frame.copy() if self._frame is not None else None

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=3)
        if self._cap:
            self._cap.release()


# ──────────────────────────────────────────────────────────────────────
# Scanner + Detector  (combined — both operate on pixel columns)
# ──────────────────────────────────────────────────────────────────────

class Scanner:
    """Reads pixel columns from the MJPEG frame to extract:
    - Bird Y position (from red pixels at BIRD_X_PX)
    - Bird Y velocity (from Y change across frames)
    - Pipe gap position (from red+navy pixels at RIGHT_SCAN_X_PX)
    """

    def __init__(self):
        self._prev_y_px: Optional[int] = None
        self._prev_t: Optional[float] = None
        self.velocity_px_s: float = 0.0  # pixel-space Y velocity
        self._last_gap_wda: Optional[int] = None  # for new-pipe detection

    # ── bird Y (pixel column at BIRD_X_PX) ──────────────────────────

    def bird_y(self, frame: np.ndarray) -> Optional[int]:
        """Scan the bird's fixed X column, return Y in WDA logical points."""
        col_bgr = frame[:, BIRD_X_PX, :]
        col_hsv = cv2.cvtColor(col_bgr.reshape(1, -1, 3), cv2.COLOR_BGR2HSV).reshape(-1, 3)

        mask = (
            cv2.inRange(col_hsv, RED1_LOWER, RED1_UPPER)
            | cv2.inRange(col_hsv, RED2_LOWER, RED2_UPPER)
        )
        red_indices = np.where(mask > 0)[0]
        if len(red_indices) < 3:
            return None

        y_px = int(np.median(red_indices))

        # Update velocity
        now = time.time()
        if self._prev_y_px is not None and self._prev_t is not None:
            dt = now - self._prev_t
            if dt > 0:
                self.velocity_px_s = (y_px - self._prev_y_px) / dt
        self._prev_y_px = y_px
        self._prev_t = now

        return y_px // SCALE

    def bird_velocity_wda(self) -> float:
        """Return velocity in WDA points per second."""
        return self.velocity_px_s / SCALE

    # ── pipe gap (pixel column at RIGHT_SCAN_X_PX) ──────────────────

    def pipe_gap(self, frame: np.ndarray) -> Optional[tuple[int, int, int]]:
        """Scan the right-edge column for red (top) and navy (bottom) pipe pixels.
        Returns (gap_center_wda, gap_top_wda, gap_bottom_wda) or None."""
        col_bgr = frame[:, RIGHT_SCAN_X_PX, :]
        col_hsv = cv2.cvtColor(col_bgr.reshape(1, -1, 3), cv2.COLOR_BGR2HSV).reshape(-1, 3)

        red_mask = (
            cv2.inRange(col_hsv, RED1_LOWER, RED1_UPPER)
            | cv2.inRange(col_hsv, RED2_LOWER, RED2_UPPER)
        )
        navy_mask = cv2.inRange(col_hsv, NAVY_LOWER, NAVY_UPPER)

        reds = np.where(red_mask > 0)[0]
        navies = np.where(navy_mask > 0)[0]

        # Need enough pixels to be confident
        if len(reds) < 5 or len(navies) < 5:
            return None

        gap_top_px = int(reds[-1])    # lowest red pixel = bottom of top pipe
        gap_bot_px = int(navies[0])   # highest navy pixel = top of bottom pipe
        center_px = (gap_top_px + gap_bot_px) // 2

        return (center_px // SCALE, gap_top_px // SCALE, gap_bot_px // SCALE)

    def is_new_pipe(self, gap_center_wda: int) -> bool:
        """Return True only the first time a given gap_center is seen (new pipe)."""
        if self._last_gap_wda is None or abs(gap_center_wda - self._last_gap_wda) > 5:
            self._last_gap_wda = gap_center_wda
            return True
        return False

    def reset(self):
        """Call when game restarts."""
        self._prev_y_px = None
        self._prev_t = None
        self.velocity_px_s = 0.0
        self._last_gap_wda = None


# ──────────────────────────────────────────────────────────────────────
# Tap Queue
# ──────────────────────────────────────────────────────────────────────

@dataclass(order=True)
class TapEvent:
    """A tap scheduled at an absolute timestamp (time.time() domain)."""
    time_s: float
    x: int = field(compare=False)
    y: int = field(compare=False)


class TapQueue:
    """Thread-safe priority queue of TapEvents sorted by time_s."""

    def __init__(self):
        self._q = queue.PriorityQueue()

    def push(self, events: list[TapEvent]):
        for e in events:
            self._q.put(e)

    def pop_ready(self, now: float) -> list[TapEvent]:
        """Pop all events whose time_s <= now (atomic)."""
        ready: list[TapEvent] = []
        with self._q.mutex:
            while self._q.queue and self._q.queue[0].time_s <= now:
                ready.append(heapq.heappop(self._q.queue))
        return ready

    def empty(self) -> bool:
        return self._q.empty()

    def clear(self):
        with self._q.mutex:
            self._q.queue.clear()

    def size(self) -> int:
        return self._q.qsize()


# ──────────────────────────────────────────────────────────────────────
# Physics Planner
# ──────────────────────────────────────────────────────────────────────

class PhysicsPlanner:
    """Given current bird state and target gap, pre-compute the full tap
    schedule needed to fly through the gap.

    All physics in pixel space to avoid integer-division drift.
    """

    def __init__(self):
        # Will be overwritten by self-calibration; these are sane defaults
        # for a typical Flappy Bird @3x.
        self.gravity_px_s2: float = 900.0
        self.flap_impulse_px_s: float = 380.0
        self.pipe_speed_px_s: float = 200.0

    # ── self-calibration ────────────────────────────────────────────

    def calibrate(self, wda: WDAClient, stream: MJPEGStream, scanner: Scanner):
        """Auto-measure gravity, flap impulse, and pipe speed on-device.

        Procedure (from context doc §7):
          Gravity+Flap:  tap → 2 screenshots 100ms apart → measure Y deltas
          Pipe speed:    let pipe appear → 2 screenshots → measure X shift
        """
        print("[calibrate] Starting self-calibration…")
        time.sleep(0.5)

        frame = stream.get_frame()
        if frame is None:
            print("[calibrate] No frame available, using defaults")
            return

        # ── Gravity (free-fall measurement, no taps) ────────────────
        # Collect 5 frames of undisturbed bird fall
        ys_px: list[float] = []
        ts: list[float] = []
        for _ in range(5):
            f = stream.get_frame()
            if f is not None:
                col = f[:, BIRD_X_PX, :]
                col_hsv = cv2.cvtColor(col.reshape(1, -1, 3), cv2.COLOR_BGR2HSV).reshape(-1, 3)
                mask = cv2.inRange(col_hsv, RED1_LOWER, RED1_UPPER) | cv2.inRange(col_hsv, RED2_LOWER, RED2_UPPER)
                reds = np.where(mask > 0)[0]
                if len(reds) >= 3:
                    ys_px.append(float(np.median(reds)))
                    ts.append(time.time())
            time.sleep(0.05)

        if len(ys_px) >= 3:
            vs = [(ys_px[i+1] - ys_px[i]) / (ts[i+1] - ts[i]) for i in range(len(ys_px)-1)]
            gs = [(vs[i+1] - vs[i]) / (ts[i+2] - ts[i+1]) for i in range(len(vs)-1)]
            self.gravity_px_s2 = abs(float(np.mean(gs)))
            print(f"[calibrate] gravity = {self.gravity_px_s2:.1f} px/s²")
        else:
            print("[calibrate] Could not measure gravity, keeping default")

        # ── Flap impulse (tap, then measure rise) ───────────────────
        y_before = ys_px[-1] if ys_px else None
        if y_before is not None:
            t_before = time.time()
            wda.tap(TAP_X, TAP_Y)
            time.sleep(0.05)
            f_after = stream.get_frame()
            if f_after is not None:
                col = f_after[:, BIRD_X_PX, :]
                col_hsv = cv2.cvtColor(col.reshape(1, -1, 3), cv2.COLOR_BGR2HSV).reshape(-1, 3)
                mask = cv2.inRange(col_hsv, RED1_LOWER, RED1_UPPER) | cv2.inRange(col_hsv, RED2_LOWER, RED2_UPPER)
                reds = np.where(mask > 0)[0]
                if len(reds) >= 3:
                    y_after = float(np.median(reds))
                    dt = time.time() - t_before
                    rise = y_before - y_after  # positive = bird went up
                    if rise > 0 and dt > 0.01:
                        # flap_impulse ≈ velocity change from tap
                        # rise ≈ (flap_impulse * dt) - 0.5 * g * dt²
                        # → flap_impulse ≈ (rise + 0.5 * g * dt²) / dt
                        self.flap_impulse_px_s = (rise + 0.5 * self.gravity_px_s2 * dt * dt) / dt
                        print(f"[calibrate] flap_impulse = {self.flap_impulse_px_s:.1f} px/s")
                    else:
                        print(f"[calibrate] Bird did not rise (rise={rise:.0f}), keeping default")
                else:
                    print("[calibrate] Could not find bird after tap")
            else:
                print("[calibrate] No frame after tap")
        else:
            print("[calibrate] Could not get bird Y before tap")

        # ── Pipe speed (wait for pipe, track horizontal leading edge) ──
        print("[calibrate] Waiting for pipe to measure speed…")
        pipe_xs: list[float] = []
        pipe_ts: list[float] = []
        # Wait up to 10 s for a pipe to appear
        for _ in range(100):
            f = stream.get_frame()
            if f is not None:
                hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
                # Scan for red pipe pixels in the top third of the screen
                red_mask = cv2.inRange(hsv[: SCREEN_PIXEL_H // 3, :], RED1_LOWER, RED1_UPPER) | \
                           cv2.inRange(hsv[: SCREEN_PIXEL_H // 3, :], RED2_LOWER, RED2_UPPER)
                red_cols = np.where(red_mask > 0)[1]
                if len(red_cols) > 0:
                    left_edge = float(red_cols.min())
                    pipe_xs.append(left_edge)
                    pipe_ts.append(time.time())
                    if len(pipe_xs) >= 5:
                        break
            time.sleep(0.1)

        if len(pipe_xs) >= 3:
            speeds = [
                (pipe_xs[i+1] - pipe_xs[i]) / (pipe_ts[i+1] - pipe_ts[i])
                for i in range(len(pipe_xs) - 1)
            ]
            self.pipe_speed_px_s = abs(float(np.mean(speeds)))
            print(f"[calibrate] pipe_speed = {self.pipe_speed_px_s:.1f} px/s")
        else:
            print("[calibrate] Could not measure pipe speed, keeping default")

        print("[calibrate] Done")

    # ── schedule computation ────────────────────────────────────────

    def compute_schedule(
        self,
        bird_y_wda: int,
        bird_vel_wda: float,
        gap_center_wda: int,
        pipe_distance_px: int,
    ) -> list[TapEvent]:
        """Pre-compute the tap schedule to fly through the gap.

        Args:
            bird_y_wda:       Bird Y in WDA logical points (now)
            bird_vel_wda:     Bird Y velocity in WDA pts/s (positive = falling)
            gap_center_wda:   Target Y (center of gap) in WDA points
            pipe_distance_px: Horizontal pixel distance from bird to pipe

        Returns:
            List of TapEvent with absolute timestamps (time.time() domain).
        """
        if self.pipe_speed_px_s <= 0:
            return []

        time_to_reach = pipe_distance_px / self.pipe_speed_px_s
        if time_to_reach <= 0:
            return []

        # Work in pixel space for precision, convert at boundaries
        y_px = float(bird_y_wda * SCALE)
        v_px = float(bird_vel_wda * SCALE)
        target_px = float(gap_center_wda * SCALE)
        dead_zone_px_actual = DEAD_ZONE_PX

        now = time.time()
        schedule: list[TapEvent] = []
        t = 0.0
        dt = 0.02  # 20 ms simulation step
        tap_count = 0
        max_taps = 30  # safety limit

        while t < time_to_reach and tap_count < max_taps:
            # Euler integration
            y_px += v_px * dt
            v_px += self.gravity_px_s2 * dt
            t += dt

            # Decision: if bird has fallen too far below the dead zone, tap
            if y_px > target_px + dead_zone_px_actual:
                # Flap: instantaneous upward velocity impulse
                v_px -= self.flap_impulse_px_s
                schedule.append(TapEvent(time_s=now + t, x=TAP_X, y=TAP_Y))
                tap_count += 1

        return schedule


# ──────────────────────────────────────────────────────────────────────
# Executor
# ──────────────────────────────────────────────────────────────────────

class Phase(Enum):
    WARMUP = "WARMUP"
    PLAYING = "PLAYING"


class Executor:
    """Background thread that fires taps according to the queue.
    - Phase WARMUP: blind rhythm tap every ~400 ms (keep bird airborne)
    - Phase PLAYING: pop from TapQueue and fire at scheduled times
    """

    def __init__(self, wda: WDAClient, tap_queue: TapQueue):
        self.wda = wda
        self.queue = tap_queue
        self.phase = Phase.WARMUP
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while self._running:
            if self.phase == Phase.WARMUP:
                self.wda.tap(TAP_X, TAP_Y)
                time.sleep(WARMUP_INTERVAL)
            else:
                now = time.time()
                ready = self.queue.pop_ready(now)
                for ev in ready:
                    self.wda.tap(ev.x, ev.y)
                time.sleep(0.005)

    def set_phase(self, phase: Phase):
        self.phase = phase

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=2)


# ──────────────────────────────────────────────────────────────────────
# Main Orchestrator
# ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Flappy Bird iOS Bot")
    parser.add_argument("--host", default="localhost", help="WDA host")
    parser.add_argument("--port", type=int, default=8100, help="WDA port")
    parser.add_argument("--no-calibrate", action="store_true", help="Skip physics calibration")
    args = parser.parse_args()

    # ── init components ─────────────────────────────────────────────
    wda = WDAClient(args.host, args.port)
    stream = MJPEGStream(args.host, args.port)
    scanner = Scanner()
    planner = PhysicsPlanner()
    tap_queue = TapQueue()
    executor = Executor(wda, tap_queue)

    print(f"[bot] Connecting to WDA at {args.host}:{args.port}…")
    try:
        wda.get_session()
        print("[bot] WDA session established")
    except Exception as e:
        print(f"[bot] Failed to create WDA session: {e}")
        return

    print("[bot] Starting MJPEG stream…")
    try:
        stream.start()
    except RuntimeError as e:
        print(f"[bot] {e}")
        return

    # ── calibration (optional) ──────────────────────────────────────
    if not args.no_calibrate:
        planner.calibrate(wda, stream, scanner)
    else:
        print("[bot] Skipping calibration, using default physics constants")

    # ── start executor ──────────────────────────────────────────────
    executor.start()
    print(f"[bot] Executor started ({executor.phase.value})")

    # ── main detect-plan loop ───────────────────────────────────────
    print("[bot] Entering main loop (Ctrl+C to stop)")
    try:
        while True:
            frame = stream.get_frame()
            if frame is None:
                time.sleep(0.02)
                continue

            # Scan current frame
            bird_y = scanner.bird_y(frame)
            bird_vel = scanner.bird_velocity_wda()
            gap = scanner.pipe_gap(frame)

            # ── WARMUP → PLAYING transition ─────────────────────────
            if executor.phase == Phase.WARMUP and gap is not None:
                if scanner.is_new_pipe(gap[0]):
                    print(f"[bot] Pipe detected → switching to PLAYING")
                    executor.set_phase(Phase.PLAYING)
                    tap_queue.clear()

            # ── PLAN: on new pipe, compute tap schedule ─────────────
            if executor.phase == Phase.PLAYING and gap is not None and bird_y is not None:
                gap_center_wda, _, _ = gap
                if scanner.is_new_pipe(gap[0]):
                    # Find the pipe's leading (left) edge for accurate distance.
                    # Scan the top portion of the frame for red pipe pixels
                    # and locate the leftmost column.
                    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
                    red_mask = (
                        cv2.inRange(hsv[: SCREEN_PIXEL_H // 3, :], RED1_LOWER, RED1_UPPER)
                        | cv2.inRange(hsv[: SCREEN_PIXEL_H // 3, :], RED2_LOWER, RED2_UPPER)
                    )
                    pipe_cols = np.where(red_mask > 0)[1]
                    if len(pipe_cols) > 0:
                        pipe_left_edge_px = int(pipe_cols.min())
                    else:
                        pipe_left_edge_px = RIGHT_SCAN_X_PX
                    pipe_distance_px = max(pipe_left_edge_px - BIRD_X_PX, 200)
                    # Clear stale taps from previous pipe, then push new schedule
                    tap_queue.clear()
                    schedule = planner.compute_schedule(
                        bird_y, bird_vel, gap_center_wda, pipe_distance_px
                    )
                    if schedule:
                        tap_queue.push(schedule)
                        print(
                            f"[bot] Pipe gap_center={gap_center_wda} WDA "
                            f"dist={pipe_distance_px}px → {len(schedule)} taps "
                            f"over ~{schedule[-1].time_s - schedule[0].time_s:.1f}s"
                        )
                    else:
                        print(f"[bot] Pipe gap_center={gap_center_wda} → no taps")

            # Small yield to keep loop responsive
            time.sleep(0.01)

    except KeyboardInterrupt:
        print("\n[bot] KeyboardInterrupt — shutting down…")
    finally:
        executor.stop()
        stream.stop()
        print("[bot] Shutdown complete")


if __name__ == "__main__":
    main()
