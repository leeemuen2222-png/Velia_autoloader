"""Original SKEL %45 native affine animation/constraint solver.
Preserved from the supplied complete %45 project (non-editor class only).
"""
import math,time
from bisect import bisect_left,bisect_right
from collections import OrderedDict
from .affine import evaluate,sample_records,point,weighted,axes,mul
from .animation import track_value,ease
from .ik import applied_row,one_bone,two_bone

def wrap(a):return math.remainder(a,math.tau)
def rot(m,r):
    a,b,c,d,x,y=m;co,si=math.cos(r),math.sin(r);return (co*a-si*c,co*b-si*d,si*a+co*c,si*b+co*d,x,y)
def angle(m):return math.atan2(m[2],m[0])
def shift(m,x,y):return (*m[:4],x,y)
def invpoint(m,x,y):
    a,b,c,d,tx,ty=m;det=a*d-b*c
    if abs(det)<1e-12:return None
    return ((d*(x-tx)-b*(y-ty))/det,(-c*(x-tx)+a*(y-ty))/det)
def transform_world(m,target,flags,v):
    local,relative=flags;rr,xx,yy,sx,sy,sh,mr,mt,ms,mh=v
    sign=1 if target[0]*target[3]-target[1]*target[2]>=0 else -1
    rr,sh=math.radians(rr)*sign,math.radians(sh)*sign
    m=rot(m,wrap(angle(target)+rr-(0 if relative else angle(m)))*mr)
    x,y=point(target,xx,yy);m=shift(m,m[4]+(x if relative else x-m[4])*mt,m[5]+(y if relative else y-m[5])*mt)
    a,b,c,d,x,y=m
    for j,offset in ((0,sx),(1,sy)):
        length=math.hypot((a,b)[j],(c,d)[j]);tlen=math.hypot(target[j],target[j+2]);f=1+(tlen-1+offset)*ms if relative else (length+(tlen-length+offset)*ms)/length if length>1e-12 else 1
        if j==0:a*=f;c*=f
        else:b*=f;d*=f
    h=wrap(math.atan2(target[3],target[1])-angle(target)-math.pi/2)
    own=wrap(math.atan2(d,b)-math.atan2(c,a)-math.pi/2)
    r=math.atan2(d,b)+wrap(h+sh-(0 if relative else own))*mh;l=math.hypot(b,d)
    return (a,l*math.cos(r),c,l*math.sin(r),x,y)

def compose(row,parent=None):
    _,_,x,y,r,sx,sy,hx,hy,mode,_=row
    local=axes(r,sx,sy,hx,hy)
    if parent is None:return (*local,x,y)
    a,b,c,d,_,_=parent;wx,wy=point(parent,x,y)
    if mode==0:mat=mul((a,b,c,d),local)
    elif mode==1:mat=local
    elif mode==2:
        ss=a*a+c*c
        if ss>1e-4:
            f=abs(a*d-b*c)/ss;b=c*f;d=a*f;pr=math.atan2(c,a)
        else:a=c=0.;pr=math.pi/2-math.atan2(d,b)
        mat=mul((a,-b,c,d),axes(r-pr,sx,sy,hx,hy))
    elif mode in (3,4):
        co,si=math.cos(r),math.sin(r);u=a*co+b*si;v=c*co+d*si;n=math.hypot(u,v)
        u,v=(u/n,v/n) if n>1e-5 else (0.,0.)
        sign=-1. if mode==3 and a*d-b*c<0 else 1.
        mat=mul((u,-v*sign,v,u*sign),axes(0,sx,sy,hx,hy))
    else:raise ValueError('Unsupported transform mode')
    return (*mat,wx,wy)

def path_curves(vertices,closed):
    v=list(vertices[1:])+list(vertices[:2]) if closed else list(vertices[1:-1])
    return [tuple(v[i:i+4]) for i in range(0,len(v)-3,3)]

def cubic(curve,t):
    a,b,c,d=curve;u=1-t
    x,y=(u**3*a[k]+3*u*u*t*b[k]+3*u*t*t*c[k]+t**3*d[k] for k in (0,1))
    dx,dy=(3*(u*u*(b[k]-a[k])+2*u*t*(c[k]-b[k])+t*t*(d[k]-c[k])) for k in (0,1))
    if abs(dx)+abs(dy)<1e-12:dx,dy=d[0]-a[0],d[1]-a[1]
    return x,y,math.atan2(dy,dx)

def path_points(vertices,closed):
    return [cubic(c,j/64)[:2] for i,c in enumerate(path_curves(vertices,closed)) for j in range(65) if j or not i]

def path_sampler(points,closed):
    # Polyline arc-length table for the constant-speed mode.
    clean=[points[0]]
    for p in points[1:]:
        if math.dist(p,clean[-1])>1e-12:clean.append(p)
    points=clean
    if len(points)==1:return 0.,lambda d:(*points[0],0.)
    distances=[0.]
    for a,b in zip(points,points[1:]):distances.append(distances[-1]+math.dist(a,b))
    length=distances[-1]
    def sample(d):
        if closed and length>0:d%=length
        i=max(1,min(len(points)-1,bisect_left(distances,d)));a,b=points[i-1:i+1];span=distances[i]-distances[i-1];t=(d-distances[i-1])/span
        return (a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t,math.atan2(b[1]-a[1],b[0]-a[0]))
    return length,sample

def authored_path_sampler(curves,closed,lengths):
    # Non-constant-speed paths use authored cumulative curve lengths.
    ends=list(lengths[:len(curves)])
    if len(ends)!=len(curves) or any(b<=a for a,b in zip([0.]+ends,ends)):
        raise ValueError('Invalid authored path lengths')
    length=ends[-1]
    def sample(d):
        if closed:d%=length
        if d<0 or d>length:
            before=d<0;x,y,a=cubic(curves[0 if before else -1],0. if before else 1.);delta=d if before else d-length
            return x+math.cos(a)*delta,y+math.sin(a)*delta,a
        i=min(len(curves)-1,bisect_left(ends,d));lo=ends[i-1] if i else 0.
        return cubic(curves[i],(d-lo)/(ends[i]-lo))
    return length,sample

def deform_weights(weights,frames,t):
    """Spine 3.8 stores sparse XY offsets, per influence for weighted meshes."""
    if not frames or t<frames[0][0]:return weights
    i=bisect_right([f[0] for f in frames],t)-1
    a=frames[i][1];b=a;u=0.
    if i+1<len(frames):
        b=frames[i+1][1];u=ease((t-frames[i][0])/max(1e-12,frames[i+1][0]-frames[i][0]),frames[i][2])
    if not a[1] and not b[1]:return weights
    length=2*sum(map(len,weights))
    for start,values in (a,b):
        if start<0 or start+len(values)>length:raise ValueError('Deform span exceeds attachment vertices')
    def offset(k,rec):
        start,values=rec;idx=k-start
        return values[idx] if 0<=idx<len(values) else 0.
    k=0;out=[]
    for vertex in weights:
        row=[]
        for bone,x,y,w in vertex:
            dx=offset(k,a)*(1-u)+offset(k,b)*u;dy=offset(k+1,a)*(1-u)+offset(k+1,b)*u;k+=2
            row.append((bone,x+dx,y+dy,w))
        out.append(tuple(row))
    return tuple(out)

class NativeModel:
    def __init__(self,raw,parse):
        self.records=[];self.meshes=[];self.constraints=[];self.animations={};self.slots=[];self.extra={}
        self.version,self.bones,self.regions=parse(raw,constraint_report=self.constraints,compatibility=[],meshes=self.meshes,all_attachments=True,affine_report=self.records,animation_tracks=self.animations,slot_report=self.slots,native_extra=self.extra)
        self.meshmap=dict(self.meshes);self.children=[[] for _ in self.bones]
        for i,b in enumerate(self.bones):
            if b.parent>=0:self.children[b.parent].append(i)
        counters={};self.ordered=[]
        for r in self.constraints:
            k=r[0];j=counters.get(k,0);counters[k]=j+1;self.ordered.append((r,j))
        self.ordered.sort(key=lambda v:v[0][2]);self.cache=OrderedDict();self.pose_cache=OrderedDict()
        if len({r[0][2] for r in self.ordered})!=len(self.ordered):raise ValueError('Duplicate native constraint order')
        total_vertices=sum(len(v[4]) for _,v in self.meshes)+4*len(self.regions)
        self.frame_estimate45=max(1024,total_vertices*160+len(self.records)*320+len(self.regions)*256)
        self.cache_limit=min(3600,max(1,(512*1024**2)//self.frame_estimate45))
    def frame(self,name=None,t=0.,skin='default',gpu=False):
        key=(name,t,skin,gpu)
        if key in self.cache:self.cache.move_to_end(key);return self.cache[key]
        deform=self.extra.get('deform',{}).get(name,{})
        def deformed(token,weights):
            # A linked mesh only inherits the parent's timeline when requested.
            seen=set()
            while token in self.extra.get('linked',{}) and token not in seen:
                seen.add(token);parent_skin,parent_key,inherit=self.extra['linked'][token]
                if not inherit:break
                token=(parent_skin,token[1],parent_key)
            return deform_weights(weights,deform.get(token),t)
        anim=self.animations.get(name);rows=sample_records(self.records,anim,t);m=evaluate(rows);notes=set();keys=[s[4] for s in self.slots];colors=[s[3] for s in self.slots];order=list(range(len(keys)));tracks={}
        if anim:
            for g,i,typ,frames in anim['tracks']:
                if g=='slot':
                    v=track_value(frames,t,'step' if typ==0 else 'color')
                    if typ==0 and frames and t>=frames[0][0]:keys[i]=v
                    elif typ!=0 and v is not None:colors[i]=v
                elif g=='draw' and frames[0][0]<=t:
                    new=[None]*len(keys);moved=set()
                    for j,off in frames[0][1]:
                        if off>=2**31:off-=2**32
                        if 0<=j+off<len(new):new[j+off]=j;moved.add(j)
                    rest=iter(i for i in range(len(new)) if i not in moved);order=[next(rest) if v is None else v for v in new]
                else:tracks[g,i,typ]=track_value(frames,t,'ik' if g=='ik' else 'number')
        # Applied transforms are tracked independently from setup/timeline locals.
        # World constraints invalidate them; local constraints recover from the
        # current matrix on demand. Descendants follow the changed parent.
        applied=[list(r) for r in rows];valid=[True]*len(rows)
        def get_applied(i):
            if not valid[i]:
                p=rows[i][1];applied[i]=applied_row(applied[i],m[i],m[p] if p>=0 else None);valid[i]=True
            return list(applied[i])
        def update(i,new,local=None):
            m[i]=new;valid[i]=local is not None
            if local is not None:applied[i]=list(local)
            stack=list(self.children[i])
            while stack:
                child=stack.pop();m[child]=compose(rows[child],m[rows[child][1]]);applied[child]=list(rows[child]);valid[child]=True;stack.extend(self.children[child])
        active_bones=set(self.extra.get('skin_bones',{}).get(skin,[]))
        for i in tuple(active_bones):
            while rows[i][1]>=0:i=rows[i][1];active_bones.add(i)
        enabled=[]
        for i,row in enumerate(rows):enabled.append((not row[10] or i in active_bones) and (row[1]<0 or enabled[row[1]]))
        for rec,j in self.ordered:
            kind,n,_,required,ids,target,details,_=rec
            if required and j not in self.extra['skin_constraints'].get((skin,kind),[]):continue
            if not ids or not all(enabled[i] for i in ids) or not enabled[self.slots[target][2] if kind=='Path' else target]:continue
            if kind=='Transform':
                flags,vals=details;v=list(vals);mix=tracks.get(('transform',j,0))
                if mix is not None:v[6:]=mix
                for i in ids:
                    if flags[0]:
                        try:a=get_applied(i);b=get_applied(target)
                        except ValueError:notes.add('singular applied transform; local constraint skipped');continue
                        rr,x,y,sx,sy,sh,mr,mt,ms,mh=v;rel=flags[1]
                        a[4]+=wrap(b[4]+math.radians(rr)-(0 if rel else a[4]))*mr
                        for k,off in ((2,x),(3,y)):a[k]+=(b[k]+off-(0 if rel else a[k]))*mt
                        for k,off in ((5,sx),(6,sy)):a[k]=a[k]*(1+(b[k]-1+off)*ms) if rel else a[k]+(b[k]+off-a[k])*ms
                        a[8]+=wrap(b[8]+math.radians(sh)-(0 if rel else a[8]))*mh
                        p=a[1];new=compose(a,m[p] if p>=0 else None)
                        update(i,new,a)
                    else:update(i,transform_world(m[i],m[target],flags,v))
            elif kind=='IK':
                (mix,soft),bend,(compress,stretch,uniform)=details;v=tracks.get(('ik',j,0))
                if v is not None:mix,soft,bend,compress,stretch=v
                if not mix:continue
                tx,ty=m[target][4:];i=ids[0];a=m[i];dx,dy=tx-a[4],ty-a[5];dist=math.hypot(dx,dy)
                try:
                    ar=get_applied(i);p=ar[1];parent=m[p] if p>=0 else None
                    if len(ids)==1:
                        nr=one_bone(ar,parent,a,(tx,ty),self.bones[i].length,mix,compress,stretch,uniform,compose)
                        update(i,compose(nr,parent),nr);continue
                    if len(ids)==2 and rows[ids[1]][1]==i:
                        ci=ids[1];cr=get_applied(ci);result=two_bone(ar,cr,parent,(tx,ty),self.bones[ci].length,mix,bend,stretch,soft,compose)
                        if result is not None:
                            nr,nc=result;update(i,compose(nr,parent),nr);update(ci,compose(nc,m[i]),nc);continue
                except ValueError:notes.add('singular IK; compatibility fallback')
                if len(ids)==1:
                    length=abs(self.bones[i].length)*math.hypot(a[0],a[2]);f=1.
                    if length>1e-8 and ((compress and dist<length) or (stretch and dist>length)):f=1+(dist/length-1)*mix
                    a=(a[0]*f,a[1]*(f if uniform else 1),a[2]*f,a[3]*(f if uniform else 1),*a[4:]);update(i,rot(a,wrap(math.atan2(dy,dx)-angle(a))*mix))
                elif len(ids)==2:
                    child=ids[1];b=m[child];l1=math.dist(a[4:],b[4:]);l2=abs(self.bones[child].length)*math.hypot(b[0],b[2]);reach=l1+l2
                    if min(l1,l2)<1e-8:notes.add('degenerate two-bone IK');continue
                    if soft>0 and dist>reach-soft:
                        # Quadratic ease from the soft range to the maximum reach.
                        z=min(2*soft,max(0.,dist-(reach-soft)));dist=reach-soft+z-z*z/(4*soft)
                    elif stretch and dist>reach and abs(abs(rows[i][5])-abs(rows[i][6]))<1e-4:
                        f=1+(dist/reach-1)*mix;a=(a[0]*f,a[1]*(f if uniform else 1),a[2]*f,a[3]*(f if uniform else 1),*a[4:]);update(i,a);l1=math.dist(m[i][4:],m[child][4:]);l2=abs(self.bones[child].length)*math.hypot(m[child][0],m[child][2])
                    d=max(abs(l1-l2)+1e-8,min(l1+l2-1e-8,dist));theta=math.atan2(dy,dx);beta=math.acos(max(-1,min(1,(d*d+l1*l1-l2*l2)/(2*d*l1))))*bend
                    current=math.atan2(m[child][5]-a[5],m[child][4]-a[4]);update(i,rot(m[i],wrap(theta-beta-current)*mix));b=m[child];gx=a[4]+d*math.cos(theta);gy=a[5]+d*math.sin(theta);update(child,rot(b,wrap(math.atan2(gy-b[5],gx-b[4])-angle(b))*mix));notes.add('two-bone IK compatibility approximation')
                else:notes.add('unsupported IK chain')
            elif kind=='Path':
                p=self.extra['paths'].get((skin,target,keys[target])) or self.extra['paths'].get(('default',target,keys[target]))
                if not p:continue
                closed,constant,weights,lengths=p;token=(skin,target,keys[target]) if (skin,target,keys[target]) in self.extra['paths'] else ('default',target,keys[target]);verts=weighted(m,deformed(token,weights));curves=path_curves(verts,closed)
                if not curves:notes.add('degenerate path');continue
                if constant:length,sampler=path_sampler(path_points(verts,closed),closed)
                else:
                    try:length,sampler=authored_path_sampler(curves,closed,lengths)
                    except ValueError:notes.add('invalid authored path lengths; path skipped');continue
                pm,sm,rm=details[0];rr,pos,spacing,mr,mt=details[1];v=tracks.get(('path',j,0));pos=v[0] if v is not None else pos;v=tracks.get(('path',j,1));spacing=v[0] if v is not None else spacing;v=tracks.get(('path',j,2));mr,mt=v if v is not None else (mr,mt)
                if pm==1:pos*=length
                for i in ids:
                    a=m[i];bl=abs(self.bones[i].length)*math.hypot(a[0],a[2]);step=spacing*length if sm==2 else spacing+bl if sm==0 else spacing;x,y,r=sampler(pos);X,Y,_=sampler(pos+step)
                    if rm!=0:r=math.atan2(Y-y,X-x)
                    if rm==2 and bl>1e-8:
                        f=1+(math.dist((x,y),(X,Y))/bl-1)*mr;a=(a[0]*f,a[1],a[2]*f,a[3],*a[4:])
                    a=rot(a,wrap(r+math.radians(rr)-angle(a))*mr);update(i,shift(a,a[4]+(x-a[4])*mt,a[5]+(y-a[5])*mt));pos+=step
                notes.add('path constraint compatibility approximation')
        geometry=[];rank={v:i for i,v in enumerate(order)};active={(a[-5],a[-2]) for a in self.regions if a[-3]==skin}
        for j,(slot,source,attachment_key,path,color,uv,tri,weights) in enumerate(self.static_geometry()):
            if attachment_key!=keys[slot] or source!=(skin if (slot,attachment_key) in active else 'default') or not enabled[self.slots[slot][2]]:continue
            weights=deformed((source,slot,attachment_key),weights)
            geometry.append((j if gpu else slot,path,weights if gpu else weighted(m,weights),uv,tri,color,colors[slot]))
        geometry.sort(key=lambda a:rank[self.regions[a[0]][-5] if gpu else a[0]])
        clips=self.extra.get('clips',{})
        if clips and not gpu:
            from .clip import triangulate,clip_geometry
            by_slot={g[0]:g for g in geometry};geometry=[];clip=None;end=None
            for slot in order:
                token=(skin,slot,keys[slot])
                if token not in clips:token=('default',slot,keys[slot])
                if clip is None and token in clips and enabled[self.slots[slot][2]]:
                    end,w=clips[token]
                    try:clip=triangulate(weighted(m,deformed(token,w)))
                    except ValueError:notes.add('Invalid clipping polygon; ignored');clip=None;end=None
                    # The clipping attachment itself is never drawn.
                    continue
                g=by_slot.get(slot)
                if g is not None:
                    if clip is not None:
                        _,path,pts,uv,tri,co,col=g;pts,uv,tri=clip_geometry(pts,uv,tri,clip)
                        if tri:geometry.append((slot,path,pts,uv,tri,co,col))
                    else:geometry.append(g)
                if slot==end:clip=None;end=None
        result=(m,geometry,sorted(notes));self.cache[key]=result
        while len(self.cache)>getattr(self,"cache_limit",240):self.cache.popitem(last=False)
        return result
    def static_geometry(self):
        if hasattr(self,'geometry42'):return self.geometry42
        self.geometry42=[]
        for j,a in enumerate(self.regions):
            slot,_,source,k,_=a[-5:]
            if j in self.meshmap:
                bone,path,color,col,uv,tri,weights=self.meshmap[j]
            else:
                bone,path,r,x,y,sx,sy,w,h,color,col=a[:11];co,si=math.cos(math.radians(r)),math.sin(math.radians(r));weights=[]
                for u,v in ((-.5,.5),(.5,.5),(.5,-.5),(-.5,-.5)):
                    u*=w*sx;v*=h*sy;weights.append(((bone,x+co*u-si*v,y+si*u+co*v,1.),))
                uv=((0,0),(1,0),(1,1),(0,1));tri=(0,1,2,0,2,3)
            self.geometry42.append((slot,source,k,path,color,uv,tri,weights))
        return self.geometry42

