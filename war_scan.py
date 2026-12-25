"""Five-minute moderation scan. Only an admin route reads the stored data."""
from datetime import datetime, timezone
from time import time, monotonic
from urllib.parse import urlsplit, parse_qs, urlencode, urljoin
from zoneinfo import ZoneInfo

from sqlalchemy import Column, Integer, JSON, MetaData, Table, select, text
from requests import RequestException

from war_admin import INDEX, game_reader, listing, readable, report

records = Table('admin_war_reports', MetaData(),
                Column('id', Integer, primary_key=True, autoincrement=False),
                Column('payload', JSON, nullable=False))
CLOCK = ZoneInfo('Europe/Moscow')


def stamp():
    return datetime.now(CLOCK).strftime('%d.%m.%Y %H:%M МСК')


def pages(get, start, doc):
    pending = {start: doc}
    seen = set()
    result = {}
    category = parse_qs(urlsplit(start).query).get('filter')
    while pending:
        path, page = pending.popitem()
        if path in seen:
            continue
        seen.add(path)
        if page is None:
            page = get(path)
        _, cards = listing(page)
        if not cards and not page.select('a[href*="/moderation/wars"]') and 'МОДЕРАЦИЯ ВОЙН' not in page.get_text().upper():
            raise ValueError('Unexpected moderation page')
        result.update(cards)
        for link in page.select('a[href]'):
            u = urlsplit(urljoin(start, link['href']))
            if u.path != '/moderation/wars' or not readable(u):
                continue
            args = parse_qs(u.query)
            if 'page' not in args or args.get('filter', category) != category:
                continue
            params = {'filter': category[0]} if category else {}
            params['page'] = str(int(args['page'][0]))
            target = u.path + '?' + urlencode(params)
            if target not in seen:
                pending[target] = None
    return result


def scan(get, lookup, old, save):
    first = get(INDEX)
    tabs, _ = listing(first)
    if len(tabs) < 2:
        raise ValueError('Missing moderation menu')
    errors = 0
    list_errors = False
    seen = {}
    for tab in (0, 1, 2, 3):
        try:
            path = tabs[tab]
            cards = pages(get, path, first if path == INDEX else None)
        except (KeyError, ValueError, RequestException):
            list_errors = True
            errors += 1
            continue
        for wid, caption in cards.items():
            if wid > 0:
                seen.setdefault(wid, (tab, caption))
    # Oldest attempt first across categories, including after a partial scan.
    for wid in sorted(seen, key=lambda k: (old.get(k, {}).get('attempt', 0), seen[k][0])):
        tab, caption = seen[wid]
        previous = old.get(wid, {})
        if tab == 3 and previous.get('tab') == 3 and previous.get('final'):
            continue
        item = dict(previous, caption=caption or previous.get('caption',''),
                    tab=tab, attempt=time(), final=False)
        try:
            data = report(get, wid, lookup)
            if None in data['totals'] and previous.get('complete'):
                raise ValueError('Incomplete statistics')
            item.update(data, complete=None not in data['totals'], saved=stamp(),
                        final=tab == 3 and None not in data['totals'], failed=False)
        except (RequestException, ValueError):
            errors += 1
            item['failed'] = True
        save(wid, item)
    for wid, item in old.items():
        if wid not in seen and len(tabs) >= 4 and not list_errors and item['tab'] != 4:
            save(wid, dict(item, tab=4))
    return dict(checked=stamp(), errors=errors, count=len(seen))


def setup(app, db, Player):
    def read_all():
        with db.engine.connect() as con:
            return dict(con.execute(select(records)).all())

    def save(wid, item):
        with db.engine.begin() as con:
            if not con.execute(records.update().where(records.c.id == wid).values(payload=item)).rowcount:
                con.execute(records.insert().values(id=wid, payload=item))

    def cache(tab, wid):
        from sqlalchemy import inspect
        if not inspect(db.engine).has_table(records.name):
            return None
        with db.engine.connect() as con:
            stmt = select(records)
            if wid and wid > 0:
                stmt = stmt.where(records.c.id.in_([0,wid]))
            items = dict(con.execute(stmt).all())
        state = items.pop(0, {})
        if state and int(time() // 300) - state.get("slot", 0) > 1:
            state["interrupted"] = True
        if not items and not state:
            return None
        if wid and wid > 0:
            item = items.get(wid)
            if not item or not item.get('rows'):
                return dict(error='Отчёт ещё не получен. Повторная проверка каждые 5 минут.')
            item.pop("tab", None)
            return dict(item, state=state)
        return dict(wars={i:items[i]['caption'] for i in sorted(items, reverse=True)
                          if items[i]['tab'] == tab}, state=state)

    def run():
        with app.app_context(), db.engine.begin() as lock:
            if lock.dialect.name == 'postgresql':
                if not lock.scalar(text('SELECT pg_try_advisory_xact_lock(47675001)')):
                    return
            records.create(db.engine, checkfirst=True)
            old = read_all()
            state = old.pop(0, {})
            slot = int(time() // 300)
            if state.get('slot') == slot:
                return
            start = monotonic()

            def lookup(ids):
                try:
                    players = Player.query.filter(Player.id.in_(ids)).all()
                    db.session.expunge_all()
                    return {p.id:p for p in players}
                finally:
                    db.session.remove()

            try:
                with game_reader() as fetch:
                    def get(path):
                        if monotonic() - start > 270:
                            raise TimeoutError()
                        return fetch(path)
                    status = scan(get, lookup, old, save)
            except (TimeoutError, RequestException, ValueError):
                status = dict(checked=stamp(), errors=1, interrupted=True)
                app.logger.warning('War check incomplete. Check game session and response times.')
            save(0, dict(status, slot=slot))
    return cache, run


def schedule(scheduler, run):
    scheduler.add_job(run, 'cron', minute='*/5', second=0, id='admin-war-scan',
                      next_run_time=datetime.now(timezone.utc), coalesce=True,
                      max_instances=1, replace_existing=True, misfire_grace_time=60)
