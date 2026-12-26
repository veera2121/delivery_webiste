"""Reversible customer-only Flutter Web release. Register after classic routes."""
from datetime import datetime
from pathlib import Path
import html
import json
import os
import re

from flask import jsonify, request, session, Response, send_from_directory, redirect
from flask_login import current_user
from flask_wtf.csrf import generate_csrf, validate_csrf
from wtforms.validators import ValidationError

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "customer_web_build"
PREFIX = "/customer-app/"
TRUE = {"1", "true", "yes", "on"}
def flag(name):
    return os.getenv(name, "").strip().lower() in TRUE
def classic_mode():
    return os.getenv("CUSTOMER_UI", "classic").strip().lower() != "flutter"
def usable_build():
    return (BUILD/"index.html").is_file() and (BUILD/"main.dart.js").is_file()
def eligible():
    return usable_build() and (not classic_mode() or flag("CUSTOMER_WEB_TEST"))
def ordering_enabled():
    if not eligible() or not flag("CUSTOMER_WEB_ENABLE_ORDERING"):
        return False
    key = os.getenv("RAZORPAY_KEY_ID", "")
    if flag("CUSTOMER_WEB_TEST"):
        return flag("CUSTOMER_WEB_TEST_DB_CONFIRMED") and key.startswith("rzp_test_")
    return not classic_mode() and key.startswith("rzp_live_")
def public_firebase():
    # Reuse the public browser config already served by the classic site.
    # Optional JSON env override is the Firebase WEB SDK config, NOT a service account.
    try:
        value = os.getenv("CUSTOMER_WEB_FIREBASE_CONFIG")
        if value: config=json.loads(value)
        else:
            source=(ROOT/"static"/"engagement"/"browser.js").read_text(encoding="utf-8")
            config={}
            for key in ("apiKey","authDomain","projectId","storageBucket","messagingSenderId","appId","measurementId"):
                m=re.search(r"\b"+key+r"\s*:\s*[\"']([^\"'\r\n]+)[\"']",source)
                if m: config[key]=m.group(1)
        config={k:v for k,v in config.items() if k in {"apiKey","authDomain","projectId","storageBucket","messagingSenderId","appId","measurementId"} and isinstance(v,str)}
        if not all(config.get(k) for k in ("apiKey","projectId","messagingSenderId","appId")): return None,None
        vapid=os.getenv("CUSTOMER_WEB_VAPID_KEY","").strip()
        if not vapid:
            browser=(ROOT/"static"/"engagement"/"browser.js").read_text(encoding="utf-8")
            m=re.search(r"\bvapidKey\s*:\s*[\"']([A-Za-z0-9_-]+)[\"']",browser)
            vapid=m.group(1) if m else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{60,150}",vapid):return None,None
        return config,vapid
    except (OSError,ValueError,AttributeError,TypeError):
        return None,None
def map_tag():
    key=os.getenv("RUCHIGO_WEB_MAPS_KEY","").strip()
    if not key:
        try:
            m=re.search(r"maps\.googleapis\.com/maps/api/js\?key=([A-Za-z0-9_-]+)",(ROOT/"templates"/"cart.html").read_text(encoding="utf-8"))
            key=m.group(1) if m else ""
        except OSError: pass
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,120}",key):return ""
    return '<script src="https://maps.googleapis.com/maps/api/js?key='+html.escape(key,quote=True)+'"></script>'
def no_store(response):
    response.headers["Cache-Control"]="no-store, max-age=0"
    return response
def safe_origin():
    origin=request.headers.get("Origin","").rstrip("/")
    allowed=request.host_url.rstrip("/")
    if request.headers.get("Sec-Fetch-Site") in {"cross-site","same-site"}:return False
    return bool(origin and origin==allowed)
def register_customer_web(app):
    if "rg_customer_web" in app.view_functions:return
    from models import Customer, FCMToken
    from customer_engagement_models import EngagementDevice
    from extensions import db
    def signed_in():
        return current_user.is_authenticated and isinstance(current_user._get_current_object(),Customer)
    def push_allowed():
        return eligible() and flag("CUSTOMER_WEB_ENABLE_PUSH") and public_firebase()[0] is not None
    def detach(old_token):
        if not old_token or not signed_in():return
        FCMToken.query.filter_by(token=old_token,user_id=current_user.id,device="web").delete(synchronize_session=False)
        EngagementDevice.query.filter_by(token=old_token,customer_id=current_user.id,platform="web").delete(synchronize_session=False)
    # Keep the current root handler, including AJAX and all classic direct links.
    @app.before_request
    def customer_web_entry():
        if request.endpoint=="home" and request.method=="GET" and not classic_mode() and not flag("CUSTOMER_WEB_TEST") and eligible() and ordering_enabled() and request.headers.get("X-Requested-With")!="XMLHttpRequest":
            return no_store(redirect(PREFIX,302))
        # Voluntary browser-client marker distinguishes this rollout from native
        # app API traffic. It is not authentication; existing backend validation
        # remains required. Reconciliation of prior payments stays available.
        if (request.method=="POST" and request.headers.get("X-RucHiGo-Customer-Web")=="1"
            and request.path in {"/api/place-order","/api/app/payment/create"}
            and not ordering_enabled()):
            return jsonify(success=False,message="New web orders are temporarily disabled. Please use the classic website."),409
        if request.endpoint in {"logout","api_app_customer_logout"} and signed_in():
            old=session.get("_rg_flutter_web_token")
            if old:
                try:
                    detach(old);db.session.commit();session.pop("_rg_flutter_web_token",None)
                except Exception:
                    db.session.rollback()
                    return jsonify(success=False,message="Could not securely unlink browser notifications; retry logout."),503
    def index():
        if not eligible():
            return no_store(redirect("/" if classic_mode() else "/?classic=1",302)) if classic_mode() else ("Customer web build is unavailable.",503)
        source=(BUILD/"index.html").read_text(encoding="utf-8")
        if 'href="/customer-app/"' not in source:return "Invalid Flutter Web base path",503
        result=Response(source.replace("<!-- RG_WEB_MAPS_SCRIPT -->",map_tag()),mimetype="text/html")
        if flag("CUSTOMER_WEB_TEST"):result.headers["X-Robots-Tag"]="noindex, nofollow"
        return no_store(result)
    app.add_url_rule(PREFIX,"rg_customer_web",index,methods=["GET"])
    app.add_url_rule("/customer-app","rg_customer_web_slash",lambda:redirect(PREFIX),methods=["GET"])
    @app.get("/customer-app/<path:filename>")
    def rg_customer_web_asset(filename):
        if not eligible():return "Customer web disabled",404
        path=(BUILD/filename).resolve()
        if not path.is_relative_to(BUILD.resolve()) or not path.is_file():return "Not found",404
        if filename=="index.html":return index()
        # Only shipped raster assets are cached in the visitor's browser.
        # Keep HTML, configuration, scripts, payment, push and APIs unchanged.
        if (filename.startswith(("assets/assets/", "icons/"))
                and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif", ".ico"}):
            response = send_from_directory(BUILD, filename, conditional=True, max_age=3600)
            response.headers["Cache-Control"] = "private, max-age=3600"
            return response
        return no_store(send_from_directory(BUILD,filename,max_age=0))
    @app.get("/api/customer-web/capabilities")
    def rg_customer_web_capabilities():
        firebase,vapid=public_firebase() if push_allowed() else (None,None)
        return no_store(jsonify(ordering_enabled=ordering_enabled(),push_enabled=bool(firebase),
            firebase=firebase,vapid_key=vapid,csrf=generate_csrf() if signed_in() else None))
    def check_write():
        if not signed_in():return jsonify(success=False,message="Sign in first."),401
        if not safe_origin() or not request.is_json:return jsonify(success=False,message="Same-origin request required."),403
        try: validate_csrf(request.headers.get("X-CSRFToken",""))
        except ValidationError:return jsonify(success=False,message="Session verification failed."),403
        return None
    @app.post("/api/customer-web/push/register")
    def rg_customer_web_push_register():
        denied=check_write()
        if denied:return denied
        if not push_allowed():return jsonify(success=False,message="Browser push disabled."),403
        data=request.get_json(silent=True) or {}
        token=data.get("token")
        if not isinstance(token,str) or not re.fullmatch(r"[A-Za-z0-9_:\-.]{10,255}",token):
            return jsonify(success=False,message="Invalid browser token."),400
        try:
            previous=session.get("_rg_flutter_web_token")
            existing=FCMToken.query.filter_by(token=token).first()
            if existing and (existing.device!="web" or existing.user_id not in (None,current_user.id)):
                return jsonify(success=False,message="This browser token is linked to a different account."),409
            if previous and previous!=token:detach(previous)
            if not existing:
                existing=FCMToken(token=token,device="web",user_id=current_user.id)
                db.session.add(existing)
            existing.user_id=current_user.id;existing.last_active=datetime.utcnow()
            db.session.commit()
            session["_rg_flutter_web_token"]=token
            return jsonify(success=True)
        except Exception:
            db.session.rollback();return jsonify(success=False,message="Unable to register browser device."),503
    @app.post("/api/customer-web/push/unregister")
    def rg_customer_web_push_unregister():
        denied=check_write()
        if denied:return denied
        try:
            detach(session.get("_rg_flutter_web_token"))
            db.session.commit()
            session.pop("_rg_flutter_web_token",None)
            return jsonify(success=True)
        except Exception:
            db.session.rollback();return jsonify(success=False,message="Unable to unlink browser device."),503
    @app.get("/customer-web-push-sw.js")
    def rg_customer_web_push_worker():
        if not push_allowed():return "Push disabled",404
        config,_=public_firebase()
        source=(ROOT/"customer_web_push_worker.js").read_text(encoding="utf-8")
        result=Response("const RG_FIREBASE = "+json.dumps(config)+";\n"+source,mimetype="application/javascript")
        result.headers["Service-Worker-Allowed"]="/customer-web-push/"
        return no_store(result)
