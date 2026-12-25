"""Access to reports only. Never grant or modify the owner's admin flag."""
import base64
import war_history
import hashlib
import hmac
import os
import secrets
import time
from collections import OrderedDict
from threading import Lock

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, make_response, redirect, render_template, request, session
from sqlalchemy import Column, Integer, MetaData, String, Table, select, update

slots = Table('war_access_slots', MetaData(),
              Column('id', Integer, primary_key=True, autoincrement=False),
              Column('nonce', String(64), nullable=False),
              Column('first', String(64)), Column('second', String(64)))
custom = Table('war_custom_codes', slots.metadata,
               Column('slot', Integer, primary_key=True, autoincrement=False),
               Column('ciphertext', String(1024), nullable=False))
DEVICE = '__Host-war-device'
LABELS = ('first', 'second')


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def register_access(app, db, owner, owner_guard):
    attempts = OrderedDict()
    mutex = Lock()
    initialized = False

    def cipher(row_id, nonce):
        key = os.environ['WEKINGS_PASSWORD'].encode()
        context = f'war-custom/v1/{row_id}/{nonce}'.encode()
        return Fernet(base64.urlsafe_b64encode(hmac.digest(key, context, 'sha256')))

    def codes(con):
        return dict(con.execute(select(custom)).all())

    def password(row, encrypted):
        if row.nonce.startswith('c:'):
            try:
                return cipher(row.id, row.nonce).decrypt(encrypted[row.id].encode()).decode()
            except (KeyError, InvalidToken):
                return None
        # Derive each code from a server-only secret and a revocable random nonce.
        key = os.environ.get('WEKINGS_PASSWORD')
        if not key:
            abort(503)
        msg = f'war-access/v1/{row.id}/{row.nonce}'.encode()
        return hmac.digest(key.encode(), msg, 'sha256').hex()[:24]

    def init():
        nonlocal initialized
        if initialized:
            return
        with db.engine.begin() as con:
            if con.dialect.name == 'postgresql':
                con.execute(select(db.func.pg_advisory_xact_lock(47675002)))
            slots.create(con, checkfirst=True)
            custom.create(con, checkfirst=True)
            war_history.history.create(con, checkfirst=True)
            existing = set(con.scalars(select(slots.c.id)))
            for n in range(1, 7):
                if n not in existing:
                    con.execute(slots.insert().values(id=n, nonce=secrets.token_hex(32)))

        initialized = True

    def check_form():
        token = session.get('war_csrf')
        if not token or not hmac.compare_digest(token.encode(),request.form.get('csrf','').encode()):
            abort(403)

    def screen(**kwargs):
        token = session.setdefault('war_csrf', secrets.token_urlsafe(32))
        res = make_response(render_template('war_access.html', csrf=token, **kwargs))
        res.headers.update({'Cache-Control':'private, no-store','X-Frame-Options':'DENY',
                            'Referrer-Policy':'no-referrer','X-Robots-Tag':'noindex'})
        return res

    @app.route('/admin/war-passwords', methods=['GET','POST'])
    def war_passwords():
        denied = owner_guard()
        if denied is not None:
            return denied
        if not os.environ.get('WEKINGS_PASSWORD'):
            abort(503)
        init()
        error = None
        n = None
        if request.method == 'POST':
            check_form()
            n = request.form.get('slot', type=int)
            action = request.form.get('action')
            if n not in range(1,7) or action not in (*LABELS,'rotate','custom'):
                abort(400)
            with db.engine.begin() as con:
                # Serialize changes across all six slots to prevent duplicate passwords.
                locked = con.execute(select(slots).order_by(slots.c.id).with_for_update()).all()
                row = next(r for r in locked if r.id == n)
                if digest(row.nonce+str(row.first)+str(row.second)) != request.form.get('version'):
                    abort(409)
                if action == 'custom':
                    value = request.form.get('new_password', '')
                    encrypted = codes(con)
                    if not 8 <= len(value) <= 128 or value != value.strip() or not value.isprintable():
                        error = 'Введите от 8 до 128 символов без пробелов в начале и конце.'
                    elif value != request.form.get('repeat_password'):
                        error = 'Пароли не совпадают.'
                    elif value == os.environ['WEKINGS_PASSWORD']:
                        error = 'Выберите другой пароль.'
                    elif any(value == password(r, encrypted) for r in locked):
                        error = 'Этот пароль уже используется. Выберите другой.'
                if not error:
                    if action in LABELS:
                        values = {action:None}
                    else:
                        nonce = secrets.token_hex(31)
                        con.execute(custom.delete().where(custom.c.slot == n))
                        if action == 'custom':
                            nonce = 'c:' + nonce
                            token = cipher(n, nonce).encrypt(value.encode()).decode()
                            con.execute(custom.insert().values(slot=n, ciphertext=token))
                        values = dict(nonce=nonce, first=None, second=None)
                    con.execute(update(slots).where(slots.c.id==n).values(**values))
            if not error:
                if action in ('custom','rotate'):
                    session['war_saved'] = n
                return redirect(f'/admin/war-passwords#slot-{n}',303)
        with db.engine.connect() as con:
            encrypted = codes(con)
            current = con.execute(select(slots).order_by(slots.c.id)).all()
            rows = [dict(id=r.id, code=password(r, encrypted), devices=[k for k in LABELS if getattr(r,k)],
                         version=digest(r.nonce+str(r.first)+str(r.second)))
                    for r in current]
            bindings = {(r.id,i):getattr(r,k) for r in current for i,k in enumerate(LABELS,1)}
            war_history.describe(con, rows, bindings)
        return screen(rows=rows, error=error, editing=n, saved=session.pop('war_saved', None))

    @app.route('/wars/login', methods=['GET','POST'])
    def war_login():
        if request.method == 'GET':
            return screen()
        check_form()
        now = time.monotonic()
        ip = request.remote_addr
        with mutex:
            times = [t for t in attempts.pop(ip,[]) if now-t<60]
            attempts[ip] = times
            if len(attempts)>4096:
                attempts.popitem(last=False)
            if len(times)>=20:
                return screen(error='Попробуйте через минуту.'),429
            times.append(now)
        bad = 'Проверьте логин и пароль.'
        if request.form.get('login','').strip().casefold() != 'administrator':
            return screen(error=bad),401
        # Saved passwords never have leading or trailing whitespace.
        supplied = request.form.get('password','').strip().encode()
        if not 8 <= len(supplied) <= 512:
            return screen(error=bad),401
        init()
        device = request.cookies.get(DEVICE) or secrets.token_urlsafe(32)
        fingerprint = digest(device)
        with db.engine.begin() as con:
            encrypted = codes(con)
            match = next((r for r in con.execute(select(slots))
                          if hmac.compare_digest((password(r, encrypted) or '').encode(),supplied)),None)
            if not match:
                return screen(error=bad),401
            row = con.execute(select(slots).where(slots.c.id==match.id).with_for_update()).one()
            if row.nonce != match.nonce:
                return screen(error=bad),401
            if fingerprint not in (row.first,row.second):
                free = next((k for k in LABELS if not getattr(row,k)),None)
                if not free:
                    return screen(error='Оба места заняты. Обратитесь к владельцу сайта.'),403
                result = con.execute(update(slots).where(slots.c.id==row.id,slots.c[free].is_(None),
                                    slots.c.nonce==row.nonce).values({free:fingerprint}))
                if result.rowcount != 1:
                    abort(409)
            place = 1 if row.first==fingerprint else 2 if row.second==fingerprint else LABELS.index(free)+1
            event = war_history.record(con, row.id, place, fingerprint)
        session['war_access'] = [row.id, fingerprint, int(time.time())+43200, event]
        res = redirect('/admin/wars',303)
        res.set_cookie(DEVICE,device,max_age=31536000,secure=True,httponly=True,samesite='Lax',path='/')
        return res

    @app.post('/wars/logout')
    def war_logout():
        check_form()
        session.pop('war_access',None)
        return redirect('/wars/login',303)

    def guard():
        if not os.environ.get('WEKINGS_PASSWORD'):
            abort(503)
        if owner():
            return None
        access = session.get('war_access')
        if access and access[2]>time.time() and access[1]==digest(request.cookies.get(DEVICE,'')):
            with db.engine.begin() as con:
                row = con.execute(select(slots).where(slots.c.id==access[0])).first()
                if row and access[1] in (row.first,row.second):
                    war_history.activity(con, access)
                    return None
        return redirect('/wars/login')
    return guard
