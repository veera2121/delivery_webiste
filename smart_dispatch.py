"""Road matrix based insertion; no routing service means no additional offer."""
import os, math
import requests
import logging
from functools import lru_cache
from time import monotonic
from itertools import permutations
logger = logging.getLogger(__name__)


def coords(obj):
    try:
        p = (float(obj.latitude), float(obj.longitude))
        return p if all(math.isfinite(x) for x in p) and abs(p[0]) <= 90 and abs(p[1]) <= 180 else None
    except (AttributeError, ValueError, TypeError):
        return None


GOOGLE_MATRIX_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"


@lru_cache(maxsize=128)
def _google_matrix(points, bucket):
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if not key:
        return None
    def waypoint(p):
        return {"waypoint": {"location": {"latLng": {"latitude": p[0], "longitude": p[1]}}}}
    payload = {"origins": [waypoint(p) for p in points],
               "destinations": [waypoint(p) for p in points],
               "travelMode": "DRIVE", "routingPreference": "TRAFFIC_UNAWARE"}
    headers = {"Content-Type": "application/json", "X-Goog-Api-Key": key,
               "X-Goog-FieldMask": "originIndex,destinationIndex,status,condition,distanceMeters,duration"}
    try:
        response = requests.post(GOOGLE_MATRIX_URL, json=payload, headers=headers, timeout=(3, 5))
        if response.status_code != 200:
            logger.warning("SMART GOOGLE ROUTING FAILED: HTTP %s", response.status_code)
            return None
        data = response.json()
        if not isinstance(data, list):
            return None
        n = len(points)
        d = [[None]*n for _ in points]
        t = [[None]*n for _ in points]
        for e in data:
            i, j = int(e.get("originIndex", 0)), int(e.get("destinationIndex", 0))
            if not (0 <= i < n and 0 <= j < n) or d[i][j] is not None:
                return None
            if e.get("status", {}).get("code", 0) or e.get("condition") != "ROUTE_EXISTS":
                return None
            distance = float(e.get("distanceMeters", 0))
            duration = float(e["duration"].removesuffix("s"))
            if any(not math.isfinite(v) or v < 0 for v in (distance, duration)):
                return None
            d[i][j], t[i][j] = distance, duration
        if any(v is None for m in (d,t) for row in m for v in row):
            return None
        logger.info("SMART GOOGLE ROUTING SUCCESS: %s points", n)
        return d,t
    except Exception as exc:
        logger.warning("SMART GOOGLE ROUTING ERROR: %s", type(exc).__name__)
        return None


def matrix(points):
    if not points or len(points) > 7 or any(p is None for p in points):
        return None
    try:
        normalized = tuple((round(float(lat), 4), round(float(lng), 4)) for lat,lng in points)
        if any(not math.isfinite(lat) or not math.isfinite(lng) or abs(lat)>90 or abs(lng)>180 for lat,lng in normalized):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return _google_matrix(normalized, int(monotonic() // 60))


GOOGLE_ROUTE_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"


def decode_polyline(encoded):
    points=[]; index=0; lat=lng=0
    while index < len(encoded):
        values=[]
        for _ in range(2):
            value=shift=0
            while True:
                if index >= len(encoded) or shift > 30:
                    raise ValueError("Invalid polyline")
                b=ord(encoded[index])-63; index+=1
                if not 0 <= b <= 63: raise ValueError("Invalid polyline")
                value |= (b & 31) << shift
                if b < 32: break
                shift+=5
            values.append(~(value >> 1) if value & 1 else value >> 1)
        lat+=values[0]; lng+=values[1]
        points.append((lat/1e5,lng/1e5))
    return points


@lru_cache(maxsize=128)
def _route_geometry(points, bucket):
    key=os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if not key or len(points)<2: return None
    def waypoint(p):
        return {"location":{"latLng":{"latitude":p[0],"longitude":p[1]}}}
    payload={"origin":waypoint(points[0]),"destination":waypoint(points[-1]),
             "intermediates":[waypoint(p) for p in points[1:-1]],
             "travelMode":"DRIVE","routingPreference":"TRAFFIC_UNAWARE",
             "polylineQuality":"HIGH_QUALITY"}
    try:
        r=requests.post(GOOGLE_ROUTE_URL,json=payload,headers={
            "X-Goog-Api-Key":key,"X-Goog-FieldMask":"routes.polyline.encodedPolyline",
            "Content-Type":"application/json"},timeout=(3,5))
        r.raise_for_status()
        line=decode_polyline(r.json()["routes"][0]["polyline"]["encodedPolyline"])
        return tuple(line) if len(line)>=2 else None
    except Exception as exc:
        logger.warning("SMART ROUTE GEOMETRY FAILED: %s",type(exc).__name__)
        return None


def route_geometry(points):
    return _route_geometry(tuple(points),int(monotonic()//60))


def corridor_distance_m(point, line):
    # Local tangent-plane approximation suitable for short delivery routes.
    scale=111195.0; lon_scale=scale*math.cos(math.radians(point[0]))
    def xy(p): return ((p[1]-point[1])*lon_scale,(p[0]-point[0])*scale)
    best=math.inf
    for a,b in zip(line,line[1:]):
        x,y=xy(a); u,v=xy(b); dx=u-x; dy=v-y
        denom=dx*dx+dy*dy
        f=max(0,min(1,-(x*dx+y*dy)/denom)) if denom else 0
        best=min(best,math.hypot(x+f*dx,y+f*dy))
    return best


def best_route(stops, d, t, stop_seconds, limits=None, max_elapsed=None, max_distance=None):
    best = None
    for seq in permutations(stops):
        seen=set(); arrivals={}; elapsed=distance=0; prev=0; valid=True
        for idx, oid, pickup in seq:
            if not pickup and any(s[1]==oid and s[2] for s in stops) and oid not in seen:
                valid=False; break
            distance += d[prev][idx]; elapsed += t[prev][idx]
            if pickup: seen.add(oid)
            else:
                arrivals[oid]=elapsed
                if limits and oid in limits and elapsed>limits[oid]: valid=False; break
            elapsed += stop_seconds; prev=idx
        if max_elapsed is not None and elapsed > max_elapsed: valid=False
        if max_distance is not None and distance > max_distance: valid=False
        if valid and (best is None or (elapsed,distance)<(best[0],best[1])):
            best=(elapsed,distance,arrivals,seq)
    return best


def picked_up(order):
    return order.status in ("Picked Up", "Started") or order.pickup_status in ("picked_up", "restaurant_confirmed")


def same_customer(a,b):
    return bool(a.customer_id and a.customer_id==b.customer_id and coords(a) is not None and coords(a)==coords(b))


def plan(order, active, rider, settings, deadlines=None, now=None):
    if not settings.smart_batch_enabled or not settings.allow_multiple_orders or not 1<=len(active)<min(3, int(settings.max_orders_per_rider or 1)):
        return None
    if any(o.rider_response!='Accepted' or o.status not in ('Out for Delivery','Picked Up','Started') for o in active): return None
    if not settings.smart_after_pickup and any(o.status in ('Picked Up','Started') or o.pickup_status in ('picked_up','restaurant_confirmed') for o in active): return None
    if not settings.smart_multi_restaurant and any(o.restaurant_id!=order.restaurant_id for o in active): return None
    points=[coords(rider)]; stops=[]; restaurants=[]; drops=[]
    for o in [*active,order]:
        p,q=coords(o.restaurant),coords(o)
        if not p or not q or not points[0]: return None
        pi=len(points); points.append(p); restaurants.append(pi)
        if not picked_up(o):
            stops.append((pi,o.id,True))
        qi=len(points); points.append(q); drops.append(qi); stops.append((qi,o.id,False))
    result=matrix(points)
    if result is None: return None
    d,t=result
    if any(max(d[i][restaurants[-1]],d[restaurants[-1]][i])>settings.smart_restaurant_km*1000 for i in restaurants[:-1]): return None
    baseline=best_route([s for s in stops if s[1]!=order.id],d,t,settings.smart_stop_min*60)
    if baseline is None: return None
    limits={k:v+settings.smart_delay_min*60 for k,v in baseline[2].items()}
    if deadlines is not None:
        if now is None or any(k not in deadlines for k in limits): return None
        limits={k:min(v, deadlines[k]-now) for k,v in limits.items()}
    proposed=best_route(stops,d,t,settings.smart_stop_min*60,limits, max_elapsed=baseline[0]+settings.smart_extra_time_min*60, max_distance=baseline[1]+settings.smart_detour_km*1000)
    if proposed is None or proposed[1]-baseline[1]>settings.smart_detour_km*1000: return None
    # Check actual baseline road corridor only after inexpensive insertion checks.
    baseline_points=[points[0]]+[points[idx] for idx, _, _ in baseline[3]]
    geometry=route_geometry(baseline_points)
    if not geometry: return None
    corridor_m=corridor_distance_m(points[drops[-1]],geometry)
    on_route=corridor_m<=settings.smart_route_km*1000
    return {'arrival_seconds':proposed[2],'on_route':on_route,'corridor_km':round(corridor_m/1000,3),'sequence':[{'order_id':oid,'action':'pickup' if pickup else 'deliver'} for _,oid,pickup in proposed[3]],'same_customer':settings.smart_same_customer and any(same_customer(o,order) for o in active),'extra_km':round(max(0,proposed[1]-baseline[1])/1000,2),'extra_minutes':round(max(0,proposed[0]-baseline[0])/60,1)}
