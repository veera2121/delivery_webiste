import re
import secrets
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import urlsplit
from flask import Blueprint, request, render_template, redirect, url_for, abort, session, flash, jsonify

def normalize(name):
    name = unicodedata.normalize('NFKC', name or '').lower()
    name = re.sub(r'\b(full|half|family pack|1/2 persons)\b', ' ', name)
    name = re.sub(r'[^\w]+', ' ', name)
    aliases = {'chkn':'chicken','biriyani':'biryani','kabab':'kebab','manchuria':'manchurian','mancho':'manchow','raitha':'raita','prawns':'prawn','spl':'special'}
    return ' '.join(aliases.get(w,w) for w in name.split())

def canonical_kind(value):
    key = re.sub(r'[^a-z]', '', str(value or '').lower())
    return {'vegetarian':'veg','nonvegetarian':'nonveg','nonveg':'nonveg','veg':'veg','beverage':'beverage','side':'side','dairy':'dairy'}.get(key, '')

def match(name, category, kind, images):
    key = normalize(name)
    if not key or not canonical_kind(kind): return None, "unmatched"
    candidates = [i for i in images if normalize(i.category)==normalize(category) and canonical_kind(i.kind)==canonical_kind(kind)]
    exact = [i for i in candidates if key in [normalize(i.name)]+[normalize(a) for a in i.aliases.split('\n') if a.strip()]]
    if len(exact)==1: return exact[0], 'exact'
    if len(exact)>1: return None, 'ambiguous'
    ranked = sorted(((SequenceMatcher(None,key,normalize(i.name)).ratio(),i.id,i) for i in candidates),reverse=True)
    if ranked and ranked[0][0]>=.8: return ranked[0][2], 'review'
    return None, 'unmatched'

def register_food_image_library(app, db, MenuItem, *, is_admin, upload_image=None, name_field='name', category_field='category', type_field='type', image_field='image_url'):
    """Register once before migrations. upload_image(file) must return a persistent HTTPS URL."""
    class FoodImage(db.Model):
        __tablename__='food_library_images'
        id=db.Column(db.Integer,primary_key=True)
        name=db.Column(db.String(200),nullable=False)
        category=db.Column(db.String(120),nullable=False)
        kind=db.Column(db.String(40),nullable=False)
        url=db.Column(db.Text,nullable=False)
        aliases=db.Column(db.Text,nullable=False,default='')
        active=db.Column(db.Boolean,nullable=False,default=True)
    class FoodImageChange(db.Model):
        __tablename__='food_library_changes'
        id=db.Column(db.Integer,primary_key=True)
        item_id=db.Column(db.Integer,nullable=False,index=True)
        old_url=db.Column(db.Text)
        new_url=db.Column(db.Text,nullable=False)
        undone=db.Column(db.Boolean,nullable=False,default=False)
    bp=Blueprint('food_library',__name__,template_folder='templates',url_prefix='/admin/food-image-library')
    def valid_url(value):
        try:
            u=urlsplit(value)
            return u.scheme=='https' and bool(u.hostname) and not u.username and not u.password
        except ValueError: return False
    @bp.before_request
    def guard():
        if not is_admin(): abort(403)
        if 'food_library_csrf' not in session: session['food_library_csrf']=secrets.token_hex(32)
        if request.method=='POST' and not secrets.compare_digest(request.form.get('token',''),session['food_library_csrf']): abort(400)
    def images(): return FoodImage.query.filter_by(active=True).all()
    def item_kind(item):
        extra = getattr(item, 'extra_data', None)
        if isinstance(extra, dict):
            if extra.get('dietary_conflict'): return ''
            if extra.get('food_type'): return canonical_kind(extra['food_type'])
        return canonical_kind(getattr(item,type_field))
    def suggest(item, pool): return match(getattr(item,name_field),getattr(item,category_field),item_kind(item),pool)
    def compatible(item, image):
        return bool(item_kind(item) and item_kind(item)==canonical_kind(image.kind) and normalize(getattr(item,category_field))==normalize(image.category))
    @bp.get('/menu-search')
    def menu_search():
        from models import Restaurant
        term = request.args.get('q','').strip()[:100]
        if len(term)<2: return jsonify(items=[], truncated=False)
        query = db.session.query(MenuItem, Restaurant.name).join(Restaurant, Restaurant.id==MenuItem.restaurant_id)
        query = query.filter(Restaurant.category_type=='restaurant')
        for word in term.split():
            query = query.filter(getattr(MenuItem,name_field).icontains(word, autoescape=True))
        found = query.order_by(getattr(MenuItem,name_field),MenuItem.id).limit(201).all()
        return jsonify(items=[dict(id=i.id,name=getattr(i,name_field),category=getattr(i,category_field),kind=item_kind(i),url=getattr(i,image_field),restaurant=r) for i,r in found[:200]],truncated=len(found)>200)
    def assign(item, image):
        old=getattr(item,image_field)
        if old==image.url: return
        db.session.add(FoodImageChange(item_id=item.id,old_url=old,new_url=image.url))
        setattr(item,image_field,image.url)
    def auto_match(item):
        if getattr(item,image_field): return False
        image,status=suggest(item,images())
        if status=='exact': assign(item,image); return True
        return False
    @bp.route('/',methods=['GET','POST'])
    def dashboard():
        if request.method=='POST':
            action=request.form.get('action')
            if action=='save':
                ident=request.form.get('id',type=int)
                obj=db.session.get(FoodImage,ident) if ident else FoodImage()
                if obj is None: abort(404)
                url=request.form.get('url','').strip()
                f=request.files.get('photo')
                if f and f.filename:
                    if not upload_image: abort(400,'Configure existing persistent upload callback first')
                    url=upload_image(f)
                if not valid_url(url): abort(400,'HTTPS image URL required')
                for field in ('name','category','kind'):
                    value=request.form.get(field,'').strip()
                    if not value or len(value)> (40 if field=='kind' else 120 if field=='category' else 200): abort(400)
                    setattr(obj,field,value)
                obj.kind=canonical_kind(obj.kind)
                if not obj.kind: abort(400,'Choose a valid food type')
                obj.url=url; obj.aliases=request.form.get('aliases',''); obj.active=True
                db.session.add(obj)
                db.session.flush()
                if request.form.get('apply_matches') and not ident:
                    from models import Restaurant
                    selected=set(request.form.getlist('menu_selected',type=int))
                    if len(selected)>200: abort(400,'Too many selections')
                    count=0
                    for item in MenuItem.query.filter(MenuItem.id.in_(selected)).with_for_update().all():
                        restaurant=db.session.get(Restaurant,item.restaurant_id)
                        if not restaurant or restaurant.category_type!='restaurant' or not compatible(item,obj): continue
                        if getattr(item,image_field): continue
                        if normalize(getattr(item,name_field)) not in {normalize(obj.name),*(normalize(a) for a in obj.aliases.splitlines())}: continue
                        assign(item,obj); count+=1
                    flash(f'Image saved; {count} missing menu images assigned.')
                else: flash('Image saved to library.')
            elif action=='disable':
                obj=db.session.get(FoodImage,request.form.get('id',type=int))
                if not obj: abort(404)
                obj.active=False
            elif action=='apply':
                pool=images()
                for ident in request.form.getlist('selected',type=int):
                    item=MenuItem.query.filter_by(id=ident).with_for_update().first()
                    if item and not getattr(item,image_field):
                        image,status=suggest(item,pool)
                        if status=='exact': assign(item,image)
            elif action=='manual':
                item=MenuItem.query.filter_by(id=request.form.get('item_id',type=int)).with_for_update().first(); image=db.session.get(FoodImage,request.form.get('image_id',type=int))
                if not item or not image or not image.active: abort(404)
                if getattr(item,image_field): abort(409,'Existing image preserved')
                if not compatible(item,image): abort(400,'Category/type mismatch')
                assign(item,image)
                if request.form.get('learn'):
                    alias=getattr(item,name_field)
                    if alias not in image.aliases.splitlines(): image.aliases+='\n'+alias
            elif action=='undo':
                change=db.session.get(FoodImageChange,request.form.get('id',type=int))
                if not change or change.undone: abort(404)
                item=db.session.get(MenuItem,change.item_id)
                if not item or getattr(item,image_field)!=change.new_url: abort(409,'Image changed since assignment')
                setattr(item,image_field,change.old_url); change.undone=True
            else: abort(400)
            db.session.commit(); return redirect(url_for('.dashboard'))
        pool=images(); page=max(1,request.args.get('page',1,type=int)); q=MenuItem.query.filter(db.or_(getattr(MenuItem,image_field)==None,getattr(MenuItem,image_field)==''))
        rid=request.args.get('restaurant_id',type=int)
        if rid is not None: q=q.filter_by(restaurant_id=rid)
        from models import Restaurant
        q=q.join(Restaurant,Restaurant.id==MenuItem.restaurant_id).filter(Restaurant.category_type=="restaurant",getattr(MenuItem,name_field).isnot(None),db.func.trim(getattr(MenuItem,name_field))!="")
        rows=[(i,*suggest(i,pool)) for i in q.order_by(MenuItem.id).offset((page-1)*50).limit(50).all()]
        return render_template('food_library.html',pool=pool,rows=rows,token=session['food_library_csrf'],page=page,rid=rid,changes=FoodImageChange.query.order_by(FoodImageChange.id.desc()).limit(50).all(),name_field=name_field,upload=bool(upload_image),compatible=compatible)
    app.register_blueprint(bp)
    return auto_match
