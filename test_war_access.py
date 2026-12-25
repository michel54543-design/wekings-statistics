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
        self.assertEqual(enter(a,chosen),303)
        self.assertEqual(enter(c,chosen),303)
        self.assertEqual(enter(b,chosen),403)
        self.assertEqual(custom(4,chosen).status_code,200)
        self.assertEqual(page(admin,panel).select('code')[1].text,chosen)
        self.assertEqual(a.get(panel).location,'/wekings-login')
        from war_access import custom as codes_table
        with app.app_context():
            self.assertNotIn(chosen,db.session.scalar(db.select(codes_table.c.ciphertext)))
