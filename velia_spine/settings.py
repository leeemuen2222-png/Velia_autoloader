"""Lightweight Spine settings and cache identity; import without Pillow/NumPy/Numba."""
from __future__ import annotations
import json, math, hashlib
from pathlib import Path
MAX_ATLAS_BYTES = 4 * 1024 * 1024
SPRITE_PIVOT = (320.0, 370.0)
SPRITE_BAKER_REVISION = 'v40-rotate-native-aa2'

DEFAULT_SETTINGS = {
    'enabled': True, 'model': 'build_char_4152_morphs', 'bone_roles': {},
    'animation': 'Sit', 'click_animation': 'Interact',
    'sit_animation': 'Sit', 'seat_bone': 'F_Hip',
    'sit_on_border': True, 'scale': 0.85,
    'horizontal_position': 0.55, 'vertical_offset_px': 0,
    'seat_offset_px': -12, 'fps': 60,
    'transition_ms': 480, 'overflow_px': 170,
    'start_time_seconds': 0.0, 'animation_speed': 1.0,
    'flip_horizontal': False, 'render_scale': 1.0,
    'hit_mask_interval_ms': 350,
    'preload_enabled': True, 'preload_frames_per_tick': 2,
    'frame_cache_mb': 1536, 'preload_max_seconds': 30.0,
    'overlay_top_px': 180, 'overlay_bottom_px': 380,
    'overlay_left_fraction': 0.32,
    'prebuffer_seconds': 5.0, 'prebuffer_click_seconds': 5.0,
    'disk_frame_cache': True, 'disk_cache_mb': 1024,
    'qimage_cache_mb': 256,
    'antialias_samples': 2,
    'sprite_cache_mb': 768,
    'pet_enabled': True, 'allow_drag': True, 'autonomous_walk': True,
    'standing_animation': 'Relax', 'walking_animation': 'Move',
    'pet_gravity': 1650.0, 'pet_walk_speed': 65.0,
    'pet_wander_interval_ms': 9000, 'pet_drag_threshold_px': 9,
    'pet_decision_distance_px': 180, 'pet_decision_interval_ms': 6500,
    'pet_continue_weight': 60, 'pet_turn_weight': 30, 'pet_sit_weight': 10,
    'pet_sit_duration_ms': 4500,
    'pet_initial_sit_offset_px': 10,
    'pet_sit_offset_px': 10, 'pet_move_native_facing': 'left',
    'ragdoll_enabled': True, 'ragdoll_strength': 0.80,
    'ragdoll_spring': 17.0, 'ragdoll_damping': 7.0,
    'ragdoll_max_angle': 52.0, 'ragdoll_render_fps': 30,
    'ragdoll_base_animation': 'Relax',
    'ragdoll_gravity_pull': 1.0,
    'ragdoll_joint_mass_scale': 1.0,
    'ragdoll_contact_restitution': 0.14,
    'ragdoll_contact_friction': 0.65,
    'ragdoll_physics_hz': 120,
    'ragdoll_bone_blend_ms': 300,
    'ragdoll_grab_radius_px': 32.0,
    'ragdoll_body_drag_gain': 0.38,
    'ragdoll_grabbed_limb_limit_degrees': 165.0,
    'ragdoll_free_limb_limit_degrees': 105.0,
    'ragdoll_grabbed_joint_compliance': 0.55,
    'ragdoll_vector_solver': True,
    'ragdoll_vector_constraint_iterations': 7,
    'ragdoll_vector_velocity_damping': 4.0,
    'ragdoll_vector_gravity_gain': 1.0,
    'ragdoll_vector_mouse_gain': 1.0,
    'ragdoll_vector_root_damping': 2.8,
    'ragdoll_torque_response': 1.0,
    'ragdoll_motion_sensitivity': 1.8,
    'ragdoll_limb_swing_degrees': 90.0,
    'ragdoll_drag_decay_ms': 85,
    'ragdoll_drag_deadzone_px': 1.5,
    'pet_throw_window_ms': 90,
    'pet_throw_idle_ms': 90,
    'pet_throw_min_speed': 95.0,
    'ragdoll_blend_out_ms': 260,
    'ragdoll_landing_enabled': True,
    'ragdoll_landing_duration_ms': 550,
    'ragdoll_landing_impact': 0.55,
    'ragdoll_live_antialias': 1,
    'ragdoll_auto_fallback': True,
    'ragdoll_renderer': 'gpu',
    'ragdoll_frame_budget_ms': 38.0,
    'ragdoll_slow_frame_limit': 4,
    'ragdoll_max_size_ratio': 1.4,
}


def load_spine_settings(news_dir):
    try:
        data = json.loads((Path(news_dir) / 'effects' / 'presets.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        data = {}
    values = data.get('spinedisplay', {}) if isinstance(data, dict) else {}
    if not isinstance(values, dict):
        values = {}
    result = {**DEFAULT_SETTINGS, **{k: v for k, v in values.items() if k in DEFAULT_SETTINGS}}
    name = result['model']
    if isinstance(name, str) and name.lower().endswith('.skel'):
        name = name[:-5]
    if not isinstance(name, str) or not safe_asset_name(name):
        result['enabled'] = False
    else:
        result['model'] = name
    if not isinstance(result['bone_roles'], dict):
        result['bone_roles'] = {}
    for k in ('animation', 'click_animation', 'sit_animation', 'seat_bone', 'standing_animation', 'walking_animation'):
        if not isinstance(result[k], str) or len(result[k]) > 100:
            result[k] = DEFAULT_SETTINGS[k]
    limits = {
        'scale': (float, .15, 3.0),
        'horizontal_position': (float, .05, .95),
        'vertical_offset_px': (int, -500, 500),
        'seat_offset_px': (int, -250, 250),
        'fps': (int, 8, 60),
        'transition_ms': (int, 80, 1600),
        'overflow_px': (int, 50, 600),
        'start_time_seconds': (float, 0.0, 120.0),
        'animation_speed': (float, 0.1, 3.0),
        'render_scale': (float, 1.0, 1.0),
        'preload_frames_per_tick': (int, 0, 4),
        'frame_cache_mb': (int, 64, 2048),
        'disk_cache_mb': (int, 64, 4096),
        'qimage_cache_mb': (int, 64, 1024),
        'overlay_top_px': (int, 0, 500),
        'overlay_bottom_px': (int, 100, 900),
        'overlay_left_fraction': (float, 0.20, 0.75),
        'prebuffer_seconds': (float, 0.0, 5.0),
        'prebuffer_click_seconds': (float, 0.0, 5.0),
        'preload_max_seconds': (float, 1.0, 30.0),
        'hit_mask_interval_ms': (int, 150, 1500),
        'antialias_samples': (int, 1, 2),
        'sprite_cache_mb': (int, 128, 2048),
        'pet_gravity': (float, 150.0, 4500.0),
        'pet_walk_speed': (float, 5.0, 360.0),
        'pet_wander_interval_ms': (int, 2000, 120000),
        'pet_drag_threshold_px': (int, 3, 30),
        'pet_decision_distance_px': (int, 25, 1200),
        'pet_decision_interval_ms': (int, 1000, 120000),
        'pet_continue_weight': (int, 1, 1000),
        'pet_turn_weight': (int, 1, 1000),
        'pet_sit_weight': (int, 0, 1000),
        'pet_sit_duration_ms': (int, 1000, 60000),
        'pet_initial_sit_offset_px': (int, -200, 200),
        'pet_sit_offset_px': (int, -200, 200),
        'ragdoll_strength': (float, 0.0, 1.0),
        'ragdoll_spring': (float, 1.0, 60.0),
        'ragdoll_damping': (float, 0.1, 30.0),
        'ragdoll_max_angle': (float, 5.0, 85.0),
        'ragdoll_render_fps': (int, 12, 60),
        'ragdoll_landing_duration_ms': (int, 100, 1500),
        'ragdoll_landing_impact': (float, 0.0, 2.0),
        'ragdoll_gravity_pull': (float, 0.0, 2.0),
        'ragdoll_joint_mass_scale': (float, 0.1, 5.0),
        'ragdoll_contact_restitution': (float, 0.0, .75),
        'ragdoll_contact_friction': (float, 0.0, 1.0),
        'ragdoll_physics_hz': (int, 60, 240),
        'ragdoll_bone_blend_ms': (int, 100, 1000),
        'ragdoll_grab_radius_px': (float, 12., 75.),
        'ragdoll_body_drag_gain': (float, 0.05, 1.0),
        'ragdoll_grabbed_limb_limit_degrees': (float, 110., 175.),
        'ragdoll_free_limb_limit_degrees': (float, 75., 155.),
        'ragdoll_grabbed_joint_compliance': (float, 0.15, 1.0),
        'ragdoll_vector_constraint_iterations': (int, 3, 12),
        'ragdoll_vector_velocity_damping': (float, 0.2, 20.0),
        'ragdoll_vector_gravity_gain': (float, 0.1, 2.0),
        'ragdoll_vector_mouse_gain': (float, 0.1, 2.0),
        'ragdoll_vector_root_damping': (float, 0.5, 10.0),
        'ragdoll_torque_response': (float, 0.1, 2.5),
        'ragdoll_motion_sensitivity': (float, 0.0, 4.0),
        'ragdoll_limb_swing_degrees': (float, 30.0, 125.0),
        'ragdoll_drag_decay_ms': (int, 25, 250),
        'ragdoll_drag_deadzone_px': (float, 0.0, 8.0),
        'pet_throw_window_ms': (int, 30, 200),
        'pet_throw_idle_ms': (int, 30, 300),
        'pet_throw_min_speed': (float, 0.0, 500.0),
        'ragdoll_blend_out_ms': (int, 80, 1000),
        'ragdoll_live_antialias': (int, 1, 2),
        'ragdoll_frame_budget_ms': (float, 16.0, 100.0),
        'ragdoll_slow_frame_limit': (int, 2, 16),
        'ragdoll_max_size_ratio': (float, 1.1, 2.0),
    }
    for k, (fn, lo, hi) in limits.items():
        try:
            v = fn(result[k])
            if not math.isfinite(v):
                raise ValueError(k)
            result[k] = max(lo, min(hi, v))
        except (ValueError, TypeError, OverflowError):
            result[k] = DEFAULT_SETTINGS[k]
    result['preload_enabled'] = result['preload_enabled'] is not False
    result['disk_frame_cache'] = result['disk_frame_cache'] is not False
    for key in ('pet_enabled', 'allow_drag', 'autonomous_walk', 'ragdoll_enabled', 'ragdoll_landing_enabled', 'ragdoll_auto_fallback', 'ragdoll_vector_solver'):
        result[key] = result[key] is not False
    if not isinstance(result['flip_horizontal'], bool):
        result['flip_horizontal'] = DEFAULT_SETTINGS['flip_horizontal']
    if result['pet_move_native_facing'] not in ('left', 'right'):
        result['pet_move_native_facing'] = 'left'
    if result['ragdoll_renderer'] not in ('gpu','cpu'):
        result['ragdoll_renderer'] = 'gpu'
    if not isinstance(result['ragdoll_base_animation'], str) or len(result['ragdoll_base_animation'])>100:
        result['ragdoll_base_animation'] = 'Relax'
    if result['enabled']:
        from .compatibility import resolve_model_settings
        try:
            root = Path(news_dir) / 'effects' / 'spinedisplay'
            result = resolve_model_settings(root, result)
        except Exception as exc:
            result['enabled'] = False
            result['_asset_error'] = f'{type(exc).__name__}: {exc}'
            print('[Velia Spine V65] Model load failed:', result['_asset_error'])
    return result


def safe_asset_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 180 and name not in ('.','..')
            and name == name.strip() and not name.endswith('.')
            and not any(c in name for c in '/\\:*?"<>|')
            and name.split('.')[0].upper() not in ('CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10)))
            and all(ord(c) >= 32 for c in name))


def atlas_page_files(root, name, pages):
    """Resolve declared pages; single-page renamed triplets may use model.png."""
    root = Path(root)
    if not pages:
        raise ValueError('Atlas has no texture pages')
    paths = {}
    for page in pages:
        if not safe_asset_name(page):
            raise ValueError(f'Unsafe atlas page name: {page}')
        path = root / page
        # A same-stem PNG is the user's explicit single-page triplet. This
        # also avoids accidentally reading an older character's shared page
        # when the atlas was renamed but its first line was not.
        if len(pages)==1 and (root/(name+'.png')).is_file():
            path = root/(name+'.png')
        if not path.is_file():
            raise FileNotFoundError(f'Missing atlas texture: {page}')
        paths[page]=path
    return paths


def _read_atlas(path):
    if path.stat().st_size > MAX_ATLAS_BYTES:
        raise ValueError('Atlas exceeds size limit')
    pages, regions, page, region = {}, {}, None, None
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        v = line.strip()
        if not v:
            page, region = None, None
        elif ':' not in v:
            if page is None:
                page, region = v, None
                pages[page] = {}
            else:
                region = v
                regions[v] = {'page': page}
        else:
            k, value = (t.strip() for t in v.split(':', 1))
            if region is None and page is not None:
                pages[page][k] = value
            elif region is not None:
                regions[region][k] = value
    return pages, regions



def model_fingerprint(root, name):
    digest = hashlib.sha256(SPRITE_BAKER_REVISION.encode('ascii'))
    pages, _ = _read_atlas(Path(root) / (name+'.atlas'))
    paths = {filename:Path(root)/filename for filename in (name+'.skel', name+'.atlas')}
    paths.update(sorted(atlas_page_files(root,name,pages).items()))
    for filename,path in paths.items():
        digest.update(filename.encode('utf-8'))
        digest.update(path.read_bytes())
    return digest.hexdigest()[:20]


def sprite_cache_root(root, name, settings=None):
    # Stored alongside the model (a user-editable data location), separate from
    # the news text and effects configuration.
    fingerprint = model_fingerprint(root, name)
    # Preserve the existing V64 cache only when all legacy placement semantics
    # match. Other assets/configurations get independent V65 caches.
    if settings is not None and not (name == DEFAULT_SETTINGS['model'] and
            settings.get('seat_bone') == 'F_Hip' and
            settings.get('fps') == DEFAULT_SETTINGS['fps'] and
            settings.get('antialias_samples') == DEFAULT_SETTINGS['antialias_samples'] and
            all(settings.get(k)==DEFAULT_SETTINGS[k] for k in
                ('animation','sit_animation','standing_animation','walking_animation','click_animation','ragdoll_base_animation'))):
        layout = json.dumps([settings.get('seat_bone'),
                             [settings.get(k) for k in ('animation','sit_animation','standing_animation','walking_animation','click_animation','ragdoll_base_animation')],
                             settings.get('fps'),settings.get('antialias_samples'),'v65-adaptive'], ensure_ascii=False)
        fingerprint += '-' + hashlib.sha256(layout.encode('utf-8')).hexdigest()[:12]
    return Path(root) / 'frames' / fingerprint
