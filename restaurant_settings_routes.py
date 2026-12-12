from datetime import date, time, datetime, timedelta
from math import isfinite
from urllib.parse import urlsplit
from secrets import token_urlsafe, compare_digest


def register_restaurant_settings(app, db, Restaurant, Category, RestaurantUser, DeliveryLocationSettings, get_location, sync_menu):
    from flask import request, session, redirect, url_for, render_template, flash, abort
    types = ['restaurant','bakery','grocery']
    groups = [
        ('Basic information', [('name','Restaurant name','text',200,''),('phone','Phone','tel',20,''),('email','Email','email',200,''),('address','Address','text',500,''),('sheet_url','Google Sheet CSV URL','url',500,''),('location','Location','text',100,'')]),
        ('Location and delivery', [('latitude','Latitude','number',0,''),('longitude','Longitude','number',0,''),('delivery_radius_km','Delivery radius (km)','number',0,5),('delivery_charge','Base delivery charge (₹)','number',0,30),('free_delivery_limit','Free delivery minimum (₹)','number',0,499),('force_delivery_charge','Force delivery charge','checkbox',0,False)]),
        ('Operating hours', [('opening_time','Opening time','time',0,'10:00'),('closing_time','Closing time','time',0,'22:00'),('accept_orders_until','Accept orders until','time',0,''),('break_enabled','Enable break','checkbox',0,False),('break_start_time','Break start','time',0,''),('break_end_time','Break end','time',0,''),('is_accepting_orders','Accept orders','checkbox',0,True),('start_date','Launch date','date',0,'')]),
        ('Store appearance', [('is_veg','Vegetarian store','checkbox',0,True),('rating','Rating (0–5)','number',0,4),('price_level','Price level','text',10,'₹₹'),('delivery_time','Delivery time label','text',20,'30–40 mins'),('popular_items','Popular items','text',255,''),('is_best_seller','Best seller','checkbox',0,False),('is_fast_delivery','Fast delivery','checkbox',0,False),('homepage_position','Homepage position','number',0,999)])]
    def token():
        if not session.get('_restaurant_settings_csrf'): session['_restaurant_settings_csrf'] = token_urlsafe(32)
        return session['_restaurant_settings_csrf']
    def form(restaurant=None):
        if not session.get('admin_logged_in'): return redirect(url_for('admin_login'))
        editing = restaurant is not None
        categories = Category.query.order_by(Category.section, Category.name).all()
        available_types = types + ([restaurant.category_type] if editing and restaurant.category_type not in types else [])
        values = {key: getattr(restaurant,key) if editing else default for _, fields in groups for key,_,_,_,default in fields}
        values.update(category_type=restaurant.category_type if editing else 'restaurant', status=restaurant.status if editing else 'coming_soon', admin_order_override=restaurant.admin_order_override if editing else 'inherit')
        selected = {c.id for c in restaurant.categories} if editing else set()
        if request.method == 'POST':
            if not compare_digest(token(),request.form.get('_settings_csrf','')): abort(400)
            try:
                data = {}
                for _,fields in groups:
                    for key,label,kind,length,default in fields:
                        raw=request.form.get(key,'').strip()
                        if kind=='checkbox': value=key in request.form
                        elif kind=='time': value=time.fromisoformat(raw) if raw else None
                        elif kind=='date': value=date.fromisoformat(raw) if raw else None
                        elif kind=='number':
                            value=(int(raw) if key=='homepage_position' else float(raw)) if raw else None
                            if value is None and key not in ('latitude','longitude'): raise ValueError(label+' is required.')
                            if value is not None and not isfinite(value): raise ValueError(label+' is invalid.')
                        else:
                            value=raw
                            if len(value)>length: raise ValueError(label+' is too long.')
                        data[key]=value
                for key in ('name','location','opening_time','closing_time'):
                    if not data[key]: raise ValueError(key.replace('_',' ').title()+' is required.')
                if not editing and not all(data[k] for k in ('phone','email','sheet_url')): raise ValueError('Phone, email and sheet URL are required.')
                if data['sheet_url']:
                    u=urlsplit(data['sheet_url'])
                    if u.scheme!='https' or u.hostname!='docs.google.com' or u.username or u.password: raise ValueError('Use an HTTPS Google Sheets URL.')
                if (data['latitude'] is None)!=(data['longitude'] is None): raise ValueError('Enter both coordinates or neither.')
                for key,lo,hi in [('latitude',-90,90),('longitude',-180,180),('rating',0,5),('delivery_radius_km',0,1000),('delivery_charge',0,100000),('free_delivery_limit',0,1000000),('homepage_position',0,2147483647)]:
                    if data[key] is not None and not lo<=data[key]<=hi: raise ValueError(key.replace('_',' ')+' is out of range.')
                if data['break_enabled'] and (not data['break_start_time'] or not data['break_end_time'] or data['break_start_time']==data['break_end_time']): raise ValueError('Enter distinct break start and end times.')
                for key,allowed in [('category_type',available_types),('status',['active','coming_soon','suspended']),('admin_order_override',['inherit','force_on','force_off'])]:
                    data[key]=request.form.get(key)
                    if data[key] not in allowed: raise ValueError('Invalid '+key)
                selected={int(x) for x in request.form.getlist('categories')}
                if not selected.issubset({c.id for c in categories}): raise ValueError('Invalid category selection.')
                duplicate=Restaurant.query.filter(Restaurant.name==data['name'])
                if editing: duplicate=duplicate.filter(Restaurant.id!=restaurant.id)
                if duplicate.first(): raise ValueError('Restaurant name already exists.')
                username=request.form.get('admin_username','').strip(); password=request.form.get('admin_password','')
                if not editing:
                    if bool(username)!=bool(password) or len(username)>200 or (password and len(password)<8): raise ValueError('Provide both login fields and a password of at least 8 characters, or leave both empty.')
                    if username and RestaurantUser.query.filter_by(username=username).first(): raise ValueError('Username already exists.')
                data['location']=' '.join(data['location'].split()).title()
                location=get_location(data['location'])
                if not location: raise ValueError('Delivery location unavailable.')
                obj=restaurant if editing else Restaurant()
                for key,value in data.items(): setattr(obj,key,value)
                obj.delivery_location_id=location.id
                obj.categories=[c for c in categories if c.id in selected]
                if not editing:
                    db.session.add(obj); db.session.flush()
                    if username:
                        user=RestaurantUser(username=username,restaurant_id=obj.id); user.set_password(password); db.session.add(user)
                db.session.commit()
            except ValueError as exc:
                db.session.rollback(); flash(str(exc),'danger'); return redirect(request.path)
            except Exception:
                db.session.rollback(); app.logger.exception('Restaurant settings save failed'); flash('Unable to save restaurant settings.','danger'); return redirect(request.path)
            flash('Restaurant settings saved.','success')
            if not editing and request.form.get('sync_now'):
                try:
                    if not sync_menu(obj): flash('Restaurant saved; menu sync failed.','warning')
                except Exception:
                    db.session.rollback(); flash('Restaurant saved; menu sync failed.','warning')
            return redirect(url_for('admin_manage_restaurants'))
        return render_template('restaurant_settings_form.html',groups=groups,values=values,categories=categories,selected=selected,types=available_types,restaurant=restaurant,editing=editing,settings_csrf=token(),locations=DeliveryLocationSettings.query.order_by(DeliveryLocationSettings.location).all())
    def add(): return form()
    def edit(restaurant_id):
        if not session.get('admin_logged_in'): return redirect(url_for('admin_login'))
        return form(Restaurant.query.get_or_404(restaurant_id))
    def listing():
        if not session.get('admin_logged_in'): return redirect(url_for('admin_login'))
        return render_template('admin_manage_restaurants.html',restaurants=Restaurant.query.order_by(Restaurant.name).all())
    app.view_functions['add_restaurant']=add
    app.view_functions['edit_restaurant']=edit
    app.add_url_rule('/admin/manage-restaurants','admin_manage_restaurants',listing)
