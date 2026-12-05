"""Timeline curves and color interpolation copied from SKEL %45."""
import bisect, math

def wrap(a): return (a+math.pi)%(2*math.pi)-math.pi
def ease(u,c):
    u=max(0.,min(1.,u))
    if c=='step' or c=='Stepped': return float(u>=1)
    if c=='Smoothstep': return u*u*(3-2*u)
    if c=='Minimum jerk': return u**3*(10+u*(-15+6*u))
    if c=='Cosine': return (1-math.cos(math.pi*u))/2
    if isinstance(c,list):
        x1,y1,x2,y2=c
        def b(t,a,z): return 3*(1-t)**2*t*a+3*(1-t)*t*t*z+t**3
        lo,hi=0.,1.
        for _ in range(24):
            m=(lo+hi)/2
            if b(m,x1,x2)<u:lo=m
            else:hi=m
        return b((lo+hi)/2,y1,y2)
    return u

def mix_color(a,b,u):
    return sum(max(0,min(255,round(((a>>k)&255)*(1-u)+((b>>k)&255)*u)))<<k for k in (0,8,16,24))
def track_value(keys,t,kind):
    if not keys or t<keys[0][0]:return None
    i=bisect.bisect_right([k[0] for k in keys],t)-1
    a=keys[i][1]
    if i==len(keys)-1 or kind=='step':return a
    k,n=keys[i],keys[i+1]; u=ease((t-k[0])/max(1e-10,n[0]-k[0]),k[2]); b=n[1]
    if kind=='color':return mix_color(a,b,u)
    if kind=='angle':return [a[0]+math.degrees(wrap(math.radians(b[0]-a[0])))*u]
    if kind=='ik':return [a[0]+(b[0]-a[0])*u,a[1]+(b[1]-a[1])*u,*a[2:]]
    return [x+(y-x)*u for x,y in zip(a,b)]

