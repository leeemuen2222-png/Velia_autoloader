"""Affine pose utilities and an independent geometric IK solver.
Radians, model units, unit skeleton-scale convention. No third-party runtime code.
"""
import math
TAU=math.tau
EPS=1e-11

def wrap(x):return math.remainder(x,TAU)
def det(m):return m[0]*m[3]-m[1]*m[2]
def mul(m,x,y):return m[0]*x+m[1]*y,m[2]*x+m[3]*y
def inv(m,x,y):
    d=det(m)
    if abs(d)<EPS:raise ValueError('Singular affine matrix')
    return (m[3]*x-m[1]*y)/d,(-m[2]*x+m[0]*y)/d

def basis(row,parent):
    # Orientation inheritance only. Translation always follows parent.
    if parent is None or row[9]==1:return (1.,0.,0.,1.),0.
    a,b,c,d=parent[:4];mode=row[9]
    if mode==0:return (a,b,c,d),0.
    if mode==2:
        q=a*a+c*c
        if q>1e-4:
            s=abs(a*d-b*c)/q;b=c*s;d=a*s;rot=math.atan2(c,a)
        else:a=c=0.;rot=math.pi/2-math.atan2(d,b)
        return (a,-b,c,d),rot
    if mode in (3,4):
        co,si=math.cos(row[4]),math.sin(row[4]);x,y=mul(parent,co,si);norm=math.hypot(x,y)
        if norm<EPS:raise ValueError('Singular no-scale orientation')
        x/=norm;y/=norm;sign=-1. if mode==3 and det(parent)<0 else 1.
        return (x,-sign*y,y,sign*x),row[4]
    raise ValueError('Unknown affine inheritance')

def applied_row(row,world,parent):
    """Recover a canonical local transform from the current world matrix.
    Preserve preferred signs when possible, represent shear exactly. Singular
    transforms are explicitly rejected instead of introducing NaNs.
    """
    r=list(row);a,b,c,d,wx,wy=world
    r[2:4]=(wx,wy) if parent is None else inv(parent,wx-parent[4],wy-parent[5])
    if parent is not None and r[9] in (3,4):
        # The inherited basis is orthogonal. Choose local rotation that makes
        # the first local column align with its preferred sign.
        v=(a,c) if r[5]>=0 else (-a,-c)
        if math.hypot(*v)<EPS:raise ValueError('Collapsed applied x axis')
        x,y=inv(parent,*v);r[4]=math.atan2(y,x)
    B,shift=basis(r,parent);la,lc=inv(B,a,c);lb,ld=inv(B,b,d)
    sx,sy=math.hypot(la,lc),math.hypot(lb,ld)
    if sx<EPS or sy<EPS:raise ValueError('Collapsed applied axis')
    if row[5]<0:sx=-sx
    if row[6]<0:sy=-sy
    angle=math.atan2(lc/sx,la/sx);yangle=math.atan2(ld/sy,lb/sy)
    r[4]=angle+shift;r[5:7]=sx,sy;r[7]=0.;r[8]=wrap(yangle-angle-math.pi/2)
    if r[9] in (3,4) and parent is not None:
        # basis depends on rotation; angle should be zero to numerical precision.
        r[4]=shift;r[7]=angle
    r[4]=row[4]+wrap(r[4]-row[4]);return r

def aim(row,parent,dx,dy):
    if math.hypot(dx,dy)<EPS:return row[4]
    mode=row[9];sign=math.pi if row[5]<0 else 0.
    if parent is not None and mode in (3,4):
        reflect=-1 if mode==3 and det(parent)<0 else 1
        theta=math.atan2(dy,dx)-reflect*(row[7]+sign)
        x,y=inv(parent,math.cos(theta),math.sin(theta));return math.atan2(y,x)
    B,shift=basis(row,parent);x,y=inv(B,dx,dy)
    return math.atan2(y,x)+shift-row[7]-sign

def one_bone(row,parent,world,target,length,mix,compress,stretch,uniform,compose):
    a=list(row);dx=target[0]-world[4];dy=target[1]-world[5]
    desired=aim(a,parent,dx,dy);full=list(a);full[4]=desired
    w=compose(full,parent);reach=abs(length)*math.hypot(w[0],w[2]);d=math.hypot(dx,dy)
    if reach>EPS and ((compress and d<reach) or (stretch and d>reach)):
        factor=1+(d/reach-1)*mix;a[5]*=factor
        if uniform:a[6]*=factor
    a[4]+=wrap(desired-a[4])*mix;return a

def two_bone(row,child,grandparent,target,length,mix,bend,stretch,soft,compose):
    """Solve a two-bone normal inheritance chain geometrically. Handles signed
    scales, nonuniform scales, shear, and arbitrary child offsets. Returns
    None for unsupported inheritance modes; caller keeps compatibility path.
    """
    if row[9]!=0 or child[9]!=0 or child[1]<0:return None
    from .affine import axes
    p=list(row);c=list(child);origin=compose(p,grandparent)[4:];dx,dy=target[0]-origin[0],target[1]-origin[1]
    tx,ty=(dx,dy) if grandparent is None else inv(grandparent,dx,dy)
    dist=math.hypot(tx,ty);theta=math.atan2(ty,tx);radius=length*c[5]
    if abs(radius)<EPS:return None
    A=axes(0,p[5],p[6],p[7],p[8]);cx,cy=c[2:4];ox,oy=mul(A,cx,cy);base=math.hypot(ox,oy)
    if base<EPS:return None
    # Softness is a geometric ease near the maximum extension in parent space.
    # For nonuniform/sheared chains use sampled actual reach; official runtime's
    # special nonuniform offset rules are not assumed here.
    def vec(q):return mul(A,cx+radius*math.cos(q+c[7]),cy+radius*math.sin(q+c[7]))
    def norm(q):return math.hypot(*vec(q))
    a,b,d,e=A;xx=a*a+d*d;yy=b*b+e*e;xy=a*b+d*e
    circular=abs(xx-yy)<1e-9*max(1.,xx,yy) and abs(xy)<1e-9*max(1.,xx,yy)
    samples=None
    if circular:
        reach=base+abs(radius)*math.sqrt(xx);low=abs(base-abs(radius)*math.sqrt(xx))
    else:
        # Locate the extrema of squared distance as well as root brackets.
        # Merely sampling reach clips otherwise reachable targets near an extremum.
        def derivative(q):
            x,y=vec(q);u,v=mul(A,-radius*math.sin(q+c[7]),radius*math.cos(q+c[7]));return x*u+y*v
        angles=[i*TAU/64 for i in range(65)];critical=[]
        for lo,hi in zip(angles,angles[1:]):
            f0=derivative(lo);f1=derivative(hi)
            if f0==0:critical.append(lo)
            if f0*f1<0:
                for _ in range(45):
                    mid=(lo+hi)/2;fm=derivative(mid)
                    if f0*fm<=0:hi=mid
                    else:lo=mid;f0=fm
                critical.append((lo+hi)/2)
        samples=[(q,norm(q)) for q in sorted(set(angles+critical))];reach=max(v for q,v in samples);low=min(v for q,v in samples)
    if soft>0 and dist>reach-soft:
        z=min(2*soft,max(0.,dist-reach+soft));dist=reach-soft+z-z*z/(4*soft);dist=max(0.,dist)
    elif stretch and circular and dist>reach and reach>EPS:
        # The uniform parent scales both child offset and tip. Blend the scale
        # separately, solve the full target before blending rotation.
        factor=1+(dist/reach-1)*mix;p[5]*=factor;p[6]*=factor;A=axes(0,p[5],p[6],p[7],p[8]);ox,oy=mul(A,cx,cy);base=math.hypot(ox,oy);xx=A[0]**2+A[2]**2;reach=base+abs(radius)*math.sqrt(xx);low=abs(base-abs(radius)*math.sqrt(xx))
    wanted=max(low,min(reach,dist));candidates=[]
    if circular:
        l=abs(radius)*math.sqrt(xx);cos=max(-1.,min(1.,(wanted*wanted-base*base-l*l)/(2*base*l)))
        off=math.atan2(cy,cx);q=math.acos(cos)
        candidates=[off+sign*q-c[7]-(math.pi if radius<0 else 0.) for sign in (1,-1)]
    else:
        # Bracket roots on the 1D smooth distance function, then bisect. For
        # unreachable targets choose the nearest extremum; no length stretching.
        for (q0,n0),(q1,n1) in zip(samples,samples[1:]):
            f0=n0-wanted;f1=n1-wanted
            if abs(f0)<1e-9:candidates.append(q0)
            if f0*f1<0:
                lo,hi=q0,q1
                for _ in range(42):
                    mid=(lo+hi)*.5;fm=norm(mid)-wanted
                    if f0*fm<=0:hi=mid
                    else:lo=mid;f0=fm
                candidates.append((lo+hi)*.5)
        if not candidates:
            q=min(samples,key=lambda z:abs(z[1]-wanted))[0];lo,hi=q-TAU/64,q+TAU/64
            for _ in range(35):
                x=(2*lo+hi)/3;y=(lo+2*hi)/3
                if abs(norm(x)-wanted)<abs(norm(y)-wanted):hi=y
                else:lo=x
            candidates=[(lo+hi)/2]
    def score(q):
        vx,vy=vec(q);cross=ox*(vy-oy)-oy*(vx-ox);actual=1 if cross>=0 else -1
        # Bend direction is evaluated in the actual parent space, including reflection.
        return (0 if actual==bend or abs(cross)<1e-9 else 1,abs(norm(q)-wanted),abs(wrap(q-c[4])))
    q=min(candidates,key=score);vx,vy=vec(q);pr=theta-math.atan2(vy,vx)
    p[4]+=wrap(pr-p[4])*mix;c[4]+=wrap(q-c[4])*mix
    return p,c
