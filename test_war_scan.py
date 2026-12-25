from contextlib import nullcontext
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch
from apscheduler.schedulers.background import BackgroundScheduler
from bs4 import BeautifulSoup
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from war_admin import INDEX, TABS, FIELDS, register_wars
from war_scan import schedule, setup


class WarScanTests(TestCase):
    def test_interval(self):
        scheduler = BackgroundScheduler(timezone='UTC')
        schedule(scheduler, lambda: None)
        job = scheduler.get_job('admin-war-scan')
        self.assertEqual(job.max_instances, 1)
        now = datetime(2026,12,25,12,55,tzinfo=timezone.utc)
        self.assertEqual((job.trigger.get_next_fire_time(now, now)-now).total_seconds(),300)

    def test_rounds(self):
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
        app.testing = True
        db = SQLAlchemy(app)
        class Player(db.Model):
            id = db.Column(db.Integer, primary_key=True)
            nickname = db.Column(db.String)
            level = 20
            for field in FIELDS:
                locals()[field] = db.Column(db.Integer)
        cache, run = setup(app, db, Player)
        register_wars(app, lambda: None, Player, cache)
        with app.app_context():
            db.create_all()
            db.session.add_all(Player(id=i, nickname=f'Player{i}', **dict.fromkeys(FIELDS,i)) for i in (1,2))
            db.session.commit()
        menu = ''.join(f'<a href="/moderation/wars?filter={key}">{title}</a>'
                       for key,title in zip(['waiting','declared','running','done'],TABS))
        card = '<div>A — B <a href="/clan/war/4767">Открыть войну</a></div>'
        pages = {'/moderation/wars?filter='+k:menu for k in ('waiting','running','done')}
        pages[INDEX] = menu + '<a href="?page=2">2</a><a href="?filter=done&page=2">2</a>'
        pages[INDEX+'&page=2'] = menu + card
        pages['/moderation/wars?filter=running'] += card
        base = '/clan/war/4767'
        pages[base] = ''
        for i,role in enumerate(('attacker','defender'),1):
            path = base+'/warriors/'+role
            pages[base]+=f'<a href="{path}">Воины: 1</a>'
            pages[path]=f'<a href="/hero/detail?player={i}">nick</a>'
        calls = []
        def get(path):
            calls.append(path)
            return BeautifulSoup(pages[path],'html.parser')
        with patch('war_scan.game_reader',return_value=nullcontext(get)), patch('war_scan.time',return_value=300) as clock:
            run()
            run()
            self.assertEqual([p for p in calls if p.startswith('/moderation/')], [INDEX, INDEX+'&page=2'])
            self.assertEqual(calls.count(base),1)
            client = app.test_client()
            self.assertIn(b'4767',client.get('/admin/wars').data)
            self.assertIn(b'Player1',client.get('/admin/wars?war=4767').data)
            pages[base]=''
            clock.return_value=600
            run()
            with app.app_context():
                self.assertTrue(cache(1,4767)['failed'])
                self.assertEqual(cache(1,4767)['totals'],[5,10])
            pages[INDEX] = menu
            clock.return_value=900
            run()
            self.assertIn(b'4767',client.get('/admin/wars?tab=4').data)
            pages[INDEX] = 'login'
            clock.return_value=1200
            run()
            with app.app_context():
                self.assertTrue(cache(1,None)['state']['interrupted'])
                self.assertIn('error',cache(1,4767))
                self.assertEqual(cache(4,4767)['totals'],[5,10])
