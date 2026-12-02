"""Shift sheet links: CRUD, branch isolation and access on a temporary database."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest


class ShiftSheetSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='shift-sheet-test-')
        cls.saved_env = {key: os.environ.get(key) for key in ('DATABASE_PATH', 'CRM_DISABLE_SCHEDULER')}
        os.environ['DATABASE_PATH'] = str(Path(cls.tmp.name) / 'test.db')
        os.environ['CRM_DISABLE_SCHEDULER'] = '1'
        spec = importlib.util.spec_from_file_location('shift_sheet_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        spec.loader.exec_module(cls.module)
        cls.app = cls.module.app
        cls.app.config['TESTING'] = True
        with cls.module.get_db() as conn:
            cls.owner = conn.execute("SELECT id FROM users WHERE role='owner'").fetchone()[0]
            cls.branch = conn.execute('SELECT id FROM branches LIMIT 1').fetchone()[0]
            cls.other_branch = conn.execute("INSERT INTO branches(name) VALUES('Другое подразделение')").lastrowid
            cls.shifts = []
            for branch in (cls.branch, cls.other_branch):
                shift = conn.execute("INSERT INTO shifts(branch_id,date) VALUES(?, '2026-12-02')", (branch,)).lastrowid
                conn.execute('INSERT INTO shift_revenue(shift_id) VALUES(?)', (shift,))
                cls.shifts.append(shift)
            conn.commit()

    @classmethod
    def tearDownClass(cls):
        for key, value in cls.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sys.modules.pop('shift_sheet_test_app', None)
        cls.tmp.cleanup()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=self.owner, role='owner')
        with self.module.get_db() as conn:
            conn.execute('DELETE FROM shift_sheet_buttons')
            conn.execute("DELETE FROM role_menu_permissions WHERE item_code='shift_sheet_settings'")
            conn.execute("UPDATE shifts SET status='open'")
            conn.commit()

    def save(self, **changes):
        data = {'title': 'Инструкция смены', 'url': 'https://example.com/instruction?x=1&y=2', 'branch_ids': [str(self.branch)]}
        data.update(changes)
        return self.client.post('/settings/shift-sheet', data=data)

    def rows(self, table='shift_sheet_buttons'):
        with self.module.get_db() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM ' + table)]

    def test_create_edit_delete_and_branch_visibility(self):
        self.assertEqual(self.save().status_code, 302)
        button = self.rows()[0]
        html = self.client.get('/settings/shift-sheet').get_data(as_text=True)
        self.assertIn('Инструкция смены', html)
        for index, expected in enumerate((True, False)):
            html = self.client.get(f'/shift/{self.shifts[index]}').get_data(as_text=True)
            self.assertEqual('class="shift-sheet-link"' in html, expected)
        self.assertEqual(self.save(button_id=button['id'], title='Новая кнопка', branch_ids=[str(self.other_branch)]).status_code, 302)
        for index, expected in enumerate((False, True)):
            html = self.client.get(f'/shift/{self.shifts[index]}').get_data(as_text=True)
            self.assertEqual('Новая кнопка' in html, expected)
        self.assertEqual(self.client.post(f'/settings/shift-sheet/{button["id"]}/delete').status_code, 302)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.rows('shift_sheet_button_branches'), [])

    def test_validation_preserves_form_and_existing_data(self):
        self.save()
        original = self.rows()[0]
        for invalid in ({'url': 'javascript:alert(1)'}, {'url': 'data:text/html,test'},
                        {'url': 'https://'}, {'url': 'https://example.com:abc'},
                        {'url': 'https://example.com\\@bad.test'}, {'title': ' '},
                        {'title': 'x' * 81}, {'branch_ids': []}, {'branch_ids': ['999999']},
                        {'branch_ids': [str(self.branch), 'oops']}):
            with self.subTest(invalid=invalid):
                response = self.save(button_id=original['id'], **invalid)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.rows(), [original])
        html = self.save(title='Сохранить введённое', url='bad').get_data(as_text=True)
        self.assertIn('value="Сохранить введённое"', html)
        self.assertIn('value="bad"', html)
        self.assertIn(f'id="button-branch-{self.branch}" data-active="1" checked', html)

    def test_multiple_branches_closed_shift_and_escaped_title(self):
        self.assertEqual(self.save(title='<script>alert(1)</script>', branch_ids=[str(self.branch), str(self.branch), str(self.other_branch)]).status_code, 302)
        self.assertEqual(len(self.rows('shift_sheet_button_branches')), 2)
        with self.module.get_db() as conn:
            conn.execute("UPDATE shifts SET status='closed'")
            conn.commit()
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.branch, self.other_branch])
        for shift in self.shifts:
            html = self.client.get(f'/shift/{shift}').get_data(as_text=True)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
            self.assertIn('target="_blank" rel="noopener noreferrer"', html)
            self.assertNotIn('<script>alert(1)</script>', html)

    def test_permissions_apply_to_all_mutations_but_not_link_visibility(self):
        self.save()
        button_id = self.rows()[0]['id']
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.branch])
        self.assertEqual(self.client.get('/settings/shift-sheet').status_code, 302)
        self.assertEqual(self.save().status_code, 302)
        self.assertEqual(self.client.post(f'/settings/shift-sheet/{button_id}/delete').status_code, 302)
        self.assertEqual(len(self.rows()), 1)
        html = self.client.get(f'/shift/{self.shifts[0]}').get_data(as_text=True)
        self.assertIn('Инструкция смены', html)
        self.assertNotIn('Настройка листа смены', html)
        with self.module.get_db() as conn:
            conn.execute("INSERT INTO role_menu_permissions(role,item_code,visible,branch_scope) VALUES('admin','shift_sheet_settings',1,'own_only')")
            conn.commit()
        self.assertEqual(self.client.get('/settings/shift-sheet').status_code, 200)
        self.assertEqual(self.save().status_code, 302)
        self.assertEqual(len(self.rows()), 2)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn('/login', self.save().location)
        self.assertEqual(len(self.rows()), 2)

    def test_unknown_buttons_and_idempotent_initialization(self):
        self.assertEqual(self.client.get('/settings/shift-sheet?edit=999999').status_code, 404)
        self.assertEqual(self.save(button_id='999999').status_code, 404)
        self.assertEqual(self.client.post('/settings/shift-sheet/999999/delete').status_code, 404)
        self.save()
        original = self.rows()
        self.module.init_db()
        self.assertEqual(self.rows(), original)
        self.assertEqual(len(self.rows('shift_sheet_button_branches')), 1)


if __name__ == '__main__':
    unittest.main()
