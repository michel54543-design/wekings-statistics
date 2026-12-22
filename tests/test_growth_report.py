import os
import sys
import unittest
from pathlib import Path
from datetime import datetime, timezone
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.update(DATABASE_URL='sqlite:///:memory:', SCAN_ENABLED='false', DB_INIT_ON_BOOT='true', DB_MAINTENANCE_ON_BOOT='false')
from app import app, db, PlayerSnapshot, SnapshotBatch, _snapshot_dates_cache

class GrowthReportTests(unittest.TestCase):
    def setUp(self):
        self.context = app.app_context()
        self.context.push()
        db.drop_all()
        db.create_all()
        _snapshot_dates_cache.update(at=0, dates=None, finished_at=None)
        for day in [1, 4, 8]:
            at = datetime(2026, 12, day, 10, tzinfo=timezone.utc)
            db.session.add(SnapshotBatch(batch_at=at, created_at=at))
            db.session.add(PlayerSnapshot(id=day, player_id=1, nickname='Викинг', batch_at=at, clan='Север', brotherhood='Союз', level=20, power=100+day, defense=90, agility=80, mastery=70, vitality=60, stat_sum=400+day, glory=1000-day))
            if day == 8:
                db.session.add(PlayerSnapshot(id=99, player_id=2, nickname='Новичок', batch_at=at, clan='Север', level=10, power=500, stat_sum=500))
        db.session.commit()
        self.client = app.test_client()

    def tearDown(self):
        db.session.remove()
        self.context.pop()

    def login(self):
        with self.client.session_transaction() as session:
            session['wekings_admin'] = True

    def test_public_routes(self):
        for url in ['/growth-report', '/growth-report/names']:
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_group_missing_baseline_and_negative(self):
        r = self.client.get('/growth-report', query_string=dict(generate=1,kind='clan',name='Север',start='2026-12-01',end='2026-12-08'))
        self.assertEqual(r.status_code, 200)
        text=r.get_data(as_text=True)
        self.assertIn('+7', text)
        self.assertIn('-7', text)
        self.assertIn('Без начального снимка: 1', text)
        self.assertNotIn('+500', text)
        self.assertIn('Новичок', text)
        self.assertNotIn('window.print', text)
        self.assertNotIn('Скачать PDF', text)
        self.assertNotIn('/admin/db-usage', text)

    def test_player_daily_and_invalid_period(self):
        self.login()
        args=dict(generate=1,kind='nickname',name='Викинг',start='2026-12-01',end='2026-12-08')
        text=self.client.get('/growth-report',query_string=args).get_data(as_text=True)
        self.assertIn('По дням', text)
        self.assertIn('04.12.2026', text)
        self.assertIn('+3', text)
        self.assertIn('+4', text)
        args['end']='2026-12-01'
        self.assertIn('Дата окончания должна', self.client.get('/growth-report',query_string=args).get_data(as_text=True))

    def test_names_and_no_snapshots(self):
        self.login()
        self.assertEqual(self.client.get('/growth-report/names?kind=clan&q=Сев').json,['Север'])
        self.assertEqual(self.client.get('/growth-report/names?kind=invalid').status_code,400)
        self.assertEqual(self.client.get('/growth-report/names?kind=clan&end=2026-11-01').json,[])
        self.assertEqual(self.client.get('/growth-report').status_code,200)

if __name__ == '__main__':
    unittest.main()
