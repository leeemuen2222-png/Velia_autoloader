"""Drag-input kinematics in UI pixel coordinates (positive Y downward).

Pointer events are not continuous.  Never feed the last acceleration into a
physics simulation indefinitely merely because a mouseMoveEvent stopped arriving.
Pure Python, no Qt dependency: deterministic unit tests can use synthetic time.
"""
from __future__ import annotations
from collections import deque
import math


class DragMotion:
    def __init__(self, *, sensitivity=1.6, decay_ms=85.0,
                 throw_window_ms=85.0, throw_idle_ms=90.0,
                 throw_min_speed=90.0, deadzone_px=1.5):
        self.sensitivity = max(0.0, min(4.0, float(sensitivity)))
        self.decay = max(.015, float(decay_ms) / 1000.)
        self.throw_window = max(.025, float(throw_window_ms) / 1000.)
        self.throw_idle = max(.025, float(throw_idle_ms) / 1000.)
        self.throw_min_speed = max(0.0, float(throw_min_speed))
        self.deadzone = max(0.0, float(deadzone_px))
        self.reset(0., 0., 0.)

    def reset(self, now, x, y):
        self.samples = deque([(float(now),float(x),float(y))], maxlen=64)
        self.last_event = float(now)
        self.last_movement = float(now)
        self.velocity = (0., 0.)
        self.acceleration = (0., 0.)
        self._last_sample_velocity = (0., 0.)
        self._last_advance = float(now)

    def push(self, now, x, y):
        now, x, y = float(now),float(x),float(y)
        if not math.isfinite(now+x+y):
            return
        old_t, old_x, old_y = self.samples[-1]
        if now <= old_t:
            return
        dx, dy = x-old_x, y-old_y
        self.last_event = now
        if math.hypot(dx,dy) < self.deadzone:
            # Pointer jitter is not movement or a throw impulse.
            self.samples.append((now,x,y))
            return
        dt = now-old_t
        self.last_movement = now
        self.samples.append((now,x,y))
        # Use real measured event timestamps, not an artificially shortened dt.
        vx = max(-1500.,min(1500.,dx/max(.001,dt)))
        vy = max(-1500.,min(1500.,dy/max(.001,dt)))
        tau = .035
        alpha = 1.-math.exp(-dt/tau)
        pvx,pvy = self.velocity
        new_velocity = (pvx+(vx-pvx)*alpha, pvy+(vy-pvy)*alpha)
        self.acceleration = (
            max(-3500.,min(3500.,(new_velocity[0]-pvx)/max(.008,dt))),
            max(-3500.,min(3500.,(new_velocity[1]-pvy)/max(.008,dt))),
        )
        self.velocity = new_velocity
        self._last_sample_velocity = new_velocity
        self._last_advance = now

    def tick(self, now):
        """Called by the Qt tick even when there are no mouse events."""
        now = float(now)
        dt = max(0.,min(.2,now-self._last_advance))
        self._last_advance = now
        idle = max(0.,now-self.last_movement)
        if dt and idle > .016:
            # Settled hand -> both acceleration and velocity smoothly vanish.
            factor = math.exp(-dt/self.decay)
            self.velocity = tuple(v*factor for v in self.velocity)
            self.acceleration = tuple(a*factor for a in self.acceleration)
        if idle >= self.decay*4:
            self.velocity=(0.,0.)
            self.acceleration=(0.,0.)
        return tuple(a*self.sensitivity for a in self.acceleration)

    def release(self, now, x=None, y=None):
        """Preserve only a recent flick; a hold before release is not a throw."""
        now = float(now)
        if x is not None and y is not None:
            self.push(now,x,y)
        if now-self.last_movement > self.throw_idle:
            return (0.,0.)
        recent = [p for p in self.samples if now-p[0] <= self.throw_window]
        if len(recent) < 2:
            return (0.,0.)
        # Choose the earliest recent sample, with an actual time span.
        first, last = recent[0],recent[-1]
        span=last[0]-first[0]
        if span < .008:
            return (0.,0.)
        vx=(last[1]-first[1])/span
        vy=(last[2]-first[2])/span
        speed=math.hypot(vx,vy)
        if speed < self.throw_min_speed:
            return (0.,0.)
        # The earliest segment might be a decelerated hold; let only fresh
        # movement contribute.  Never extrapolate a stale historical sample.
        return (max(-1100.,min(1100.,vx)),max(-1000.,min(1000.,vy)))
