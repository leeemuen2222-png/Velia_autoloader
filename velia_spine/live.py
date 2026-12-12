"""V51: asynchronous, GPU-skinned live Spine ragdoll.

The GL context and all GL resources are confined to this worker thread.
The main thread only consumes immutable RGBA byte arrays. No permanent
slow-frame cutoff: high frame cost never switches off an otherwise valid rig.
"""
from __future__ import annotations
import math
import threading
import time
import traceback
import logging
import sys
from pathlib import Path


class LiveRagdoll:
    def __init__(self, root, model_name, settings):
        self.root = Path(root)
        self.name = model_name
        self.settings = dict(settings)
        self._stop = threading.Event()
        self._warm_requested = False
        self.error = None
        self.degraded = False
        self.degrade_reason = None
        self._lock = threading.Lock()
        self._state = None
        self._target_animation = None
        self._landmarks = {}
        self._root_angle = 0.0
        self._pending_impact = 0.0
        self._mode_epoch = 0
        self._latest = None
        self._sequence = 0
        self._shown = -1
        self.backend = 'starting'
        self.backend_reason = None
        self._prewarm_completed = False
        self._thread = threading.Thread(target=self._run, name='velia-gpu-ragdoll', daemon=True)
        self._thread.start()

    def warm(self):
        """Request one-time GPU/atlas/rig initialization in the existing worker.

        No OpenGL work or blocking wait occurs on the Qt GUI thread.
        """
        with self._lock:
            if not self._prewarm_completed:
                self._warm_requested = True

    def grab_landmarks(self, animation):
        with self._lock:
            points = self._landmarks.get(animation) or self._landmarks.get(self.settings.get('ragdoll_base_animation')) or next(iter(self._landmarks.values()), [])
            return list(points)

    def grab_angle(self):
        with self._lock:
            return self._root_angle

    def submit(self, active, acceleration=(0,0), *, settling=False, impact=0.0,
               mirrored=False, target_animation=None, grab_bone=None, grab_role='body',
               grab_held=False, grab_local=None, scene_scale=1.0):
        with self._lock:
            new_state = (bool(active), tuple(acceleration), bool(settling), bool(mirrored),
                         grab_bone, grab_role, bool(grab_held), grab_local, float(scene_scale))
            old_mode = ((self._state[0], self._state[2], self._state[4])
                        if self._state is not None else (False, False, None))
            new_mode = (new_state[0], new_state[2], new_state[4])
            if old_mode != new_mode:
                self._mode_epoch += 1
                self._latest = None
            self._state = new_state
            self._target_animation = target_animation
            if impact > 0:
                self._pending_impact = max(float(impact), self._pending_impact)
            self._sequence += 1

    def fetch(self):
        with self._lock:
            if self._latest is None or self._latest[0] == self._shown:
                return None
            serial, data, rect, premul, pin_offset, com_offset = self._latest
            self._shown = serial
            return data, rect, premul, pin_offset, com_offset

    def stop(self):
        self._stop.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)

    def _run(self):
        renderer = None
        gpu = None
        rig = None
        last = time.monotonic()
        active_since = None
        accumulator = 0.0
        settled_since = None
        failed_logged = False
        logger = logging.getLogger('velia_spine.ragdoll')
        if not logger.handlers:
            logger.setLevel(logging.INFO)
            formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
            try:
                location = self.root.parents[2] / 'logs' / 'velia_ragdoll.log'
                location.parent.mkdir(parents=True, exist_ok=True)
                handler = logging.FileHandler(location, encoding='utf-8')
                handler.setFormatter(formatter)
                logger.addHandler(handler)
            except (OSError, IndexError):
                pass
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        logger.info('V54 live ragdoll thread started; requested backend=%s',
                    self.settings.get('ragdoll_renderer', 'gpu'))
        backend = 'gpu'
        empty_frames = 0
        try:
            while not self._stop.is_set():
                with self._lock:
                    state = self._state
                    impact = self._pending_impact
                    self._pending_impact = 0.0
                    epoch = self._mode_epoch
                    target_animation = self._target_animation
                    warm = self._warm_requested
                idle = state is None or not (state[0] or state[2])
                # Preinitialize the renderer, GPU context, model and physics rig
                # while the character is sitting in the home screen. Previously
                # these costly allocations happened on the very first grab.
                prewarming = idle and warm and renderer is None
                if idle and not prewarming:
                    active_since = None
                    settled_since = None
                    accumulator = 0.0
                    if rig is not None:
                        rig.reset()
                    last = time.monotonic()
                    self._stop.wait(.016)
                    continue
                if prewarming:
                    state = (False, (0.0, 0.0), False,
                             bool(self.settings.get('flip_horizontal', False)),
                             None, 'body', False, None, 1.0)
                if renderer is None:
                    from .frames import SpineSpriteRenderer
                    from .physics import BoneSpringRig
                    renderer = SpineSpriteRenderer(self.root, self.name,
                        dict(self.settings, disk_frame_cache=False, antialias_samples=1))
                    renderer.load()
                    original_seat_index = renderer.seat_index
                    rig = BoneSpringRig(renderer.model.bones,
                        strength=self.settings.get('ragdoll_strength', .8),
                        spring=self.settings.get('ragdoll_spring', 17.),
                        damping=self.settings.get('ragdoll_damping', 7.),
                        max_degrees=self.settings.get('ragdoll_max_angle', 52.),
                        gravity_pull=self.settings.get('ragdoll_gravity_pull', 1.0),
                        limb_swing_degrees=self.settings.get('ragdoll_limb_swing_degrees', 90.0),
                        joint_mass_scale=self.settings.get('ragdoll_joint_mass_scale', 1.0),
                        contact_restitution=self.settings.get('ragdoll_contact_restitution', .14),
                        contact_friction=self.settings.get('ragdoll_contact_friction', .65),
                        body_drag_gain=self.settings.get('ragdoll_body_drag_gain', .38),
                        grabbed_limb_limit_degrees=self.settings.get('ragdoll_grabbed_limb_limit_degrees', 165.),
                        free_limb_limit_degrees=self.settings.get('ragdoll_free_limb_limit_degrees', 105.),
                        grabbed_joint_compliance=self.settings.get('ragdoll_grabbed_joint_compliance', .55),
                        vector_gravity_gain=self.settings.get('ragdoll_vector_gravity_gain', 1.),
                        vector_mouse_gain=self.settings.get('ragdoll_vector_mouse_gain', 1.),
                        vector_root_damping=self.settings.get('ragdoll_vector_root_damping', 2.8),
                        vector_solver=self.settings.get('ragdoll_vector_solver', True),
                        vector_constraint_iterations=self.settings.get('ragdoll_vector_constraint_iterations', 7),
                        vector_velocity_damping=self.settings.get('ragdoll_vector_velocity_damping', 4.),
                        bone_roles=renderer.bone_roles, model_unit_factor=1.5/renderer.unit_scale,
                        seat_index=renderer.seat_index)
                    from .grab import landmarks_from_pose
                    landmarks = {}
                    for candidate in dict.fromkeys(renderer.settings[k] for k in
                            ('animation','sit_animation','standing_animation','walking_animation','click_animation','ragdoll_base_animation')):
                        mats = renderer.model.frame(candidate, 0., gpu=True)[0]
                        landmarks[candidate] = landmarks_from_pose(
                            rig.bones, mats, renderer.seat_index, unit_scale=renderer.unit_scale)
                    with self._lock:
                        self._landmarks = landmarks
                    logger.info('V63 coupled articulated solver=%s; constraint passes=%s; model bones=%s',
                                rig.vector_solver_enabled,
                                self.settings.get('ragdoll_vector_constraint_iterations', 7),
                                len(renderer.model.bones))
                    backend = self.settings.get('ragdoll_renderer', 'gpu')
                    if backend == 'gpu':
                        try:
                            from .gpu import GPUSpineSkinner
                            gpu = GPUSpineSkinner(renderer)
                            self.backend = 'gpu'
                            logger.info('GPU Spine skinner initialized')
                        except Exception as exc:
                            self.backend_reason = f'{type(exc).__name__}: {exc}'
                            logger.exception('GPU initialization failed; switching to asynchronous CPU ragdoll')
                            gpu = None
                            backend = 'cpu'
                    if backend == 'cpu':
                        self.backend = 'cpu'
                        logger.info('Live ragdoll rendering on CPU worker thread (1x)')
                    # Loading/initializing the actual GPU skinner is the
                    # important part of warmup, not simply waking a thread.
                    # Do not publish a fake physical frame to the UI.
                    if prewarming:
                        # Prime not only GL context and shaders but the first
                        # draw call: lazy VAO/vertex buffers and GPU readback
                        # otherwise still stall the first physical frame.
                        if gpu is not None:
                            try:
                                anim = renderer.settings['ragdoll_base_animation']
                                if anim not in renderer.available:
                                    anim = renderer.available[0]
                                warm_pixels = gpu.render(anim, 0.0, rig)
                                if not warm_pixels.any():
                                    raise RuntimeError('Prewarm draw returned empty pixels')
                                logger.info('GPU ragdoll first draw primed successfully')
                            except Exception as exc:
                                self.backend_reason = f'{type(exc).__name__}: {exc}'
                                logger.exception('GPU warm draw failed; switching to CPU fallback')
                                try:
                                    gpu.shutdown()
                                except Exception:
                                    pass
                                gpu = None
                                backend = 'cpu'
                                self.backend = 'cpu'
                        with self._lock:
                            self._prewarm_completed = True
                            self._warm_requested = False
                        logger.info('Ragdoll renderer prewarm completed; backend=%s', self.backend)
                        last = time.monotonic()
                        continue
                now = time.monotonic()
                if active_since is None:
                    active_since = now
                if state[2]:
                    if settled_since is None:
                        settled_since = now
                else:
                    settled_since = None
                dt = min(.16, max(.001, now-last))
                last = now
                anim = renderer.settings['ragdoll_base_animation']
                if anim not in renderer.available:
                    anim = renderer.settings['standing_animation']
                if anim not in renderer.available:
                    anim = renderer.available[0]
                duration = max(.1, float(renderer.model.animations[anim].get('duration',1.) or 1.))
                pose_time = (now-active_since) % duration
                base = renderer.model.frame(anim,pose_time,gpu=True)[0]
                if state[6] and state[4] in rig.ids:
                    rig.set_grab(state[4], state[5], held=True, local_point=state[7])
                    # Keep the baked-frame torso pivot fixed. The mouse joint is a
                    # *separate* point constraint, not a new camera origin.
                    renderer.seat_index = original_seat_index
                else:
                    if rig.grab_held:
                        rig.release_grab()
                    renderer.seat_index = original_seat_index
                if impact and state[2]:
                    rig.landing_impulse(impact,
                        strength=self.settings.get('ragdoll_landing_impact',0.55),
                        base_matrices=base, screen_units=renderer.unit_scale*state[8])
                # Fixed-timestep angular dynamics, independent of GPU render
                # throughput. Bound catch-up to prevent a spiral of death.
                hz = max(60, min(240, int(self.settings.get('ragdoll_physics_hz', 120))))
                quantum = 1.0 / hz
                accumulator = min(accumulator + dt, quantum*12)
                while accumulator >= quantum:
                    rig.advance(quantum, acceleration=state[1],
                                suspended=state[0], base_matrices=base,
                                mirrored=state[3],
                                gravity=self.settings.get('pet_gravity', 1650.),
                                torque_response=self.settings.get('ragdoll_torque_response',1.0),
                                freefall=state[0] and not state[6] and abs(state[1][1] - self.settings.get('pet_gravity', 1650.)) < 1e-5,
                                screen_units=renderer.unit_scale*state[8])
                    accumulator -= quantum
                with self._lock:
                    self._root_angle = rig.root_angle
                # Joint-space blend-out, rather than alpha blending two images.
                # The target pose is the normal animation's *bone matrices*.
                # It is used by the same GPU mesh skinning pass.
                pose_override = None
                if settled_since is not None:
                    transition_s = max(.1, float(self.settings.get('ragdoll_bone_blend_ms',300)) / 1000.)
                    blend_delay = max(.1, float(self.settings.get('ragdoll_landing_duration_ms',550))/1000.)
                    blend = min(1., max(0., (now-settled_since-blend_delay)/transition_s))
                    if target_animation in renderer.available and target_animation != anim:
                        target_duration = max(.1, float(renderer.model.animations[target_animation].get('duration',1.) or 1.))
                        target_mats = renderer.model.frame(target_animation, (now-settled_since)%target_duration, gpu=True)[0]
                        pose_override = _mix_affines(base, target_mats, blend)
                    # Pose offsets are smoothly reduced as the target pose takes over.
                    if blend > 0:
                        rig.settle_blend(1.0-math.exp(-5.0*dt/transition_s) if blend<1.0 else 1.0)
                render_start = time.monotonic()
                payload = None
                if gpu is not None:
                    try:
                        render_anim = (target_animation if settled_since is not None and blend >= .98 and target_animation in renderer.available else anim)
                        render_t = ((now-settled_since) if settled_since is not None and render_anim == target_animation else pose_time)
                        rgba = gpu.render(render_anim, render_t, rig, pose_override=pose_override)
                        import numpy as np
                        if (rgba.ndim != 3 or rgba.shape[2] != 4 or
                                rgba.dtype != np.uint8):
                            raise RuntimeError('GPU returned invalid RGBA buffer')
                        alpha = rgba[:, :, 3]
                        ys, xs = np.nonzero(alpha)
                        if len(xs):
                            empty_frames = 0
                            x0,y0 = max(0,int(xs.min())-4), max(0,int(ys.min())-4)
                            x1,y1 = min(rgba.shape[1],int(xs.max())+5), min(rgba.shape[0],int(ys.max())+5)
                            chunk = np.ascontiguousarray(rgba[y0:y1,x0:x1])
                            origin_x, origin_y = gpu.current_origin
                            x0_display = x0 - int(origin_x - 320.)
                            y0_display = y0 - int(origin_y - 370.)
                            payload = (chunk.tobytes(), (x0_display,y0_display,
                                       chunk.shape[1],chunk.shape[0]), True)
                        else:
                            empty_frames += 1
                            if empty_frames >= 2:
                                raise RuntimeError('GPU produced 2 consecutive fully transparent frames')
                    except Exception as exc:
                        self.backend_reason = f'{type(exc).__name__}: {exc}'
                        logger.exception('GPU frame failed; switching to asynchronous CPU ragdoll')
                        try:
                            gpu.shutdown()
                        except Exception:
                            pass
                        gpu = None
                        backend = 'cpu'
                        self.backend = 'cpu'
                if gpu is None:
                    image = renderer.render_dynamic(anim, pose_time, rig, antialias=1, pose_override=pose_override)
                    bbox = image.getbbox()
                    if bbox:
                        x0,y0,x1,y1 = bbox
                        x0=max(0,x0-4);y0=max(0,y0-4)
                        x1=min(image.width,x1+4);y1=min(image.height,y1+4)
                        cropped=image.crop((x0,y0,x1,y1))
                        origin_x,origin_y=renderer.dynamic_origin
                        payload=(cropped.tobytes(),(x0-int(origin_x-320.),y0-int(origin_y-370.),cropped.width,cropped.height),False)
                    elif not failed_logged:
                        logger.error('CPU renderer returned fully transparent frame; check model atlas')
                        failed_logged = True
                if payload:
                    # Publish the actual deformed mouse-joint location in
                    # sprite pixels, in the SAME frame as the image. The UI
                    # uses it to place the image so the selected hand/foot
                    # stays exactly under the pointer as the body rotates.
                    pin_offset = com_offset = None
                    deform = rig.modified_matrices(pose_override if pose_override is not None else base)
                    pivot = deform[original_seat_index][4:6] if original_seat_index is not None else (0.,0.)
                    if rig.grab_held and rig.grab_bone in rig.ids:
                        point = rig.pin_point(deform)
                        pin_offset = ((point.x-pivot[0])*renderer.unit_scale,
                                      -(point.y-pivot[1])*renderer.unit_scale)
                    if rig.articulated is not None:
                        point = rig.articulated.com(deform)
                        com_offset = ((point.x-pivot[0])*renderer.unit_scale,
                                      -(point.y-pivot[1])*renderer.unit_scale)
                    with self._lock:
                        if self._mode_epoch == epoch and not self._stop.is_set():
                            self._sequence += 1
                            self._latest=(self._sequence,*payload,pin_offset,com_offset)
                # GPU setup and occasional slow frames do not disable ragdoll.
                # Frames are throttled; the Qt timer never waits on this thread.
                fps = max(12,min(60,int(self.settings.get('ragdoll_render_fps',30))))
                if gpu is None:
                    fps = min(fps, 24)  # keep CPU fallback bounded
                remaining = 1./fps-(time.monotonic()-now)
                if remaining > 0:
                    self._stop.wait(remaining)
        except Exception as exc:
            self.error=f'{type(exc).__name__}: {exc}'
            self.degraded=True
            self.degrade_reason=self.error
            self.backend='failed'
            logger.exception('Both GPU and CPU Ragdoll paths failed')
        finally:
            if gpu is not None:
                try: gpu.shutdown()
                except Exception: pass
            if renderer is not None:
                renderer.shutdown()


def _mix_affines(first, second, t):
    """Interpolate world bone matrices using shortest-angle rotation.

    Preserve each transform's local 2x2 scale/shear/reflection, then blend
    it in the interpolated rotation frame. Avoid the zero-length bone caused
    by raw matrix interpolation across +/-180 degree angles.
    """
    import math
    t = max(0., min(1., float(t)))
    if t <= 0. or len(first) != len(second):
        return first
    if t >= 1.:
        return second
    result=[]
    for a,b in zip(first,second):
        aa=math.atan2(a[2],a[0]); ab=math.atan2(b[2],b[0])
        change=(ab-aa+math.pi)%(2.*math.pi)-math.pi
        angle=aa+t*change
        c,s=math.cos(angle),math.sin(angle)
        def local(m,ref):
            ca,sa=math.cos(ref),math.sin(ref)
            # Rotation inverse times native matrix [[a,b],[c,d]].
            return (ca*m[0]+sa*m[2],ca*m[1]+sa*m[3],
                    -sa*m[0]+ca*m[2],-sa*m[1]+ca*m[3])
        la=local(a,aa); lb=local(b,ab)
        u,v,w,z=((1-t)*x+t*y for x,y in zip(la,lb))
        result.append((c*u-s*w,c*v-s*z,s*u+c*w,s*v+c*z,
                       (1-t)*a[4]+t*b[4],(1-t)*a[5]+t*b[5]))
    return result
