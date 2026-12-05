"""Affine setup and animation-channel evaluation, independent of the rigid IK editor.
Unit skeleton scale; constraints and deform timelines are deliberately not evaluated here.
"""
import math
from .animation import track_value

def mul(a,b):
    A,B,C,D=a; E,F,G,H=b
    return A*E+B*G,A*F+B*H,C*E+D*G,C*F+D*H

def axes(r,sx,sy,hx,hy):
    return math.cos(r+hx)*sx,math.cos(r+math.pi/2+hy)*sy,math.sin(r+hx)*sx,math.sin(r+math.pi/2+hy)*sy

def evaluate(records):
    """World transforms (a,b,c,d,x,y), with Spine's 5 inheritance modes."""
    out=[]
    for i,(_,p,x,y,r,sx,sy,hx,hy,mode,skin) in enumerate(records):
        local=axes(r,sx,sy,hx,hy)
        if p<0:out.append((*local,x,y));continue
        if p>=i:raise ValueError('Invalid parent order')
        a,b,c,d,px,py=out[p]; wx=a*x+b*y+px;wy=c*x+d*y+py
        if mode==0:m=mul((a,b,c,d),local)
        elif mode==1:m=local
        elif mode==2:
            # Remove parent rotation/reflection, retain its stretch/shear.
            ss=a*a+c*c
            if ss>1e-4:
                f=abs(a*d-b*c)/ss;b=c*f;d=a*f;pr=math.atan2(c,a)
            else:a=c=0.;pr=math.pi/2-math.atan2(d,b)
            m=mul((a,-b,c,d),axes(r-pr,sx,sy,hx,hy))
        elif mode in (3,4):
            co,si=math.cos(r),math.sin(r); za=a*co+b*si;zc=c*co+d*si
            norm=math.hypot(za,zc)
            if norm>1e-5:za/=norm;zc/=norm
            else:za=zc=0.
            sign=-1. if mode==3 and a*d-b*c<0 else 1.
            m=mul((za,-zc*sign,zc,za*sign),axes(0,sx,sy,hx,hy))
        else:raise ValueError('Unsupported transform mode')
        out.append((*m,wx,wy))
    return out

def point(m,x,y):
    a,b,c,d,wx,wy=m;return a*x+b*y+wx,c*x+d*y+wy

def weighted(matrices,weights):
    out=[]
    for vertex in weights:
        x=y=0.
        for i,u,v,w in vertex:
            px,py=point(matrices[i],u,v);x+=px*w;y+=py*w
        out.append((x,y))
    return out

def sample_records(records,animation,t):
    rows=[list(r) for r in records]
    if animation:
        for group,i,typ,keys in animation['tracks']:
            if group!='bone':continue
            v=track_value(keys,t,'angle' if typ==0 else 'number')
            if v is None:continue
            if typ==0:rows[i][4]+=math.radians(v[0])
            elif typ==1:rows[i][2]+=v[0];rows[i][3]+=v[1]
            elif typ==2:rows[i][5]*=v[0];rows[i][6]*=v[1]
            elif typ==3:rows[i][7]+=math.radians(v[0]);rows[i][8]+=math.radians(v[1])
    return rows
