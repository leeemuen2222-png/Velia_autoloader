"""Mouse-joint style Spine picking; pure Python, no Qt/GL required.

The coordinates returned by landmarks_from_pose are *sprite pixels* relative
 to the baked sprite pivot. The UI converts them to display pixels only once.
"""
from __future__ import annotations
import math

CANDIDATES = (
    # Actual hand controls exist in this model. V59–61 only picked forearms,
    # making visible palms effectively impossible to grab.
    ('F_Hand_R', 'hand'), ('F_Hand_L', 'hand'),
    ('F_Shoes_R', 'foot'), ('F_Shoes_L', 'foot'),
    ('F_Calf_R', 'foot'), ('F_Calf_L', 'foot'),
    ('F_Forearm_R', 'hand'), ('F_Forearm_L', 'hand'),
    ('F_Arm_R', 'hand'), ('F_Arm_L', 'hand'),
    ('F_Leg_R', 'foot'), ('F_Leg_L', 'foot'),
    ('F_Head', 'body'), ('F_Breast', 'body'), ('F_Hip', 'body'),
)


def landmarks_from_pose(bones, matrices, seat_index, unit_scale=1.5):
    """Project runtime bone endpoints into normalized unmirrored sprite pixels."""
    if seat_index is None or not (0 <= seat_index < len(matrices)):
        return []
    px, py = matrices[seat_index][4:6]
    names = {b.name: (i, b) for i, b in enumerate(bones)}
    points = []
    candidates = list(CANDIDATES)
    if not any(name in names for name,role in candidates if role=='body'):
        candidates.append((bones[seat_index].name,'body'))
    for name, role in candidates:
        hit = names.get(name)
        if hit is None:
            continue
        i, bone = hit
        m = matrices[i]
        length = max(0., min(150./max(.0001,unit_scale), float(getattr(bone, 'length', 0.) or 0.)))
        # Shoes often have zero-length bones; their root is the visible grip.
        fraction = (.18 if name.startswith('F_Hand_') else .65) if role == 'hand' else .35 if role == 'foot' else .45
        x = m[4] + m[0] * length * fraction
        y = m[5] + m[2] * length * fraction
        points.append((name, role, (x - px) * unit_scale, -(y - py) * unit_scale,
                       tuple(m[:4]), length*fraction, unit_scale))
    return points


def choose_grab(points, click_offset, scene_scale, mirrored, radius=32.):
    """Return (bone name, role, projected display offset) or body fallback.

    The click position and output are both relative to the sprite's parent
    anchor. Mirroring must happen *before* comparing distances.
    """
    cx, cy = click_offset
    nearest = None
    for name, role, ox, oy, *_ in points:
        dx = (-ox if mirrored else ox) * scene_scale
        dy = oy * scene_scale
        distance = math.hypot(dx - cx, dy - cy)
        if distance <= radius and (nearest is None or distance < nearest[0]):
            nearest = (distance, name, role, dx, dy)
    return (nearest[1], nearest[2], (nearest[3], nearest[4])) if nearest else (None, 'body', (0., 0.))


def pin_torque(body_vector, rotation, gravity_gain=14.0):
    """Normalized gravitational torque around an anchored limb in Spine Y-up.

    A mass above the mouse anchor is an unstable equilibrium, so a bounded
    perturbation starts the fall. This is a reduced-order pendulum, not a
    complete impulse-based multibody solver.
    """
    x, y = body_vector
    length = max(1., math.hypot(x, y))
    rx = (math.cos(rotation) * x - math.sin(rotation) * y) / length
    return -gravity_gain * rx


def choose_grab_local(points, click_offset, scene_scale, mirrored, radius=32.):
    """Select a bone and invert the displayed click into its local affine."""
    name,role,offset=choose_grab(points,click_offset,scene_scale,mirrored,radius)
    if name is None:
        body=[p for p in points if p[1]=='body']
        name,role,offset=choose_grab(body,click_offset,scene_scale,mirrored,float('inf'))
    for p in points:
        if p[0]!=name or len(p)<7: continue
        a,b,c,d=p[4]; det=a*d-b*c
        if abs(det)<1e-8: break
        dx=(click_offset[0]-offset[0])*(-1 if mirrored else 1)/(scene_scale*p[6])
        dy=-(click_offset[1]-offset[1])/(scene_scale*p[6])
        return name,role,offset,(p[5]+(d*dx-b*dy)/det,(-c*dx+a*dy)/det)
    return name,role,offset,None
