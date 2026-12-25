from unittest import TestCase
from unittest.mock import patch
from bs4 import BeautifulSoup
from flask import Flask, session, redirect
from flask_sqlalchemy import SQLAlchemy
from war_access import register_access
from war_admin import register_wars

class AccessTest(TestCase):
    @patch.dict('os.environ', WEKINGS_PASSWORD='unit-test-only')
    def test_guests(self):
        app=Flask(__name__)
        app.config.update(SECRET_KEY='test',TESTING=True,SQLALCHEMY_DATABASE_URI='sqlite://')
        db=SQLAlchemy(app)
        def owner():
            return session.get('wekings_admin') is True
        def guard():
            return None if owner() else redirect('/wekings-login')
        access=register_access(app,db,owner,guard)
        register_wars(app,access,None,lambda t,w:dict(wars={}))
        admin,a,b,c=[app.test_client() for _ in range(4)]
        with admin.session_transaction() as sess:
            sess['wekings_admin']=True
        panel='/admin/war-passwords'
        login='/wars/login'
        wars='/admin/wars'
        def page(client,path):
            return BeautifulSoup(client.get(path).data,'html.parser')
        def enter(client,pw):
            csrf=page(client,login).select_one('[name=csrf]')['value']
            return client.post(login,data=dict(csrf=csrf,login='Administrator',password=pw)).status_code
        def change(action):
            fields={i['name']:i['value'] for i in page(admin,panel).select_one('form').select('input')}
            self.assertEqual(admin.post(panel,data=dict(fields,action=action)).status_code,303)
        codes=[tag.text for tag in page(admin,panel).select('code')]
        self.assertEqual(len(set(codes)),6)
        self.assertEqual(a.get(wars).location,login)
        self.assertEqual(a.post(login).status_code,403)
        self.assertEqual(enter(a,'wrong'),401)
        for client in (a,a,b):
            self.assertEqual(enter(client,codes[0]),303)
            self.assertEqual(client.get(wars).status_code,200)
            self.assertEqual(client.get(panel).location,'/wekings-login')
        self.assertEqual(enter(c,codes[0]),403)
        self.assertEqual(enter(c,codes[1]),303)
        change('first')
        self.assertEqual(a.get(wars).status_code,302)
        self.assertEqual(b.get(wars).status_code,200)
        self.assertEqual(enter(c,codes[0]),303)
        change('rotate')
        for client in (b,c):
            self.assertEqual(client.get(wars).status_code,302)
        self.assertEqual(enter(a,codes[0]),401)
        self.assertEqual(enter(a,codes[1]),303)
        with a.session_transaction() as s:
            token=s['war_csrf']
        self.assertEqual(a.post('/wars/logout',data=dict(csrf=token)).status_code,303)
        self.assertEqual(a.get(wars).status_code,302)
        self.assertEqual(admin.get(wars).status_code,200)

        def custom(n, value, repeat=None):
            form=page(admin,panel).select('article')[n-1].select('form')[-1]
            fields={i['name']:i['value'] for i in form.select('input[type=hidden]')}
            return admin.post(panel,data=dict(fields,action='custom',new_password=value,
                                             repeat_password=value if repeat is None else repeat))
        chosen='Пример-12345!'
        self.assertEqual(enter(a,codes[1]),303)
        self.assertEqual(enter(b,codes[2]),303)
        self.assertEqual(custom(2,chosen,'other').status_code,200)
        self.assertEqual(custom(2,'short').status_code,200)
        self.assertEqual(custom(2,codes[2]).status_code,200)
        self.assertEqual(a.get(wars).status_code,200)
        self.assertEqual(custom(2,chosen).status_code,303)
        self.assertEqual(a.get(wars).status_code,302)
        self.assertEqual(b.get(wars).status_code,200)
        self.assertEqual(enter(a,codes[1]),401)
        field=page(a,login).select_one('[name=login]')
        self.assertEqual(field['value'],'Administrator')
        self.assertTrue(field.has_attr('readonly'))
        self.assertEqual(enter(a,chosen.swapcase()),401)
        self.assertEqual(enter(a,' '+chosen+'\u00a0'),303)
        self.assertEqual(enter(c,chosen),303)
        self.assertEqual(enter(b,chosen),403)
        self.assertEqual(custom(4,chosen).status_code,200)
        self.assertEqual(page(admin,panel).select('code')[1].text,chosen)
        self.assertEqual(a.get(panel).location,'/wekings-login')
        from war_access import custom as codes_table
        with app.app_context():
            self.assertNotIn(chosen,db.session.scalar(db.select(codes_table.c.ciphertext)))

    @patch.dict('os.environ', WEKINGS_PASSWORD='test-only', RENDER='true')
    def test_history(self):
        import war_history as wh
        app=Flask(__name__)
        app.config.update(SECRET_KEY='test',TESTING=True,SQLALCHEMY_DATABASE_URI='sqlite://')
        db=SQLAlchemy(app)
        def owner():
            return session.get('wekings_admin') is True
        guard=register_access(app,db,owner,lambda: None if owner() else redirect('/wekings-login'))
        register_wars(app,guard,None,lambda t,w:dict(wars={}))
        admin,guest=app.test_client(),app.test_client()
        with admin.session_transaction() as sess:
            sess['wekings_admin']=True
        panel='/admin/war-passwords'
        login='/wars/login'
        code=BeautifulSoup(admin.get(panel).data,'html.parser').select_one('code').text
        csrf=BeautifulSoup(guest.get(login).data,'html.parser').select_one('[name=csrf]')['value']
        headers={'User-Agent':'Android Chrome/110','CF-Connecting-IP':'8.8.8.8'}
        with patch('war_history.maxminddb.open_database') as geo:
            geo.return_value.__enter__.return_value.get.return_value={'city':{'names':{'ru':'Город'}}}
            for pw,status in [('a'*24,401),(code,303)]:
                res=guest.post(login,data=dict(csrf=csrf,login='Administrator',password=pw),headers=headers)
                self.assertEqual(res.status_code,status)
        self.assertEqual(guest.get(panel).status_code,302)
        self.assertNotIn(b'8.8.8.8',guest.get('/admin/wars').data)
        html=admin.get(panel).get_data(as_text=True)
        self.assertIn('Город · IP 8.8.8.8',html)
        self.assertEqual(html.count('8.8.8.8'),2)
        self.assertNotIn(b'8.8.8.8',guest.get(panel,follow_redirects=True).data)
        self.assertNotIn(b'8.8.8.8',guest.get(login).data)
        self.assertEqual(wh._owner_address('93.**.**.224','old'),'93.**.**.224')
        sealed=wh._seal('2001:4860:4860::8888','device')
        self.assertLessEqual(len(sealed),64)
        self.assertEqual(wh._owner_address(sealed,'device'),'2001:4860:4860::8888')
        self.assertEqual(wh._owner_address(sealed,'other'),'—')
        self.assertIn('Android · Chrome',html)
        with app.app_context(),db.engine.begin() as con:
            event=con.execute(db.select(wh.history)).one()
            self.assertNotIn('8.8.8.8',event.network)
            con.execute(wh.history.update().values(seen=event.seen-500))
        guest.get('/admin/wars')
        with app.app_context(),db.engine.begin() as con:
            self.assertGreaterEqual(con.scalar(db.select(wh.history.c.seen)),event.seen)
            con.execute(wh.history.update().values(entered=event.entered-wh.AGE))
        self.assertNotIn(b'8.8.8.8',admin.get(panel).data)
        with app.app_context(),db.engine.begin() as con:
            wh.purge(con)
            self.assertIsNone(con.execute(db.select(wh.history)).first())
