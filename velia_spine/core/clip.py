"""Clip indexed textured triangles against a simple concave Spine clip polygon.
CPU geometry only; rasterization remains in the full-resolution GPU viewport.
"""
import math
EPS=1e-9

def cross(a,b,c):return (b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])
def triangulate(points):
    pts=[]
    for p in points:
        if not pts or math.dist(p,pts[-1])>EPS:pts.append(tuple(p))
    if len(pts)>1 and math.dist(pts[0],pts[-1])<=EPS:pts.pop()
    if len(pts)<3:return []
    area=sum(a[0]*b[1]-a[1]*b[0] for a,b in zip(pts,pts[1:]+pts[:1]))
    if area<0:pts.reverse()
    # Remove collinear vertices first, to avoid degenerate ears.
    while len(pts)>3:
        j=next((i for i in range(len(pts)) if abs(cross(pts[i-1],pts[i],pts[(i+1)%len(pts)]))<=EPS),None)
        if j is None:break
        pts.pop(j)
    ix=list(range(len(pts)));out=[]
    while len(ix)>3:
        for j,b in enumerate(ix):
            a=ix[j-1];c=ix[(j+1)%len(ix)];A,B,C=pts[a],pts[b],pts[c]
            if cross(A,B,C)<=EPS:continue
            if any(min(cross(A,B,pts[k]),cross(B,C,pts[k]),cross(C,A,pts[k]))>=-EPS for k in ix if k not in (a,b,c)):continue
            out.append((A,B,C));ix.pop(j);break
        else:raise ValueError('Invalid or self-intersecting clip polygon')
    if len(ix)==3 and cross(*(pts[k] for k in ix))>EPS:out.append(tuple(pts[k] for k in ix))
    return out

def clip_triangle(subject,clip):
    poly=list(subject)
    for a,b in zip(clip,clip[1:]+clip[:1]):
        if not poly:break
        out=[];p=poly[-1];dp=cross(a,b,p)
        for q in poly:
            dq=cross(a,b,q)
            if (dp>=0)!=(dq>=0):
                t=dp/(dp-dq);out.append(tuple(x+(y-x)*t for x,y in zip(p,q)))
            if dq>=0:out.append(q)
            p,dp=q,dq
        poly=out
    return poly

def clip_geometry(pts,uv,indices,clip):
    result=[];tex=[];tri=[]
    for k in range(0,len(indices),3):
        subject=[(*pts[i],*uv[i]) for i in indices[k:k+3]]
        for piece in clip:
            poly=clip_triangle(subject,piece)
            if len(poly)<3:continue
            start=len(result);result.extend(p[:2] for p in poly);tex.extend(p[2:] for p in poly)
            for i in range(1,len(poly)-1):
                if abs(cross(poly[0],poly[i],poly[i+1]))>EPS:tri.extend((start,start+i,start+i+1))
    return result,tex,tri
