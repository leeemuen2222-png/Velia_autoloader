"""V65: resolve a Spine asset's semantic roles without editing source data.

The canonical names are private physics identifiers, never written to SKEL.
Ambiguous or unknown roles are left unmapped instead of inventing joints.
"""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
import re
import math

SETUP_ANIMATION = '__velia_setup__'
ANIMATION_KEYS = ('animation','sit_animation','standing_animation','walking_animation',
                  'click_animation','ragdoll_base_animation')
ANIMATION_ALIASES = {
    'sit_animation': ('sit','sitting','sitidle','idlesit','seated','sitonborder','chairidle'),
    'standing_animation': ('relax','idle','stand','standing','standidle','idlestand','idleloop','breath','default','wait','rest'),
    'walking_animation': ('move','walk','walking','walkloop','moveloop','run','running'),
    'click_animation': ('interact','interaction','click','tap','touch','greet','greeting','react','reaction'),
}
BODY = {'F_Hip':('hip','hips','pelvis','waist','butt','seat'),
        'F_Breast':('breast','chest','upperchest','upperbody','torso','spine2','spine02','spine1','spine01','spine'),
        'F_Body':('body','lowerbody','trunk','torso'), 'F_Head':('head','skull')}
LIMBS = {'F_Arm':('upperarm','arm','humerus','armupper'),
         'F_Forearm':('forearm','lowerarm','elbow','armlower'),
         'F_Hand':('hand','wrist','palm'),
         'F_Leg':('thigh','upperleg','legupper','upleg','femur','leg'),
         'F_Calf':('calf','shin','lowerleg','leglower','knee','tibia','leg'),
         'F_Shoes':('shoes','shoe','foot','ankle'),
         'F_Ear':('ear','ear1')}
ROLE_NAMES = tuple(BODY) + tuple(f'{r}_{s}{"_1" if r=="F_Ear" else ""}' for r in LIMBS for s in ('R','L')) + ('F_Hair_7','F_Hair_14')


def _norm(value):
    return re.sub(r'[^a-z0-9]', '', value.casefold())


def _short(name):
    # Strip namespace and common exporter prefixes, without substring guesses.
    name = re.split(r'[:/|]', name)[-1]
    name = re.sub(r'^mixamorig[_.\- ]*', '', name, flags=re.I)
    name = re.sub(r'^(?:bip\d*|bone|def|jnt|rig)[_.\- ]+', '', name, flags=re.I)
    name = re.sub(r'^[fb][_.\- ]+', '', name, flags=re.I)
    return _norm(name)


def _animation(names, requested, aliases):
    if requested in names:
        return requested
    # Prefer exact case-folded/full normalized names, then final path component.
    for target in (requested, *aliases):
        if not isinstance(target,str) or not target:
            continue
        norm = _norm(target)
        for key in (lambda n:_norm(n), lambda n:_norm(re.split(r'[/|:]', n)[-1])):
            matches = [n for n in names if key(n) == norm]
            if len(matches) == 1:
                return matches[0]
    return None


def resolve_animations(names, settings):
    names = tuple(names)
    if not names:
        names = (SETUP_ANIMATION,)
    result = {}
    for role, aliases in ANIMATION_ALIASES.items():
        result[role] = _animation(names, settings.get(role,''), aliases)
    explicit_start = _animation(names, settings.get('animation',''), ())
    stand = result['standing_animation'] or result['sit_animation'] or explicit_start or names[0]
    sit = result['sit_animation']
    walk = result['walking_animation']
    click = result['click_animation']
    result['animation'] = explicit_start or sit or stand
    result['standing_animation'] = stand
    result['sit_animation'] = sit or stand
    result['walking_animation'] = walk or stand
    result['click_animation'] = click or stand
    result['ragdoll_base_animation'] = (_animation(names, settings.get('ragdoll_base_animation',''), ANIMATION_ALIASES['standing_animation']) or stand)
    result.update(_has_sit=bool(sit), _has_walk=bool(walk), _has_click=bool(click),
                  autonomous_walk=bool(settings.get('autonomous_walk',True) and walk))
    return result


def resolve_roles(bones, overrides=None):
    names = [b.name for b in bones]
    roles = {r:r for r in ROLE_NAMES if r in names}
    used = set(roles.values())
    # Explicit override wins. Each physical joint must have a unique index.
    for role, actual in (overrides or {}).items():
        if role not in ROLE_NAMES or actual not in names:
            raise ValueError(f'Unknown bone role override: {role} -> {actual}')
        for previous in list(roles):
            if roles[previous] == actual and previous != role:
                del roles[previous]
        roles[role] = actual
    used = set(roles.values())
    candidates = {n:_short(n) for n in names}
    def assign(role, variants):
        if role in roles:
            return
        for variant in variants:
            matches = [n for n,k in candidates.items() if k==variant and n not in used]
            if len(matches)==1:
                roles[role]=matches[0]; used.add(matches[0]); return
    for role, aliases in BODY.items():
        assign(role,aliases)
    for label,aliases in LIMBS.items():
        for side,longside in (('R','right'),('L','left')):
            role=f'{label}_{side}' + ('_1' if label=='F_Ear' else '')
            variants = [v for alias in aliases for s in (longside,side.lower()) for v in (s+alias,alias+s)]
            assign(role,variants)
    # Reject falsely paired joints on unrelated branches for inferred names.
    ids = {n:i for i,n in enumerate(names)}
    def beneath(child,parent):
        i=ids[child]; p=ids[parent]; seen=set()
        while i>=0 and i not in seen:
            if i==p:return True
            seen.add(i); i=bones[i].parent
        return False
    for side in ('R','L'):
        for upper, lower, tip in (('F_Arm','F_Forearm','F_Hand'),('F_Leg','F_Calf','F_Shoes')):
            u,l,t=(f'{label}_{side}' for label in (upper,lower,tip))
            if u in roles and l in roles and roles[l]!=l and l not in (overrides or {}) and not beneath(roles[l],roles[u]):
                del roles[l]
            # Separate foot controls are valid in Spine; do not assume a
            # hierarchy for the distal marker. The rig only follows known
            # original separate shoe controls, not arbitrary inferred ones.
    return roles


def canonical_bones(bones, roles=None):
    """Index-identical copies for physics only; native matrices remain untouched."""
    roles = resolve_roles(bones) if roles is None else roles
    reverse = {actual:role for role,actual in roles.items()}
    # Prevent an unmapped original canonical name from stealing an override.
    return [replace(b,name=reverse.get(b.name, 'unmapped:'+b.name if b.name in roles and roles[b.name]!=b.name else b.name))
            for b in bones]


def seat_name(bones, roles, requested='F_Hip'):
    names = [b.name for b in bones]
    if requested in names:
        return requested
    for role in ('F_Hip','F_Body','F_Breast'):
        if role in roles:return roles[role]
    if not names: raise ValueError('SKEL contains no bones')
    return names[0]


@lru_cache(maxsize=4)
def _model_metadata(path, size, mtime):
    from .core import NativeModel, parse
    if size > 20*1024*1024:
        raise ValueError('SKEL exceeds size limit')
    m = NativeModel(Path(path).read_bytes(),parse)
    return tuple(m.animations) or (SETUP_ANIMATION,), tuple(m.bones)


def resolve_model_settings(root, settings):
    path = Path(root)/(settings['model']+'.skel')
    stat=path.stat()
    names,bones = _model_metadata(str(path.resolve()),stat.st_size,stat.st_mtime_ns)
    result=dict(settings)
    result.update(resolve_animations(names,settings))
    roles=resolve_roles(bones,settings.get('bone_roles'))
    result['_bone_roles']=roles
    requested=settings.get('seat_bone','F_Hip')
    # Default F_Hip refers to the semantic hip, even if exporter renames it.
    if requested=='F_Hip' and 'F_Hip' in roles:
        requested=roles['F_Hip']
    result['seat_bone']=seat_name(bones,roles,requested)
    result['_animation_names']=names
    if not result['_has_sit']:
        result['pet_sit_weight']=0
        result['sit_on_border']=False
    return result


def adaptive_unit_scale(bounds, default=1.5):
    """Shrink only if the sampled art would exceed the standard sprite canvas."""
    if bounds is None:return default
    x0,y0,x1,y1=bounds
    if not all(math.isfinite(v) for v in bounds): raise ValueError('Non-finite model bounds')
    # Standard sprite pivot (320,370), canvas 640x768; keep a small margin.
    largest=max(x1-x0,y1-y0,1e-6)
    # Very small authored coordinate systems otherwise make a nearly invisible
    # pet. Leave ordinary Spine/Arknights units (including V64) untouched.
    preferred=max(default, min(100., 420./largest)) if largest*default<220. else default
    return min(preferred, 312/max(1e-6,-x0),312/max(1e-6,x1),362/max(1e-6,y1),390/max(1e-6,-y0))
