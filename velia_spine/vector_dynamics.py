"""2D world-space force/momentum helpers for Velia's reduced-order ragdoll.

All vectors are in Spine model coordinates (Y positive UP). The Qt mouse
acceleration is converted into this frame exactly once by screen_force().
The renderer continues to skin the original weighted Spine mesh; this module
never translates or detaches an attachment.

Reference: Box2D constrained bodies and mouse joint; XPBD compliant joints.
This is a reduced-coordinate articulated solver, not a collision-world engine.
"""
from __future__ import annotations
from dataclasses import dataclass
import math


@dataclass(frozen=True, slots=True)
class Vec2:
    x: float
    y: float

    def __add__(self, other): return Vec2(self.x + other.x, self.y + other.y)
    def __sub__(self, other): return Vec2(self.x - other.x, self.y - other.y)
    def __mul__(self, scalar): return Vec2(self.x * scalar, self.y * scalar)
    __rmul__ = __mul__
    def __truediv__(self, scalar): return Vec2(self.x / scalar, self.y / scalar)
    def dot(self, other): return self.x * other.x + self.y * other.y
    def cross(self, other): return self.x * other.y - self.y * other.x
    def length(self): return math.hypot(self.x, self.y)
    def rotated(self, angle):
        c, s = math.cos(angle), math.sin(angle)
        return Vec2(c*self.x - s*self.y, s*self.x + c*self.y)
    def finite(self): return math.isfinite(self.x) and math.isfinite(self.y)


ZERO = Vec2(0., 0.)


def screen_force(mouse_acceleration, gravity, mirrored=False, freefall=False):
    """Apparent acceleration of masses relative to the controlled frame.

    Qt has Y down, Spine has Y up. Horizontal mirroring reverses the
    model's positive X. A free-falling frame has no uniform weight force.
    """
    if freefall:
        return ZERO
    ax, ay = mouse_acceleration
    ax = max(-3500., min(3500., float(ax)))
    ay = max(-3500., min(3500., float(ay)))
    return Vec2(ax if mirrored else -ax, ay - float(gravity))


@dataclass(slots=True)
class NodeVectorState:
    """Instantaneous world-space properties of each effective mass centre."""
    position: Vec2 = ZERO
    velocity: Vec2 = ZERO
    momentum: Vec2 = ZERO
    acceleration: Vec2 = ZERO
    gravity: Vec2 = ZERO
    mass: float = 1.


def bone_tip(bone, affine, fraction=1.):
    length = max(0., min(180., abs(float(getattr(bone, 'length', 0.) or 0.))))
    return Vec2(affine[4] + affine[0]*length*fraction,
                affine[5] + affine[2]*length*fraction)


def bone_origin(affine): return Vec2(affine[4], affine[5])


def weighted_com(parts):
    """Mass-weighted COM of [(point, mass), ...], in Spine coordinates."""
    x = y = total = 0.
    for point, mass in parts:
        if mass > 0:
            x += point.x * mass
            y += point.y * mass
            total += mass
    return (Vec2(x / total, y / total), total) if total else (ZERO, 0.)


def constrained_joint_torque(joint, com, apparent, mass, inertia, length_scale=45.):
    """Torque r×F and inertial angular acceleration, normalized by scale.

    Force acts at the segment/subchain COM, not at its root or animation
    rest vector. The caller uses CURRENT (rotated) world-space matrices.
    """
    lever = (com - joint) / max(1., length_scale)
    moment = lever.cross(apparent * mass)
    return moment / max(.05, inertia)


def shortest_angle(angle):
    return (angle + math.pi) % (2. * math.pi) - math.pi


@dataclass(slots=True)
class _Chain:
    upper: int
    lower: int
    length1: float
    length2: float
    elbow: Vec2
    tip: Vec2
    elbow_velocity: Vec2 = ZERO
    tip_velocity: Vec2 = ZERO
    last_root: Vec2 = ZERO


def _unit(value, fallback=Vec2(0., -1.)):
    distance = value.length()
    return value / distance if distance > 1e-8 else fallback


def _angle(value): return math.atan2(value.y, value.x)


def _clamp_angle(angle, limit, previous=0.):
    # Select the equivalent signed angle closest to the previous joint value.
    # Without unwrapping, crossing +180/-180 flips a hanging arm from +175
    # to -175 degrees in ONE frame, injecting nonphysical angular momentum.
    angle=shortest_angle(angle)
    options=(angle-2*math.pi,angle,angle+2*math.pi)
    continuous=min(options,key=lambda v:abs(v-previous))
    return max(-limit,min(limit,continuous))


class VectorChainEngine:
    """Two-link constrained particle dynamics for 2D Spine arms and legs.

    Shoulder/hip origins are kinematic, the elbow/knee and wrist/ankle tips
    are moving masses. Each step performs semi-implicit velocity integration,
    length projection, and revolute-angle constraint projection, then maps
    final segment vectors back to local Spine joint offsets. The authored
    mesh weighting and bone hierarchy remain unchanged.

    This is a small PBD/XPBD-inspired reduced-order solver: it deliberately
    does not claim to support arbitrary ragdoll polygon collisions.
    """
    def __init__(self, bones, ids, masses, iterations=7, velocity_damping=4.):
        self.bones = bones
        self.ids = ids
        self.masses = masses
        self.iterations = max(3,min(12,int(iterations)))
        self.damping = max(.2,min(20.,float(velocity_damping)))
        self.chains: dict[str,_Chain] = {}
        for group, label in (('arms','F_Arm'),('legs','F_Leg')):
            for side in ('R','L'):
                upper = ids.get(f'{label}_{side}')
                lower = ids.get(f'{"F_Forearm" if group=="arms" else "F_Calf"}_{side}')
                if upper is not None and lower is not None:
                    self.chains[f'{group}_{side}'] = _Chain(upper, lower, 0., 0., ZERO, ZERO)
        self.nodes: dict[int,NodeVectorState] = {}

    def reset(self):
        for chain in self.chains.values():
            chain.length1=chain.length2=0.
            chain.elbow=chain.tip=chain.last_root=ZERO
            chain.elbow_velocity=chain.tip_velocity=ZERO
        self.nodes.clear()

    def settle(self, factor):
        damping = max(0., 1.-float(factor))
        for chain in self.chains.values():
            chain.elbow_velocity = chain.elbow_velocity*damping
            chain.tip_velocity = chain.tip_velocity*damping
            # Blend toward the last valid kinematic root while preserving
            # current rod lengths; the regular joint-matrix blend handles pose.

    def step(self, dt, base, current, root_angle, effective_acceleration,
             joint_context, state, grabbed_bone=None, grabbed_role='body',
             suspended=True, gravity_vector=Vec2(0., -1650.)):
        """Update chain vectors and write constrained local-angle offsets.

        Each chain is independent but attached to the CURRENT transformed
        Spine torso. Endpoints are never allowed to separate from their
        shared elbow/knee, and are invariant under simple horizontal mirroring.
        """
        if dt <= 0 or current is None:
            return
        dt=min(dt,1./30.)
        eps=1e-8
        for key,chain in self.chains.items():
            upper, lower = chain.upper, chain.lower
            root=bone_origin(current[upper])
            authored_root=bone_origin(base[upper])
            authored_joint=bone_origin(base[lower])
            authored_end=bone_tip(self.bones[lower],base[lower])
            L1=max(2.,(authored_joint-authored_root).length())
            L2=max(2.,(authored_end-authored_joint).length())
            if chain.length1<=0 or chain.length2<=0:
                chain.length1,chain.length2=L1,L2
                chain.elbow=bone_origin(current[lower])
                chain.tip=bone_tip(self.bones[lower],current[lower])
                chain.last_root=root
            # Recompute length to follow animation scale without changing
            # authored proportions. No position teleport on normal frames.
            chain.length1=L1
            chain.length2=L2
            old_elbow,old_tip=chain.elbow,chain.tip
            # Bound velocity. The rest node mass has already been folded into
            # the corresponding (uniform gravity) acceleration, while the
            # projection uses actual segment inverse masses.
            accel=effective_acceleration if suspended else ZERO
            decay=math.exp(-self.damping*dt)
            ev=(chain.elbow_velocity + accel*dt)*decay
            tv=(chain.tip_velocity + accel*dt)*decay
            max_speed=1000.
            if ev.length()>max_speed: ev=_unit(ev)*max_speed
            if tv.length()>max_speed: tv=_unit(tv)*max_speed
            p1=chain.elbow+ev*dt
            p2=chain.tip+tv*dt
            if not suspended:
                # Recover toward the authoritative Spine animated pose as a
                # damped vector motion. Otherwise PBD rods can remain at a
                # gravity-deflected angle forever after landing.
                target1=root+(authored_joint-authored_root).rotated(root_angle)
                target2=target1+(authored_end-authored_joint).rotated(root_angle)
                recover=1.-math.exp(-10.*dt)
                p1=p1+(target1-p1)*recover
                p2=p2+(target2-p2)*recover
                ev=ev*math.exp(-10.*dt)
                tv=tv*math.exp(-10.*dt)
            # Mouse point lies at the authored forearm/shoe tip. The whole
            # rig is rotated around it by the root-body pendulum. Keeping the
            # relevant terminal point kinematic makes it actually carry load.
            side=key[-1]
            pinned=(grabbed_role=='hand' and key==f'arms_{side}' and
                    grabbed_bone in (f'F_Arm_{side}',f'F_Forearm_{side}',f'F_Hand_{side}')) or (
                    grabbed_role=='foot' and key==f'legs_{side}' and
                    grabbed_bone in (f'F_Leg_{side}',f'F_Calf_{side}',f'F_Shoes_{side}'))
            pin_target = None
            pin_distance = L2
            pin_on_upper = False
            if pinned:
                idx=self.ids.get(grabbed_bone)
                if idx is not None:
                    grabbed_bone_data=self.bones[idx]
                    aff=current[idx]
                    fraction=(.18 if grabbed_bone.startswith('F_Hand_') else .65) if grabbed_role=='hand' else .35
                    pin_target=bone_tip(grabbed_bone_data,aff,fraction)
                    if idx==upper:
                        pin_on_upper=True
                        pin_distance=max(1.,min(L1,L1*fraction))
                    else:
                        pin_distance=max(1.,min(L1+L2,(pin_target-bone_origin(current[lower])).length()))
                if pin_target is None:
                    pinned=False
                else:
                    p2=pin_target
            # The pin endpoint uses zero inverse mass. Otherwise the lighter
            # endpoint is corrected more, matching PBD mass weighting.
            w1=1/max(.05,self.masses.get(upper,1.))
            w2=0. if pinned else 1/max(.05,self.masses.get(lower,1.))
            group='arms' if key.startswith('arms') else 'legs'
            lim1=max(abs(v) for v in joint_context(upper,group)[:2])
            lim2=max(abs(v) for v in joint_context(lower,group)[:2])
            # In a foot-hang the torso may be rotated by nearly 180 degrees.
            # A resting 85/105-degree clamp would literally prevent the free
            # arms from rotating toward world DOWN. Relax limits continuously
            # with inversion, preserving limits during normal body dragging.
            inversion=min(1., abs(shortest_angle(root_angle))/math.pi)
            if grabbed_role in ('hand','foot'):
                lim1=max(lim1, lim1+(math.radians(175.)-lim1)*inversion)
                lim2=max(lim2, lim2+(math.radians(175.)-lim2)*inversion)
            base_angle1=_angle(authored_joint-authored_root)+root_angle
            base_angle2=_angle(authored_end-authored_joint)+root_angle
            # With an authored angle >180 deg crossing, shortest_angle keeps
            # the elbow's relative angle continuous and avoids a sign flip.
            for _ in range(self.iterations):
                # First rod: shoulder/hip anchored in torso.
                direction=_unit(p1-root,_unit(authored_joint-authored_root))
                p1=root+direction*L1
                # Second rod: project toward fixed distance with inverse mass.
                d=p2-p1
                length=d.length()
                if length>eps:
                    correction=d*((length-L2)/length)
                    total=w1+w2
                    if total>eps:
                        p1=p1+correction*(w1/total)
                        p2=p2-correction*(w2/total)
                # Revolute shoulder/hip relative to its animated rest axis.
                d=p1-root
                arm_angle=_angle(d)
                arm_delta=_clamp_angle(arm_angle-base_angle1,lim1,state[upper][0])
                projected_arm=Vec2(math.cos(base_angle1+arm_delta),math.sin(base_angle1+arm_delta))
                p1=root+projected_arm*L1
                # Revolute elbow/knee relative to the moving proximal rod.
                d2=p2-p1
                elbow_delta=_clamp_angle(_angle(d2)-(_angle(projected_arm)+shortest_angle(base_angle2-base_angle1)),lim2,state[lower][0])
                second_angle=_angle(projected_arm)+shortest_angle(base_angle2-base_angle1)+elbow_delta
                candidate=p1+Vec2(math.cos(second_angle),math.sin(second_angle))*L2
                if not pinned:
                    p2=candidate
                else:
                    # Honor the selected point on the *actual* forearm, upper
                    # arm or shoe, rather than assuming every grab is at a bone
                    # tip. Solve two fixed-length rods analytically when the
                    # anchor is reachable (circle intersection).
                    span=pin_target-root
                    length=span.length()
                    if pin_on_upper:
                        p1=root+_unit(span)*L1
                        p2=p1+_unit(candidate-p1)*L2
                    elif length>eps and abs(L1-pin_distance)<length<L1+pin_distance:
                        axis=span/length
                        along=(L1*L1-pin_distance*pin_distance+length*length)/(2*length)
                        height=math.sqrt(max(0.,L1*L1-along*along))
                        mid=root+axis*along
                        sideways=Vec2(-axis.y,axis.x)*height
                        first=mid+sideways
                        second=mid-sideways
                        p1=first if (first-p1).length() <= (second-p1).length() else second
                        p2=p1+_unit(pin_target-p1)*L2
                    else:
                        # Unreachable target: avoid NaN and excess energy.
                        p1=root+_unit(span)*L1
                        p2=p1+_unit(pin_target-p1)*L2
            # Exact distance enforcement for the freely moving endpoints.
            if not pinned:
                p1=root+_unit(p1-root)*L1
                p2=p1+_unit(p2-p1)*L2
            assert p1.finite() and p2.finite(), 'Nonfinite vector chain state'
            chain.elbow=p1
            chain.tip=p2
            # A clamped estimate of actual endpoint speed is the input for
            # the next step, not the cursor's stale last mouseMove delta.
            ev=(p1-old_elbow)/dt
            tv=(p2-old_tip)/dt
            if ev.length()>max_speed: ev=_unit(ev)*max_speed
            if tv.length()>max_speed: tv=_unit(tv)*max_speed
            chain.elbow_velocity=ev
            chain.tip_velocity=tv if not pinned else ZERO
            chain.last_root=root
            # Map vector-constrained rods back into the hierarchical Spine
            # rotations. No extra translation of the attached texture.
            target1=_angle(p1-root)
            theta1=_clamp_angle(target1-base_angle1,lim1,state[upper][0])
            target2=_angle(p2-p1)
            theta2=_clamp_angle(target2-(base_angle2+theta1),lim2,state[lower][0])
            state[upper][0]=theta1
            state[lower][0]=theta2
            # Angular velocity estimate from endpoint velocities / lever arm.
            state[upper][1]=max(-14.,min(14.,(p1-root).cross(ev)/(L1*L1)))
            state[lower][1]=max(-14.,min(14.,(p2-p1).cross(tv-ev)/(L2*L2)))
            self.nodes[upper]=NodeVectorState(
                position=p1,velocity=ev,momentum=ev*self.masses.get(upper,1.),
                acceleration=accel,gravity=gravity_vector*self.masses.get(upper,1.),
                mass=self.masses.get(upper,1.))
            self.nodes[lower]=NodeVectorState(
                position=p2,velocity=tv,momentum=tv*self.masses.get(lower,1.),
                acceleration=accel,gravity=gravity_vector*self.masses.get(lower,1.),
                mass=self.masses.get(lower,1.))
