# Flappy Bird iOS Bot — Full Context Document

## Overview

Automating a Flappy Bird clone on iPhone using **WebDriverAgent (WDA)**.  
The bot uses lightweight computer vision (color-based pixel scanning, no ML) and a  
**predict-and-schedule** architecture to sidestep WDA latency entirely.

---

## 1. The Game

### What the game looks like
- **Bird/character**: Pixel-art blue stick figure with a **red/orange body** — the red part is the detection target
- **Top pipes**: Bold **red/magenta/pink** pipes hanging down from clouds at the top
- **Bottom pipes**: **Dark navy blue** pipes rising from the bottom
- **Background**: Light sky blue
- **Gap**: The open air between the bottom of the top (red) pipes and the top of the bottom (navy) pipes — the bird flies through this

### Key game properties
- Gap **SIZE** is fixed (always the same height) — confirmed
- Gap **POSITION** (vertical) is random per pipe — varies high/mid/low
- Physics are deterministic: gravity constant, flap impulse constant, pipe speed constant

---

## 2. Why Not ML / Full OpenCV

WDA screenshot → process → tap has ~100–300ms round-trip latency.  
Flappy Bird at speed punishes reactive logic. Full CV pipelines (especially ML) make this worse.

**Solution: don't react, predict.**

---

## 3. Core Strategy: Detect Once, Schedule Ahead

When a pipe **first enters the right edge** of the screen, the bird has ~2–3 seconds before reaching it.  
Use that window to:

1. Scan a single **pixel column** at the right edge (~50 pixels, not a full frame)
2. Extract `gap_center_y` of the incoming pipe
3. Use known physics constants to **pre-compute the full tap sequence** needed to thread the gap
4. Push the schedule to a queue
5. Execute blindly — no more screenshots needed until the next pipe

Latency only matters if you're reacting. Pre-scheduled taps fire at precise times regardless of network lag.

---

## 4. Architecture

```
┌─────────────────────────────────────────────────────┐
│                                                     │
│   Scanner ──→ Detector ──→ Planner ──→ Queue        │
│      ↑                                   │          │
│   MJPEG                              Executor       │
│   Stream                                 │          │
│                                    WDA Tap API      │
└─────────────────────────────────────────────────────┘
```

### Components

**Scanner** *(runs every ~50ms in background thread)*
- Reads from WDA's **MJPEG stream endpoint** — NOT individual screenshot polling
- Scans one vertical pixel column at the right edge of screen → detects incoming pipes
- Scans one pixel column at bird's fixed X → gets current bird Y
- Compares two Y readings across frames → estimates bird velocity
- Outputs: `bird_y`, `bird_velocity`, `new_pipe_detected`, `gap_center_y`

**Detector**
- Processes scanner output
- Gap top: lowest Y of red pixels in the right-edge scan column
- Gap bottom: highest Y of navy pixels in the same column
- `gap_center = (gap_top + gap_bottom) / 2`
- Since gap size is fixed, midpoint is always the right target
- Flags only *new* pipes (ignores ones already tracked)

**Planner**
- Inputs: `bird_y`, `bird_velocity`, `gap_center_y`, `time_until_bird_reaches_pipe`
- Uses physics constants (gravity + flap impulse, both fixed) to compute exact tap schedule
- Outputs: ordered list of `tap_at_time_T` events
- Pushes schedule to Queue

**Queue**
- Thread-safe time-ordered list of scheduled taps
- New pipe schedules appended to end — handles close pipe spacing naturally

**Executor** *(always running in separate thread)*
- **Phase 1** (no pipes yet): fires a fixed tap every ~400ms to keep bird airborne
- **Phase 2** (pipes detected): pops from queue, fires WDA tap when `current_time >= scheduled_time`
- Switches from Phase 1 → Phase 2 the moment Scanner first detects a pipe

### Why two threads matter
Scanner and Executor run **concurrently**. While Executor is firing taps for Pipe 1,  
Scanner is already detecting Pipe 2 and Planner is computing its schedule.  
Close pipe spacing is handled by the Queue — Pipe 2's schedule just appends behind Pipe 1's.

### Phase 1 detail (startup)
The game starts and the bird immediately falls. No pipes are visible yet.  
Before any pipe detection, Executor fires blind taps every ~400ms to keep bird mid-screen.  
Scanner watches the right edge continuously. First pipe pixel detected → switch to Phase 2.

### Close pipe edge case
If two pipes appear very close together:
- Scanner detects Pipe 2 as soon as it enters the right edge (maximum lead time)
- Pipe 2's schedule is queued behind Pipe 1's automatically
- No gap in execution — seamless handoff

### Speed increase edge case
If the game speeds up at higher scores:
- Self-calibration routine (see Section 7) re-measures pipe speed periodically
- Planner uses updated speed → `time_until_bird_reaches_pipe` stays accurate

---

## 5. Detection: Color Ranges (Calibrated from Screenshot)

All values in **OpenCV HSV** (H: 0–180, S: 0–255, V: 0–255)

### Bird (red body)
Red wraps in HSV — use two ranges OR'd together:
```
Lower red: H=[0,10],   S=[150,255], V=[150,255]
Upper red: H=[160,180], S=[150,255], V=[150,255]
```
Filter by blob area: **50–5000 px** (bird body). Pipes are >50,000 px.

### Top pipe (red/magenta)
Same red ranges as bird but blob area >50,000 — exclude to isolate bird.

### Bottom pipe (navy blue)
```
H=[105,125], S=[230,255], V=[140,215]
```

### Sky background (to ignore)
```
H ~102, S ~200, V ~218  → light sky blue, exclude from all detections
```

---

## 6. Calibrated Game Constants

Measured from screenshot: `flappy_bird_01.PNG`  
Device scale factor: **@3x**  
Screenshot pixel dimensions: **1320 × 2868 px**

### Bird
| Property | Pixel coords | WDA coords (@3x) |
|---|---|---|
| Fixed X | 228 | **76** |
| Y in screenshot | 1029 | **343** |
| Detection blob area | 1616 px | — |

Bird X (`76` in WDA) is **constant** — scanner always reads this column for Y tracking.

### Gap (next pipe in screenshot)
| Property | Pixel | WDA (@3x) |
|---|---|---|
| `gap_top_y` | 1119 | **373** |
| `gap_bottom_y` | 1337 | **445** |
| `gap_center_y` | 1228 | **409** |
| `gap_size` | 218 px | **72 pts** |

Gap size (**72 WDA points**) is fixed across all pipes.  
Dead zone = ±36 pts from center (half the gap). Tap when bird drifts outside this.

---

## 7. Self-Calibration (Physics Constants)

Since no video was available, the bot measures physics at first launch:

**Gravity + Flap Impulse:**
1. Fire one WDA tap
2. Take 2 screenshots ~100ms apart
3. Measure bird Y change between frames
4. Rise on frame 1 → flap impulse; fall on frame 2+ → gravity

**Pipe Speed:**
1. Let a pipe appear
2. Take 2 screenshots ~100ms apart
3. Measure horizontal pipe X shift between frames
4. `pipe_speed_px_per_ms = delta_x / 100`

This auto-calibrates on every launch. Also handles speed increases at higher scores  
if recalibration is triggered periodically (e.g. every 10 pipes).

---

## 8. WDA Setup Notes

### Device info
| Property | Value |
|---|---|
| Scale factor | @3x |
| Screenshot pixels | 1320 × 2868 |
| WDA logical screen size | **440 × 956 pts** (pixels ÷ 3) |
| Game bundle ID | *(user has this — fill in before running)* |
| WDA host | *(user has this — fill in before running)* |
| WDA port | *(user has this — fill in before running)* |

### Coordinate spaces — critical distinction
- **CV / scanner** works in **pixel space** (1320×2868)
- **WDA taps** use **logical point space** (440×956)
- Always divide pixel coords by 3 before sending to WDA
- The calibrated constants in Section 6 are already in WDA logical coords

### Key WDA coordinates
| What | WDA coords |
|---|---|
| Right-edge scan column X | **438** (2 pts from right edge, pixel col 1314) |
| Tap anywhere to flap | **220, 478** (screen center — Flappy Bird accepts any tap) |
| Phase 1 warmup tap | same as above: **220, 478** |

### WDA session setup
```python
# Recommended library: facebook-wda (pip install facebook-wda)
import wda

client  = wda.Client("http://<WDA_HOST>:<WDA_PORT>")
session = client.session("<BUNDLE_ID>")   # launches the app
# session is reused for all taps
session.tap(220, 478)                      # example tap
```

### MJPEG stream URL
```
http://<WDA_HOST>:<WDA_PORT>/mjpeg
```
Read with OpenCV:
```python
cap = cv2.VideoCapture("http://<WDA_HOST>:<WDA_PORT>/mjpeg")
ret, frame = cap.read()   # frame is in pixel space (1320×2868)
```

### Tap endpoint (raw HTTP alternative)
```
POST http://<WDA_HOST>:<WDA_PORT>/session/{id}/wda/tap/0
Body: {"x": 220, "y": 478}
```

---

## 9. Scripts Written

### `find_bird.py`
Detects bird centroid from a screenshot. Outputs pixel + WDA coords, saves annotated image.
```bash
python find_bird.py screenshot.png --scale 3
```
**Output:**
```
Bird (pixels): (228, 1029)
Bird (WDA @3x): (76, 343)
```

### `find_gap.py`
Detects all pipe gaps from a screenshot. Outputs gap_top, gap_bottom, gap_center in WDA coords.
```bash
python find_gap.py screenshot.png --scale 3
```
**Output:**
```
Pipe 1 (WDA x=373):
   gap_top    → WDA y = 373
   gap_bottom → WDA y = 445
   gap_center → WDA y = 409  ← aim here
   gap_size   → WDA   = 72 pts
```

Both scripts save an annotated PNG showing detected coordinates overlaid on the screenshot.

---

## 10. What Still Needs to Be Built

### A. MJPEG Stream Reader
Connect to WDA's MJPEG stream, decode frames continuously, feed to Scanner thread.

### B. Pixel Column Scanner
- Read frame → crop to single pixel column at right edge → detect red/navy pixels → output gap coords
- Read frame → crop to single pixel column at bird's X (WDA 76) → find red pixels → output bird Y

### C. Physics Planner
Given:
- `bird_y` (current)
- `bird_velocity` (estimated from last 2 frames)
- `gap_center_y` (target)
- `pipe_distance` (horizontal pixels to pipe)
- `pipe_speed_px_per_ms`

Compute: list of tap timestamps that arc the bird from current Y to gap_center_y  
by the time it reaches the pipe's X position.

```
time_to_reach = pipe_distance / pipe_speed_px_per_ms
```
Then solve for tap count and intervals using:
```
y(t) = y0 + v0*t - 0.5*gravity*t²
v_after_tap = v_before + flap_impulse
```

### D. Tap Queue + Executor
Thread-safe priority queue. Executor polls it and fires `POST /tap` via WDA when time is reached.

### E. Main Orchestrator
```python
phase = "WARMUP"   # → "PLAYING"

while True:
    frame     = mjpeg_stream.get_frame()
    bird_y    = scanner.get_bird_y(frame)
    bird_vel  = scanner.get_velocity()
    pipe      = scanner.get_next_pipe(frame)

    if phase == "WARMUP":
        executor.tap_every(400)          # blind rhythm taps
        if pipe:
            phase = "PLAYING"

    if phase == "PLAYING" and pipe and pipe.is_new:
        schedule  = planner.compute(bird_y, bird_vel, pipe.gap_center_y, pipe.distance)
        tap_queue.push(schedule)
```

---

## 11. Decision Rule (Fallback / Debug Mode)

If scheduling logic needs debugging, this simple reactive rule works as a fallback:

```python
DEAD_ZONE = 20  # WDA points — half the tolerance band

if bird_y > gap_center_y + DEAD_ZONE:
    wda.tap()   # bird too low, flap
# else: do nothing, gravity pulls bird back toward center
```

Tap coordinate: any fixed point on screen (e.g. `x=200, y=900` in WDA coords).

---

## 12. File Summary

| File | Purpose |
|---|---|
| `find_bird.py` | Detect bird centroid from screenshot |
| `find_gap.py` | Detect pipe gap boundaries from screenshot |
| `flappy_bird_01.PNG` | Reference screenshot used for calibration |
| `bird_detected.png` | Annotated output from find_bird.py |
| `gap_detected.png` | Annotated output from find_gap.py |