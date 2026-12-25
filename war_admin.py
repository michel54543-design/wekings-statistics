"""Read-only view of clan war registrations."""
import re
from contextlib import contextmanager
from itertools import zip_longest
from urllib.parse import urljoin, urlsplit, parse_qs
from bs4 import BeautifulSoup
from flask import abort, redirect, request, render_template, make_response
from requests import RequestException

TABS = ('Ожидают одобрения', 'Назначены', 'Идут', 'Завершены', 'Архив')
INDEX = '/moderation/wars?filter=declared'
FIELDS = ('power', 'defense', 'agility', 'mastery', 'vitality')


def label(tag):
    return ' '.join(tag.stripped_strings)


def listing(doc):
    tabs = {1: INDEX}
    wars = {}
    for link in doc.select('a[href]'):
        url = urlsplit(link['href'])
        name = label(link)
        if url.path == '/moderation/wars' and name in TABS:
            if not url.query or re.fullmatch(r'filter=[a-zA-Z_-]+', url.query):
                tabs[TABS.index(name)] = url.path + ('?' + url.query if url.query else '')
        match = re.fullmatch(r'/clan/war/([0-9]+)/?', url.path)
        if match and 'Открыть войну' in name:
            card = link.parent
            while card.parent and label(card) == name:
                card = card.parent
            caption = label(card).split('Открыть войну')[0].strip()
            wars[int(match[1])] = caption[:240] if len(card.select('a[href*="/clan/war/"]')) == 1 else ''
    return tabs, wars


ROLES = ('attacker', 'defender')


def sides(doc, wid):
    result = {}
    for link in doc.select('a[href]'):
        path = urlsplit(link['href']).path.rstrip('/')
        match = re.fullmatch(fr'/clan/war/{wid}/warriors/(attacker|defender)', path)
        if not match:
            continue
        role = match[1]
        number = re.search(r'\d+', label(link))
        if not number:
            continue
        count = int(number[0])
        if role in result and result[role][1] != count:
            raise ValueError('В заявке разные числа воинов для одной стороны.')
        clan = link.find_previous('a', href=re.compile(r'/clan/(?!war)'))
        result[role] = (label(clan) if clan else '', count, path)
    if len(result) != 2:
        raise ValueError('Не удалось определить обе стороны этой войны.')
    teams = [result[role] for role in ROLES]
    if teams[0][0] == teams[1][0]:
        teams = [('', count, path) for _, count, path in teams]
    return teams


def roster(doc, count):
    ids = []
    for link in doc.select('a[href]'):
        url = urlsplit(link['href'])
        if url.path != '/hero/detail':
            continue
        pid = parse_qs(url.query).get('player', [''])[0]
        if pid.isdecimal() and int(pid) not in ids:
            ids.append(int(pid))
    if len(ids) != count or not ids:
        raise ValueError('Число профилей не совпадает с заявкой. Сравнение остановлено.')
    return ids


def by_level(team):
    def rank(player):
        level = player.get('level')
        score = player.get('score')
        return (int(level) if level is not None else -1, score if score is not None else -1)
    return sorted(team, key=rank, reverse=True)


def compare(groups, players):
    teams = []
    seen = set()
    for ids in groups:
        team = []
        for pid in ids:
            if pid in seen:
                raise ValueError('Повтор игрока в заявке.')
            seen.add(pid)
            player = players.get(pid)
            stats = [getattr(player, k, None) for k in FIELDS]
            score = sum(stats) if None not in stats else None
            team.append(dict(name=player.nickname if player else f'ID {pid}',
                             level=getattr(player, 'level', None), stats=stats, score=score))
        teams.append(by_level(team))
    totals = [sum(p['score'] for p in team) if all(p['score'] is not None for p in team) else None for team in teams]
    return list(zip_longest(*teams)), totals


def load(get, tab, wid, lookup):
    tabs, wars = listing(get(INDEX))
    if tab not in tabs:
        raise ValueError('Вкладка не найдена в меню игры.')
    if tab != 1:
        wars = listing(get(tabs[tab]))[1]
    data = dict(wars=wars)
    if not wid:
        return data
    if wid not in wars:
        raise ValueError('Война отсутствует в выбранном списке.')
    return dict(data, **report(get, wid, lookup))


def report(get, wid, lookup):
    info = sides(get(f'/clan/war/{wid}'), wid)
    groups = [roster(get(path), size) for _, size, path in info]
    rows, totals = compare(groups, lookup(groups[0] + groups[1]))
    return dict(info=info, rows=rows, totals=totals)


def readable(url):
    if url.path == '/moderation/wars':
        return not url.query or all(re.fullmatch(r'filter=[a-zA-Z_-]+|page=[0-9]+', x)
                                    for x in url.query.split('&'))
    return not url.query and bool(re.fullmatch(
        r'/clan/war/[0-9]+(?:/warriors/(?:attacker|defender))?/?', url.path))


@contextmanager
def game_reader():
    from scraper import _session, BASE_URL, TIMEOUT
    with _session(saved=True) as client:
        def get(path):
            url = urlsplit(urljoin(BASE_URL + '/', path))
            if (url.scheme != 'https' or url.netloc != urlsplit(BASE_URL).netloc
                or not readable(url)):
                raise ValueError('Нужно уточнить формат ссылки на состав.')
            r = client.get(url.geturl(), timeout=TIMEOUT, allow_redirects=False)
            if r.status_code != 200:
                raise ValueError('Проверьте вход в игру и права на модерацию.')
            return BeautifulSoup(r.content, 'html.parser', from_encoding='utf-8')
        yield get


def register_public_wars(app, Player, cache):
    @app.route('/wars/login', methods=['GET', 'POST'])
    @app.post('/wars/logout')
    def legacy_war_login():
        return redirect('/wars', 303)

    def public_tabs():
        if request.args.get('tab', '1') not in ('1', '3'):
            abort(404)
        if 'war' in request.args:
            wid = request.args.get('war', type=int)
            if not wid or not 0 < wid <= 2147483647:
                abort(404)

    register_wars(app, public_tabs, Player, cache, public=True)


def register_wars(app, guard, Player, cache=None, *, public=False):
    @app.get('/admin/wars')
    def admin_wars():
        denied = guard()
        if denied is not None:
            return denied
        tab = request.args.get('tab', 1, type=int)
        wid = request.args.get('war', type=int)
        def lookup(ids):
            return {p.id: p for p in Player.query.filter(Player.id.in_(ids)).all()}
        data = cache(tab, wid) if cache else None
        if data and data.get('rows'):
            # Older reports were saved in score order. Keep each side independent.
            left, right = zip(*data['rows'])
            data = dict(data, rows=list(zip_longest(by_level(filter(None, left)),
                                                    by_level(filter(None, right)))))
        if data is None:
            try:
                with game_reader() as get:
                    data = load(get, tab, wid, lookup)
            except (RequestException, ValueError):
                data = dict(error='Не удалось загрузить войну. Проверьте вход и составы.')
        response = make_response(render_template('wars.html', tabs=TABS, tab=tab, wid=wid, **data))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    if public:
        app.add_url_rule('/wars', 'public_wars', admin_wars)
