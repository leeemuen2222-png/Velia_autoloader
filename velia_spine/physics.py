"""Pure-Python, deterministic horizontal-platform motion for a Velia pet.

The engine moves the pre-rendered Spine sprite in UI coordinates; it never
modifies a bone, its atlas, or the rasterized images. Positive Y is down.
"""
from dataclasses import dataclass
import math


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
                 max_degrees=52., gravity_bias=.8):
        self.bones = bones
        self.ids = {b.name: i for i, b in enumerate(bones)}
        self.parents = [b.parent for b in bones]
        self.children = [[] for _ in bones]
        for i, p in enumerate(self.parents):
            if p >= 0:
                self.children[p].append(i)
        # Spine's shoe controls are NOT children of the calf. The model's
        # F_Shoes_[RL] bones are parented to Front, while their mesh vertices
        # are influenced by both shoe and calf bones. Treat them as followers
        # of the calf's final world-space rigid transform to avoid seams.
        # This is model-topology detection, not a second physics simulation.
        self.followers = {}
        for side in ('R', 'L'):
            calf = self.ids.get('F_Calf_' + side)
            shoe = self.ids.get('F_Shoes_' + side)
            if calf is not None and shoe is not None:
                # Do not double transform a bone already beneath its driver.
                ancestor = self.parents[shoe]
                while ancestor >= 0 and ancestor != calf:
                    ancestor = self.parents[ancestor]
                if ancestor != calf:
                    self.followers[shoe] = calf
        self.groups = {name: [self.ids[n] for n in names if n in self.ids]
                       for name, names in self.DEFAULT_GROUPS.items()}
        self.dynamic = set(i for group in self.groups.values() for i in group)
        self.state = {i: [0., 0.] for i in self.dynamic}
        self.strength = float(strength)
        self.spring = float(spring)
        self.damping = float(damping)
        self.limit = math.radians(max_degrees)
        self.gravity_bias = float(gravity_bias)
        self.activity = 0.

    def reset(self):
        for record in self.state.values():
            record[:] = (0., 0.)
        self.activity = 0.

    def advance(self, dt, *, acceleration=(0., 0.), suspended=True, base_matrices=None):
        """Semi-implicit spring step. Inertia responds oppositely to drag acceleration."""
        dt = max(0., min(float(dt), .035))
        ax, ay = acceleration
        ax = max(-3500., min(3500., float(ax)))
        ay = max(-3500., min(3500., float(ay)))
        self.activity = min(1., self.activity + dt * 7.) if suspended else max(0., self.activity - dt*5.)
        for group, indices in self.groups.items():
            group_gain = {'arms':1., 'legs':.9, 'ears':.36, 'hair':.25}[group]
            for i in indices:
                row = self.state[i]
                target = 0.
                if base_matrices is not None and suspended and self.children[i]:
                    # Angle of the actual bone segment (not the arbitrary Spine X axis).
                    c = self.children[i][0]
                    x0,y0 = base_matrices[i][4:6]
                    x1,y1 = base_matrices[c][4:6]
                    seg_angle = math.atan2(y1-y0, x1-x0)
                    # Spine Y points upward. A hanging segment should aim downward.
                    gravity_delta = math.remainder(-math.pi/2-seg_angle, 2*math.pi)
                    target += max(-self.limit,min(self.limit,gravity_delta*self.gravity_bias))
                # Acceleration does not directly teleport bones; it supplies angular impulse.
                inertial = -ax * .00016 * group_gain
                if group in ('ears','hair'):
                    inertial += -ay*.00005*group_gain
                target = (target*self.strength + inertial) * self.activity
                group_limit = self.limit * {'arms':1.0,'legs':1.0,'ears':.32,'hair':.40}[group]
                target = max(-group_limit,min(group_limit,target))
                theta, omega = row
                omega += (self.spring*(target-theta)-self.damping*omega)*dt
                theta = max(-group_limit,min(group_limit,theta+omega*dt))
                row[:] = (theta, omega)

    def landing_impulse(self, downward_speed, *, strength=0.55):
        """Add a bounded landing jolt, then let the existing springs recover.

        This affects bone angles only and never changes platform collision state.
        One call per landing prevents repeated impulses each UI tick.
        """
        speed = max(0., min(1550., float(downward_speed)))
        gain = max(0., min(2., float(strength)))
        shock = min(7.0, speed / 250.0) * gain
        for group, indices in self.groups.items():
            factor = {'arms': 1.0, 'legs': 0.72,
                      'ears': 0.20, 'hair': 0.32}[group]
            for i in indices:
                row = self.state[i]
                # Alternate joint signs to avoid an unnatural rigid-body swivel.
                sign = -1. if (i & 1) else 1.
                row[1] += sign * shock * factor
        self.activity = 1.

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
                angle_parent += turn
            own = self.state[i][0] if i in self.state else 0.
            angle = angle_parent+own
            co,si = math.cos(angle),math.sin(angle)
            a,b,c,d = m[:4]
            computed.append((co*a-si*c,co*b-si*d,si*a+co*c,si*b+co*d,x,y))
            inherited.append(angle)
        return computed
