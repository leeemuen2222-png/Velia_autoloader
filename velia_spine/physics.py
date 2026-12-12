"""Pure-Python, deterministic horizontal-platform motion for a Velia pet.

The engine moves the pre-rendered Spine sprite in UI coordinates; it never
modifies a bone, its atlas, or the rasterized images. Positive Y is down.
"""
from dataclasses import dataclass
import math
from .vector_dynamics import (Vec2, ZERO, NodeVectorState, screen_force,
                              weighted_com, bone_tip, bone_origin,
                              constrained_joint_torque, VectorChainEngine)


@dataclass(frozen=True)
class Platform:
    left: float
    right: float
    y: float
    kind: str = 'module'


class PetPhysics:
    def __init__(self, x, y, *, gravity=1650.0, max_fall=1550.0,
                 air_drag=0.10, foot_offset=110.0):
        self.x, self.y = float(x), float(y)  # Sprite anchor in parent coordinates
        self.vx, self.vy = 0.0, 0.0
        self.gravity = float(gravity)
        self.max_fall = float(max_fall)
        self.air_drag = float(air_drag)
        self.foot_offset = float(foot_offset)
        self.platform = None
        self.state = 'seated'

    @property
    def feet(self):
        return self.y + self.foot_offset

    def release(self, vx, vy):
        self.vx = max(-1100.0, min(1100.0, float(vx)))
        self.vy = max(-1000.0, min(1000.0, float(vy)))
        self.state = 'falling'
        self.platform = None

    def pick_up(self):
        self.state = 'dragging'
        self.platform = None
        self.vx = self.vy = 0.0

    def drag_to(self, x, y):
        if self.state == 'dragging':
            self.x, self.y = float(x), float(y)

    def step(self, dt, platforms):
        if self.state != 'falling':
            return None
        dt = max(0.0, min(float(dt), 0.033))  # prevent big jumps on slow GUI frames
        previous_feet = self.feet
        self.vy = min(self.max_fall, self.vy + self.gravity * dt)
        self.vx *= math.exp(-self.air_drag * dt)
        self.x += self.vx * dt
        self.y += self.vy * dt
        if self.vy < 0:
            return None
        candidates = [p for p in platforms if
                      p.left + 12 <= self.x <= p.right - 12 and
                      previous_feet <= p.y + 1 and self.feet >= p.y]
        if candidates:
            landed = min(candidates, key=lambda p: p.y)
            self.y = landed.y - self.foot_offset
            self.vx = self.vy = 0.0
            self.platform = landed
            self.state = 'standing'
            return landed
        return None

    def walk(self, target_x, dt, speed, platform):
        if self.state not in ('standing','walking'):
            return False
        target_x = min(platform.right - 16, max(platform.left + 16, target_x))
        step = min(abs(target_x - self.x), max(0, speed * dt))
        direction = 1 if target_x >= self.x else -1
        self.x += direction * step
        self.y = platform.y - self.foot_offset
        self.state = 'walking' if step > 0.01 else 'standing'
        return abs(target_x - self.x) <= 0.5


class BoneSpringRig:
    """Inertial joint offsets for an existing Spine 3.8 hierarchy.

    The Spine pose solver remains authoritative for all attachments, constraints,
    UVs and draw order. Only selected limb/secondary-bone world transforms are
    rotated about their original joint positions during a grab/fall.
    """
    DEFAULT_GROUPS = {
        'arms': ('F_Arm_R', 'F_Forearm_R', 'F_Arm_L', 'F_Forearm_L'),
        'legs': ('F_Leg_R', 'F_Calf_R', 'F_Leg_L', 'F_Calf_L'),
        'ears': ('F_Ear_R_1', 'F_Ear_L_1'),
        'hair': ('F_Hair_7', 'F_Hair_14'),
    }

    def __init__(self, bones, *, strength=.8, spring=17., damping=7.0,
                 max_degrees=52., gravity_bias=.8, gravity_pull=1.0,
                 limb_swing_degrees=90.0, joint_mass_scale=1.0,
                 contact_restitution=0.14, contact_friction=0.65,
                 body_drag_gain=0.38, grabbed_limb_limit_degrees=165.,
                 free_limb_limit_degrees=105., grabbed_joint_compliance=0.55,
                 vector_gravity_gain=1.0, vector_mouse_gain=1.0,
                 vector_root_damping=2.8, vector_solver=True,
                 vector_constraint_iterations=7, vector_velocity_damping=4.,
                 bone_roles=None, model_unit_factor=1.0, seat_index=0):
        from .compatibility import resolve_roles, canonical_bones
        self.bone_roles = resolve_roles(bones) if bone_roles is None else dict(bone_roles)
        self.model_unit_factor = max(1e-4, float(model_unit_factor))
        self.seat_index = int(seat_index) if seat_index is not None else 0
        self.original_names = [b.name for b in bones]
        self.legacy_roles = all(self.bone_roles.get(n)==n for n in ('F_Hip','F_Breast','F_Head','F_Arm_R','F_Arm_L','F_Forearm_R','F_Forearm_L','F_Leg_R','F_Leg_L','F_Calf_R','F_Calf_L'))
        self.actual_to_role = {n:r for r,n in self.bone_roles.items()}
        self.bones = bones = canonical_bones(bones,self.bone_roles)
        self.vector_gravity_gain = max(.1, min(2., float(vector_gravity_gain)))
        self.vector_mouse_gain = max(.1, min(2., float(vector_mouse_gain)))
        self.vector_root_damping = max(.5, min(10., float(vector_root_damping)))
        self.vector_solver_enabled = bool(vector_solver)
        self.ids = {b.name: i for i, b in enumerate(bones)}
        self.parents = [b.parent for b in bones]
        self.children = [[] for _ in bones]
        for i, p in enumerate(self.parents):
            if p >= 0:
                self.children[p].append(i)
        # Some Spine rigs store a distal marker under a shared parent
        # instead of the lower limb. For known shoe controls, or a reliably
        # named distal bone whose parent is an ancestor of its driver, carry
        # the rigid delta to the marker exactly once. Preserve native order.
        self.followers = {}
        def ancestor_of(a,b):
            while b>=0:
                if b==a:return True
                b=self.parents[b]
            return False
        for side in ('R','L'):
            for lower,tip in (('F_Calf','F_Shoes'),('F_Forearm','F_Hand')):
                driver=self.ids.get(lower+'_'+side); end=self.ids.get(tip+'_'+side)
                if driver is None or end is None or driver>=end or ancestor_of(driver,end):
                    continue
                shared_parent=self.parents[end]>=0 and ancestor_of(self.parents[end],driver)
                known_shoe=(tip=='F_Shoes' and self.bone_roles.get(tip+'_'+side)==tip+'_'+side
                            and self.bone_roles.get(lower+'_'+side)==lower+'_'+side)
                if shared_parent or known_shoe:
                    self.followers[end]=driver
        self.groups = {name: [self.ids[n] for n in names if n in self.ids]
                       for name, names in self.DEFAULT_GROUPS.items()}
        self.dynamic = set(i for group in self.groups.values() for i in group)
        self.state = {i: [0., 0.] for i in self.dynamic}
        self.node_vectors = {i: NodeVectorState() for i in self.dynamic}
        self.strength = float(strength)
        self.spring = float(spring)
        self.damping = float(damping)
        self.limit = math.radians(max_degrees)
        self.gravity_bias = float(gravity_bias)
        self.limb_swing_limit = math.radians(max(30., min(125., float(limb_swing_degrees))))
        self.gravity_pull = max(0., min(2., float(gravity_pull)))
        self.activity = 0.
        # Mouse-joint response is context dependent. Dragging the torso does
        # not inject the same angular energy as lifting a limb by its tip.
        self.body_drag_gain = max(.05, min(1., float(body_drag_gain)))
        self.grabbed_limb_limit = math.radians(max(110., min(175., float(grabbed_limb_limit_degrees))))
        self.free_limb_limit = math.radians(max(75., min(155., float(free_limb_limit_degrees))))
        self.grabbed_joint_compliance = max(.15, min(1., float(grabbed_joint_compliance)))
        # Model-space articulated rigid segments: each segment has a lumped
        # mass and planar inertia about its authored joint. Physical units are
        # normalized to model lengths, not display pixels (scale independent).
        self.mass_scale = max(.1, min(5., float(joint_mass_scale)))
        self.restitution = max(0., min(.75, float(contact_restitution)))
        self.friction = max(0., min(1., float(contact_friction)))
        self.mass = {}
        self.inertia = {}
        self.joint_limits = {}
        for group, indices in self.groups.items():
            density = {'arms':.75, 'legs':1.7, 'ears':.12, 'hair':.10}[group]
            for idx in indices:
                length = max(8., abs(float(getattr(bones[idx], 'length', 0.) or 0.)))
                mass = self.mass_scale * density * max(.35, min(2.8, length / 45.))
                # Rod about a pin joint: I = m L^2 / 3, in normalized units.
                inertia = max(.025, mass * (max(10., length)/45.)**2 / 3.)
                self.mass[idx], self.inertia[idx] = mass, inertia
                name = bones[idx].name.lower()
                if 'forearm' in name or 'calf' in name:
                    bounds = (-math.radians(100.), math.radians(100.))
                elif 'arm_' in name or 'leg_' in name:
                    bounds = (-math.radians(85.), math.radians(85.))
                elif group in ('ears', 'hair'):
                    bounds = (-math.radians(22.), math.radians(22.))
                else:
                    bounds = (-self.limit, self.limit)
                self.joint_limits[idx] = bounds
        # The torso is a kinematic rigid anchor fixed by the cursor/platform.
        # Its mass/inertia affect the mass model but it is not free to drift
        # away from the desktop pet's existing collision anchor.
        self.body_anchor = {}
        for torso_name, density in (('F_Body', 3.2), ('F_Breast', 1.7), ('F_Hip', 1.5)):
            torso_i = self.ids.get(torso_name)
            if torso_i is not None:
                length = max(10., float(getattr(bones[torso_i], 'length', 0.) or 0.))
                mass = self.mass_scale * density
                self.body_anchor[torso_i] = (mass, mass * (length / 45.)**2 / 3.)
        self._last_contact = ()
        self.vector_chains = VectorChainEngine(bones, self.ids, self.mass,
            iterations=vector_constraint_iterations,
            velocity_damping=vector_velocity_damping)
        # A pointer joint may pin a forearm or shoe, not just the torso.
        self.grab_bone = None
        self.grab_role = 'body'
        self.grab_fraction = 0.0
        self.root_angle = 0.0
        self.root_omega = 0.0
        self.grab_held = False
        self._grab_transition = 0.0
        self.grab_local = None
        from .articulated import ArticulatedSolver
        self.articulated = ArticulatedSolver(self) if self.vector_solver_enabled else None

    def set_grab(self, bone_name, role='body', held=True, local_point=None):
        """Attach an articulated body to a mouse pin without copying textures."""
        bone_name = self.actual_to_role.get(bone_name,bone_name)
        if bone_name not in self.ids or role not in ('hand', 'foot', 'body'):
            bone_name, role = None, 'body'
        if bone_name != self.grab_bone and held and not self.grab_held:
            if bone_name and role == 'foot' and abs(self.root_omega) < .01:
                self.root_omega = .12 if bone_name.endswith('_R') else -.12
        self.grab_bone = bone_name
        self.grab_role = role
        self.grab_fraction = ((.18 if bone_name.startswith('F_Hand_') else .65) if role == 'hand'
                              else .35 if role == 'foot' else 0.)
        self.grab_held = bool(held and bone_name)
        self.grab_local = local_point if self.grab_held else None

    def pin_point(self, matrices):
        i = self.ids[self.grab_bone]
        m = matrices[i]
        x,y = self.grab_local if self.grab_local is not None else (max(0.,min(100.*self.model_unit_factor,float(self.bones[i].length or 0.)))*self.grab_fraction,0.)
        return Vec2(m[4]+m[0]*x+m[1]*y,m[5]+m[2]*x+m[3]*y)

    def release_grab(self):
        self.grab_held = False
        self.grab_bone = None
        self.grab_role = 'body'
        self.grab_fraction = 0.
        self.grab_local = None
        # The body retains angular velocity briefly but the scene reference
        # returns to the fixed seated/standing sprite pivot.

    def _joint_context(self, index, group):
        """Return (limit_min, limit_max, motor_factor, inertial_factor).

        Held limb can fold/raise freely without changing other limbs' limits.
        Torso-held poses remain close to their animated rest shapes.
        """
        name = self.bones[index].name
        selected = (self.grab_held and self.grab_role in ('hand', 'foot')
                    and name.endswith('_' + self.grab_bone.rsplit('_', 1)[-1])
                    and ((self.grab_role == 'hand' and group == 'arms')
                         or (self.grab_role == 'foot' and group == 'legs')))
        if group not in ('arms', 'legs'):
            lo, hi = self.joint_limits.get(index, (-self.limit, self.limit))
            return lo, hi, 1., 1.
        if selected:
            # In 2D there is no depth axis to raise the hand toward camera;
            # shoulders/elbows need a broad signed rotation interval.
            limit = self.grabbed_limb_limit
            return -limit, limit, self.grabbed_joint_compliance, 1.
        if self.grab_held and self.grab_role in ('hand', 'foot'):
            lo, hi = self.joint_limits[index]
            limit = max(abs(lo), abs(hi), self.free_limb_limit)
            return -limit, limit, .85, .65
        # Pinning the torso imposes a smaller, predictable acceleration on
        # limbs: avoid violent symmetric flailing during a regular drag.
        lo, hi = self.joint_limits[index]
        return lo, hi, 1., self.body_drag_gain

    def reset(self):
        self.release_grab()
        self.root_angle = self.root_omega = 0.0
        for record in self.state.values():
            record[:] = (0., 0.)
        self.activity = 0.
        self.node_vectors = {i: NodeVectorState() for i in self.dynamic}
        self.vector_chains.reset()

    def advance(self, dt, *, acceleration=(0., 0.), suspended=True,
                base_matrices=None, mirrored=False, gravity=1650.,
                torque_response=1.0, freefall=False, screen_units=1.5):
        """Apply gravity and inertial *torques* in a common Spine Y-up frame.

        acceleration is the measured acceleration of the grabbed character in
        Qt screen coordinates (Y down), NOT a force on the limbs.  Apparent
        acceleration at the joint is gravity minus body acceleration. A body
        in ideal free fall therefore has near-zero apparent weight.

        mirrored refers to the display's horizontal flip: its inverse maps
        pointer acceleration into the unmirrored model's X axis.

        The angular response is a torque from r cross F, not a fixed sign or
        an angle towards an arbitrary global direction.  This prevents a limb
        on the left of the body responding like a limb on the right.
        """
        dt = max(0., min(float(dt), .035))
        if dt <= 0.:
            return
        ax, ay = acceleration
        ax = max(-3500., min(3500., float(ax)))
        ay = max(-3500., min(3500., float(ay)))
        gravity = max(100., min(4500., float(gravity)))
        gain = max(.1, min(2.5, float(torque_response)))
        # Convert Qt Y-down / mirrored screen coordinates into ONE Spine Y-up
        # frame. All subsequent force and torque operations use Vec2 there.
        force = screen_force((ax, ay), gravity, mirrored=mirrored, freefall=freefall)
        grav_force = Vec2(0., -gravity*self.vector_gravity_gain) if not freefall else ZERO
        if not freefall:
            inertial_part = force - Vec2(0., -gravity)
            force = grav_force + inertial_part*self.vector_mouse_gain
        if self.articulated is not None and base_matrices is not None:
            self.articulated.step(dt, base_matrices, force * gain * self.gravity_pull, suspended, screen_units)
            return
        # Use the ACTUAL deformed world pose, including existing root inversion
        # and the previous joint rotations. V60 used the unrotated base pose:
        # once upside-down, its computed gravity torques pointed the wrong way.
        current = self.modified_matrices(base_matrices) if base_matrices is not None else None
        if self.grab_held and current is not None:
            pin_idx = self.ids[self.grab_bone]
            pin = bone_origin(current[pin_idx])
            pin_length = max(0., min(100., float(getattr(self.bones[pin_idx], 'length', 0.) or 0.)))
            m = current[pin_idx]
            pin = pin + Vec2(m[0], m[2]) * (pin_length * self.grab_fraction)
            # Pin-induced rotation is driven by the mass of the ENTIRE body,
            # rather than the arbitrary F_Body point. Include both legs,
            # both arms, trunk and hip when computing the hanging COM.
            body_parts = []
            for i, (mass, _I) in self.body_anchor.items():
                body_parts.append((bone_tip(self.bones[i], current[i], .5), mass))
            for i in self.dynamic:
                body_parts.append((bone_tip(self.bones[i], current[i], .5),
                                   self.mass.get(i, 0.)))
            com, total_mass = weighted_com(body_parts)
            lever = com - pin
            length = max(15., lever.length())
            # Noninertial mouse acceleration is real on held bodies, too.
            # Preserve the tuned pendulum timescale with a bounded lever arm.
            pin_accel = (lever / length).cross(force)
            torque_pin = 14.0 * pin_accel / gravity
            if abs(torque_pin) < .015 and lever.y > 0 and self.grab_role == 'foot':
                torque_pin = (0.13 if self.grab_bone.endswith('_R') else -0.13)
            self.root_omega += (torque_pin - self.vector_root_damping*self.root_omega) * dt
            self.root_omega = max(-5., min(5., self.root_omega))
            self.root_angle += self.root_omega * dt
            # Re-evaluate matrices for limb gravity after moving the root.
            current = self.modified_matrices(base_matrices)
        elif abs(self.root_angle) > 1e-5 or abs(self.root_omega) > 1e-5:
            self.root_omega += (-11.*self.root_angle - 5.*self.root_omega) * dt
            self.root_angle += self.root_omega*dt
            if abs(self.root_angle)<.0005 and abs(self.root_omega)<.0005:
                self.root_angle=self.root_omega=0.0
            if base_matrices is not None:
                current = self.modified_matrices(base_matrices)
        self.activity = (min(1., self.activity + dt*12.) if suspended
                         else max(0., self.activity - dt*5.))
        # For each articulated segment, the gravitational load on its pin
        # includes its OWN mass and the masses of all downstream segments.
        # E.g. shoulder carries upper arm + forearm; hip carries thigh+calf.
        # The shoe bones do not descend from the calf in this Spine model,
        # so the calf carries the corresponding shoe follower mass explicitly.
        coms = {}
        if current is not None:
            for i in self.dynamic:
                bone = self.bones[i]
                m = current[i]
                centre = bone_tip(bone, m, .5)
                if abs(getattr(bone, 'length', 0.) or 0.) < 1e-4:
                    if self.children[i]:
                        centre = (bone_origin(m) + bone_origin(current[self.children[i][0]])) * .5
                    elif self.parents[i] >= 0:
                        centre = (bone_origin(m) + bone_origin(current[self.parents[i]])) * .5
                parts = [(centre, self.mass.get(i, 1.))]
                for child in self.dynamic:
                    ancestor = self.parents[child]
                    while ancestor >= 0 and ancestor != i:
                        ancestor = self.parents[ancestor]
                    if ancestor == i:
                        parts.append((bone_tip(self.bones[child],current[child],.5),
                                      self.mass.get(child,1.)))
                # Shoe weight also acts on the calf, despite foreign parenting.
                if self.bones[i].name.startswith('F_Calf_'):
                    shoe = self.ids.get('F_Shoes_'+self.bones[i].name.rsplit('_',1)[-1])
                    if shoe is not None:
                        parts.append((bone_tip(self.bones[shoe],current[shoe],.5), .32*self.mass.get(i,1.)))
                coms[i] = weighted_com(parts)
        for group, indices in self.groups.items():
            if self.vector_solver_enabled and group in ('arms', 'legs'):
                continue  # these chains use constrained 2D node vectors below
            group_gain = {'arms':1., 'legs':.82, 'ears':.22, 'hair':.22}[group]
            for i in indices:
                theta, omega = self.state[i]
                lo, hi, motor_factor, inertial_factor = self._joint_context(i, group)
                inertia = self.inertia.get(i, 1.)
                mass = self.mass.get(i, 1.)
                torque = 0.
                if current is not None and suspended and self.gravity_pull > 0.:
                    joint = bone_origin(current[i])
                    centre, downstream_mass = coms[i]
                    # Distinguish gravity from the mouse acceleration so body
                    # grabbing reduces *drag shake*, not static gravity.
                    acceleration_force = force
                    if self.grab_role == 'body':
                        acceleration_force = grav_force + (force-grav_force)*inertial_factor
                    raw_alpha = constrained_joint_torque(joint, centre, acceleration_force,
                                                          downstream_mass, inertia)
                    # Normalize screen-pixel gravity to model-space response.
                    # Keep mass/inertia effects and finite torque under control.
                    torque = max(-100.,min(100.,raw_alpha * 30. * gain * group_gain * self.gravity_pull / gravity))
                    # Update the actual world-space vector state for each joint.
                    # Angular velocity yields tangential linear momentum at COM.
                    lever = centre - joint
                    velocity = Vec2(-omega*lever.y, omega*lever.x)
                    self.node_vectors[i] = NodeVectorState(
                        position=centre, velocity=velocity,
                        momentum=velocity*downstream_mass,
                        acceleration=acceleration_force,
                        gravity=grav_force*downstream_mass,
                        mass=downstream_mass)
                # The holding point of the chosen limb is controlled by the
                # mouse; other joints remain compliant and obey world gravity.
                motor = self.spring*max(.1,motor_factor)*theta + self.damping*omega
                alpha = torque*self.activity - motor/max(.4,inertia)
                omega += alpha*dt
                omega = max(-14., min(14., omega))
                theta += omega*dt
                if theta > hi:
                    theta = hi
                    omega = min(0.,omega)*self.restitution
                elif theta < lo:
                    theta = lo
                    omega = max(0.,omega)*self.restitution
                if abs(theta) < 1e-5 and abs(omega) < 1e-4 and not suspended:
                    theta = omega = 0.
                self.state[i][:] = (theta, omega)
        if self.vector_solver_enabled and current is not None:
            self.vector_chains.step(dt, base_matrices, current, self.root_angle,
                force, self._joint_context, self.state,
                grabbed_bone=self.grab_bone if self.grab_held else None,
                grabbed_role=self.grab_role if self.grab_held else 'body',
                suspended=suspended, gravity_vector=grav_force)
            self.node_vectors.update(self.vector_chains.nodes)

    def landing_impulse(self, downward_speed, *, strength=0.55, base_matrices=None, screen_units=1.5):
        """Apply unilateral floor contact impulses to distal joint segments.

        Only the lowermost tips participate in ground contact, with softer
        secondary jiggle transmitted through connected joints. This is a
        reduced-order contact solver: the platform collider still belongs to
        PetPhysics, not a full polygon rigid-body dynamics world.
        """
        speed = max(0., min(1550., float(downward_speed)))
        gain = max(0., min(2., float(strength)))
        if speed <= 0 or gain <= 0:
            return
        if self.articulated is not None and base_matrices is not None:
            self.articulated.landing_impulse(base_matrices,speed,gain,screen_units)
            return
        foot_indices = self.groups['legs']
        if base_matrices is not None and foot_indices:
            points=[]
            for i in foot_indices:
                m=base_matrices[i]
                length=float(getattr(self.bones[i], 'length', 0.) or 0.)
                # Foot contact under the lowest model-space endpoint (Y up).
                tip_y=m[5]+m[2]*length
                points.append((tip_y,i))
            bottom=min(y for y,_ in points)
            touching={i for y,i in points if y <= bottom+22.0}
        else:
            touching={i for i in foot_indices if 'calf' in self.bones[i].name.lower()}
        self._last_contact=tuple(sorted(touching))
        shock=min(7.,speed/250.) * gain
        for group, indices in self.groups.items():
            for i in indices:
                if group == 'legs':
                    factor = 1.0 if i in touching else .24
                elif group == 'arms':
                    factor = .12
                else:
                    factor = .08
                if factor <= 0.:
                    continue
                # Contact is an upward normal impulse at a grounded limb.
                # Use world lever arm to determine the signed angular kick.
                sign = (-1. if (i & 1) else 1.)
                if base_matrices is not None:
                    m=base_matrices[i]
                    lever=m[0] * max(1.,float(getattr(self.bones[i], 'length', 0.) or 1.))
                    if abs(lever)>1e-5:
                        sign=1. if lever>0 else -1.
                effective_inertia=max(.08,self.inertia.get(i,1.))
                self.state[i][1] += sign*shock*factor / math.sqrt(effective_inertia)
                self.state[i][1] *= (1.0 - .30*self.friction)
        if self.vector_solver_enabled:
            # A floor impulse travels through the actual endpoint velocities,
            # not only into now-inactive legacy angular variables.
            for chain in self.vector_chains.chains.values():
                if chain.lower in touching:
                    chain.tip_velocity = chain.tip_velocity + Vec2(0.,shock*12.)
                    chain.elbow_velocity = chain.elbow_velocity + Vec2(0.,shock*3.)
        self.activity = 1.

    def settle_blend(self, fraction):
        """Decay physical pose *at joint level* before returning to animation.

        Unlike fading two whole sprite images, this produces exactly one
        skinned mesh with a continuous skeleton and therefore no ghost limbs.
        """
        f = max(0., min(1., float(fraction)))
        smooth = f*f*(3. - 2.*f)
        self.vector_chains.settle(smooth)
        self.root_angle *= 1.-smooth
        self.root_omega *= 1.-smooth
        for theta_omega in self.state.values():
            theta_omega[0] *= (1. - smooth)
            theta_omega[1] *= (1. - smooth)

    def modified_matrices(self, base):
        """Apply hierarchical rigid joint rotations without rescaling attachments."""
        computed = []
        inherited = []
        for i, m in enumerate(base):
            parent = self.parents[i]
            if parent < 0:
                x,y = m[4:6]
                angle_parent = 0.
            else:
                bp = base[parent]
                mp = computed[parent]
                angle_parent = inherited[parent]
                dx,dy = m[4]-bp[4], m[5]-bp[5]
                co,si = math.cos(angle_parent),math.sin(angle_parent)
                x = mp[4]+co*dx-si*dy
                y = mp[5]+si*dx+co*dy
            # Follower correction has to happen at the attachment's bone,
            # before its descendants are traversed. It preserves the authored
            # calf-to-shoe position even though the Spine parent is 'Front'.
            driver = self.followers.get(i)
            if driver is not None:
                anchor = base[driver]
                moved = computed[driver]
                turn = inherited[driver]
                dx, dy = m[4] - anchor[4], m[5] - anchor[5]
                co, si = math.cos(turn), math.sin(turn)
                x = moved[4] + co * dx - si * dy
                y = moved[5] + si * dx + co * dy
                angle_parent = turn
            own = self.state[i][0] if i in self.state else 0.
            angle = angle_parent+own
            co,si = math.cos(angle),math.sin(angle)
            a,b,c,d = m[:4]
            computed.append((co*a-si*c,co*b-si*d,si*a+co*c,si*b+co*d,x,y))
            inherited.append(angle)
        # Whole-rig rotation around the selected contact point. Apply the
        # same rigid transform to *every* bone, including slot and mesh
        # influences, avoiding the detached-hand/shoe artifacts of shifting
        # only a polygon or only one control bone.
        theta = self.root_angle
        if abs(theta) > 1e-7:
            if self.grab_bone is not None:
                point = self.pin_point(computed)
                pin = (point.x,point.y)
            elif self.articulated is not None:
                point = self.articulated.com(computed)
                pin = (point.x,point.y)
            else:
                anchor = self.ids.get('F_Hip', 0)
                pin = computed[anchor][4:6]
            co,si=math.cos(theta),math.sin(theta)
            px,py=pin
            turned=[]
            for a,b,c,d,x,y in computed:
                dx,dy=x-px,y-py
                turned.append((co*a-si*c,co*b-si*d,
                               si*a+co*c,si*b+co*d,
                               px+co*dx-si*dy,py+si*dx+co*dy))
            return turned
        return computed
