"""Owner-only, 30-day history of successful war logins."""
import base64
import hmac
import gzip
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
import ipaddress
import logging
import os
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import maxminddb
import requests
from sqlalchemy import BigInteger, Column, Integer, MetaData, String, Table, select
from flask import request

history = Table('war_login_history', MetaData(),
    Column('id', Integer, primary_key=True),
    Column('slot', Integer, nullable=False),
    Column('place', Integer, nullable=False),
    Column('device', String(64), nullable=False),
    Column('client', String(96), nullable=False),
    Column('network', String(64), nullable=False),
    Column('location', String(200), nullable=False),
    Column('entered', BigInteger, index=True, nullable=False),
    Column('seen', BigInteger, nullable=False))
AGE = 30*86400
MSK = ZoneInfo('Europe/Moscow')
log = logging.getLogger(__name__)
folder = Path(tempfile.mkdtemp(prefix='war-city-'))
city_db = folder / 'dbip.mmdb'


def refresh_city():
    # A monthly local copy. No visitor addresses are sent to DB-IP.
    now = datetime.now(timezone.utc)
    if city_db.exists() and city_db.stat().st_mtime > time.time()-7*86400:
        return
    tmp = folder / 'download.tmp'
    for date in (now, now.replace(day=1)-timedelta(days=1)):
        url = f'https://download.db-ip.com/free/dbip-city-lite-{date:%Y-%m}.mmdb.gz'
        try:
            with requests.get(url,stream=True,timeout=(6,30)) as response:
                response.raise_for_status()
                with gzip.GzipFile(fileobj=response.raw) as data, tmp.open('wb') as out:
                    shutil.copyfileobj(data,out,128*1024)
            with maxminddb.open_database(str(tmp)) as reader:
                reader.metadata()
            tmp.replace(city_db)
            log.info('War city database ready')
            return
        except Exception:
            tmp.unlink(missing_ok=True)
    log.warning('War city database unavailable')


def purge(con):
    con.execute(history.delete().where(history.c.entered <= int(time.time())-AGE))


def schedule_history(app, db, scheduler):
    def maintenance():
        with app.app_context(), db.engine.begin() as con:
            if con.dialect.name == 'postgresql':
                con.execute(select(db.func.pg_advisory_xact_lock(47675002)))
            history.create(con,checkfirst=True)
            purge(con)
        refresh_city()
    scheduler.add_job(maintenance,'interval',hours=1,id='war-login-maintenance',
                      next_run_time=datetime.now(timezone.utc),max_instances=1,coalesce=True)


def origin():
    addr = request.remote_addr or ''
    if os.getenv('RENDER') == 'true':
        addr = (request.headers.get('CF-Connecting-IP') or
                request.headers.get('X-Forwarded-For','').split(',')[-1].strip() or addr)
    try:
        ip = ipaddress.ip_address(addr)
        ip = getattr(ip,'ipv4_mapped',None) or ip
    except ValueError:
        return '—','Не определено'
    if not ip.is_global:
        return '—','Не определено'
    try:
        with maxminddb.open_database(str(city_db)) as reader:
            data = reader.get(str(ip)) or {}
        labels = [data.get(k,{}).get('names',{}) for k in ('country','city')]
        location = ', '.join(filter(None,(n.get('ru') or n.get('en') for n in labels)))
    except Exception:
        location = ''
    return str(ip),location[:200] or 'Не определено'


def client_name():
    ua = request.user_agent.string.lower()
    system = next((name for key,name in [('android','Android'),('iphone','iPhone'),
        ('ipad','iPad'),('windows','Windows'),('macintosh','macOS'),('linux','Linux')]
        if key in ua),'Устройство не определено')
    browser = next((name for key,name in [('edg','Edge'),('samsungbrowser','Samsung Internet'),
        ('yabrowser','Яндекс Браузер'),('opr/','Opera'),('firefox','Firefox'),('fxios','Firefox'),
        ('brave','Brave'),('chrome','Chrome'),('crios','Chrome'),('safari','Safari')]
        if key in ua),'Браузер не определён')
    return system+' · '+browser


def _address_cipher():
    key = hmac.digest(os.environ['WEKINGS_PASSWORD'].encode(), b'war-history/ip/v1', 'sha256')
    return AESGCM(key)


def _seal(address, device):
    if address == '—':
        return address
    nonce = os.urandom(12)
    encrypted = _address_cipher().encrypt(nonce, ipaddress.ip_address(address).packed, device.encode())
    # IPv6: 12 bytes of nonce + 16 address + 16 tag fit the existing 64-character field.
    return 'ip1:' + base64.urlsafe_b64encode(nonce + encrypted).decode()


def _owner_address(value, device):
    if not value.startswith('ip1:'):
        return value  # Historical masked entries
    try:
        raw = base64.urlsafe_b64decode(value[4:])
        packed = _address_cipher().decrypt(raw[:12], raw[12:], device.encode())
        return str(ipaddress.ip_address(packed))
    except (InvalidTag, ValueError):
        return '—'


def record(con, slot, place, device):
    now = int(time.time())
    network, location = origin()
    result = con.execute(history.insert().values(slot=slot,place=place,device=device,
        network=_seal(network, device), location=location,client=client_name(),entered=now,seen=now))
    return result.inserted_primary_key[0]


def activity(con, access):
    if len(access)<4:
        return
    now = int(time.time())
    con.execute(history.update().where(history.c.id==access[3],history.c.slot==access[0],
                history.c.device==access[1],history.c.seen<now-30).values(seen=now))


def describe(con, rows, bindings):
    now = int(time.time())
    def display(ts):
        return datetime.fromtimestamp(ts,MSK).strftime('%d.%m.%Y %H:%M')
    by_slot = {r['id']:r for r in rows}
    for r in rows:
        r.update(events=[],details={})
    events = con.execute(select(history).where(history.c.entered>now-AGE)
                         .order_by(history.c.entered.desc(),history.c.id.desc()))
    for e in events:
        r = by_slot[e.slot]
        event = dict(client=e.client,location=e.location,network=_owner_address(e.network, e.device),
                     entered=display(e.entered),seen=display(e.seen),recent=now-e.seen<300,
                     place=e.place)
        r['events'].append(event)
        if bindings.get((e.slot,e.place))==e.device:
            r['details'].setdefault(e.place,event)
