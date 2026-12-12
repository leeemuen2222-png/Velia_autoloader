"""Offscreen OpenGL Spine skinning, isolated to the live worker thread.

Requires optional `moderngl` and `glcontext`. No QWidget, QOpenGLWidget,
QPixmap or GL object crosses the worker/UI thread boundary. OpenGL handles
are created, used and released by the same worker.

A floating-point RGBA texture stores per-vertex influences (bone, local x/y,
weight); the vertex shader fetches up to the authored number of influences.
A separate floating-point texture stores six world-affine coefficients per
bone. Thus *all* native weighted mesh vertices are skinned on the GPU, not
just a limited four-influence approximation.
"""
from __future__ import annotations

import numpy as np

from .frames import SPRITE_WIDTH, SPRITE_HEIGHT, SPRITE_PIVOT, SPRITE_UNIT_SCALE

_VERT = '''#version 330
uniform sampler2D u_bones;
uniform sampler2D u_weights;
uniform int u_influences;
uniform vec2 u_pivot;
uniform vec2 u_size;
uniform vec2 u_origin;
uniform float u_scale;
in vec2 in_uv;
out vec2 v_uv;
void main() {
    int vid = gl_VertexID;
    vec2 pos = vec2(0.0);
    for (int j = 0; j < u_influences; ++j) {
        vec4 inf = texelFetch(u_weights, ivec2(vid, j), 0);
        if (inf.w == 0.0) continue;
        int index = int(inf.x + 0.5);
        vec4 m = texelFetch(u_bones, ivec2(0, index), 0);
        vec4 tr = texelFetch(u_bones, ivec2(1, index), 0);
        pos += (vec2(dot(m.xy, inf.yz), dot(m.zw, inf.yz)) + tr.xy) * inf.w;
    }
    vec2 pixel = vec2(u_origin.x + (pos.x-u_pivot.x)*u_scale,
                      u_origin.y - (pos.y-u_pivot.y)*u_scale);
    gl_Position = vec4(pixel.x/u_size.x*2.0-1.0,
                       1.0-pixel.y/u_size.y*2.0, 0.0, 1.0);
    v_uv = in_uv;
}
'''

_FRAG = '''#version 330
uniform sampler2D u_image;
uniform float u_alpha;
in vec2 v_uv;
out vec4 fragColor;
void main() {
    vec4 color = texture(u_image, v_uv);
    float a = color.a * u_alpha;
    fragColor = vec4(color.rgb * a, a);
}
'''


class GPUSpineSkinner:
    """GPU skinner producing a standard RGBA Pillow-compatible numpy image.

    Texture upload/draw remains in the worker. The final readback is bounded
    to 640x768x4 for ordinary poses, or 1024x1152x4 for limb pins;
    native GPU renderer does not render 2x CPU supersampling.
    """
    def __init__(self, renderer):
        try:
            import moderngl
        except ImportError as exc:
            raise RuntimeError('GPU Spine requires: python -m pip install moderngl glcontext') from exc
        self.gl = moderngl
        self.ctx = moderngl.create_standalone_context(require=330)
        self.program = self.ctx.program(vertex_shader=_VERT, fragment_shader=_FRAG)
        self.frame = self.ctx.texture((SPRITE_WIDTH, SPRITE_HEIGHT), components=4, dtype='f1')
        self.fbo = self.ctx.framebuffer(color_attachments=[self.frame])
        # Suspended-by-foot poses can place the entire body beneath the grip.
        # Keep a larger GPU target for pinned limb grabs only. Normal live
        # frames continue using the smaller, faster 640x768 target.
        self.expanded_size = (1024, 1152)
        self.expanded_frame = self.ctx.texture(self.expanded_size, components=4, dtype='f1')
        self.expanded_fbo = self.ctx.framebuffer(color_attachments=[self.expanded_frame])
        self.current_origin = (float(SPRITE_PIVOT[0]), float(SPRITE_PIVOT[1]))
        self.renderer = renderer
        self.textures = {}
        self.vao_cache = {}
        self.weight_cache = {}
        self.bone_texture = None
        self.ctx.enable(moderngl.BLEND)
        # The shader emits premultiplied pixels. Alpha must also accumulate.
        self.ctx.blend_func = (moderngl.ONE, moderngl.ONE_MINUS_SRC_ALPHA)
        self.program['u_bones'].value = 0
        self.program['u_weights'].value = 1
        self.program['u_image'].value = 2
        self.program['u_size'].value = (SPRITE_WIDTH, SPRITE_HEIGHT)
        self.program['u_origin'].value = self.current_origin
        self.program['u_scale'].value = renderer.unit_scale
        for path, source in renderer.textures.items():
            rgba = np.asarray(source, dtype=np.uint8)
            if rgba.ndim != 3 or rgba.shape[2] != 4:
                continue
            rgba = np.ascontiguousarray(rgba)
            texture = self.ctx.texture((rgba.shape[1], rgba.shape[0]), 4, rgba.tobytes())
            texture.filter = (moderngl.LINEAR, moderngl.LINEAR)
            texture.repeat_x = False
            texture.repeat_y = False
            self.textures[path] = texture
        if not self.textures:
            raise RuntimeError('No valid Spine atlas textures available to GPU')

    def _bones(self, matrices):
        # Two RGBA texels per bone: (a,b,c,d), (tx,ty,0,0).
        packed = np.zeros((len(matrices), 2, 4), dtype=np.float32)
        packed[:, 0, :] = np.asarray([m[:4] for m in matrices], dtype=np.float32)
        packed[:, 1, :2] = np.asarray([m[4:6] for m in matrices], dtype=np.float32)
        if self.bone_texture is None or self.bone_texture.size != (2, len(matrices)):
            if self.bone_texture is not None:
                self.bone_texture.release()
            self.bone_texture = self.ctx.texture((2, len(matrices)), 4, dtype='f4')
            self.bone_texture.filter = (self.gl.NEAREST, self.gl.NEAREST)
        self.bone_texture.write(packed.tobytes())
        self.bone_texture.use(location=0)

    def _draw_expanded(self, key, weights, uv, triangles, image, opacity):
        if image is None or opacity <= 0.001 or not triangles or not weights:
            return
        tri = tuple(map(int, triangles))
        if any(i < 0 or i >= len(weights) or i >= len(uv) for i in tri):
            return
        if len(tri) > self.ctx.info['GL_MAX_TEXTURE_SIZE']:
            raise RuntimeError('Mesh needs a GPU with a larger texture dimension')
        maximum = max(len(weights[i]) for i in tri)
        if not maximum:
            return
        signature = (tri, tuple(uv), maximum)
        entry = self.vao_cache.get(key)
        if entry is not None and entry['signature'] != signature:
            entry['vao'].release()
            entry['vbo'].release()
            entry['texture'].release()
            entry = None
        if entry is None:
            uv_data = np.asarray([uv[i] for i in tri], dtype=np.float32)
            vbo = self.ctx.buffer(uv_data.tobytes())
            vao = self.ctx.vertex_array(self.program, [(vbo, '2f', 'in_uv')])
            weight_tex = self.ctx.texture((len(tri), maximum), 4, dtype='f4')
            weight_tex.filter = (self.gl.NEAREST, self.gl.NEAREST)
            entry = {'signature':signature, 'vbo':vbo,'vao':vao,
                     'texture':weight_tex, 'previous':None}
            self.vao_cache[key] = entry
        dense = np.zeros((maximum, len(tri), 4), dtype=np.float32)
        for column, source_idx in enumerate(tri):
            for j, influence in enumerate(weights[source_idx]):
                dense[j, column] = influence
        raw = dense.tobytes()
        if raw != entry['previous']:
            entry['texture'].write(raw)
            entry['previous'] = raw
        entry['texture'].use(location=1)
        image.use(location=2)
        self.program['u_influences'].value = maximum
        self.program['u_alpha'].value = opacity
        entry['vao'].render(self.gl.TRIANGLES)

    def render(self, animation, t, rig, *, pose_override=None):
        duration = max(.001, float(self.renderer.model.animations[animation]['duration']))
        matrices, geometry, _ = self.renderer.model.frame(animation, t % duration, gpu=True)
        modified = rig.modified_matrices(pose_override if pose_override is not None else matrices)
        pivot = modified[self.renderer.seat_index][4:6] if self.renderer.seat_index is not None else (0.,0.)
        self.program['u_pivot'].value = pivot
        self._bones(modified)
        expanded = bool(getattr(rig, 'grab_held', False) or abs(getattr(rig, 'root_angle', 0.)) > .35)
        width, height = self.expanded_size if expanded else (SPRITE_WIDTH, SPRITE_HEIGHT)
        self.current_origin = (width/2., height/2.) if expanded else (float(SPRITE_PIVOT[0]), float(SPRITE_PIVOT[1]))
        self.program['u_size'].value = (width,height)
        self.program['u_origin'].value = self.current_origin
        buffer = self.expanded_fbo if expanded else self.fbo
        buffer.use()
        self.ctx.viewport = (0, 0, width, height)
        buffer.clear(0.0, 0.0, 0.0, 0.0)
        for region, path, weights, uv, tri, color, slot in geometry:
            texture = self.textures.get(path)
            if texture is None:
                texture = self.textures.get(path.rsplit('/', 1)[-1])
            alpha = ((int(color)&255)/255.)*((int(slot)&255)/255.)
            self._draw_expanded(region, weights, uv, tri, texture, alpha)
        raw = buffer.read(components=4, alignment=1)
        # GL readback starts at the bottom row. The shader uses premultiplied
        # alpha, matching Qt Format_RGBA8888_Premultiplied.
        return np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 4))[::-1].copy()

    def shutdown(self):
        for entry in self.vao_cache.values():
            for key in ('vao', 'vbo', 'texture'):
                try:
                    entry[key].release()
                except Exception:
                    pass
        for obj in [*self.textures.values(), self.bone_texture, self.expanded_fbo,
                    self.expanded_frame, self.fbo, self.frame, self.program]:
            if obj is not None:
                try:
                    obj.release()
                except Exception:
                    pass
        self.ctx.release()
