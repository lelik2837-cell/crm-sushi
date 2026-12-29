"""Календарь повышенной оплаты и начисления в изолированных сменах."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


def rule(factor=2, km=False, orders=False):
    return dict(factor=factor, multiply_km=km, multiply_orders=orders)


class DayPayTests(unittest.TestCase):
    day = '2026-12-31'

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location('pay_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        cls.addClassCleanup(sys.modules.pop, spec.name)
        with patch.dict(os.environ, DATABASE_PATH=str(Path(tmp.name) / 'test.db'), CRM_DISABLE_SCHEDULER='1'):
            spec.loader.exec_module(cls.module)
        cls.module.app.testing = True
        with cls.module.get_db() as db:
            cls.branch = db.execute('SELECT id FROM branches LIMIT 1').fetchone()[0]
            cls.other = db.execute("INSERT INTO branches(name) VALUES('Другой филиал')").lastrowid

    def setUp(self):
        self.client = self.module.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=1, role='owner')
        with self.module.get_db() as db:
            for table in ('day_pay_employee_rules', 'day_pay_rules', 'branch_group_members', 'branch_groups', 'change_log', 'salary_payments', 'courier_extra_routes',
                          'employee_shifts', 'shift_revenue', 'shifts'):
                db.execute('DELETE FROM ' + table)
        self.shift = self.open_shift(self.branch, self.day)

    def open_shift(self, branch, day):
        with self.module.get_db() as db:
            sid = db.execute('INSERT INTO shifts(branch_id,date) VALUES(?,?)', (branch, day)).lastrowid
            db.execute('INSERT INTO shift_revenue(shift_id,total_revenue) VALUES(?,10000)', (sid,))
            return sid

    def settings(self):
        return self.client.get('/settings', query_string=dict(tab='bonuses', section='double',
                                                              branch_id=self.branch, day=self.day)).get_data(as_text=True)

    def save(self, changes, **params):
        data = dict(branch_id=self.branch, day=self.day, changes=changes)
        data.update(params)
        return self.client.post('/settings/day-pay', json=data)

    def add(self, role='courier', shift=None, **kwargs):
        data = dict(role_snapshot=role, full_name_snapshot='Иван', rate_snapshot=100,
                    rate_per_km_snapshot=10, rate_per_order_snapshot=50,
                    hours_worked=4, km=5 if role == 'courier' else 0,
                    orders=3 if role == 'courier' else 0, base_pay=99999, total_amount=99999)
        data.update(kwargs)
        response = self.client.post(f'/shift/{shift or self.shift}/save-staff', json=data)
        self.assertTrue(response.json['ok'])
        return response.json['id']

    def row(self, staff_id):
        with self.module.get_db() as db:
            return dict(db.execute('SELECT * FROM employee_shifts WHERE id=?', (staff_id,)).fetchone())

    def test_sections_and_assignment_list(self):
        old = self.client.get('/settings?tab=bonuses').get_data(as_text=True)
        self.assertIn('Премия от выручки', old)
        self.assertIn('Двойная оплата', old)
        self.assertIn('/settings/bonus-rules/add', old)
        html = self.settings()
        self.assertNotIn('/settings/bonus-rules/add', html)
        self.assertIn('id="dp-add"', html)
        self.assertIn('id="dp-table"', html)
        self.assertIn('id="filter-people"', html)
        self.assertIn('id="dp-day"', html)
        self.assertIn('day_pay.js', html)

    def test_role_day_branch_and_snapshot_isolation(self):
        self.assertTrue(self.save({'courier': rule(), 'admin': rule('1,5')}).json['ok'])
        second = self.open_shift(self.other, self.day)
        tomorrow = self.open_shift(self.branch, '2027-01-01')
        for role, shift, expected in [('admin', self.shift, 600), ('courier', self.shift, 1000),
                                      ('packer', self.shift, 400), ('courier', second, 600),
                                      ('courier', tomorrow, 600)]:
            row = self.row(self.add(role, shift))
            self.assertEqual(row['base_pay'], expected)
            self.assertEqual(row['rate_snapshot'], 100)
        html = self.client.get(f'/shift/{self.shift}').get_data(as_text=True)
        self.assertNotIn('day-pay-info', html)
        self.assertNotIn('Коэффициенты на ', html)
        self.assertEqual(html.count('class="sf-factor"'), 3)
        self.assertEqual(html.count('class="sf-full-name"'), 3)

    def test_change_remove_and_repeat_save(self):
        sid = self.add(bonus_amount=35, penalty_amount=10)
        for value, base in [(rule(), 1000), (rule(km=True), 1050), (rule(orders=True), 1150),
                            (rule(1.5, True, True), 900), (None, 600)]:
            self.assertEqual(self.save({'courier': value}).status_code, 200)
            self.assertEqual(self.row(sid)['base_pay'], base)
            for _ in range(2):
                self.client.post(f'/shift/{self.shift}/save-staff',
                                 json=dict(id=sid, hours_worked=4, base_pay=9999, total_amount=9999))
                row = self.row(sid)
                self.assertEqual(row['base_pay'], base)
                self.assertEqual(row['total_amount'], base + 25)
                self.assertEqual((row['rate_snapshot'], row['rate_per_km_snapshot'], row['rate_per_order_snapshot']),
                                 (100, 10, 50))

    def test_revenue_bonus_uses_new_payroll_and_original_hours(self):
        first = self.add('cook', hours_worked=3, bonus_amount=30)
        second = self.add('cook', hours_worked=1, penalty_amount=10)
        self.assertEqual(self.row(first)['auto_bonus'], 112)
        self.save({'cook': rule()})
        self.assertEqual(self.row(first)['auto_bonus'], 75)
        self.assertEqual(self.row(second)['auto_bonus'], 25)
        self.assertEqual(self.row(first)['total_amount'], 705)
        self.assertEqual(self.row(second)['total_amount'], 215)
        self.save({'cook': rule(3)})
        self.assertEqual(self.row(first)['auto_bonus'], 0)
        self.assertEqual(self.row(first)['total_amount'], 930)

    def test_before_shift_and_extra_routes(self):
        self.save({'courier': rule(km=True)}, day='2027-01-01')
        shift = self.open_shift(self.branch, '2027-01-01')
        sid = self.add(shift=shift)
        path = f'/shift/{shift}/staff/{sid}/route'
        route = self.client.post(path + '/add', json=dict(km=2)).json
        self.assertEqual(route['total_amount'], 1140)
        path += '/' + str(route['route_id'])
        self.assertEqual(self.client.post(path + '/update', json=dict(km=6)).json['total_amount'], 1220)
        self.assertEqual(self.client.post(path + '/delete').json['total_amount'], 1050)

    def test_closed_shift_cannot_be_changed_even_with_old_form(self):
        sid = self.add()
        self.save({'courier': rule()})
        before = self.row(sid)
        with self.module.get_db() as db:
            db.execute("UPDATE shifts SET status='closed' WHERE id=?", (self.shift,))
        self.assertIn('Начисления защищены', self.settings())
        for change in ({'courier': None}, {'courier': rule(3)}, {'admin': rule()}):
            self.assertEqual(self.save(change).status_code, 409)
        self.save({'courier': rule(3)}, day='2027-01-01')
        self.assertEqual(self.row(sid), before)
        with self.module.get_db() as db:
            rules = self.module.day_pay.shift_rules(db, self.shift)
            self.assertEqual(list(rules), ['courier'])
            self.assertEqual(rules['courier']['factor'], 2)

    def test_paid_role_protected_including_partial_payments(self):
        sid = self.add(is_paid=True)
        admin = self.add('admin')
        before = self.row(sid)
        self.assertEqual(self.save({'courier': rule(), 'admin': rule()}).status_code, 409)
        self.assertEqual(self.row(admin)['base_pay'], 400)
        self.assertTrue(self.save({'admin': rule()}).json['ok'])
        self.assertEqual(self.row(sid), before)
        with self.module.get_db() as db:
            db.execute('INSERT INTO salary_payments(employee_shift_id, amount, payment_date) VALUES(?,10,?)',
                       (admin, self.day))
        self.assertEqual(self.save({'admin': None}).status_code, 409)
        self.assertEqual(self.row(admin)['base_pay'], 800)

    def test_validation_and_permissions(self):
        for factor in (0, -1, 1, 'nan', 'inf', True, None, '1..5'):
            self.assertEqual(self.save({'admin': rule(), 'courier': rule(factor)}).status_code, 400)
        self.assertEqual(self.save({'admin': rule()}, day='2026-02-30').status_code, 400)
        self.assertEqual(self.save({'admin': rule()}, branch_id=9999).status_code, 400)
        self.assertEqual(self.save({'bad_role': rule()}).status_code, 400)
        self.assertEqual(self.save({'admin': rule(km='false')}).status_code, 400)
        with self.client.session_transaction() as session:
            session.update(role='admin')
        self.assertEqual(self.save({'admin': rule()}).status_code, 302)
        with self.module.get_db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM day_pay_rules').fetchone()[0], 0)

    def test_close_freezes_settings_even_after_changes_and_revenue_save(self):
        with self.module.get_db() as db:
            emp = db.execute("""INSERT INTO employees(branch_id,full_name,role,rate,pay_monthly)
                                VALUES(?, 'Повар', 'cook', 100, 1)""", (self.branch,)).lastrowid
        sid = self.add('cook', employee_id=emp, bonus_amount=14)
        self.save({'cook': rule()})
        before = self.row(sid)
        self.assertEqual(before['total_amount'], 914)
        with patch.object(self.module.threading, 'Thread'):
            result = self.client.post(f'/shift/{self.shift}/close', data={'closed_by_name': 'Тест'})
        self.assertEqual(result.status_code, 302)
        with self.module.get_db() as db:
            self.assertEqual(db.execute('SELECT status FROM shifts WHERE id=?', (self.shift,)).fetchone()[0],
                             'closed')
            db.execute('UPDATE employees SET rate=800,pay_monthly=0 WHERE id=?', (emp,))
            db.execute('INSERT INTO employee_pay_monthly_branches(employee_id,role,branch_id) VALUES(?,?,?)',
                       (emp, 'cook', self.other))
            db.execute("""INSERT INTO bonus_rules(role,threshold_pct,bonus_pct) VALUES('cook',99,90)""")
            self.addCleanup(self.remove_test_bonus)
            self.assertEqual(self.module.calculate_bonuses(db, self.shift), [])
        self.assertEqual(self.save({'cook': None}).status_code, 409)
        self.assertEqual(self.client.post('/settings/change/manual/save', json={str(self.shift): 250}).status_code, 409)
        self.assertEqual(self.client.post(f'/shift/{self.shift}/save-revenue',
                                          json=dict(total_revenue=1000)).json['auto_bonuses'], [])
        self.assertEqual(self.row(sid), before)
        html = self.client.get(f'/shift/{self.shift}').get_data(as_text=True)
        self.assertIn('data-total="914.0"', html)
        self.assertIn('Ежемес.</div>', html)
        self.assertNotIn('"threshold_pct": 99', html)
        self.assertIn('"factor": 2.0', html)
        self.assertEqual(self.client.post(f'/shift/{self.shift}/pay-staff/{sid}', json={'amount': 1}).status_code, 400)
        self.client.post(f'/shift/{self.shift}/reopen')
        self.assertTrue(self.save({'cook': None}).json['ok'])
        with self.module.get_db() as db:
            self.assertIsNone(db.execute('SELECT * FROM closed_staff_payment_modes WHERE staff_id=?', (sid,)).fetchone())
            self.assertIsNone(db.execute('SELECT * FROM closed_shift_pay_settings WHERE shift_id=?', (self.shift,)).fetchone())

    def remove_test_bonus(self):
        with self.module.get_db() as db:
            db.execute("DELETE FROM bonus_rules WHERE threshold_pct=99 AND role='cook'")

    def test_existing_archive_migration_preserves_amounts_and_payment_mode(self):
        with self.module.get_db() as db:
            emp = db.execute("""INSERT INTO employees(branch_id,full_name,role,rate,pay_monthly)
                                VALUES(?, 'Архив', 'admin', 100, 0)""", (self.branch,)).lastrowid
            db.execute("""INSERT INTO employee_pay_monthly_history(employee_id,role,pay_monthly,effective_from)
                          VALUES(?, 'admin', 1, '2026-01-01')""", (emp,))
        sid = self.add('admin', employee_id=emp)
        with self.module.get_db() as db:
            db.execute("UPDATE shifts SET status='closed' WHERE id=?", (self.shift,))
            db.execute('UPDATE employee_shifts SET total_amount=832.25,auto_bonus=44 WHERE id=?', (sid,))
            db.execute("DELETE FROM api_settings WHERE key='archive_pay_modes_v1'")
        before = self.row(sid)
        self.module.init_db()
        with self.module.get_db() as db:
            db.execute('DELETE FROM employee_pay_monthly_history WHERE employee_id=?', (emp,))
        self.module.init_db()
        html = self.client.get(f'/shift/{self.shift}').get_data(as_text=True)
        self.assertIn('Ежемес.</div>', html)
        self.assertIn('832,25 ₽', html)
        self.assertIn('const BONUS_RULES = [];', html)
        self.assertEqual(self.row(sid), before)

    def test_stale_calendar_does_not_replace_newer_changes(self):
        self.save({'courier': rule(2)})
        response = self.save({'courier': rule(3)}, previous={})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.row(self.add())['base_pay'], 1000)

    def test_bonus_pages_skip_unrelated_queries(self):
        get_db = self.module.get_db
        queries = []

        def traced_db():
            db = get_db()
            db.set_trace_callback(queries.append)
            return db

        with patch.object(self.module, 'get_db', traced_db):
            for section, unused in [('', 'day_pay_rules'), ('&section=double', 'bonus_rules')]:
                with self.subTest(section=section):
                    queries.clear()
                    response = self.client.get('/settings?tab=bonuses' + section)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn('flatpickr', response.get_data(as_text=True))
                    sql = ' '.join(queries).lower()
                    for name in ('api_', 'rate_template', 'user_dashboard', 'expense_categories', unused):
                        self.assertNotIn(name, sql)

    def test_other_settings_keep_their_templates(self):
        for tab in ('rates', 'categories', 'dashboard', 'api', 'salary_payouts', 'roles'):
            with self.subTest(tab=tab):
                response = self.client.get('/settings?tab=' + tab)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn('flatpickr.min.js', html)
                self.assertNotIn('id="editRuleModal"', html)

    def person(self, name, role='courier', branch=None):
        branch = branch or self.branch
        with self.module.get_db() as db:
            eid = db.execute('INSERT INTO employees(branch_id,full_name,role,rate) VALUES(?,?,?,100)',
                             (branch, name, role)).lastrowid
            db.execute('INSERT INTO employee_branches(employee_id,branch_id) VALUES(?,?)', (eid, branch))
            return eid

    def group(self, *bids):
        with self.module.get_db() as db:
            gid = db.execute("INSERT INTO branch_groups(name) VALUES('Центр')").lastrowid
            db.executemany('INSERT INTO branch_group_members(group_id,branch_id) VALUES(?,?)',
                           [(gid, b) for b in bids])
            return gid

    def assign(self, changes, bids=None, **extra):
        data = dict(action='add', branch_ids=bids or [self.branch], day=self.day, changes=changes)
        data.update(extra)
        return self.client.post('/settings/day-pay', json=data)

    def test_personal_rule_and_revert_to_role_without_stacking(self):
        eid = self.person('Мария')
        key = f'{eid}:courier'
        first = self.add(employee_id=eid, full_name_snapshot='Мария', bonus_amount=15)
        second = self.add(employee_id=self.person('Илья'), full_name_snapshot='Илья')
        self.save({'courier': rule(1.5)})
        r = self.assign({key: rule(2, True)})
        self.assertEqual(r.status_code, 200)
        items = {item['key']: item for item in r.json['assignments']}
        self.assertEqual(items[key]['name'], 'Мария')
        self.assertEqual(items['courier']['staff'], [[self.row(second)['employee_id'], 'Илья']])
        self.assertEqual(self.row(first)['total_amount'], 1065)
        self.assertEqual(self.row(second)['base_pay'], 800)
        self.assertEqual(self.assign({key: rule(3)}).status_code, 409)
        self.assertEqual(self.assign({key: rule(3)}, action='edit', previous=[1.5,False,False]).status_code, 409)
        self.assertTrue(self.assign({key: rule(3)}, action='edit', previous=[2,True,False]).json['ok'])
        self.assertEqual(self.row(first)['total_amount'], 1415)
        self.assertTrue(self.assign({key: None}, action='delete', previous=[3,False,False]).json['ok'])
        self.assertEqual(self.row(first)['total_amount'], 815)
        self.assertEqual(self.row(second)['base_pay'], 800)

    def test_group_multiple_people_extra_role_and_date_scope(self):
        eid = self.person('Елена', 'admin')
        other = self.person('Алексей', branch=self.other)
        self.group(self.branch, self.other)
        with self.module.get_db() as db:
            db.execute("INSERT INTO employee_roles(employee_id,role,rate) VALUES(?,'courier',100)", (eid,))
        result = self.assign({f'{eid}:courier': rule(2,False,True), f'{other}:courier': rule()},
                             [self.branch, self.other, self.branch])
        self.assertEqual(len(result.json['assignments']), 4)
        sid = self.open_shift(self.other, self.day)
        self.assertEqual(self.row(self.add('admin', employee_id=eid))['base_pay'], 400)
        self.assertEqual(self.row(self.add(shift=sid, employee_id=eid))['base_pay'], 1150)
        self.assertEqual(self.row(self.add(employee_id=other))['base_pay'], 1000)
        tomorrow = self.open_shift(self.other, '2027-01-01')
        self.assertEqual(self.row(self.add(shift=tomorrow, employee_id=eid))['base_pay'], 600)

    def test_multi_branch_rejects_whole_save_for_closed_and_paid(self):
        self.group(self.branch, self.other)
        eid = self.person('Иван')
        current = self.add(employee_id=eid)
        sid = self.open_shift(self.other, self.day)
        self.add(shift=sid, employee_id=eid, is_paid=True)
        for status in ('open', 'closed'):
            with self.module.get_db() as db:
                db.execute('UPDATE shifts SET status=? WHERE id=?', (status, sid))
            result = self.assign({f'{eid}:courier': rule()}, [self.branch,self.other])
            self.assertEqual(result.status_code, 409)
            self.assertEqual(self.row(current)['base_pay'], 600)
            with self.module.get_db() as db:
                self.assertEqual(self.module.day_pay.assignments(db), [])

    def test_personal_route_and_closed_snapshot(self):
        eid = self.person('Николай')
        key = f'{eid}:courier'
        self.assign({key: rule(2, True, True)})
        sid = self.add(employee_id=eid)
        self.assertEqual(self.row(sid)['base_pay'], 1200)
        saved = self.client.post(f'/shift/{self.shift}/save-staff', json=dict(id=sid, hours_worked=5)).json
        self.assertEqual(saved['auto_bonuses'][0]['personal_rule']['employee_id'], eid)
        self.assertEqual(self.row(sid)['base_pay'], 1400)
        route = self.client.post(f'/shift/{self.shift}/staff/{sid}/route/add', json={'km': 3}).json
        self.assertEqual(route['total_amount'], 1560)
        with patch.object(self.module.threading, 'Thread'):
            self.client.post(f'/shift/{self.shift}/close', data={'closed_by_name':'Тест'})
        self.assertEqual(self.assign({key: None}, action='delete', previous=[2,True,True]).status_code, 409)
        with self.module.get_db() as db:
            self.assertEqual(self.module.day_pay.assignments(db)[0]['locked'], 'Смена закрыта')
            db.execute('DELETE FROM day_pay_employee_rules')
            self.assertEqual(self.module.day_pay.shift_rules(db, self.shift)[key]['factor'], 2)
        self.assertEqual(self.row(sid)['total_amount'], 1560)

    def test_personal_invalid_scope(self):
        eid = self.person('Другой', branch=self.other)
        for key in (f'{eid}:courier', f'{eid}:admin', '999999:courier', 'bad:role'):
            self.assertEqual(self.assign({key: rule()}).status_code, 400)
        self.assertEqual(self.assign({'cook': rule()}, branch_ids=[]).status_code, 400)
