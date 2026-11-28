"""Public hiring form and card uploads. Uses an isolated temporary database."""
import importlib.util
import io
import os
import sys
from pathlib import Path
import tempfile
import unittest

from PIL import Image


class VacancyPublicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='vacancy-public-test-')
        cls.saved_env = {key: os.environ.get(key) for key in ('DATABASE_PATH', 'CRM_DISABLE_SCHEDULER')}
        os.environ['DATABASE_PATH'] = str(Path(cls.tmp.name) / 'test.db')
        os.environ['CRM_DISABLE_SCHEDULER'] = '1'
        spec = importlib.util.spec_from_file_location('vacancy_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        spec.loader.exec_module(cls.module)
        cls.app = cls.module.app
        cls.app.config['TESTING'] = True
        with cls.module.get_db() as conn:
            cls.owner = conn.execute("SELECT id FROM users WHERE role='owner' LIMIT 1").fetchone()[0]
            cls.other_owner = conn.execute("INSERT INTO users(username,password_hash,role,full_name) VALUES('card-test-owner','unused','owner','Test')").lastrowid
            cls.director = conn.execute("INSERT INTO users(username,password_hash,role,full_name) VALUES('vacancy-director','unused','director','Director')").lastrowid
            conn.commit()

    @classmethod
    def tearDownClass(cls):
        for key, value in cls.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sys.modules.pop('vacancy_test_app', None)
        cls.tmp.cleanup()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=self.owner, role='owner')
        with self.module.get_db() as conn:
            for table in ('job_application_values', 'job_applications', 'job_position_cards', 'job_application_fields', 'job_positions', 'job_vacancy_tokens', 'job_vacancy_settings'):
                conn.execute('DELETE FROM ' + table)
            conn.execute("DELETE FROM branches WHERE name != 'КВАДРАТ'")
            conn.commit()
            self.module._ensure_job_defaults(conn, self.owner)
            self.positions = conn.execute('SELECT * FROM job_positions WHERE owner_id=? ORDER BY sort_order', (self.owner,)).fetchall()
            self.pos = self.positions[0]
            self.token = self.module._job_vacancy_token(conn, self.owner)
            self.other_token = self.module._job_vacancy_token(conn, self.other_owner)
        self.public = '/vacancy/apply/' + self.token
        self.card = f'/vacancies/settings/position/{self.pos["id"]}/card'

    def image(self, color=(255, 0, 0, 128)):
        out = io.BytesIO()
        Image.new('RGBA', (32, 48), color).save(out, format='PNG')
        out.seek(0)
        return out

    def upload(self, **extra):
        return self.client.post(self.card, data={'description': 'Короткое описание', 'image': (self.image(), 'courier.png'), **extra})

    def test_choice_then_only_selected_questions(self):
        home = self.client.get(self.public).get_data(as_text=True)
        self.assertIn('Хорошая работа.', home)
        self.assertNotIn('id="application-form"', home)
        for pos in self.positions:
            self.assertIn(f'position={pos["id"]}', home)
        html = self.client.get(self.public + f'?position={self.pos["id"]}').get_data(as_text=True)
        self.assertIn('id="application-form"', html)
        with self.module.get_db() as conn:
            for field in conn.execute('SELECT id,position_id FROM job_application_fields'):
                self.assertEqual(f'name="field_{field["id"]}"' in html,
                                 field['position_id'] in (None, self.pos['id']))
        self.assertNotIn('id="application-form"', self.client.get(self.public+'?position=999999').get_data(as_text=True))

    def test_validation_keeps_selected_job_and_entered_values(self):
        data = {'position_id': self.pos['id'], 'phone': '+79990000000', 'full_name': 'Имя <script>'}
        html = self.client.post(self.public, data=data).get_data(as_text=True)
        self.assertIn('Проверьте', html)
        self.assertIn('Имя &lt;script&gt;', html)
        self.assertIn(f'name="position_id" value="{self.pos["id"]}"', html)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_applications').fetchone()[0], 0)

    def test_submission_and_honeypot(self):
        data = {'position_id': self.pos['id'], 'phone': '+79990000000', 'full_name': 'Тест', 'consent': '1'}
        with self.module.get_db() as conn:
            fields = conn.execute('SELECT * FROM job_application_fields WHERE position_id=? OR position_id IS NULL', (self.pos['id'],)).fetchall()
        for field in fields:
            if field['is_required']:
                data[f'field_{field["id"]}'] = self.module.fromjson(field['options'])[0] if field['field_type'] == 'select' else 'Опыт есть'
        self.assertIn('Спасибо за отклик!', self.client.post(self.public, data=data).get_data(as_text=True))
        self.client.post(self.public, data={**data, 'website': 'bot.example'})
        with self.module.get_db() as conn:
            row = conn.execute('SELECT * FROM job_applications').fetchall()
            self.assertEqual(len(row), 1)
            self.assertEqual(row[0]['position_id'], self.pos['id'])
            self.assertIsNotNone(row[0]['consent_at'])

    def test_consent_required(self):
        data = {'position_id': self.pos['id'], 'phone': '+79990000000', 'full_name': 'Тест'}
        with self.module.get_db() as conn:
            fields = conn.execute('SELECT * FROM job_application_fields WHERE position_id=? OR position_id IS NULL', (self.pos['id'],)).fetchall()
        for field in fields:
            if field['is_required']:
                data[f'field_{field["id"]}'] = self.module.fromjson(field['options'])[0] if field['field_type'] == 'select' else 'Опыт есть'
        html = self.client.post(self.public, data=data).get_data(as_text=True)
        self.assertIn('Проверьте', html)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_applications').fetchone()[0], 0)

    def test_intro_text_and_consent_link_customizable(self):
        home = self.client.get(self.public).get_data(as_text=True)
        self.assertIn('Хорошая работа', home)
        self.client.post('/vacancies/settings/public-page', data={
            'intro_title': 'Ищем звёзд', 'intro_text': 'Пишите нам', 'consent_url': 'https://example.com/policy',
        })
        home = self.client.get(self.public).get_data(as_text=True)
        self.assertIn('Ищем звёзд', home)
        self.assertIn('Пишите нам', home)
        self.assertNotIn('Хорошая работа', home)
        form = self.client.get(self.public + f'?position={self.pos["id"]}').get_data(as_text=True)
        self.assertIn('href="https://example.com/policy"', form)

    def test_branches_field_can_be_restricted_to_subset(self):
        with self.module.get_db() as conn:
            other_branch = conn.execute("INSERT INTO branches (name) VALUES ('Вторая точка')").lastrowid
            main_branch = conn.execute("SELECT id FROM branches WHERE name='КВАДРАТ'").fetchone()[0]
            branches_field = conn.execute(
                "SELECT id FROM job_application_fields WHERE owner_id=? AND field_type='branches' LIMIT 1", (self.owner,)
            ).fetchone()[0]
        self.client.post(f'/vacancies/settings/field/{branches_field}/edit', data={
            'label': 'В каких филиалах готовы работать', 'is_active': '1', 'branch_ids': [str(main_branch)],
        })
        html = self.client.get(self.public + f'?position={self.pos["id"]}').get_data(as_text=True)
        self.assertIn('КВАДРАТ', html)
        self.assertNotIn('Вторая точка', html)

    def test_image_persists_alpha_description_and_etag(self):
        result = self.upload()
        self.assertEqual(result.status_code, 302)
        self.assertIn(f'section=position-{self.pos["id"]}', result.location)
        self.assertIn('Короткое описание', self.client.get(self.public).get_data(as_text=True))
        image_url = self.public + f'/image/{self.pos["id"]}'
        image = self.client.get(image_url)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.mimetype, 'image/png')
        self.assertEqual(Image.open(io.BytesIO(image.data)).getpixel((0, 0))[3], 128)
        self.assertEqual(self.client.get(image_url, headers={'If-None-Match': image.headers['ETag']}).status_code, 304)
        self.assertEqual(self.client.get('/vacancy/apply/'+self.other_token+f'/image/{self.pos["id"]}').status_code, 404)
        self.assertEqual(self.client.get('/vacancy/apply/invalid/image/'+str(self.pos['id'])).status_code, 404)
        self.module.init_db()  # Same schema initialization as a deploy/restart.
        self.assertEqual(self.client.get(image_url).status_code, 200)
        self.client.post(self.card, data={'description': 'Без картинки', 'remove_image': '1'})
        self.assertEqual(self.client.get(image_url).status_code, 404)
        self.assertIn('Без картинки', self.client.get(self.public).get_data(as_text=True))

    def test_bad_upload_does_not_replace_existing_card(self):
        self.upload()
        for payload in (b'<svg onload="alert(1)"/>', b'\x89PNG\r\n\x1a\ntruncated', b'x' * (5*1024*1024+1)):
            result = self.client.post(self.card, data={'description': 'Не сохранять', 'image': (io.BytesIO(payload), 'fake.png')})
            self.assertEqual(result.status_code, 302)
            with self.module.get_db() as conn:
                card = conn.execute('SELECT * FROM job_position_cards WHERE position_id=?', (self.pos['id'],)).fetchone()
                self.assertEqual(card['description'], 'Короткое описание')
                self.assertTrue(card['image_data'])

    def test_card_owner_and_role_isolation(self):
        self.upload()
        with self.client.session_transaction() as session:
            session.update(user_id=self.other_owner, role='owner')
        self.assertEqual(self.upload().status_code, 404)
        self.assertEqual(self.client.get(f'/vacancies/settings/position/{self.pos["id"]}/image').status_code, 404)
        with self.client.session_transaction() as session:
            session.update(user_id=self.owner, role='courier')
        self.assertEqual(self.upload().status_code, 302)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.upload().status_code, 302)

    def test_hidden_and_empty_positions(self):
        self.upload()
        with self.module.get_db() as conn:
            conn.execute('UPDATE job_positions SET is_active=0 WHERE owner_id=?', (self.owner,))
            conn.commit()
        self.assertIn('Сейчас нет открытых вакансий', self.client.get(self.public).get_data(as_text=True))
        self.assertNotIn('id="application-form"', self.client.get(self.public+f'?position={self.pos["id"]}').get_data(as_text=True))
        self.assertEqual(self.client.get(self.public+f'/image/{self.pos["id"]}').status_code, 404)
        self.assertEqual(self.client.get(f'/vacancies/settings/position/{self.pos["id"]}/image').status_code, 200)
        self.assertEqual(self.client.get('/vacancy/apply/invalid').status_code, 404)

    def test_card_settings_and_position_deletion(self):
        self.upload()
        html = self.client.get('/vacancies?tab=settings&section=position-'+str(self.pos['id'])).get_data(as_text=True)
        self.assertIn('multipart/form-data', html)
        self.assertIn('Короткое описание', html)
        self.assertIn('name="remove_image"', html)
        self.client.post(f'/vacancies/settings/position/{self.pos["id"]}/delete')
        with self.module.get_db() as conn:
            self.assertIsNone(conn.execute('SELECT 1 FROM job_position_cards WHERE position_id=?', (self.pos['id'],)).fetchone())

    def seed_access_applications(self):
        with self.module.get_db() as conn:
            self.module._ensure_job_defaults(conn, self.other_owner)
            conn.execute("INSERT INTO job_positions(owner_id,code,name) VALUES(?, 'custom-manager', '  УПРАВЛЯЮЩИЙ  ')", (self.owner,))
            conn.execute("UPDATE job_positions SET is_active=0 WHERE code='kitchen'")
            positions = conn.execute('SELECT * FROM job_positions ORDER BY id').fetchall()
            applications = []
            for pos in positions:
                app_id = conn.execute(
                    "INSERT INTO job_applications(owner_id,position_id,full_name,phone) VALUES(?,?,?,?)",
                    (pos['owner_id'], pos['id'], f"Candidate-{pos['id']}", '+79990000000')
                ).lastrowid
                applications.append((dict(pos), app_id))
            conn.commit()
        return applications

    def login_as(self, user_id, role):
        with self.client.session_transaction() as session:
            session.clear()
            session.update(user_id=user_id, role=role)

    def test_director_sees_all_non_manager_applications(self):
        applications = self.seed_access_applications()
        self.login_as(self.director, 'director')
        home = self.client.get('/vacancies')
        self.assertEqual(home.status_code, 200)
        html = home.get_data(as_text=True)
        self.assertIn('href="/vacancies"', html)
        self.assertNotIn('Настройка формы', html)
        self.assertNotIn('Настроить вопросы', html)
        self.assertNotIn(self.token, html)
        for pos, app_id in applications:
            restricted = pos['code'] in ('manager', 'custom-manager')
            with self.subTest(position=pos['id']):
                self.assertEqual(f'value="position-{pos["id"]}"' in html, not restricted)
                page = self.client.get(f'/vacancies?tab=position-{pos["id"]}').get_data(as_text=True)
                self.assertEqual(f'Candidate-{pos["id"]}<' in page, not restricted)
                self.assertEqual(f'action="/vacancies/application/{app_id}/note"' in page, not restricted)
        manager_page = self.client.get('/vacancies?tab=manager').get_data(as_text=True)
        for pos, _app_id in applications:
            if pos['code'] in ('manager', 'custom-manager'):
                self.assertNotIn(f'Candidate-{pos["id"]}<', manager_page)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_positions WHERE owner_id=?', (self.director,)).fetchone()[0], 0)
            self.assertIsNone(conn.execute('SELECT 1 FROM job_vacancy_tokens WHERE owner_id=?', (self.director,)).fetchone())

    def test_director_application_actions_enforce_same_scope(self):
        applications = self.seed_access_applications()
        self.login_as(self.director, 'director')
        for pos, app_id in applications:
            restricted = pos['code'] in ('manager', 'custom-manager')
            tab = f'position-{pos["id"]}'
            for action, data in [('status', {'status': 'invited'}), ('note', {'internal_note': 'Позвонить'})]:
                with self.subTest(position=pos['id'], action=action):
                    response = self.client.post(f'/vacancies/application/{app_id}/{action}', data={**data, 'tab': tab})
                    self.assertEqual(response.status_code, 404 if restricted else 302)
                    if not restricted:
                        self.assertIn('tab='+tab, response.location)
            with self.module.get_db() as conn:
                row = conn.execute('SELECT * FROM job_applications WHERE id=?', (app_id,)).fetchone()
                self.assertEqual(row['status'], 'new' if restricted else 'invited')
                self.assertEqual(row['internal_note'], '' if restricted else 'Позвонить')
            response = self.client.post(f'/vacancies/application/{app_id}/delete', data={'tab': tab})
            self.assertEqual(response.status_code, 404 if restricted else 302)
            with self.module.get_db() as conn:
                self.assertEqual(conn.execute('SELECT 1 FROM job_applications WHERE id=?', (app_id,)).fetchone() is not None, restricted)

    def test_director_cannot_configure_forms_even_by_direct_request(self):
        self.login_as(self.director, 'director')
        self.assertEqual(self.client.get('/vacancies?tab=settings').status_code, 403)
        # Exercise every settings endpoint so new access cannot bypass owner checks.
        for rule in self.app.url_map.iter_rules():
            if not rule.rule.startswith('/vacancies/settings/'):
                continue
            url = rule.rule.replace('<int:pos_id>', str(self.pos['id'])).replace('<int:field_id>', '1')
            with self.subTest(url=url):
                response = self.client.post(url, data={'name': 'Changed', 'label': 'Changed'}) if 'POST' in rule.methods else self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.location, '/dashboard')
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_positions').fetchone()[0], len(self.positions))
            self.assertEqual(conn.execute('SELECT token FROM job_vacancy_tokens WHERE owner_id=?', (self.owner,)).fetchone()[0], self.token)

    def test_owner_scope_and_other_roles_unchanged(self):
        applications = self.seed_access_applications()
        manager = next((pos, app_id) for pos, app_id in applications if pos['owner_id'] == self.owner and pos['code'] == 'manager')
        self.assertIn(f'Candidate-{manager[0]["id"]}<', self.client.get('/vacancies?tab=manager').get_data(as_text=True))
        foreign = next(app_id for pos, app_id in applications if pos['owner_id'] == self.other_owner)
        for action, data in [('status', {'status': 'hired'}), ('note', {'internal_note': 'Forbidden'}), ('delete', {})]:
            self.assertEqual(self.client.post(f'/vacancies/application/{foreign}/{action}', data=data).status_code, 404)
        for role in ('admin', 'callcenter'):
            self.login_as(self.director, role)
            self.assertEqual(self.client.get('/vacancies').status_code, 302)
            self.assertEqual(self.client.post(f'/vacancies/application/{manager[1]}/delete').status_code, 302)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.client.get('/vacancies').status_code, 302)

    def test_director_empty_list_does_not_seed_own_vacancies(self):
        with self.module.get_db() as conn:
            conn.execute("UPDATE job_positions SET name='Управляющий'")
            conn.commit()
        self.login_as(self.director, 'director')
        page = self.client.get('/vacancies')
        self.assertEqual(page.status_code, 302)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_positions WHERE owner_id=?', (self.director,)).fetchone()[0], 0)

    def save_access(self, grants):
        data = {'position_ids': [str(p['id']) for p in self.positions]}
        for position_id, role, mode in grants:
            data[f'{mode}_{position_id}_{role}'] = '1'
        return self.client.post('/vacancies/settings/access', data=data)

    def test_owner_access_tab_and_persistent_grants(self):
        html = self.client.get('/vacancies?tab=access').get_data(as_text=True)
        self.assertIn('Доступ к вакансиям по ролям', html)
        for role in self.module.ROLE_CONFIGURABLE:
            self.assertIn(f'name="view_{self.pos["id"]}_{role}"', html)
            self.assertIn(f'name="edit_{self.pos["id"]}_{role}"', html)
        manager = next(p for p in self.positions if p['code'] == 'manager')
        response = self.save_access([(manager['id'], 'director', 'edit'), (self.pos['id'], 'admin', 'view')])
        self.assertEqual(response.location, '/vacancies?tab=access')
        self.module.init_db()  # Saved grants and explicit denials survive restart.
        with self.module.get_db() as conn:
            perms = self.module._job_position_permissions(conn, self.positions)
            self.assertEqual(perms[manager['id']]['director']['can_view'], 1)
            self.assertEqual(perms[manager['id']]['director']['can_edit'], 1)
            self.assertEqual(perms[self.pos['id']]['director']['can_view'], 0)
            self.assertEqual(perms[self.pos['id']]['admin']['can_view'], 1)
            self.assertEqual(perms[self.pos['id']]['admin']['can_edit'], 0)
        self.login_as(self.director, 'director')
        page = self.client.get('/vacancies')
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'value="position-{manager["id"]}"', page.get_data(as_text=True))
        self.assertNotIn(f'value="position-{self.pos["id"]}"', page.get_data(as_text=True))
        self.assertEqual(self.client.get('/vacancies?tab=access').status_code, 403)

    def test_view_only_and_revoked_access_enforced_for_each_role(self):
        with self.module.get_db() as conn:
            app_id = conn.execute(
                "INSERT INTO job_applications(owner_id,position_id,full_name,phone,internal_note) VALUES(?,?,'Visible Candidate','+79990000000','Existing note')",
                (self.owner, self.pos['id'])
            ).lastrowid
            conn.commit()
        for role in self.module.ROLE_CONFIGURABLE:
            with self.subTest(role=role):
                self.login_as(self.owner, 'owner')
                self.save_access([(self.pos['id'], role, 'view')])
                self.login_as(self.director, role)
                html = self.client.get('/vacancies').get_data(as_text=True)
                self.assertIn('Visible Candidate', html)
                self.assertIn('Existing note', html)
                self.assertIn('Только просмотр', html)
                self.assertNotIn(f'action="/vacancies/application/{app_id}/', html)
                self.assertNotIn('Настройка доступа', html)
                for action, data in [('status', {'status': 'hired'}), ('note', {'internal_note': 'Forbidden'}), ('delete', {})]:
                    self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/{action}', data=data).status_code, 403)
                self.assertEqual(self.client.post('/vacancies/settings/access', data={'position_ids': str(self.pos['id'])}).status_code, 302)
                with self.module.get_db() as conn:
                    row = conn.execute('SELECT * FROM job_applications WHERE id=?', (app_id,)).fetchone()
                    self.assertEqual(row['status'], 'new')
                    self.assertEqual(row['internal_note'], 'Existing note')
                self.login_as(self.owner, 'owner')
                self.save_access([])
                self.login_as(self.director, role)
                self.assertEqual(self.client.get('/vacancies').status_code, 302)
                self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/delete').status_code, 302)

    def test_edit_grants_enable_all_actions_for_each_role(self):
        manager = next(p for p in self.positions if p['code'] == 'manager')
        for role in self.module.ROLE_CONFIGURABLE:
            with self.subTest(role=role):
                self.login_as(self.owner, 'owner')
                self.save_access([(manager['id'], role, 'edit')])
                with self.module.get_db() as conn:
                    app_id = conn.execute(
                        "INSERT INTO job_applications(owner_id,position_id,phone) VALUES(?,?,'+79990000000')",
                        (self.owner, manager['id'])
                    ).lastrowid
                    conn.commit()
                self.login_as(self.director, role)
                html = self.client.get('/vacancies').get_data(as_text=True)
                self.assertIn(f'action="/vacancies/application/{app_id}/note"', html)
                tab = f'position-{manager["id"]}'
                for action, data in [('status', {'status': 'hired'}), ('note', {'internal_note': 'Allowed'})]:
                    result = self.client.post(f'/vacancies/application/{app_id}/{action}', data={**data, 'tab': tab})
                    self.assertEqual(result.status_code, 302)
                    self.assertIn('tab='+tab, result.location)
                with self.module.get_db() as conn:
                    row = conn.execute('SELECT * FROM job_applications WHERE id=?', (app_id,)).fetchone()
                    self.assertEqual(row['status'], 'hired')
                    self.assertEqual(row['internal_note'], 'Allowed')
                self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/delete').status_code, 302)
                with self.module.get_db() as conn:
                    self.assertIsNone(conn.execute('SELECT 1 FROM job_applications WHERE id=?', (app_id,)).fetchone())

    def test_access_save_owner_isolation_and_concurrent_new_position(self):
        with self.module.get_db() as conn:
            self.module._ensure_job_defaults(conn, self.other_owner)
            foreign = conn.execute('SELECT id FROM job_positions WHERE owner_id=? LIMIT 1', (self.other_owner,)).fetchone()[0]
            new_id = conn.execute("INSERT INTO job_positions(owner_id,code,name) VALUES(?,'new','Новая')", (self.owner,)).lastrowid
            conn.commit()
        # Tampering cannot change either owner's grants, even in a mixed request.
        result = self.client.post('/vacancies/settings/access', data={'position_ids': [str(self.pos['id']), str(foreign)]})
        self.assertEqual(result.status_code, 400)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_position_permissions').fetchone()[0], 0)
        self.save_access([])
        with self.module.get_db() as conn:
            rows = conn.execute('SELECT * FROM job_positions WHERE id IN (?,?)', (foreign, new_id)).fetchall()
            perms = self.module._job_position_permissions(conn, rows)
            self.assertTrue(perms[foreign]['director']['can_view'])
            self.assertTrue(perms[new_id]['director']['can_view'])
            self.assertIsNone(conn.execute('SELECT 1 FROM job_position_permissions WHERE position_id=?', (new_id,)).fetchone())
        self.client.post(f'/vacancies/settings/position/{self.pos["id"]}/delete')
        with self.module.get_db() as conn:
            self.assertIsNone(conn.execute('SELECT 1 FROM job_position_permissions WHERE position_id=?', (self.pos['id'],)).fetchone())

    def seed_phone_application(self, position=None, status='new'):
        position = position or self.pos
        with self.module.get_db() as conn:
            app_id = conn.execute(
                'INSERT INTO job_applications(owner_id,position_id,full_name,phone,status) VALUES(?,?,?,?,?)',
                (self.owner, position['id'], 'Phone Candidate', '+79998765432', status)
            ).lastrowid
            conn.commit()
        return app_id

    def test_phone_hidden_until_post_and_history_has_no_side_effects(self):
        app_id = self.seed_phone_application()
        html = self.client.get('/vacancies').get_data(as_text=True)
        self.assertNotIn('79998765432', html)
        self.assertNotIn('+7-999-876-5432', html)
        self.assertIn('Посмотреть телефон', html)
        self.assertIn('Кто посмотрел', html)
        self.assertEqual(self.client.get(f'/vacancies/application/{app_id}/phone').status_code, 405)
        history = self.client.get(f'/vacancies/application/{app_id}/phone-views')
        self.assertEqual(history.json, {'views': []})
        self.assertEqual(history.headers['Cache-Control'], 'no-store')
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM job_applications WHERE id=?', (app_id,)).fetchone()[0], 'new')
        response = self.client.post(f'/vacancies/application/{app_id}/phone')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.json['phone'], '+7-999-876-5432')
        self.assertEqual(response.json['status'], 'viewed')
        self.assertEqual(response.json['status_label'], 'Просмотрен')
        self.assertEqual(len(response.json['views']), 1)
        self.assertEqual(response.json['views'][0]['role'], 'Владелец')
        with self.module.get_db() as conn:
            row = conn.execute('SELECT * FROM job_phone_views WHERE application_id=?', (app_id,)).fetchone()
            self.assertEqual(row['user_id'], self.owner)
            self.assertTrue(row['viewed_at'])
        html = self.client.get('/vacancies').get_data(as_text=True)
        self.assertNotIn('+7-999-876-5432', html)
        self.assertIn('Просмотрен', html)
        self.assertEqual(len(self.client.get(f'/vacancies/application/{app_id}/phone-views').json['views']), 1)

    def test_phone_views_track_each_user_and_preserve_advanced_status(self):
        app_id = self.seed_phone_application()
        self.client.post(f'/vacancies/application/{app_id}/phone')
        self.login_as(self.director, 'director')
        response = self.client.post(f'/vacancies/application/{app_id}/phone')
        self.assertEqual(len(response.json['views']), 2)
        self.assertEqual(response.json['views'][0]['user_name'], 'Director')
        self.assertEqual(response.json['views'][0]['role'], 'Управляющий')
        for status in ('in_progress', 'invited', 'rejected', 'hired'):
            with self.subTest(status=status):
                self.client.post(f'/vacancies/application/{app_id}/status', data={'status': status})
                self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/phone').json['status'], status)
        self.module.init_db()
        self.assertEqual(len(self.client.get(f'/vacancies/application/{app_id}/phone-views').json['views']), 6)
        self.client.post(f'/vacancies/application/{app_id}/delete')
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_phone_views WHERE application_id=?', (app_id,)).fetchone()[0], 0)

    def test_phone_view_only_access_and_hidden_vacancy_protection(self):
        app_id = self.seed_phone_application()
        manager = next(p for p in self.positions if p['code'] == 'manager')
        hidden_id = self.seed_phone_application(position=manager)
        self.save_access([(self.pos['id'], 'admin', 'view')])
        self.login_as(self.director, 'admin')
        self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/phone').json['status'], 'viewed')
        self.assertEqual(self.client.get(f'/vacancies/application/{app_id}/phone-views').status_code, 200)
        self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/status', data={'status': 'hired'}).status_code, 403)
        for denied_id in (hidden_id, 999999):
            self.assertEqual(self.client.post(f'/vacancies/application/{denied_id}/phone').status_code, 404)
            self.assertEqual(self.client.get(f'/vacancies/application/{denied_id}/phone-views').status_code, 404)
        self.login_as(self.other_owner, 'owner')
        self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/phone').status_code, 404)
        self.assertEqual(self.client.get(f'/vacancies/application/{app_id}/phone-views').status_code, 404)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/phone').status_code, 302)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM job_phone_views').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT status FROM job_applications WHERE id=?', (hidden_id,)).fetchone()[0], 'new')

    def test_legacy_status_migration_preserves_answers_history_and_sequence(self):
        app_id = self.seed_phone_application()
        with self.module.get_db() as conn:
            field_id = conn.execute('SELECT id FROM job_application_fields LIMIT 1').fetchone()[0]
            conn.execute('INSERT INTO job_application_values(application_id,field_id,value) VALUES(?,?,?)', (app_id, field_id, 'Preserved answer'))
            conn.execute('INSERT INTO job_phone_views(application_id,user_id,user_name,role) VALUES(?,?,?,?)', (app_id, self.owner, 'Historic name', 'owner'))
            conn.execute("UPDATE job_applications SET consent_at='2026-11-28 00:00:00', internal_note='Preserved note' WHERE id=?", (app_id,))
            schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='job_applications'").fetchone()[0]
            conn.commit()
            conn.execute('PRAGMA foreign_keys=OFF')
            conn.execute('BEGIN')
            conn.execute(schema.replace('job_applications', 'job_applications_legacy', 1).replace("'viewed',", ''))
            conn.execute('INSERT INTO job_applications_legacy SELECT * FROM job_applications')
            conn.execute('DROP TABLE job_applications')
            conn.execute('ALTER TABLE job_applications_legacy RENAME TO job_applications')
            conn.execute("UPDATE sqlite_sequence SET seq=100000 WHERE name='job_applications'")
            conn.commit()
            conn.execute('PRAGMA foreign_keys=ON')
        self.module.init_db()
        self.module.init_db()  # Migration is idempotent.
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_key_check(job_application_values)').fetchall(), [])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check(job_phone_views)').fetchall(), [])
            self.assertEqual(conn.execute('SELECT value FROM job_application_values WHERE application_id=?', (app_id,)).fetchone()[0], 'Preserved answer')
            row = conn.execute('SELECT * FROM job_applications WHERE id=?', (app_id,)).fetchone()
            self.assertEqual(row['consent_at'], '2026-11-28 00:00:00')
            self.assertEqual(row['internal_note'], 'Preserved note')
            self.assertEqual(conn.execute('SELECT user_name FROM job_phone_views WHERE application_id=?', (app_id,)).fetchone()[0], 'Historic name')
        self.assertEqual(self.client.post(f'/vacancies/application/{app_id}/phone').json['status'], 'viewed')
        self.assertGreater(self.seed_phone_application(), 100000)


if __name__ == '__main__':
    unittest.main()
