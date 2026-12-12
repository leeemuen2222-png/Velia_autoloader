"""V63 reduced-coordinate planar articulated dynamics.

The mass matrix is assembled from segment COM Jacobians and spin inertia.
A held point removes translation; in flight the system COM removes translation.
No mesh, animation data or GL state is changed by this solver.
"""
import math
import numpy as np
from .vector_dynamics import Vec2, NodeVectorState, bone_origin, bone_tip

# Approximate stylised character mass fractions; not anthropometric claims.
MASS_PROFILE = {'F_Hip': .20, 'F_Breast': .23, 'F_Head': .10,
                'F_Leg': .105, 'F_Calf': .052, 'F_Shoes': .018,
                'F_Arm': .028, 'F_Forearm': .017, 'F_Hand': .010}

class ArticulatedSolver:
    def __init__(self, rig):
        self.rig = rig
        self.joints = sorted(rig.dynamic)
        self.parts = []
        for name, mass in MASS_PROFILE.items():
            names = (name,) if name in ('F_Hip','F_Breast','F_Head') else (name+'_R',name+'_L')
            for n in names:
                if n in rig.ids:
                    self.parts.append((rig.ids[n], mass))
        for group in ('ears','hair'):
            self.parts.extend((i,.002) for i in rig.groups[group])
        if 'F_Hip' not in rig.ids and 'F_Body' in rig.ids:
            self.parts.append((rig.ids['F_Body'],.20))
        if self.parts and not any(name in rig.ids for name in ('F_Hip','F_Body','F_Breast')):
            if not any(i==rig.seat_index for i,m in self.parts):
                self.parts.append((rig.seat_index,.43))
        if not self.parts:
            # No reliable anatomy: use a bounded rigid-body approximation
            # rather than assigning arbitrary joints and flexion constraints.
            candidates = sorted(range(len(rig.bones)),key=lambda i:abs(rig.bones[i].length or 0.),reverse=True)[:12]
            self.parts = [(i,max(1.,abs(rig.bones[i].length or 0.))) for i in candidates] or [(0,1.)]
        total = sum(m for _,m in self.parts)
        self.parts = [(i,m/total*rig.mass_scale) for i,m in self.parts]
        self.ancestors = {}
        for i in range(len(rig.bones)):
            path = set(); p = i
            while p >= 0 and p not in path:
                path.add(p)
                p = rig.followers.get(p,rig.parents[p])
            self.ancestors[i] = path
        self.last_matrix = None
        self.last_com = None
        self.last_inertia = 0.

    def centres(self, mats):
        # Head and trunk controls start near an anatomical joint; distribute
        # their mass along the authored segment, rather than at the hip alone.
        return [(i,m,bone_tip(self.rig.bones[i],mats[i],.45)) for i,m in self.parts]

    def com(self, mats):
        parts = self.centres(mats)
        total = sum(m for _,m,_ in parts)
        return Vec2(sum(m*p.x for _,m,p in parts)/total,
                    sum(m*p.y for _,m,p in parts)/total)

    def _jac(self, i, p, mats):
        # Derivatives in world space before removal of anchor translation.
        j = np.zeros((2,1+len(self.joints)))
        j[:,0] = (-p.y,p.x)
        ancestors = self.ancestors[i]
        for k, idx in enumerate(self.joints,1):
            if idx in ancestors:
                o = bone_origin(mats[idx]); d = p-o
                j[:,k] = (-d.y,d.x)
        return j

    def _mass_terms(self,mats):
        r=self.rig; n=1+len(self.joints)
        parts=self.centres(mats)
        jac=[self._jac(i,p,mats) for i,m,p in parts]
        total=sum(m for i,m,p in parts)
        if r.grab_held and r.grab_bone in r.ids:
            i=r.ids[r.grab_bone]; anchor=r.pin_point(mats)
            ref=self._jac(i,anchor,mats)
        else:
            ref=sum((m*j for (_,m,_),j in zip(parts,jac)),np.zeros((2,n)))/total
        M=np.zeros((n,n)); Js=[]
        for (i,m,p),j in zip(parts,jac):
            j=j-ref; Js.append(j)
            M+=m*(j.T@j)
            b=r.bones[i]; a=mats[i]
            length=max(8.*r.model_unit_factor,abs(float(b.length or 0.))*math.hypot(a[0],a[2]))
            spin=np.array([1.]+[float(k in self.ancestors[i]) for k in self.joints])
            M+=m*length**2/12.*np.outer(spin,spin)
        # Small positive diagonal models unrepresented soft tissue and avoids
        # singularities at massless decorative controls.
        M+=np.diag([.5]+[.25]*len(self.joints))*r.mass_scale*r.model_unit_factor**2
        return M,parts,Js

    def bounds(self,i,base):
        r=self.rig; name=r.bones[i].name
        group=next(g for g,indices in r.groups.items() if i in indices)
        lo,hi,_,_=r._joint_context(i,group)
        if name.startswith(('F_Calf_','F_Forearm_')):
            side=name[-1]; leg=name.startswith('F_Calf_')
            u=r.ids.get(('F_Leg_' if leg else 'F_Arm_')+side)
            end=r.ids.get(('F_Shoes_' if leg else 'F_Hand_')+side)
            if u is not None and end is not None:
                a=bone_origin(base[i])-bone_origin(base[u])
                b=bone_origin(base[end])-bone_origin(base[i])
                rest=math.atan2(a.cross(b),a.dot(b))
                # Model-specific flexion convention from Relax pose: both
                # knees negative; elbows mirrored. Allow slight extension.
                if r.legacy_roles:
                    sign=-1 if leg or side=='R' else 1
                elif abs(rest)>math.radians(3):
                    sign=1 if rest>0 else -1
                else:
                    # Straight imported joints have no reliable flexion sign.
                    return lo,hi
                lower,upper=sorted((sign*math.radians(-8),sign*math.radians(145)))
                lo=max(lo,lower-rest); hi=min(hi,upper-rest)
                if lo>hi: lo=hi=min(max(0.,lower-rest),upper-rest)
        return lo,hi

    def step(self,dt,base,force,suspended,screen_units=1.5):
        r=self.rig; mats=r.modified_matrices(base)
        M,parts,Js=self._mass_terms(mats); self.last_matrix=M
        self.last_com=self.com(mats); self.last_inertia=float(M[0,0])
        v=np.array([r.root_omega]+[r.state[i][1] for i in self.joints])
        # Gravity and cursor acceleration are in model units / second².
        f=np.array([force.x,force.y])/max(.01,screen_units) if suspended else np.zeros(2)
        Q=sum((m*(j.T@f) for (_,m,_),j in zip(parts,Js)),np.zeros(len(v)))
        # Directional derivative of the COM Jacobians (Jdot*qdot) accounts
        # for convective acceleration and inter-segment inertial reactions.
        if np.max(np.abs(v))>1e-4:
            eps=1e-4; saved_root=r.root_angle
            saved=[r.state[i][0] for i in self.joints]
            try:
                r.root_angle+=eps*v[0]
                for k,i in enumerate(self.joints,1): r.state[i][0]+=eps*v[k]
                _,_,next_j=self._mass_terms(r.modified_matrices(base))
            finally:
                r.root_angle=saved_root
                for i,a in zip(self.joints,saved): r.state[i][0]=a
            for (_,m,_),j,nj in zip(parts,Js,next_j):
                Q-=m*j.T@((nj-j)@v/eps)
        # Held pendulum: weak air resistance on gross rotation, with
        # internal joint damping applied only to relative angular motion.
        # Legacy root damping is scaled rather than overwriting user presets.
        damping=np.zeros(len(v))
        damping[0]=min(.45, max(.06, r.vector_root_damping*.065)) if r.grab_held else (.15 if suspended else 6.)
        if not suspended:
            Q[0]-=M[0,0]*18.*math.remainder(r.root_angle,math.tau)
        elif r.grab_held and r.grab_role=='body':
            Q[0]-=M[0,0]*2.*math.remainder(r.root_angle,math.tau)
        for k,i in enumerate(self.joints,1):
            group=next(g for g,indices in r.groups.items() if i in indices)
            _,_,motor,_=r._joint_context(i,group)
            stiffness=(.7 if suspended else 24.)*motor*max(.1,r.spring/17.)
            if group in ('ears','hair'): stiffness=max(stiffness,12.)
            Q[k]-=M[k,k]*stiffness*r.state[i][0]
            # Preserve swing energy in major joints, but retain stronger
            # damping for small decorative controls and on ground contact.
            rate = (2.8 if group in ('ears','hair') else .65) if r.grab_held else (2.8 if suspended else 8.)
            damping[k]=rate*max(.1,r.damping/7.)
        # Implicit diagonal damping is stable even when a light limb is held.
        A=M+dt*np.diag(np.diag(M)*damping)
        v=np.linalg.solve(A,M@v+dt*Q)
        # Joint-limit impulses operate on the full inverse mass matrix, so
        # stopping a knee transfers angular momentum to the rest of the rig.
        inv=np.linalg.inv(A)
        limits=[self.bounds(i,base) for i in self.joints]
        for _ in range(5):
            for k,(i,(lo,hi)) in enumerate(zip(self.joints,limits),1):
                a=r.state[i][0]
                target=max((lo-a)/dt,min((hi-a)/dt,v[k]))
                if abs(target-v[k])>1e-9:
                    v+=inv[:,k]*((target-v[k])/inv[k,k])
        v=np.clip(v,-12.,12.)
        r.root_omega=float(v[0]); r.root_angle=math.remainder(r.root_angle+dt*v[0],math.tau)
        for k,(i,(lo,hi)) in enumerate(zip(self.joints,limits),1):
            a=r.state[i][0]+dt*v[k]; clamped=max(lo,min(hi,a))
            r.state[i][:]=[clamped,float(v[k]) if abs(a-clamped)<1e-8 else 0.]
        r.activity=1. if suspended else max(0.,r.activity-dt*5.)
        for (i,m,p),j in zip(parts,Js):
            x,y=j@v; vel=Vec2(float(x),float(y))
            r.node_vectors[i]=NodeVectorState(p,vel,vel*m,Vec2(*f),Vec2(0.,-abs(f[1])*m),m)

    def landing_impulse(self,base,downward_speed,gain,screen_units=1.5):
        """Approximate one-point floor impulse, coupled through all joints.

        PetPhysics still owns the horizontal platform collider and stops the
        translational fall; this computes only the relative angular response.
        """
        r=self.rig; mats=r.modified_matrices(base)
        M,parts,Js=self._mass_terms(mats)
        total=sum(m for _,m,_ in parts)
        mean=sum((m*self._jac(i,p,mats) for i,m,p in parts),np.zeros_like(Js[0]))/total
        options=[]
        for i,m,p in parts:
            for pt in (bone_origin(mats[i]),bone_tip(r.bones[i],mats[i])):
                options.append((pt.y,i,pt))
        _,i,point=min(options,key=lambda a:a[0]); J=self._jac(i,point,mats)-mean
        v=np.array([r.root_omega]+[r.state[k][1] for k in self.joints]); inv=np.linalg.inv(M)
        normal=J[1]; tangent=J[0]
        approach=float(normal@v)-downward_speed/max(.01,screen_units)
        impulse=max(0.,-approach*(1.+r.restitution)/(1./total+normal@inv@normal))*min(1.,gain)
        v+=inv@normal*impulse
        friction=float(np.clip(-(tangent@v)/(1./total+tangent@inv@tangent),-r.friction*impulse,r.friction*impulse))
        v+=inv@tangent*friction
        v=np.clip(v,-12.,12.);r.root_omega=float(v[0])
        for k,j in enumerate(self.joints,1): r.state[j][1]=float(v[k])
        r._last_contact=(i,);r.activity=1.
