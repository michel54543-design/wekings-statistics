from war_admin import *
from flask import Flask
from types import SimpleNamespace as NS
from unittest import TestCase

class Tests(TestCase):
    def test_paths(self):
        for role in ROLES:
            self.assertTrue(readable(urlsplit(f'/clan/war/4767/warriors/{role}')))
        self.assertFalse(readable(urlsplit('/clan/war/4767/warriors/1')))
        for path in ['/clan/war/4767/reject','/moderation/wars?approve=1','/clan/war/4767?cancel=1']:
            self.assertFalse(readable(urlsplit(path)))

    def test_access(self):
        app=Flask(__name__)
        register_wars(app, lambda: ('',403), None)
        self.assertEqual(app.test_client().get('/admin/wars?war=4767').status_code,403)

    def test_example(self):
        pages={INDEX:'<div>A — B<a href="/clan/war/4767#consent-war-moderation">Открыть войну #4 767</a></div>',
               '/clan/war/4767':''.join(f'<a href="/clan/{i}">{i}</a><a href="https://wekings.mobi/clan/war/4767/warriors/{ROLES[i]}">Воины: 5</a>' for i in (1,0))}
        for i in range(2):
            pages[f'/clan/war/4767/warriors/{ROLES[i]}']=''.join(f'<a href="/hero/detail?player={j}">nick</a>' for j in range(i*5+1,i*5+6))
        def get(p): return BeautifulSoup(pages[p],'html.parser')
        def lookup(ids): return {i:NS(nickname=str(i),level=10,**dict.fromkeys(FIELDS,i)) for i in ids}
        data=load(get,1,4767,lookup)
        self.assertEqual([g[0] for g in data['info']],['0','1'])
        self.assertRaises(ValueError,sides,get('/clan/war/4767'),4766)
        self.assertEqual(data['rows'][0][0]['name'],'5')
        self.assertEqual(data['totals'],[75,200])
        with Flask(__name__).test_request_context():
            self.assertIn('166,7 %',render_template('wars.html',tabs=TABS,tab=1,wid=4767,**data))
        self.assertRaises(ValueError,roster,get('/clan/war/4767/warriors/attacker'),6)
        self.assertRaises(ValueError,load,get,1,999,lookup)
        self.assertEqual(compare([[1],[2]],{})[1],[None,None])

    def test_admin_requests(self):
        from unittest.mock import MagicMock, patch
        client = MagicMock()
        client.__enter__.return_value = client
        root = 'https://wekings.mobi'
        base = '/clan/war/4767'
        pages = {
            INDEX: f'<a href="{base}#consent-war-moderation">Открыть войну #4 767</a>',
            base: ''.join(f'<a href="{base}/warriors/{role}">Воины: 1</a>' for role in ROLES),
            base + '/warriors/attacker': '<a href="/hero/detail?player=4">Alpha</a>',
            base + '/warriors/defender': '<a href="/hero/detail?player=7">Beta</a>',
        }
        def fetch(url, timeout, allow_redirects):
            self.assertFalse(allow_redirects)
            self.assertTrue(url.startswith(root+'/'))
            return NS(status_code=200, content=pages[url[len(root):]].encode())
        client.get.side_effect = fetch
        model = MagicMock()
        model.query.filter.return_value.all.return_value = [
            NS(id=i, nickname=name, level=20, **dict.fromkeys(FIELDS, i))
            for i,name in [(7,'Beta'),(4,'Alpha')]]
        app = Flask(__name__)
        app.testing = True
        register_wars(app,lambda:None,model)
        scraper = NS(BASE_URL=root,TIMEOUT=3,_session=lambda saved:client)
        with patch.dict('sys.modules',scraper=scraper):
            res = app.test_client().get('/admin/wars?war=4767')
        self.assertEqual(res.status_code,200)
        self.assertTrue(res.cache_control.no_store)
        self.assertLess(res.data.index(b'Alpha'),res.data.index(b'Beta'))
        self.assertEqual(client.get.call_count,4)

    def test_level_order(self):
        teams = [[34,41,32,21],[43,32,15,30]]
        players = {i:NS(nickname=str(i),level=l,**dict.fromkeys(FIELDS,10-i))
                   for i,l in enumerate(teams[0]+teams[1])}
        rows, totals = compare([range(4),range(4,8)],players)
        self.assertEqual([[p['level'] for p in team] for team in zip(*rows)],
                         [[41,34,32,21],[43,32,30,15]])
        self.assertEqual(totals,[170,90])
        self.assertEqual([p['score'] for p in by_level([dict(level=None,score=90),
            dict(level=20,score=3),dict(level=20,score=5)])],[5,3,90])

    def test_saved_level_order(self):
        app=Flask(__name__)
        def hero(level):
            return dict(name='hero'+str(level),level=level,stats=[1]*5,score=5)
        def cached(tab,wid):
            return dict(info=[('A',2,''),('B',3,'')],totals=[10,15],
                        rows=[[hero(34),hero(15)],[hero(41),hero(43)],[None,hero(30)]])
        register_wars(app,lambda:None,None,cached)
        html=app.test_client().get('/admin/wars?war=4766').get_data(as_text=True)
        self.assertEqual(re.findall(r'hero(\d+)',html),['41','43','34','30','15'])

    def test_public_wars(self):
        app=Flask(__name__)
        app.testing=True
        def cache(tab,wid):
            return dict(wars={4767:'A — B'})
        register_public_wars(app,None,cache)
        client=app.test_client()
        for path in ['/wars','/wars?tab=3','/admin/wars']:
            response=client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertIn(b'4767',response.data)
            self.assertNotIn(b'/wars/logout',response.data)
            self.assertNotIn(b'password',response.data)
        for path in ['/wars?tab=0','/wars?tab=2','/wars?tab=4','/admin/war-passwords']:
            self.assertEqual(client.get(path).status_code,404)
        self.assertEqual(client.get('/wars/login').location,'/wars')
