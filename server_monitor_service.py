"""Bounded, container-local, aggregate-only observability for RucHiGo."""
import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from functools import wraps
from pathlib import Path
from threading import RLock, Thread

WINDOW = 15
MAX_ROUTES = 160
INTERVAL = 10
STALE = 45
BINS = (25, 50, 100, 200, 300, 500, 750, 1000, 1500, 2000, 3000, 5000, 10000, 30000)
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
SERVICES = {"restaurant", "bakery", "grocery"}
# Counter layout: requests, sum ms, max ms, 4xx, 5xx, histogram...
SIZE = 5 + len(BINS) + 1
SNAPSHOT_LIMIT = 4_000_000
KNOWN_INTEGRATIONS = {
    "send_delivery_otp_whatsapp": ("WhatsApp delivery OTP", "bool"),
    "send_whatsapp_order_update": ("WhatsApp order status", "bool"),
    "send_whatsapp_first_order_confirmation": ("WhatsApp first order", "bool"),
    "send_rider_whatsapp_otp": ("WhatsApp rider password OTP", "message"),
    "send_customer_login_whatsapp_otp": ("WhatsApp login OTP", "message"),
    "send_customer_whatsapp_otp": ("WhatsApp customer OTP", "message"),
    "send_rider_application_whatsapp_otp": ("WhatsApp rider OTP", "message"),
    "send_new_order_notification": ("Firebase rider notification", "bool"),
    "reconcile_razorpay_payment": ("Razorpay reconciliation", "payment"),
    "sync_razorpay_payment": ("Razorpay payment sync", "payment"),
    "calculate_distance_km": ("Google route calculation", "distance"),
}
ML_KEYS = {
    "training_hits", "training_misses", "training_age_seconds", "feature_hits",
    "feature_misses", "feature_entries", "feature_max_entries",
    "training_stale_hits", "training_refreshes", "training_refresh_failures",
    "training_waits", "refresh_in_progress", "last_refresh_ms"
}
def fresh_counter():
    return [0] * SIZE

def add(counter, ms, status):
    ms = round(max(0, ms), 2)
    counter[0] += 1
    counter[1] += ms
    counter[2] = max(counter[2], ms)
    counter[3] += int(400 <= status < 500)
    counter[4] += int(status >= 500)
    idx = next((i for i, limit in enumerate(BINS) if ms <= limit), len(BINS))
    counter[5 + idx] += 1

def merge(dst, src):
    for i, value in enumerate(src):
        dst[i] = max(dst[i], value) if i == 2 else dst[i] + value

def summarize(c):
    n = c[0]
    p95 = None
    if n:
        target = math.ceil(n * .95)
        total = 0
        for i, count in enumerate(c[5:]):
            total += count
            if total >= target:
                p95 = min(BINS[i], c[2]) if i < len(BINS) else c[2]
                break
    return {"requests": n, "avg_ms": round(c[1] / n, 1) if n else None,
            "p95_ms": round(p95, 1) if p95 is not None else None,
            "max_ms": round(c[2], 1) if n else None, "client_errors": c[3],
            "server_errors": c[4], "error_pct": round(100 * c[4] / n, 2) if n else None}

def route_key(method, rule, service=None):
    # Never use URL paths, request bodies, IP, query strings, or headers.
    if method not in METHODS:
        method = "OTHER"
    if not rule:
        rule = "(unmatched)"
    if len(rule) > 220:
        rule = "(long route pattern)"
    if rule == "/api/app/home" and service in SERVICES:
        rule += " [" + service + "]"
    return method + " " + rule

def group_for(key):
    path = key.split(" ", 1)[-1]
    if path == "/api/app/home [restaurant]": return "Food home"
    if path == "/api/app/home [bakery]": return "Bakery home"
    if path == "/api/app/home [grocery]": return "Grocery home"
    if path.startswith("/api/app/ml/"): return "ML recommendations"
    if path.startswith("/api/app/home"): return "Customer home"
    if path.startswith("/api/app/"): return "Customer app"
    if path.startswith(("/api/delivery/", "/delivery/")): return "Rider"
    if path.startswith(("/api/restaurant/", "/restaurant/", "/api/partner/", "/partner/", "/api/restaurant-partner/")): return "Restaurant partner"
    if path.startswith("/admin/"): return "Admin"
    if path.startswith("/webhooks/"): return "Webhooks"
    if path.startswith("/api/"): return "Other API"
    if path == "/": return "Web home"
    return "Website / other"

def proc_start(pid):
    try:
        s = Path("/proc/%d/stat" % pid).read_text()
        return s[s.rindex(")") + 2:].split()[19]
    except (OSError, IndexError, ValueError):
        return None

def pid_alive(pid, identity):
    if pid <= 0: return False
    if identity is not None and Path("/proc").is_dir():
        return proc_start(pid) == identity
    # Windows / systems without procfs: do not signal another process.
    # Heartbeat expiry, not a guessed process state, decides availability.
    return True

def read_count(path):
    try:
        raw = Path(path).read_text().strip()
        return int(raw) if raw != "max" else None
    except (OSError, ValueError):
        return None

def cgroup_dirs():
    # Use the process cgroup path first, then the namespace mount root.
    base = Path("/sys/fs/cgroup")
    result = []
    try:
        for row in Path("/proc/self/cgroup").read_text().splitlines():
            if row.startswith("0::"):
                suffix = row[3:].lstrip("/")
                p = (base / suffix).resolve()
                if p == base or base in p.parents:
                    result.append(p)
    except OSError:
        pass
    result.append(base)
    return list(dict.fromkeys(result))

def cgroup_values():
    for root in cgroup_dirs():
        try:
            usage = dict(line.split() for line in (root / "cpu.stat").read_text().splitlines())
            quota, period = (root / "cpu.max").read_text().split()
            cores = float(quota) / float(period) if quota != "max" else None
            return {"usage": int(usage["usage_usec"]) / 1e6,
                    "cores": cores,
                    "memory_bytes": read_count(root / "memory.current"),
                    "memory_limit_bytes": read_count(root / "memory.max")}
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            continue
    return {"usage": None, "cores": None, "memory_bytes": None, "memory_limit_bytes": None}

def rss_bytes():
    try:
        match = re.search(r"^VmRSS:\s+(\d+)\s+kB", Path("/proc/self/status").read_text(), re.M)
        if match: return int(match.group(1)) * 1024
    except OSError:
        pass
    try:
        import psutil
        return psutil.Process().memory_info().rss
    except Exception:
        return None

def default_dir(app):
    marker = "|".join((str(app.root_path), os.getenv("RAILWAY_DEPLOYMENT_ID", ""),
                       str(getattr(os, "getuid", lambda: 0)())))
    return Path(tempfile.gettempdir()) / ("ruchigo_monitor_" + hashlib.sha256(marker.encode()).hexdigest()[:20])

class Collector:
    def __init__(self, app, db, clock=time.time):
        self.app, self.db, self.clock = app, db, clock
        self.root = Path(app.config.get("RUCHIGO_MONITOR_DIRECTORY") or default_dir(app))
        self.pid = os.getpid()
        self.identity = proc_start(self.pid)
        self.token = uuid.uuid4().hex
        self.lock = RLock()
        self.flush_lock = RLock()
        self.buckets = {}
        self.active = 0
        self.started = None
        self.last_sample = None
        self.last_flush = 0
        self.previous_resource = None
        self.sampler_started = False
        self.storage_error = False
        self.db_hooked = False
        self.wrapped = []
        self.probe = None
        self.training_rows = None
        self.probe_busy = False

    def _bucket(self):
        minute = int(self.clock() // 60)
        for old in list(self.buckets):
            if old < minute - WINDOW + 1:
                del self.buckets[old]
        return self.buckets.setdefault(minute, {"routes": {}, "sql": fresh_counter(), "integrations": {}})

    def begin(self):
        with self.lock:
            self.active += 1
        return time.perf_counter()

    def finish(self, key, started, status):
        with self.lock:
            self.active = max(0, self.active - 1)
            routes = self._bucket()["routes"]
            if key not in routes and len(routes) >= MAX_ROUTES:
                key = "OTHER (route limit)"
            add(routes.setdefault(key, fresh_counter()), (time.perf_counter() - started) * 1000, status)

    def sql(self, ms, failed=False):
        with self.lock:
            add(self._bucket()["sql"], ms, 500 if failed else 200)

    def integration(self, name, outcome, elapsed, row_count=None):
        with self.lock:
            if name not in self.wrapped:
                self.wrapped.append(name)
            if row_count is not None:
                self.training_rows = row_count
            item = self._bucket()["integrations"].setdefault(name, [0, 0, 0, 0, 0])
            item[0] += 1
            item[1] += int(outcome == "success")
            item[2] += int(outcome == "failure")
            item[3] += int(outcome == "unknown")
            item[4] += max(0, round(elapsed, 1))

    def _resources(self):
        now = time.monotonic()
        t = os.times()
        own = t.user + t.system
        cg = cgroup_values()
        previous = self.previous_resource
        self.previous_resource = (now, own, cg["usage"])
        own_cpu = container_cpu = None
        if previous and now > previous[0]:
            elapsed = now - previous[0]
            own_cpu = max(0, round(100 * (own - previous[1]) / elapsed, 1))
            if cg["usage"] is not None and previous[2] is not None and cg["cores"]:
                container_cpu = max(0, round(100 * (cg["usage"] - previous[2]) / elapsed / cg["cores"], 1))
        mem = cg["memory_bytes"]
        limit = cg["memory_limit_bytes"]
        return {"worker_cpu_pct_one_core": own_cpu, "rss_bytes": rss_bytes(),
                "container_cpu_pct": container_cpu, "container_cpu_limit_cores": cg["cores"],
                "container_memory_bytes": mem, "container_memory_limit_bytes": limit,
                "container_memory_pct": round(100 * mem / limit, 1) if mem is not None and limit else None}

    def sample(self):
        resources = self._resources()
        pool = {}
        ml = None
        # All provider/cache status reads are passive, with no training or network calls.
        with self.app.app_context():
            try:
                engine = self.db.engine
                for key in ("size", "checkedout", "overflow", "checkedin"):
                    method = getattr(engine.pool, key, None)
                    if callable(method):
                        pool[key] = int(method())
            except Exception:
                pool = {}
            try:
                import sys
                module = sys.modules.get("ai_ml.model_cache")
                if module is not None:
                    stats = module.get_ml_cache_stats()
                    ml = {k: v for k, v in stats.items() if k in ML_KEYS and
                          (v is None or isinstance(v, (int, float, bool)))}
            except Exception:
                ml = None
        self.last_sample = {"resources": resources, "pool": pool, "ml": ml, "time": self.clock()}

    def _make_dir(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or not self.root.is_dir():
            raise OSError("unsafe monitor directory")
        if hasattr(os, "getuid"):
            stat = self.root.stat()
            if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                raise OSError("monitor directory must be private")
    def path(self):
        return self.root / ("worker-%s-%s.json" % (self.pid, self.token))
    def snapshot(self):
        with self.lock:
            self._bucket()
            # Copy by JSON serialization under lock so a sampler never publishes a torn counter.
            return json.loads(json.dumps({"version": 1, "pid": self.pid, "identity": self.identity,
                "token": self.token, "time": self.clock(), "started": self.started, "active": self.active,
                "sample": self.last_sample, "buckets": self.buckets, "sql_observed": self.db_hooked,
                "wrapped": self.wrapped, "probe": self.probe, "training_rows": self.training_rows}, allow_nan=False))
    def flush(self, force=False):
        with self.flush_lock:
            now = self.clock()
            if not force and now - self.last_flush < INTERVAL: return
            try:
                self._make_dir()
                payload = json.dumps(self.snapshot(), separators=(",", ":"), allow_nan=False).encode()
                if len(payload) > SNAPSHOT_LIMIT: raise ValueError("monitor snapshot too big")
                temp = self.root / (self.path().name + ".tmp")
                with temp.open("wb") as f:
                    f.write(payload)
                os.replace(temp, self.path())
                self.last_flush = now
                self.storage_error = False
            except Exception:
                self.storage_error = True
    def run(self):
        while os.getpid() == self.pid:
            try:
                self.sample()
                self.flush(force=True)
            except Exception:
                pass
            time.sleep(INTERVAL)

    def ensure_sampler(self):
        with self.lock:
            if self.sampler_started: return
            self.started = self.clock()
            self.sampler_started = True
            try:
                from gevent import monkey, spawn
                if monkey.is_module_patched("threading"):
                    spawn(self.run)
                    return
            except ImportError:
                pass
            try:
                Thread(target=self.run, name="ruchigo-monitor", daemon=True).start()
            except Exception:
                self.sampler_started = False

    def peers(self):
        """Read atomically published worker snapshots from this container only."""
        now = self.clock()
        current = self.snapshot()
        out = {self.pid: current}
        stale = 0
        try:
            self._make_dir()
            for path in list(self.root.glob("worker-*.json"))[:128]:
                if path == self.path() or path.is_symlink(): continue
                try:
                    if path.stat().st_size > SNAPSHOT_LIMIT: continue
                    data = json.loads(path.read_text())
                    if data.get("version") != 1: continue
                    age = now - data["time"]
                    pid = int(data["pid"])
                    if age > STALE or age < -5 or not pid_alive(pid, data.get("identity")):
                        stale += 1
                        if age > 1800 or not pid_alive(pid, data.get("identity")):
                            path.unlink(missing_ok=True)
                        continue
                    if pid not in out or data["time"] > out[pid]["time"]:
                        out[pid] = data
                except (OSError, ValueError, TypeError, KeyError):
                    continue
        except OSError:
            self.storage_error = True
        # Current worker is always freshest, even if its prior published file was reused.
        out[self.pid] = current
        return list(out.values()), stale

def aggregate(workers, now):
    minute = int(now // 60)
    routes, integrations = {}, {}
    total, sql = fresh_counter(), fresh_counter()
    groups = {}
    bars = {i: fresh_counter() for i in range(minute - WINDOW + 1, minute + 1)}
    for worker in workers:
        for mk, bucket in worker["buckets"].items():
            m = int(mk)
            if m not in bars: continue
            for key, value in bucket["routes"].items():
                merge(total, value); merge(bars[m], value)
                merge(routes.setdefault(key, fresh_counter()), value)
                merge(groups.setdefault(group_for(key), fresh_counter()), value)
            merge(sql, bucket["sql"])
            for name, value in bucket["integrations"].items():
                row = integrations.setdefault(name, [0, 0, 0, 0, 0])
                for i, v in enumerate(value): row[i] += v
    elapsed = max(1, min(WINDOW * 60, now - max((minute - WINDOW + 1) * 60,
                  min((w.get("started") or now for w in workers), default=now))))
    result = summarize(total)
    result["requests_per_second"] = round(total[0] / elapsed, 2)
    return {"summary": result, "history": [{"time": m * 60, **summarize(c)} for m, c in bars.items()],
            "groups": [{"name": name, **summarize(c)} for name, c in sorted(groups.items())],
            "routes": [{"name": key, **summarize(c)} for key, c in sorted(routes.items(), key=lambda x: (-x[1][2], -x[1][0]))[:100]],
            "sql": summarize(sql),
            "integrations": [{"name": name, "calls": v[0], "success": v[1], "failure": v[2],
                              "unknown": v[3], "avg_ms": round(v[4] / v[0], 1)}
                             for name, v in sorted(integrations.items())]}

def classify(mode, result):
    if mode == "bool":
        return "success" if result is True else "failure" if result is False else "unknown"
    if mode == "payment":
        # False may mean not paid yet; not necessarily a failed provider.
        return "success" if result is True else "unknown"
    if mode == "message":
        if isinstance(result, dict) and result.get("messages"):
            return "success"  # provider acceptance, not delivery
        if isinstance(result, dict) and result.get("error"):
            return "failure"
        return "unknown"
    if mode == "training":
        return "success" if result is not None else "unknown"
    if mode == "trending":
        return "success" if isinstance(result, dict) and isinstance(result.get("items"), list) else "unknown"
    if mode == "eta":
        return "success" if isinstance(result, dict) and bool(result) else "unknown"
    if mode == "distance":
        if result is None: return "failure"
        if isinstance(result, (int, float)) and not isinstance(result, bool) and math.isfinite(result) and result > 0:
            return "success"
    return "unknown"

def wrap_integration(fn, name, mode, get_collector):
    @wraps(fn)
    def observed(*args, **kwargs):
        started = time.perf_counter()
        outcome = "unknown"
        rows = None
        try:
            result = fn(*args, **kwargs)
            try:
                outcome = classify(mode, result)
                if mode == "training" and result is not None:
                    rows = len(result)
            except Exception: pass
            return result
        except BaseException:
            outcome = "failure"
            raise
        finally:
            # Observability must never change the original call's return/exception.
            try: get_collector().integration(name, outcome, (time.perf_counter() - started) * 1000, rows)
            except Exception: pass
    return observed

def dashboard_data(collector):
    now = collector.clock()
    workers, stale = collector.peers()
    data = aggregate(workers, now)
    data["generated_at"] = now
    data["window_minutes"] = WINDOW
    data["scope"] = "Current container; observed workers and rolling in-memory history"
    data["stale_workers"] = stale
    data["storage_ok"] = not collector.storage_error
    data["active_requests"] = sum(w["active"] for w in workers)
    data["workers"] = [{"pid": w["pid"], "age_seconds": round(now - w["time"], 1),
                        "observed_since": w["started"], "active": w["active"],
                        "sample": w["sample"], "sql_observed": w["sql_observed"],
                        "training_rows": w.get("training_rows")}
                       for w in sorted(workers, key=lambda w: w["pid"])]
    latest = max((w["sample"] for w in workers if w["sample"] and -5 <= now-w["sample"]["time"] <= STALE), key=lambda s: s["time"], default=None)
    data["container"] = latest["resources"] if latest else {}
    data["sql_observed_workers"] = sum(bool(w["sql_observed"]) for w in workers)
    data["integration_coverage"] = sorted({name for w in workers for name in w["wrapped"]})
    data["database_probe"] = max((w["probe"] for w in workers if w.get("probe")),
                                 key=lambda p: p["time"], default=None)
    return data
