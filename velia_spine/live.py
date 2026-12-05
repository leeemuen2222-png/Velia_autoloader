"""Non-blocking live Spine ragdoll frames for grab, fall and landing recovery.

Never runs Spine mesh rasterization or Pillow on Qt's GUI thread. Frames are
calculated in a worker and replaced atomically, dropping stale requests.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path


class LiveRagdoll:
    def __init__(self, root, model_name, settings):
        self.root = Path(root)
        self.name = model_name
        self.settings = dict(settings)
        self._stop = threading.Event()
        self._warm_requested = False
        self.error = None
        self.degraded = False  # Renderer exceeded the live-frame budget; use baked frames.
        self.degrade_reason = None
        self._lock = threading.Lock()
        self._state = None
        self._pending_impact = 0.0
        self._mode_epoch = 0
        self._latest = None
        self._sequence = 0
        self._shown = -1
        self._thread = threading.Thread(target=self._run, name='velia-live-spine', daemon=True)
        self._thread.start()

    def warm(self):
        with self._lock:
            self._warm_requested = True

    def submit(self, active, acceleration=(0, 0), *, settling=False, impact=0.0):
        """Queue newest physics state without blocking Qt.

        Landing impulse is delivered once even if multiple UI updates arrive
        before the expensive mesh renderer finishes the current frame.
        """
        with self._lock:
            new_state = (bool(active), tuple(acceleration), bool(settling))
            old_mode = ((self._state[0], self._state[2])
                        if self._state is not None else (False, False))
            new_mode = (new_state[0], new_state[2])
            if old_mode != new_mode:
                self._mode_epoch += 1
                self._latest = None  # Never resurrect an old pose on a new grab.
            self._state = new_state
            if impact > 0:
                self._pending_impact = max(self._pending_impact, float(impact))
            self._sequence += 1

    def fetch(self):
        with self._lock:
            if self._latest is None or self._latest[0] == self._shown:
                return None
            serial, data, bbox = self._latest
            self._shown = serial
            return data, bbox

    def stop(self):
        self._stop.set()

    def _run(self):
        # Lazy startup keeps initial frame presentation independent of model parsing.
        renderer = None
        rig = None
        last = time.monotonic()
        active_since = None
        over_budget = 0
        baseline_bounds = None
        try:
            while not self._stop.is_set() and not self.degraded:
                with self._lock:
                    state = self._state
                    pending_impact = self._pending_impact
                    self._pending_impact = 0.0
                    mode_epoch = self._mode_epoch
                if renderer is None:
                    with self._lock:
                        warm = self._warm_requested
                    if not warm and (state is None or not (state[0] or state[2])):
                        self._stop.wait(.025)
                        last = time.monotonic()
                        continue
                    from .frames import SpineSpriteRenderer
                    from .physics import BoneSpringRig
                    renderer = SpineSpriteRenderer(self.root, self.name,
                        dict(self.settings, disk_frame_cache=False,
                             antialias_samples=self.settings.get('ragdoll_live_antialias', 1)))
                    renderer.load()
                    rig = BoneSpringRig(renderer.model.bones,
                        strength=self.settings.get('ragdoll_strength', .8),
                        spring=self.settings.get('ragdoll_spring', 17.),
                        damping=self.settings.get('ragdoll_damping', 7.),
                        max_degrees=self.settings.get('ragdoll_max_angle', 52.))
                    # Core animator is independent from the baked PNG bank.
                if state is None or not (state[0] or state[2]):
                    active_since = None
                    if rig is not None:
                        rig.reset()
                    self._stop.wait(.025)
                    last = time.monotonic()
                    continue
                now = time.monotonic()
                if active_since is None:
                    active_since = now
                dt = min(.20, max(.001, now - last))
                last = now
                anim = self.settings.get('ragdoll_base_animation', 'Relax')
                if anim not in renderer.available:
                    anim = self.settings.get('standing_animation','Relax')
                if anim not in renderer.available:
                    anim = renderer.available[0]
                # Never pin the arms to one static Relax pose.
                duration = float(renderer.model.animations[anim].get('duration', 1.) or 1.)
                pose_time = (now - active_since) % max(.1, duration)
                matrices = renderer.model.frame(anim, pose_time, gpu=True)[0]
                if pending_impact and state[2]:
                    rig.landing_impulse(pending_impact,
                        strength=self.settings.get('ragdoll_landing_impact', 0.55))
                # Simulate elapsed wall time even when CPU mesh rendering runs
                # slower than the target display FPS; each step remains stable.
                remaining_dt = dt
                while remaining_dt > 0:
                    step = min(1. / 60., remaining_dt)
                    rig.advance(step, acceleration=state[1], suspended=state[0],
                                base_matrices=matrices)
                    remaining_dt -= step
                # Render at native pixel resolution with 2x supersampling. A 60Hz
                # UI clock displays the latest completed result without blocking.
                # The fully baked animations retain their original 2x AA. Live
                # physics runs at 1x by default: its 2x CPU raster pass was
                # measured at ~100ms/frame on the reference model, compared to
                # ~18-20ms at 1x after JIT warmup. User can select 2 for quality.
                render_started = time.monotonic()
                image = renderer.render_dynamic(anim, pose_time, rig,
                    antialias=self.settings.get('ragdoll_live_antialias', 1))
                render_ms = (time.monotonic() - render_started) * 1000.0
                # A cached normal pose supplies a size invariant. The viewport,
                # renderer and sprite pivot must not cause an apparent zoom.
                if baseline_bounds is None:
                    baseline = renderer.render_sprite(anim, .10, antialias=1)
                    b = baseline.getbbox()
                    baseline_bounds = (max(1, b[2]-b[0]), max(1, b[3]-b[1])) if b else (1, 1)
                box = image.getbbox()
                if box and (box[2]-box[0] > baseline_bounds[0]*self.settings.get('ragdoll_max_size_ratio',1.4)
                        or box[3]-box[1] > baseline_bounds[1]*self.settings.get('ragdoll_max_size_ratio',1.4)):
                    self.degraded = True
                    self.degrade_reason = 'Live mesh pose exceeded calibrated sprite dimensions'
                    with self._lock:
                        self._latest = None
                    break
                budget = self.settings.get('ragdoll_frame_budget_ms', 38.)
                over_budget = over_budget + 1 if render_ms > budget else 0
                if (self.settings.get('ragdoll_auto_fallback', True)
                        and over_budget >= self.settings.get('ragdoll_slow_frame_limit', 4)):
                    self.degraded = True
                    self.degrade_reason = f'CPU mesh too slow ({render_ms:.1f} ms/frame; budget {budget:.0f} ms)'
                    with self._lock:
                        self._latest = None
                    break
                if box:
                    x0,y0,x1,y1 = box
                    margin = 4
                    x0=max(0,x0-margin);y0=max(0,y0-margin)
                    x1=min(image.width,x1+margin);y1=min(image.height,y1+margin)
                    image = image.crop((x0,y0,x1,y1))
                    # Raw RGBA avoids expensive PNG compression on the worker
                    # and decompression on the UI thread.  Qt copies once on receipt.
                    pixels = image.tobytes()
                    with self._lock:
                        # A long render must not publish a frame belonging to
                        # an earlier grab/fall/settling state.
                        if self._mode_epoch == mode_epoch and not self._stop.is_set():
                            self._latest = (self._sequence, pixels,
                                            (x0,y0,image.width,image.height))
                            self._sequence += 1
                # Bound CPU usage if the renderer is faster than the configured cap.
                interval = 1.0 / max(12, min(60, self.settings.get('ragdoll_render_fps',30)))
                remaining = interval - (time.monotonic()-now)
                if remaining > 0:
                    self._stop.wait(remaining)
        except Exception as exc:
            # Fail open: GUI continues on pre-baked 60Hz sprite frames.
            self.error = f'{type(exc).__name__}: {exc}'
            self.degraded = True
            self.degrade_reason = self.error
        finally:
            if renderer is not None:
                renderer.shutdown()
