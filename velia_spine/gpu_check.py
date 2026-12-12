"""Windows standalone GPU check: python -m velia_spine.gpu_check"""
from __future__ import annotations
import json
from pathlib import Path
import sys
import time


def main():
    root = Path(__file__).resolve().parent.parent
    model_dir = root / 'news' / 'effects' / 'spinedisplay'
    try:
        from .settings import load_spine_settings
        from .frames import SpineSpriteRenderer
        from .physics import BoneSpringRig
        from .gpu import GPUSpineSkinner
        settings = load_spine_settings(root / 'news')
        renderer = SpineSpriteRenderer(model_dir, settings['model'],
            dict(settings, disk_frame_cache=False))
        renderer.load()
        anim = renderer.settings['ragdoll_base_animation']
        rig = BoneSpringRig(renderer.model.bones,
            bone_roles=renderer.bone_roles, model_unit_factor=1.5/renderer.unit_scale,
            seat_index=renderer.seat_index,
            strength=settings['ragdoll_strength'],
            spring=settings['ragdoll_spring'],
            damping=settings['ragdoll_damping'],
            max_degrees=settings['ragdoll_max_angle'])
        try:
            gpu = GPUSpineSkinner(renderer)
            try:
                import numpy as np
                times=[]
                for i in range(12):
                    t=i/30
                    m=renderer.model.frame(anim,t,gpu=True)[0]
                    rig.advance(1/30,acceleration=(250,100),suspended=True,base_matrices=m,screen_units=renderer.unit_scale)
                    start=time.perf_counter()
                    frame=gpu.render(anim,t,rig)
                    times.append(1000*(time.perf_counter()-start))
                    assert frame.shape[:2] in ((768,640),(1152,1024)) and frame.shape[2]==4 and frame.dtype == np.uint8
                    assert frame[:,:,3].max()>0, 'GPU result empty (check OpenGL/Atlas)'
                print(f'GPU OK; renderer={gpu.ctx.info.get("GL_RENDERER", "unknown")}')
                print(f'12 frames; warmed mean={sum(times[2:])/len(times[2:]):.2f} ms/frame')
                print('This test measures offscreen rendering, not Windows GUI latency.')
            finally:
                gpu.shutdown()
        finally:
            renderer.shutdown()
        return 0
    except Exception as exc:
        print(f'GPU TEST FAILED: {type(exc).__name__}: {exc}',file=sys.stderr)
        print('Install: python -m pip install moderngl glcontext',file=sys.stderr)
        print('Also update the graphics driver; OpenGL 3.3 or newer is required.',file=sys.stderr)
        return 1

if __name__ == '__main__':
    raise SystemExit(main())
