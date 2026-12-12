"""Velia V41: draggable desktop-pet behaviour layered over the V40 sprite player.

No mesh rasterization occurs during drag, flight or walking. The high-resolution
Spine sprite is translated as an intact image. Horizontal module tops are
one-way platforms; all positions are in the home scroll content's coordinates.
"""
from __future__ import annotations

import random
import time
import math
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, QTimer, QFileSystemWatcher
from PySide6.QtWidgets import QFrame, QWidget
from PySide6.QtGui import QImage, QPainter

from .display import SpineNewsOverlay
from .physics import PetPhysics, Platform
from .settings import SPRITE_PIVOT, load_spine_settings
from .live import LiveRagdoll
from .motion import DragMotion
from .grab import choose_grab_local


class SpinePetOverlay(SpineNewsOverlay):
    """Move one alpha-masked sprite over all home panels, without scaling it."""

    def __init__(self, home_host: QWidget, news_widget, news_dir):
        self._pet_ready = False
        self._news_dir = Path(news_dir)
        self._platforms = []
        self._drag_start = None
        self._news_forwarding = False
        self._grab_shift = (0.0, 0.0)
        self._grab_bone = None
        self._grab_role = 'body'
        self._grab_local = None
        self._live_com = None
        self._flight_com_reference = None
        self._com_history = []
        self._grab_pivot_offset = (0.0, 0.0)
        self._grab_pending_shift = None
        self._grab_pivot_active = False
        self._last_mouse_world = None
        self._mouse_samples = []
        self._drag_motion = None
        self._walking_target = None
        self._walking_platform = None
        self._walk_direction = 1
        self._walk_default_flip = False
        self._walk_started_at = 0.0
        self._walk_distance = 0.0
        self._walk_next_distance = 0.0
        self._walk_next_time = 0.0
        self._seat_until = None
        self._last_clock = time.monotonic()
        self._last_wander = time.monotonic()
        self._action_return = None
        self._base_animation = None
        self._last_geometry = None
        self._glide = None
        self._live = None
        self._ragdoll_restart_count = 0
        self._ragdoll_last_restart = 0.0
        self._live_frame = None
        self._live_show = False
        self._live_last_update = 0.0
        self._ragdoll_fade_started = None
        self._grab_last_velocity = (0.0, 0.0)
        self._grab_last_time = time.monotonic()
        self._ragdoll_acceleration = (0.0, 0.0)
        self._landed_at = 0.0
        self._ragdoll_settle_until = 0.0
        self._ragdoll_pending_impact = 0.0
        # Distinguish the first resting pose from every sit after movement.
        self._has_left_initial_seat = False
        self._initial_stand_pending = True
        super().__init__(home_host, news_widget, news_dir)
        if self._bank is None:
            return
        self._base_animation = self.settings['animation']
        self._walk_default_flip = bool(self.settings['flip_horizontal'])
        self._physics = None
        self._pet_ready = bool(self.settings['pet_enabled'])
        if self._pet_ready and self.settings['ragdoll_enabled']:
            model_root = self._news_dir / 'effects' / 'spinedisplay'
            self._live = LiveRagdoll(model_root,self.settings['model'],self.settings)
            # Warm on the worker while the initial Sit is visible. This removes
            # GPU context creation/atlas parsing from the first grab. warm()
            # only signals a condition; it never blocks the GUI thread.
            self._live.warm()
        self._watcher = QFileSystemWatcher(self)
        for filename in ('quickset.json','preset.json','presets.json'):
            preset = self._news_dir / 'effects' / filename
            if preset.is_file(): self._watcher.addPath(str(preset))
        self._watcher.fileChanged.connect(self._reload_placement_settings)
        QTimer.singleShot(0, self.reposition)

    def _reload_placement_settings(self, path):
        """Apply display/position edits without reloading the animated PNG bank."""
        if not self._pet_ready:
            return
        fresh = load_spine_settings(self._news_dir)
        if not fresh['enabled'] or fresh['model'] != self.settings['model'] or any(
                fresh.get(k) != self.settings.get(k) for k in ('animation','sit_animation','standing_animation','walking_animation','click_animation','seat_bone','_bone_roles')):
            # Model/rig changes must recreate both worker threads together.
            # Keep the old pet intact until the next application restart.
            print('[Velia Spine V65] Model/animation changes take effect after restarting Velia.')
            if path and Path(path).exists() and path not in self._watcher.files():
                self._watcher.addPath(path)
            return
        for name in ('scale','horizontal_position','seat_offset_px','vertical_offset_px',
                     'flip_horizontal','pet_gravity','pet_walk_speed','autonomous_walk',
                     'allow_drag','pet_wander_interval_ms','pet_drag_threshold_px',
                     'ragdoll_enabled','ragdoll_strength','ragdoll_spring',
                     'ragdoll_damping','ragdoll_max_angle','ragdoll_render_fps',
                     'ragdoll_base_animation', 'pet_decision_distance_px',
                     'pet_decision_interval_ms', 'pet_continue_weight',
                     'pet_turn_weight', 'pet_sit_weight', 'pet_sit_duration_ms',
                     'pet_sit_offset_px', 'pet_initial_sit_offset_px', 'pet_move_native_facing',
                     'ragdoll_auto_fallback', 'ragdoll_frame_budget_ms',
                     'ragdoll_slow_frame_limit', 'ragdoll_max_size_ratio',
                     'ragdoll_renderer', 'ragdoll_gravity_pull',
                     'ragdoll_blend_out_ms', 'ragdoll_motion_sensitivity',
                     'ragdoll_drag_decay_ms', 'ragdoll_limb_swing_degrees',
                     'pet_throw_window_ms',
                     'pet_throw_idle_ms', 'pet_throw_min_speed',
                     'ragdoll_drag_deadzone_px', 'ragdoll_torque_response',
                     'ragdoll_joint_mass_scale', 'ragdoll_contact_restitution',
                     'ragdoll_contact_friction', 'ragdoll_physics_hz',
                     'ragdoll_bone_blend_ms', 'ragdoll_grab_radius_px',
                     'ragdoll_body_drag_gain', 'ragdoll_grabbed_limb_limit_degrees',
                     'ragdoll_free_limb_limit_degrees', 'ragdoll_grabbed_joint_compliance'):
            self.settings[name] = fresh[name]
        self._walk_default_flip = bool(fresh['flip_horizontal'])
        if self._physics is not None and self._physics.state == 'walking':
            self._face_walk_direction()
        else:
            self.settings['flip_horizontal'] = bool(fresh['flip_horizontal'])
        if (self._physics and self._physics.state == 'seated'
                and not self._has_left_initial_seat):
            self._set_initial_anchor()
        self.reposition()
        self._apply_silhouette_mask()
        if path and Path(path).exists() and path not in self._watcher.files():
            self._watcher.addPath(path)

    def _news_rect_in_host(self):
        host = self.parentWidget()
        if host is None:
            return QRectF()
        # mapTo(parent) warns if Ctrl+R recreated the homepage and the
        # banner is temporarily not a descendant of the overlay host.
        point = host.mapFromGlobal(self.news_widget.mapToGlobal(QPoint(0, 0)))
        return QRectF(point.x(), point.y(), self.news_widget.width(), self.news_widget.height())

    def _initial_world_anchor(self):
        rect = self._news_rect_in_host()
        return (rect.x() + rect.width()*(.55+.45*self.settings['horizontal_position']),
                rect.bottom()+self.settings['seat_offset_px'] + self.settings['vertical_offset_px'])

    def _set_initial_anchor(self):
        x,y = self._initial_world_anchor()
        self._physics.x,self._physics.y=x,y
        self._position_sprite()

    def _collect_platforms(self):
        host = self.parentWidget()
        if host is None:
            return []
        surfaces = []
        banner = self._news_rect_in_host()
        # The bottom border of the news artwork behaves as a ledge.
        surfaces.append(Platform(banner.left(), banner.right(), banner.bottom(), 'news'))
        for widget in host.findChildren(QFrame):
            if widget is self or not widget.isVisible():
                continue
            if widget.objectName() not in ('homePanel', 'homeBanner'):
                continue
            if widget.width() < 100:
                continue
            pos = widget.mapTo(host, QPoint(0,0))
            surfaces.append(Platform(pos.x(), pos.x()+widget.width(), pos.y(), 'module'))
        # A final catch platform avoids losing the pet below the scroll content.
        surfaces.append(Platform(0, max(100,host.width()), max(10,host.height()-8), 'floor'))
        return sorted(surfaces, key=lambda p: p.y)

    def _current_foot_offset(self):
        # Top-left plus sprite pixel height = lowermost drawn pixel.  This
        # makes the platform collision consistent with the actual sprite.
        item = ((self._bank.snapshot(self.settings['standing_animation'], 0)
                 if self._bank else None) or self._draw_item or self._poster)
        if item is not None:
            image, x0, y0 = item
            return (y0 + image.height() - SPRITE_PIVOT[1]) * self._scene_scale
        return 110.0 * self._scene_scale

    def reposition(self):
        if not self._pet_ready:
            SpineNewsOverlay.reposition(self)
            return
        if self._bank is None:
            return
        host = self.parentWidget()
        if host is None:
            return
        rect = self._news_rect_in_host()
        if rect.width() <= 2 or rect.height() <= 2:
            return
        self._scene_scale = max(.01, self.settings['scale'] * 1.20 * (rect.height()/350.0))
        # Fixed local sprite pivot: overlay dimensions do not enter the scale.
        self._anchor = (450., 450.)
        self._news_banner = QRectF()  # filled after the window's position update
        if self._physics is None:
            x,y = self._initial_world_anchor()
            self._physics = PetPhysics(x,y,gravity=self.settings['pet_gravity'],
                                       foot_offset=self._current_foot_offset())
        else:
            self._physics.gravity = self.settings['pet_gravity']
            self._physics.foot_offset = self._current_foot_offset()
        self._platforms = self._collect_platforms()
        if not self.settings.get('_has_sit',True) and not self._has_left_initial_seat and self._physics.state=='seated':
            self._physics.state='standing'
            self._physics.platform=next((edge for edge in self._platforms if edge.kind=='news'),None)
            self._physics.y=rect.bottom()-self._physics.foot_offset
        self._position_sprite()
        self._apply_silhouette_mask()
        self.raise_()

    def _position_sprite(self):
        if not self._physics:
            return
        correction_x = correction_y = 0.
        if self._physics.state == 'falling' and self._flight_com_reference is not None and self._live_com is not None:
            correction_x = self._flight_com_reference[0]-self._live_com[0]
            correction_y = self._flight_com_reference[1]-self._live_com[1]
        x = round(self._physics.x-self._anchor[0]+correction_x)
        # Only the sprite visual position changes; collision/platform y stays unchanged.
        sit_lift = (self.settings['pet_initial_sit_offset_px']
                    if not self._has_left_initial_seat else self.settings['pet_sit_offset_px']) if self._physics.state == 'seated' else 0
        y = round(self._physics.y-self._anchor[1] + sit_lift + correction_y)
        geom = (x, y, 900, 1050)
        if self._last_geometry != geom:
            self.setGeometry(*geom)
            self._last_geometry = geom
        rect = self._news_rect_in_host()
        self._news_banner = rect.translated(-x,-y)

    def _set_motion(self, name):
        if not self._bank:
            return
        if not self._bank.is_ready(name):
            # Do not loop an interaction forever while the preferred idle
            # animation is still being baked.
            if (self._animation == self.settings['click_animation'] and
                    self._bank.is_ready(self._base_animation)):
                name = self._base_animation
            else:
                return
        if name != self._animation:
            self._animation = name
            self._start_time = time.monotonic()
            self._last_frame = None
            self._playback_started = True

    def _start_glide(self, target_x, target_y, platform, now):
        self._has_left_initial_seat = True
        p=self._physics
        self._glide=(now, .65, p.x, p.y, target_x, target_y, platform)
        p.state='gliding'


    def _stand_animation(self):
        return self.settings['standing_animation']

    def _apply_facing_flip(self, flipped):
        """Update only when the actual sprite orientation changes."""
        flipped = bool(flipped)
        if self.settings['flip_horizontal'] == flipped:
            return
        self.settings['flip_horizontal'] = flipped
        self._apply_silhouette_mask()
        self.update()

    def _face_walk_direction(self):
        """Combine travel direction with the user's *initial* model flip.

        ``pet_move_native_facing`` denotes the direction the Move sprite faces
        AFTER the preset's initial ``flip_horizontal`` has been applied.
        Thus a user whose initial preset has flip_horizontal=True does not
        inadvertently walk backwards due to overwriting that setting.
        """
        native_direction = -1 if self.settings['pet_move_native_facing'] == 'left' else 1
        desired_flip = self._walk_default_flip ^ (self._walk_direction != native_direction)
        self._apply_facing_flip(desired_flip)

    def _reset_walk_checkpoint(self, now):
        self._walk_started_at = now
        self._walk_distance = 0.0
        self._walk_next_distance = self.settings['pet_decision_distance_px'] * random.uniform(.85, 1.15)
        self._walk_next_time = (now + self.settings['pet_decision_interval_ms']
                                * random.uniform(.85, 1.15) / 1000.0)

    def _start_walking(self, platform, now, direction=None):
        p = self._physics
        if (platform is None or platform.right - platform.left < 65 or
                not self.settings.get('_has_walk',True) or
                not self._bank.is_ready(self.settings['walking_animation'])):
            p.state = 'standing'
            return
        self._has_left_initial_seat = True
        if direction in (-1, 1):
            self._walk_direction = direction
        elif not self._walk_started_at:
            self._walk_direction = random.choice((-1, 1))
        p.platform = platform
        p.state = 'walking'
        self._walking_platform = platform
        self._walking_target = (platform.right - 20 if self._walk_direction > 0
                                else platform.left + 20)
        self._seat_until = None
        self._reset_walk_checkpoint(now)
        self._face_walk_direction()

    def _choose_walk_action(self, now, *, at_edge=False):
        """Only decide after time/distance; never walk past a ledge."""
        p = self._physics
        platform = self._walking_platform or p.platform
        if platform is None:
            p.state = 'standing'
            return 'stand'
        if at_edge:
            action = 'turn'
        else:
            actions = ('continue', 'turn', 'sit')
            weights = (self.settings['pet_continue_weight'],
                       self.settings['pet_turn_weight'],
                       self.settings['pet_sit_weight'])
            action = random.choices(actions, weights=weights, k=1)[0]
        if action == 'sit':
            p.state = 'seated'
            p.platform = platform
            self._walking_target = None
            self._seat_until = now + self.settings['pet_sit_duration_ms'] / 1000.0
            self._last_wander = now
            self._set_motion(self.settings['sit_animation'])
            return action
        if action == 'turn':
            self._walk_direction *= -1
            self._face_walk_direction()
        p.state = 'walking'
        self._walking_target = (platform.right - 20 if self._walk_direction > 0
                                else platform.left + 20)
        self._reset_walk_checkpoint(now)
        return action

    def _tick(self):
        if not self._pet_ready:
            super()._tick()
            return
        now = time.monotonic()
        dt = max(0., min(.05, now-self._last_clock))
        self._last_clock = now
        p = self._physics
        if p is None:
            super()._tick()
            return
        if (not self.settings.get('_has_sit',True) and self._initial_stand_pending and
                not self._has_left_initial_seat and p.state=='standing' and p.platform is not None and
                self._bank.snapshot(self.settings['standing_animation'],0) is not None):
            p.foot_offset=self._current_foot_offset()
            p.y=p.platform.y-p.foot_offset
            self._initial_stand_pending=False
            self._position_sprite()
        if p.state == 'gliding' and self._glide:
            start,duration,x0,y0,x1,y1,platform=self._glide
            u=min(1.0,max(0.0,(now-start)/duration))
            # Quintic smootherstep: zero velocity at both ends.
            ease=u*u*u*(u*(u*6-15)+10)
            p.x=x0+(x1-x0)*ease
            p.y=y0+(y1-y0)*ease
            self._position_sprite()
            if u>=1.:
                p.state='standing';p.platform=platform
                self._glide=None;self._last_wander=now
        if p.state == 'falling':
            p.foot_offset = self._current_foot_offset()
            landing_speed = max(0.0, p.vy + p.gravity * dt)
            landed = p.step(dt, self._platforms)
            if landed is not None:
                self._flight_com_reference = None
                self._set_motion(self._stand_animation())
                self._walking_target = None
                self._walking_platform = None
                self._seat_until = None
                self._last_wander = now
                self._landed_at = now
                if self._live is not None and self.settings['ragdoll_landing_enabled']:
                    self._ragdoll_settle_until = now + (self.settings['ragdoll_landing_duration_ms'] + self.settings['ragdoll_bone_blend_ms'])/1000.0
                    self._ragdoll_pending_impact = landing_speed
            self._position_sprite()
        elif p.state == 'walking':
            platform = self._walking_platform
            if platform is None or self._walking_target is None:
                p.state = 'standing'
            else:
                old_x = p.x
                reached_edge = p.walk(self._walking_target, dt,
                                      self.settings['pet_walk_speed'], platform)
                self._walk_distance += abs(p.x-old_x)
                self._position_sprite()
                if reached_edge:
                    self._choose_walk_action(now, at_edge=True)
                elif (self._walk_distance >= self._walk_next_distance
                      or now >= self._walk_next_time):
                    self._choose_walk_action(now)
        elif p.state == 'seated' and self.settings['autonomous_walk']:
            if self._seat_until is not None:
                if now >= self._seat_until:
                    self._seat_until = None
                    p.state = 'standing'
                    self._last_wander = now
                    self._set_motion(self._stand_animation())
            elif (now-self._last_wander)*1000 >= self.settings['pet_wander_interval_ms']:
                ledge = p.platform or next((edge for edge in self._platforms if edge.kind=='news'),None)
                if ledge:
                    p.foot_offset = self._current_foot_offset()
                    self._start_glide(p.x,ledge.y-p.foot_offset,ledge,now)
                self._last_wander = now
        elif p.state == 'standing' and self.settings['autonomous_walk']:
            if (now-self._last_wander)*1000 >= self.settings['pet_wander_interval_ms']:
                self._last_wander = now
                self._start_walking(p.platform, now)
        if self._return_at is not None:
            if now >= self._return_at:
                self._return_at = None
                self._action_return = None
                self._set_motion(self._base_animation if p.state=='seated' else self._stand_animation())
        elif p.state in ('walking','gliding'):
            self._set_motion(self.settings['walking_animation'])
        elif p.state == 'standing':
            self._set_motion(self._stand_animation())
        elif p.state == 'seated':
            self._set_motion(self.settings['sit_animation'])
        elif p.state == 'falling':
            self._set_motion(self._stand_animation())
        elif p.state == 'dragging':
            self._set_motion(self._stand_animation())
        # Pointer updates are event-driven, but physics is continuous. Decay
        # stale input EVERY timer tick even when the mouse remains held still.
        if p.state == 'dragging' and self._drag_motion is not None:
            self._ragdoll_acceleration = self._drag_motion.tick(now)
        elif p.state != 'dragging':
            self._ragdoll_acceleration = (0., 0.)
        # A transient worker exception must not permanently disable the
        # desktop pet. Limit restarts to avoid an infinite crash loop.
        if (self._live is not None and self._live.degraded
                and self._ragdoll_restart_count < 2
                and now - self._ragdoll_last_restart > 5.0):
            self._ragdoll_restart_count += 1
            self._ragdoll_last_restart = now
            self._live.stop()
            model_root = self._news_dir / 'effects' / 'spinedisplay'
            self._live = LiveRagdoll(model_root, self.settings['model'], self.settings)
            self._live.warm()
        # Physics rendering runs separately: never block this 60 Hz Qt timer.
        if self._live is not None:
            active = p.state in ('dragging','falling')
            settling = (not active and now < self._ragdoll_settle_until
                        and self.settings['ragdoll_landing_enabled'])
            if (active or settling) and not self._live.degraded:
                self._ragdoll_fade_started = None
                accel = (self._ragdoll_acceleration if p.state == 'dragging'
                         else (0., self.settings['pet_gravity']) if active else (0., 0.))
                impact = self._ragdoll_pending_impact if settling else 0.
                self._ragdoll_pending_impact = 0.0
                self._live.submit(active, accel, settling=settling, impact=impact,
                                  mirrored=bool(self.settings['flip_horizontal']),
                                  target_animation=self._animation,
                                  grab_bone=self._grab_bone if p.state == 'dragging' else None,
                                  grab_role=self._grab_role,
                                  grab_held=p.state == 'dragging' and bool(self._grab_bone),
                                  grab_local=self._grab_local, scene_scale=self._scene_scale)
                newest = self._live.fetch()
                # Do NOT hide the last completed physical pose when the GPU
                # needs >180ms to initialize or briefly misses a frame. The
                # next valid frame replaces it; the pointer remains responsive.
                if newest is not None:
                    data, (px,py,w,h), premul, live_pin, live_com = newest
                    fmt = (QImage.Format_RGBA8888_Premultiplied if premul
                           else QImage.Format_RGBA8888)
                    frame = QImage(data,w,h,fmt).copy()
                    if not frame.isNull():
                        if (p.state == 'dragging' and self._grab_bone is not None
                                and live_pin is not None and self._last_mouse_world is not None):
                            # Correct world-space point constraint: do not
                            # switch the sprite's raster pivot to the held bone.
                            # Re-evaluate the *current deformed pin* each frame
                            # to keep a grabbed hand/foot fixed to the cursor.
                            px_model, py_model = live_pin
                            scale = self._scene_scale
                            flip = bool(self.settings['flip_horizontal'])
                            self._grab_shift = ((px_model if flip else -px_model)*scale,
                                                -py_model*scale)
                            self._grab_pivot_active = True
                            self._physics.drag_to(
                                self._last_mouse_world[0]+self._grab_shift[0],
                                self._last_mouse_world[1]+self._grab_shift[1])
                            self._position_sprite()
                        if live_com is not None:
                            self._live_com = ((-live_com[0] if self.settings['flip_horizontal'] else live_com[0])*self._scene_scale,
                                              live_com[1]*self._scene_scale)
                            if p.state == 'dragging':
                                mouse = self._last_mouse_world or (p.x,p.y)
                                self._com_history.append((now,p.x+self._live_com[0]-mouse[0],p.y+self._live_com[1]-mouse[1]))
                                self._com_history = self._com_history[-8:]
                        self._live_frame = (frame,px,py)
                        self._live_show = True
                        self._live_last_update = now
                        # The silhouette mask of a baked frame would clip limbs.
                        if not self.mask().isNull():
                            self.clearMask()
                        self.update()
            else:
                self._ragdoll_pending_impact = 0.0
                if not self._live.degraded:
                    self._live.submit(False)
                if self._live_show and self._live_frame is not None:
                    # Preserve the last *physical* frame. Its opacity fades
                    # over the baked sprite rather than abruptly changing pose.
                    if self._ragdoll_fade_started is None:
                        self._ragdoll_fade_started = now
                    elapsed = (now - self._ragdoll_fade_started) * 1000.0
                    if elapsed >= self.settings['ragdoll_blend_out_ms']:
                        self._live_show = False
                        self._live_frame = None
                        self._ragdoll_fade_started = None
                        self._apply_silhouette_mask()
                    self.update()
        # Base player handles animation time, sprite bank and painting only.
        # Prevent its return timer from overriding physical states.
        saved_return = self._return_at
        self._return_at = None
        super()._tick()
        self._return_at = saved_return
        # Restore preset orientation outside Move; walking has its own facing.
        if p.state != 'walking':
            self._apply_facing_flip(self._walk_default_flip)
        # Initial and later seated states use separate visual offsets; collisions are unchanged.
        # Refresh the overlay geometry when entering or leaving Sit.
        self._position_sprite()

    def force_pet_sit(self):
        """Debug action: settle the pet on a valid horizontal platform and Sit.

        This intentionally uses the *after-movement* seat offset, not the
        homepage's initial Spawn offset.  The physics platform stays unchanged.
        """
        if not self._pet_ready or self._physics is None or not self.settings.get('_has_sit',True):
            return False
        p = self._physics
        if p.state == 'dragging':
            # Do not fight an active mouse grab.
            return False
        self._platforms = self._collect_platforms()
        current = p.platform
        if current not in self._platforms:
            beneath = [ledge for ledge in self._platforms
                       if ledge.left + 12 <= p.x <= ledge.right - 12
                       and ledge.y >= p.feet - 1]
            current = min(beneath, key=lambda ledge: ledge.y) if beneath else None
        if current is None:
            candidates = [ledge for ledge in self._platforms
                          if ledge.left + 12 <= p.x <= ledge.right - 12]
            if not candidates:
                return False
            current = min(candidates, key=lambda ledge: abs(ledge.y-p.feet))
        self._has_left_initial_seat = True
        p.foot_offset = self._current_foot_offset()
        p.x = min(current.right-12, max(current.left+12, p.x))
        p.y = current.y - p.foot_offset
        p.vx = p.vy = 0.0
        p.platform = current
        p.state = 'seated'
        self._walking_target = None
        self._walking_platform = None
        self._glide = None
        self._seat_until = time.monotonic() + self.settings['pet_sit_duration_ms'] / 1000.0
        self._last_wander = time.monotonic()
        self._return_at = None
        self._action_return = None
        self._live_show = False
        self._live_frame = None
        self._ragdoll_fade_started = None
        self._ragdoll_settle_until = 0.0
        self._ragdoll_pending_impact = 0.0
        self._set_motion(self.settings['sit_animation'])
        self._apply_facing_flip(self._walk_default_flip)
        self._position_sprite()
        self.update()
        return True

    def _begin_interact(self):
        if not self.settings.get('_has_click',True):
            return
        name = self.settings['click_animation']
        if not self._bank or not self._bank.is_ready(name):
            return
        self._set_motion(name)
        duration = self._bank.durations.get(name, 1.)
        self._return_at = time.monotonic()+duration/max(.1,self.settings['animation_speed'])

    def _event_world(self, event):
        # Same parent coordinates on every frame, even when the overlay moves.
        pos = event.globalPosition().toPoint()
        return self.parentWidget().mapFromGlobal(pos)

    def mousePressEvent(self, event):
        if not self._pet_ready or not self.settings['allow_drag']:
            return SpineNewsOverlay.mousePressEvent(self,event)
        if event.button()!=Qt.LeftButton:
            event.ignore(); return
        local = event.position().toPoint()
        if not self._model_hit_local(local):
            event.ignore(); return
        now=time.monotonic()
        world=self._event_world(event)
        self._drag_start=(world.x(), world.y(), now)
        self._drag_start_local=(local.x(), local.y())
        self._grab_shift=(self._physics.x-world.x(), self._physics.y-world.y())
        self._grab_bone = None
        self._grab_role = 'body'
        self._grab_pivot_offset = (0.0, 0.0)
        self._grab_pending_shift = None
        self._grab_pivot_active = False
        self._last_mouse_world = (world.x(), world.y())
        self._mouse_samples=[(now, world.x(), world.y())]
        self.setCursor(Qt.ClosedHandCursor)
        event.accept()

    def mouseMoveEvent(self, event):
        if not self._pet_ready:
            return SpineNewsOverlay.mouseMoveEvent(self,event)
        if self._drag_start is not None and (event.buttons() & Qt.LeftButton):
            world=self._event_world(event)
            self._last_mouse_world = (world.x(), world.y())
            dx=world.x()-self._drag_start[0]
            dy=world.y()-self._drag_start[1]
            threshold=self.settings['pet_drag_threshold_px']
            if self._physics.state=='dragging' or dx*dx+dy*dy>=threshold*threshold:
                if self._physics.state!='dragging':
                    self._has_left_initial_seat = True
                    self._physics.pick_up()
                    self._flight_com_reference = None
                    self._live_com = None
                    self._com_history.clear()
                    self._walking_target = None
                    self._walking_platform = None
                    self._seat_until = None
                    self._ragdoll_settle_until = 0.0
                    self._ragdoll_fade_started = None
                    self._ragdoll_pending_impact = 0.0
                    self._grab_last_velocity = (0.0,0.0)
                    self._grab_last_time = time.monotonic()
                    # Choose the closest prewarmed Spine joint to the actual
                    # mouse press. A foot/hand is a real mouse-joint anchor;
                    # misses continue to use the calibrated body pivot.
                    if self._live is not None:
                        cx = self._drag_start_local[0] - self._anchor[0]
                        cy = self._drag_start_local[1] - self._anchor[1]
                        bone, role, offset, local = choose_grab_local(
                            self._live.grab_landmarks(self._animation), (cx,cy),
                            self._scene_scale, bool(self.settings['flip_horizontal']),
                            radius=self.settings.get('ragdoll_grab_radius_px',32.))
                        self._grab_bone, self._grab_role = bone, role
                        self._grab_local = local
                        self._grab_pivot_offset = offset
                        if bone is not None:
                            # Wait for the *first valid live frame* before
                            # moving the sprite's pivot to this joint. Moving
                            # the baked image first would create a visible pop.
                            self._grab_pending_shift = (offset[0]-cx, offset[1]-cy)
                    self._live_show = False
                    self._live_frame = None
                    self._drag_motion = DragMotion(
                        sensitivity=self.settings['ragdoll_motion_sensitivity'],
                        decay_ms=self.settings['ragdoll_drag_decay_ms'],
                        throw_window_ms=self.settings['pet_throw_window_ms'],
                        throw_idle_ms=self.settings['pet_throw_idle_ms'],
                        throw_min_speed=self.settings['pet_throw_min_speed'],
                        deadzone_px=self.settings['ragdoll_drag_deadzone_px'])
                    # Use the original press coordinate for the first segment.
                    self._drag_motion.reset(self._drag_start[2],
                        self._drag_start[0], self._drag_start[1])
                self._physics.drag_to(world.x()+self._grab_shift[0],
                                      world.y()+self._grab_shift[1])
                self._position_sprite()
                now=time.monotonic()
                if self._drag_motion is not None:
                    self._drag_motion.push(now, world.x(), world.y())
                    self._ragdoll_acceleration = self._drag_motion.tick(now)
                # Start physics on the very first drag event, not at the next
                # frame-timer callback. Qt painting still uses async results.
                if self._live is not None and not self._live.degraded:
                    self._live.submit(True, self._ragdoll_acceleration,
                                      mirrored=bool(self.settings['flip_horizontal']),
                                      grab_bone=self._grab_bone,
                                      grab_role=self._grab_role,
                                      grab_held=bool(self._grab_bone), grab_local=self._grab_local, scene_scale=self._scene_scale)
                self.update()
            event.accept(); return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if not self._pet_ready or not self.settings['allow_drag']:
            return SpineNewsOverlay.mouseReleaseEvent(self,event)
        if event.button()!=Qt.LeftButton or self._drag_start is None:
            event.ignore();return
        if self._physics.state=='dragging':
            now = time.monotonic()
            world = self._event_world(event)
            vx,vy = (self._drag_motion.release(now,world.x(),world.y())
                     if self._drag_motion is not None else (0.,0.))
            # The physics/world anchor is ALWAYS the torso reference point.
            # No release-time pivot compensation: the previous implementation
            # subtracted an offset twice, causing a release teleport.
            self._flight_com_reference = self._live_com
            # Estimate the actual system COM release velocity from rendered
            # frames, including the tangential swing around the mouse joint.
            if len(self._com_history)>=2 and now-self._com_history[-1][0] < .12:
                t0,x0,y0=self._com_history[-2]; t1,x1,y1=self._com_history[-1]
                if .004 < t1-t0 < .15:
                    vx += (x1-x0)/(t1-t0)
                    vy += (y1-y0)/(t1-t0)
            self._physics.release(vx,vy)
            self._grab_bone = None
            self._grab_role = 'body'
            self._grab_pivot_offset = (0., 0.)
            self._grab_pending_shift = None
            self._grab_pivot_active = False
            self._ragdoll_acceleration = (0.,0.)
            self._drag_motion = None
            self._platforms=self._collect_platforms()
        else:
            self._begin_interact()
        self._drag_start=None
        self._mouse_samples=[]
        self._drag_motion = None
        self.setCursor(Qt.OpenHandCursor)
        event.accept()

    def trigger_interact(self):
        if not self._pet_ready:
            return SpineNewsOverlay.trigger_interact(self)
        self._begin_interact()
        return True

    def eventFilter(self, obj, event):
        # Fallback for native Qt window masks that route a character click to
        # the banner instead of the transparent overlay.
        if obj is self.news_widget and self._pet_ready and self.settings['allow_drag']:
            kind=event.type()
            if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                local=self.mapFromGlobal(event.globalPosition().toPoint())
                if self._model_hit_local(local):
                    now=time.monotonic()
                    world=self.parentWidget().mapFromGlobal(event.globalPosition().toPoint())
                    self._drag_start=(world.x(),world.y(),now)
                    self._drag_start_local=(local.x(),local.y())
                    self._grab_shift=(self._physics.x-world.x(),self._physics.y-world.y())
                    self._grab_bone = None
                    self._grab_role = 'body'
                    self._grab_pivot_offset = (0., 0.)
                    self._grab_pending_shift = None
                    self._grab_pivot_active = False
                    self._last_mouse_world = (world.x(),world.y())
                    self._mouse_samples=[(now,world.x(),world.y())]
                    self._news_forwarding=True
                    return True
            elif kind == QEvent.MouseMove and self._news_forwarding:
                self.mouseMoveEvent(event)
                return True
            elif kind == QEvent.MouseButtonRelease and self._news_forwarding:
                self.mouseReleaseEvent(event)
                self._news_forwarding=False
                return True
        if obj in (self.news_widget,self.parentWidget()) and event.type() in (
                QEvent.Resize,QEvent.Move,QEvent.Show):
            QTimer.singleShot(0,self.reposition)
        return QWidget.eventFilter(self,obj,event)

    def paintEvent(self, event):
        if self._live_show and self._live_frame is not None:
            # In the recovery phase, draw the baked animation beneath the
            # last physical frame, then smoothly lower its alpha to zero.
            fading = self._ragdoll_fade_started is not None
            opacity = 1.0
            if fading:
                duration = max(1., float(self.settings['ragdoll_blend_out_ms'])) / 1000.
                t = min(1., max(0., (time.monotonic()-self._ragdoll_fade_started)/duration))
                opacity = 1. - t*t*(3.-2.*t)
                super().paintEvent(event)
            if opacity > 0.:
                image, x0, y0 = self._live_frame
                s = self._scene_scale
                ax,ay = self._anchor
                painter = QPainter(self)
                painter.setOpacity(opacity)
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
                painter.setRenderHint(QPainter.Antialiasing, True)
                if self.settings['flip_horizontal']:
                    painter.translate(2*ax,0)
                    painter.scale(-1,1)
                painter.drawImage(QRectF(ax+(x0-SPRITE_PIVOT[0])*s,
                    ay+(y0-SPRITE_PIVOT[1])*s,image.width()*s,image.height()*s),image)
                painter.end()
            return
        super().paintEvent(event)

    def closeEvent(self,event):
        if self._live is not None:
            self._live.stop()
        super().closeEvent(event)
