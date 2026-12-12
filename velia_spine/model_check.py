"""Validate the currently selected model without opening the Velia GUI.
Run: python -m velia_spine.model_check
"""
from pathlib import Path
import sys
from .settings import load_spine_settings


def main():
    renderer=None
    try:
        from .frames import SpineSpriteRenderer
        from .physics import BoneSpringRig
        root=Path(__file__).resolve().parents[1]
        settings=load_spine_settings(root/'news')
        if not settings['enabled']:
            raise ValueError(settings.get('_asset_error','Spine display disabled or invalid model name'))
        renderer=SpineSpriteRenderer(root/'news/effects/spinedisplay',settings['model'],dict(settings,disk_frame_cache=False))
        renderer.load()
        print(f'Model: {renderer.name}; Spine {renderer.model.version}; bones: {len(renderer.model.bones)}')
        print('Animations:', ', '.join(renderer.available))
        for key in ('animation','sit_animation','standing_animation','walking_animation','click_animation','ragdoll_base_animation','seat_bone'):
            print(f'  {key}: {renderer.settings[key]}')
        print('Native capabilities:', {k:settings[k] for k in ('_has_sit','_has_walk','_has_click')})
        print('Bone roles:', renderer.bone_roles)
        print(f'Sprite unit scale: {renderer.unit_scale:.4f}')
        rig=BoneSpringRig(renderer.model.bones,bone_roles=renderer.bone_roles,
                         model_unit_factor=1.5/renderer.unit_scale,seat_index=renderer.seat_index)
        anim=renderer.settings['ragdoll_base_animation']
        base=renderer.model.frame(anim,0.,gpu=True)[0]
        rig.advance(1/120,base_matrices=base,screen_units=renderer.unit_scale)
        if not renderer.render_sprite(renderer.settings['animation'],0.,antialias=1).getbbox():
            raise ValueError('Rendered frame is fully transparent; check atlas/skin/attachments')
        if not renderer.render_dynamic(anim,0.,rig,antialias=1).getbbox():
            raise ValueError('Physical frame is fully transparent')
        print('CPU model and physics check: OK (GPU/GUI not tested).')
        return 0
    except Exception as exc:
        print(f'MODEL CHECK FAILED: {type(exc).__name__}: {exc}',file=sys.stderr)
        return 1
    finally:
        if renderer is not None:renderer.shutdown()

if __name__=='__main__':raise SystemExit(main())
