"""Original SKEL %45 Spine 3.8 binary parser."""
import math,struct,uuid
from dataclasses import dataclass,field

@dataclass
class Bone:
    name: str; parent: int; x: float; y: float; r: float; initial: float
    wx: float = 0; wy: float = 0; a: float = 0; length: float = 0
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)

def parse(data, *, constraint_report=None, compatibility=None, meshes=None, all_attachments=False, states=None, animation_tracks=None, slot_report=None, affine_report=None, native_layout=None, native_extra=None):
    notes = []
    def note(msg):
        if compatibility is None: raise ValueError(msg)
        if msg not in notes: notes.append(msg)
    p = 0
    def read(fmt):
        nonlocal p
        v = struct.unpack_from('>'+fmt, data, p)[0]; p += struct.calcsize(fmt); return v
    def u(): return read('B')
    def n():
        v=0
        for i in range(5):
            b=u(); v |= (b&127) << (7*i)
            if b<128: return v
        raise ValueError('Invalid varint')
    def f():
        v=read('f')
        if not math.isfinite(v): raise ValueError('Invalid float')
        return v
    def s():
        nonlocal p
        k=n()
        if not k: return None
        if p+k-1>len(data): raise ValueError('Truncated string')
        v=data[p:p+k-1].decode(); p+=k-1; return v
    def count():
        k=n()
        if k>10000: raise ValueError('Too many entries')
        return k
    s(); version=s()
    if not version or not version.startswith('3.8.') or version=='3.8.75': raise ValueError('Requires Spine 3.8 binary')
    for _ in range(4): f()
    extra=u()
    if extra: f(); s(); s()
    string_count_pos=p
    strings=[None]+[s() for _ in range(count())]
    if native_layout is not None:native_layout.update(strings=strings,string_count_pos=string_count_pos,string_end=p,bones=[],slots=[],regions={},attachment_types={},refs=[],bone_records=[],slot_records=[],skin_records={},attachment_records={},attachment_timeline_refs=[],draw_records=[],deform_refs=[])
    def ref(): return strings[n()]
    bones=[]; bone_start=p
    for i in range(count()):
        record_start=p; name=s(); parent=n() if i else -1; start=p; r=math.radians(f()); x,y,sx,sy,shx,shy,length=[f() for _ in range(7)]; mode=n(); skin=u()
        if native_layout is not None:native_layout["bones"].append((start,name,parent,r,x,y))
        if extra: read('I')
        if native_layout is not None:native_layout['bone_records'].append((record_start,start,p))
        if parent>=i: raise ValueError('Invalid parent index')
        if sx!=1 or sy!=1 or shx or shy or mode or skin: note('骨骼缩放、剪切、特殊继承或皮肤激活条件已简化为刚性变换')
        bones.append(Bone(name,parent,x,y,r,r,length=length))
        if affine_report is not None: affine_report.append((name,parent,x,y,r,sx,sy,math.radians(shx),math.radians(shy),mode,bool(skin)))
    if not bones: raise ValueError('No bones')
    if len({b.name for b in bones})!=len(bones):raise ValueError('Duplicate bone name')
    if native_layout is not None:native_layout['bone_section']=(bone_start,p);native_layout['nonessential']=bool(extra)
    slots=[]; slot_names=[];slot_styles=[];slot_start=p
    for _ in range(count()):
        record_start=p;name=s(); bone=n(); start=p; color=read('I'); dark=read('I'); ref_start=p; attachment=ref(); ref_end=p; blend=n()
        if native_layout is not None:native_layout['slots'].append((name,bone,start,ref_start,ref_end,color,attachment))
        if native_layout is not None:native_layout['slot_records'].append((record_start,start,p,dark,blend))
        if bone>=len(bones): raise ValueError('Invalid slot bone')
        if blend not in range(4):raise ValueError('Invalid slot blend')
        slot_styles.append((dark,blend))
        slots.append((bone,color,attachment)); slot_names.append(name)
    if len(set(slot_names))!=len(slot_names):raise ValueError('Duplicate slot name')
    if slot_report is not None: slot_report.extend((j,name,bone,col,key) for j,(name,(bone,col,key)) in enumerate(zip(slot_names,slots)))
    if native_layout is not None:native_layout['slot_section']=(slot_start,p)
    # Spine 3.8 constraint records: consume all fields, never treat counts as offsets.
    reports=[]
    def index(limit,kind=None):
        at=p;value=n()
        if value>=limit: raise ValueError('Invalid native index reference')
        if native_layout is not None and kind is not None:native_layout['refs'].append((at,p,kind,value))
        return value
    def flag():
        value=u()
        if value not in (0,1): raise ValueError('Invalid constraint flag')
        return bool(value)
    for kind in ('IK','Transform','Path'):
        for _ in range(count()):
            name=s(); order=n(); skin=flag()
            affected=[index(len(bones),'bone') for _ in range(count())]
            target=index(len(slots) if kind=='Path' else len(bones),'slot' if kind=='Path' else 'bone')
            if kind=='IK':
                values=(f(),f()); bend=read('b')
                if bend not in (-1,1): raise ValueError('Invalid IK bend direction')
                flags=(flag(),flag(),flag())
                details=(values,bend,flags)
            elif kind=='Transform':
                flags=(flag(),flag()); details=(flags,tuple(f() for _ in range(10)))
            else:
                modes=(n(),n(),n())
                if any(v>=limit for v,limit in zip(modes,(2,3,3))): raise ValueError('Invalid path mode')
                details=(modes,tuple(f() for _ in range(5)))
            reports.append((kind,name,order,skin,tuple(affected),target,details,slots[target][0] if kind=='Path' else target))
    if reports and constraint_report is None:
        raise ValueError('Native constraints require explicit rigid import mode')

    skins={}
    if native_extra is not None: native_extra.update(paths={}, skin_bones={}, skin_constraints={}, linked={}, deform={}, clips={}, slot_styles=slot_styles, dark_tracks={}, events={}, event_defs=[])
    def vertices(k, bone):
        if not flag(): return [[(bone,f(),f(),1.)] for _ in range(k)]
        return [[(index(len(bones),'bone'),f(),f(),f()) for _ in range(count())] for _ in range(k)]
    def shorts(): return [read('H') for _ in range(count())]
    def skin_read(name, slots_count, section_start):
        entries={}
        for _ in range(slots_count):
            j=index(len(slots),'slot'); bone,col,active=slots[j]
            for _ in range(count()):
                record_start=p;key=ref(); nm=ref() or key; typ=u()
                if (j,key) in entries:raise ValueError('Duplicate skin attachment')
                if native_layout is not None:native_layout["attachment_types"][name,j,key]=typ
                if typ==0:
                    path=ref() or nm; start=p; vals=tuple(f() for _ in range(7)); color=read('I')
                    if native_layout is not None:native_layout['regions'][name,j,key]=(start,path,vals,color)
                    entries[j,key]=('region',(bone,path,*vals,color,col))
                elif typ==2:
                    path=ref() or nm; color=read('I'); k=count(); uv=[(f(),f()) for _ in range(k)]; tri=shorts(); vs=vertices(k,bone); n()
                    if extra: shorts(); f(); f()
                    if len(tri)%3 or any(i>=k for i in tri): raise ValueError('Invalid mesh triangles')
                    entries[j,key]=('mesh',(bone,path,color,col,uv,tri,vs))
                elif typ==3:
                    path=ref() or nm; color=read('I'); parent_skin=ref() or 'default'; parent_key=ref(); inherit=flag()
                    if native_extra is not None: native_extra['linked'][name,j,key]=(parent_skin,parent_key,inherit)
                    if extra: f(); f()
                    entries[j,key]=('linked',(bone,path,color,col,parent_skin,parent_key))
                elif typ in (1,4,5,6):
                    if typ==4: closed=flag(); constant=flag()
                    if typ==6:end_slot=index(len(slots),'slot')
                    if typ==5: f(); f(); f()
                    else:
                        k=count(); vs=vertices(k,bone)
                        if typ==6 and native_extra is not None:native_extra['clips'][name,j,key]=(end_slot,vs)
                        if typ==4:
                            lengths=[f() for _ in range(k//3)]
                            if native_extra is not None: native_extra['paths'][name,j,key]=(closed,constant,vs,lengths)
                    if extra: read('I')
                    entries[j,key]=('nonvisual',None)
                    note('碰撞框、路径、点或裁剪附件不参与刚性渲染')
                else: raise ValueError(f'Unknown attachment type {typ} at byte {p-1}')
                if native_layout is not None:native_layout['attachment_records'][name,j,key]=(record_start,p)
        if name in skins:raise ValueError('Duplicate skin name')
        skins[name]=entries
        if native_layout is not None:native_layout['skin_records'][name]=(section_start,p)
    at=p;skin_read('default',count(),at)
    named_skin_count_pos=p
    for _ in range(count()):
        name=ref()
        for kind,limit in zip(('bone','IK','Transform','Path'),(len(bones),*(sum(r[0]==k for r in reports) for k in ('IK','Transform','Path')))):
            ids=[index(limit,kind) for _ in range(count())]
            if native_extra is not None:
                if kind=='bone':native_extra['skin_bones'][name]=ids
                else:native_extra['skin_constraints'][name,kind]=ids
        at=p;skin_read(name,count(),at)
    if native_layout is not None:native_layout['named_skin_section']=(named_skin_count_pos,p,len(skins)-1)
    if len(skins)>1: note('命名皮肤已读取，保留可视附件及皮肤来源')
    def resolve(j,key,skin,seen):
        token=(skin,j,key)
        if token in seen: raise ValueError('Linked mesh cycle')
        if skin not in skins or (j,key) not in skins[skin]: raise ValueError(f'Linked mesh parent missing: {skin}/{j}/{key}')
        typ,val=skins[skin][j,key]
        if typ!='linked': return typ,val
        bone,path,color,col,parent_skin,parent_key=val
        typ,parent=resolve(j,parent_key,parent_skin,seen|{token})
        if typ!='mesh': raise ValueError('Linked mesh parent is not a mesh')
        return 'mesh',(bone,path,color,col,*parent[4:])
    regions=[]
    for j,(bone,col,key) in enumerate(slots):
        chosen=next((skin for skin in skins if (j,key) in skins[skin]),None)
        candidates=[(skin,k) for skin,entries in skins.items() for (slot,k) in entries if slot==j] if all_attachments else ([(chosen,key)] if chosen is not None else [])
        if key is not None and chosen is None: note('部分初始附件未找到，已隐藏')
        for skin,k in candidates:
            typ,val=resolve(j,k,skin,set())
            meta=(j,slot_names[j],skin,k,skin==chosen and k==key) if all_attachments else ()
            if typ=='region': regions.append((*val,*meta))
            elif typ=='mesh':
                note('网格及加权网格转换为初始姿态刚性贴图，不保留动态网格变形')
                if meshes is None: raise ValueError('Mesh conversion requires texture context')
                meshes.append((len(regions),val)); regions.append(meta if all_attachments else None)
    if all_attachments and any(not a[-1] for a in regions): note('保留所有可视类型附件；每个原始 Slot 默认仅显示初始附件')
    elif sum(len(v) for v in skins.values())>len(regions): note('非初始显示附件不进入刚性副本')
    events=count(); audio_events=[]
    for _ in range(events):
        ename=ref(); iv=n(); iv=(iv>>1)^-(iv&1); fv=f(); sv=s(); audio=s()
        audio_events.append(audio is not None)
        volume,balance=(f(),f()) if audio is not None else (None,None)
        if native_extra is not None:native_extra['event_defs'].append((ename,iv,fv,sv,audio,volume,balance))
    anim_count_pos=p; animations=count()
    if native_layout is not None:native_layout.update(anim_count_pos=anim_count_pos,anim_start=p,animations=animations)
    if events or animations: note('动画支持刚性预览；网格变形、缩放、剪切及事件不执行')
    if states is not None or animation_tracks is not None:
        if states is None: states={}
        def curve():
            t=u()
            if t==2: return [f() for _ in range(4)]
            if t not in (0,1): raise ValueError('Invalid curve')
            return 'step' if t==1 else 'linear'
        duration=0.0
        def frames(k,read_frame,curved=True):
            nonlocal duration
            result=[]
            for i in range(k):
                t=struct.unpack_from('>f',data,p)[0]; duration=max(duration,t)
                val=read_frame()
                c=curve() if curved and i+1<k else 'linear'
                result.append([t,val,c])
            return result
        def values(k):
            for _ in range(k): f()
        def state_for(skin,keys,colors):
            out=[]
            for a in regions:
                j,_,source,key,_=a[-5:]
                preferred=skin if (j,keys[j]) in skins[skin] else 'default'
                out.append((source==preferred and key==keys[j] and bool(colors[j]&255),colors[j]))
            return out
        keys=[a[2] for a in slots]; colors=[a[1] for a in slots]
        states['Setup / default']=state_for('default',keys,colors)
        for skin in skins:
            if skin!='default': states['Skin / '+skin]=state_for(skin,keys,colors)
        animation_names=set()
        for _ in range(animations):
            name=s()
            if name in animation_names:raise ValueError('Duplicate animation name')
            animation_names.add(name); ak=keys.copy(); ac=colors.copy(); duration=0.; tracks=[]
            for _ in range(count()):
                j=index(len(slots),'slot')
                for _ in range(count()):
                    typ=u(); k=count()
                    if typ not in (0,1,2): raise ValueError('Invalid slot timeline')
                    dark_frames=[]
                    def slot_frame():
                        t=f(); v=ref() if typ==0 else read('I')
                        if typ==0 and native_layout is not None:native_layout['attachment_timeline_refs'].append((j,v))
                        if typ==2: dark_frames.append(read('I'))
                        if t<=0:
                            if typ==0: ak[j]=v
                            else: ac[j]=v
                        return v
                    track=frames(k,slot_frame,typ!=0)
                    tracks.append(['slot',j,typ,track])
                    if typ==2 and native_extra is not None:native_extra['dark_tracks'].setdefault(name,{})[j]=[[a[0],((d&0xffffff)<<8)|255,a[2]] for a,d in zip(track,dark_frames)]
            for _ in range(count()):
                bi=index(len(bones),'bone')
                for _ in range(count()):
                    typ=u(); k=count()
                    if typ not in (0,1,2,3): raise ValueError('Invalid bone timeline')
                    def bone_frame():
                        f(); return [f() for _ in range(1 if typ==0 else 2)]
                    tracks.append(['bone',bi,typ,frames(k,bone_frame)])
            for _ in range(count()):
                ci=index(sum(r[0]=='IK' for r in reports),'IK'); k=count()
                def ik_frame():
                    f(); return [f(),f(),read('b'),u(),u()]
                tracks.append(['ik',ci,0,frames(k,ik_frame)])
            for _ in range(count()):
                ci=index(sum(r[0]=='Transform' for r in reports),'Transform'); tracks.append(['transform',ci,0,frames(count(),lambda:[f() for _ in range(5)][1:])])
            for _ in range(count()):
                ci=index(sum(r[0]=='Path' for r in reports),'Path')
                for _ in range(count()):
                    typ=u(); tracks.append(['path',ci,typ,frames(count(),lambda:[f() for _ in range(3 if typ==2 else 2)][1:])])
            for _ in range(count()):
                skin_names=[k for k in skins if k!='default' or skins[k]];skin_index=index(len(skin_names));skin_name=skin_names[skin_index]
                for _ in range(count()):
                    slot_index=index(len(slots),'slot')
                    for _ in range(count()):
                        attachment_key=ref(); k=count()
                        if (slot_index,attachment_key) not in skins[skin_name]:raise ValueError('Missing deform attachment')
                        if native_layout is not None:native_layout['deform_refs'].append((skin_name,slot_index,attachment_key))
                        def deform():
                            f(); size=n()
                            if size:
                                start=n()
                                if size>len(data)//4 or start>len(data):raise ValueError('Invalid deform span')
                                return (start,tuple(f() for _ in range(size)))
                            return (0,())
                        df=frames(k,deform)
                        if native_extra is not None:
                            native_extra['deform'].setdefault(name,{})[skin_name,slot_index,attachment_key]=df
            for _ in range(count()):
                t=f(); duration=max(duration,t)
                draw_start=p;offsets=[[index(len(slots)),n()] for _ in range(count())]
                if native_layout is not None:native_layout['draw_records'].append((draw_start,p,offsets))
                tracks.append(['draw',0,0,[[t,offsets,'step']]])
            for _ in range(count()):
                et=f();duration=max(duration,et); ei=index(len(audio_events)); iv=n();iv=(iv>>1)^-(iv&1);fv=f()
                override=flag();sv=s() if override else None
                volume,balance=(f(),f()) if audio_events[ei] else (None,None)
                if native_extra is not None:
                    definition=native_extra['event_defs'][ei]
                    native_extra['events'].setdefault(name,[]).append((et,definition[0],iv,fv,sv if override else definition[3],definition[4],volume,balance))
            states['首帧外观 / '+name]=state_for('default',ak,ac)
            if animation_tracks is not None: animation_tracks[name]={'duration':duration,'tracks':tracks,'slots':slots,'slot_names':slot_names}
        if p!=len(data): raise ValueError('Animation inspection did not reach end of file')
    # Animation payload is intentionally not decoded in setup-only mode.
    if not animations and p!=len(data): raise ValueError(f'Unexpected trailing data at byte {p}')
    if states is None and animations and p>=len(data): raise ValueError('Truncated animation payload')
    if compatibility is not None: compatibility.extend(notes)
    if constraint_report is not None: constraint_report.extend(reports)
    fk(bones); return version,bones,regions

def fk(bones):
    for b in bones:
        if b.parent<0: b.wx,b.wy,b.a=b.x,b.y,b.r
        else:
            p=bones[b.parent]; c,s=math.cos(p.a),math.sin(p.a)
            b.wx=p.wx+c*b.x-s*b.y; b.wy=p.wy+s*b.x+c*b.y; b.a=p.a+b.r

