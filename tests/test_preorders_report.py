"""Почасовой отчёт на изолированной базе, без запуска планировщика."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from flask import template_rendered


class PreordersReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location(
            'preorders_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        cls.addClassCleanup(sys.modules.pop, spec.name)
        with patch.dict(os.environ, DATABASE_PATH=str(Path(tmp.name) / 'test.db'), CRM_DISABLE_SCHEDULER='1'):
            spec.loader.exec_module(cls.module)
        cls.app = cls.module.app
        cls.app.testing = True
        with cls.module.get_db() as conn:
            cls.a = conn.execute('SELECT id FROM branches LIMIT 1').fetchone()[0]
            cls.b = conn.execute("INSERT INTO branches(name) VALUES('Второй филиал')").lastrowid
            cls.c = conn.execute("INSERT INTO branches(name) VALUES('Без заказов')").lastrowid
            group = conn.execute("INSERT INTO branch_groups(name) VALUES('Группа')").lastrowid
            conn.executemany('INSERT INTO branch_group_members(group_id, branch_id) VALUES(?,?)',
                             [(group, cls.a), (group, cls.b)])
            conn.executemany('''INSERT INTO orders_report
                (order_number, branch_raw, branch_id, received_at, delivery_at, amount, order_type, promised_minutes)
                VALUES (?, 'raw', ?, ?, ?, ?, ?, ?)''', [
                ('1', cls.a, '2026-12-20 12:30:00', '2026-12-22 10:00:00', 150.25, 'Доставка такси', None),
                ('2', cls.b, '2026-12-22 00:02:00', '2026-12-22 10:59:59', 320, 'Общий - самовывоз', 0),
                ('3', cls.a, '2026-12-22 23:02:00', '2026-12-22 23:59:59', 490, 'Доставка', 57),
                ('4', cls.b, '2026-12-22 18:00:00', '2026-12-23 00:00:00', 500, 'Доставка', None),
                ('6', cls.a, '2026-12-22 09:10:00', '2026-12-22 09:59:59', 999, 'Доставка', None),
                ('7', cls.a, '2026-12-22 00:00:00', '2026-12-22 00:00:00', 999, 'Доставка', None),
                ('5', None, '2026-12-22 10:00:00', '2026-12-22 16:00:00', 250, 'Доставка', None),
                ('8', cls.c, '2026-12-24 10:00:00', '2026-12-24 10:00:00', 0, 'Доставка', None),
                ('9', cls.c, '2026-12-24 10:05:00', '2026-12-24 10:05:00', 0, 'Доставка', None),
                ('10', cls.a, '2026-12-24 11:00:00', '2026-12-24 11:00:00', 600, 'Доставка', None),
            ])
            conn.commit()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=1, role='owner')

    def report(self, **filters):
        data = {}

        def capture(sender, template, context, **kwargs):
            data.update(context)

        with template_rendered.connected_to(capture, self.app):
            response = self.client.get('/reports/preorders', query_string={'date': '2026-12-22', **filters})
        self.assertEqual(response.status_code, 200)
        data['html'] = response.get_data(as_text=True)
        return data

    def test_delivery_day_and_hour_boundaries(self):
        report = self.report(branch_ids=[self.a, self.b, self.b, self.c])
        self.assertIn('href="/reports/preorders"', report['html'])
        self.assertEqual(report['time_by'], 'delivery')
        self.assertEqual(list(report['hours']), list(range(10, 24)))
        self.assertEqual(report['hours'][10]['count'], 2)
        self.assertEqual(report['hours'][10]['amount'], 470.25)
        self.assertEqual(report['hours'][23]['count'], 1)
        total = report['total']
        self.assertEqual((total['count'], total['amount']), (3, 960.25))
        self.assertEqual(total['branches'][self.a], dict(count=2, amount=640.25))
        self.assertEqual(total['branches'][self.b], dict(count=1, amount=320))
        self.assertEqual(total['branches'][self.c]['count'], 0)
        self.assertEqual(sum(h['count'] for h in report['hours'].values()), total['count'])

    def test_graph_metric_and_peaks(self):
        report = self.report(branch_ids=[self.a, self.b, self.c])
        self.assertEqual(report['metric'], 'amount')
        self.assertEqual(report['peak_hour'], 23)
        self.assertEqual(report['total']['delivery_amount'], 640.25)
        self.assertEqual(report['total']['pickup_amount'], 320)
        self.assertEqual(report['html'].count('po-chart po-mini'), 2)
        self.assertEqual(report['html'].count('class="sn-subscriber-bar-col"'), 3 * 14)
        self.assertNotIn('<h3>Без заказов</h3>', report['html'])
        self.assertIn('<th scope="col">Без заказов</th>', report['html'])
        self.assertNotIn('09:00', report['html'])
        counts = self.report(metric='count', branch_ids=[self.a, self.b])
        self.assertEqual(counts['peak_hour'], 10)
        self.assertIn('Пик в 10:00 · 2 заказа', counts['html'])
        self.assertNotIn('po-chart po-mini', self.report(branch_ids=self.a)['html'])

    def test_average_check_uses_filtered_revenue_and_count(self):
        for metric in ('amount', 'count'):
            html = self.report(metric=metric, branch_ids=[self.a, self.b])['html']
            self.assertIn('Средний чек', html)
            self.assertIn('<strong>320,08 ₽</strong>', html)
        self.assertIn('<strong>320,13 ₽</strong>', self.report(branch_ids=self.a)['html'])
        self.assertIn('<strong>235,13 ₽</strong>', self.report(branch_ids=[self.a, self.b], preorder='1')['html'])
        self.assertIn('<strong>—</strong>', self.report(date='2027-01-01')['html'])

    def test_zero_revenue_hides_only_branch_charts(self):
        for metric in ('amount', 'count'):
            report = self.report(date='2026-12-24', metric=metric, branch_ids=[self.a, self.c])
            self.assertEqual(report['html'].count('po-chart po-mini'), 1)
            self.assertEqual(report['branch_max'], 1 if metric == 'count' else 600)
            self.assertEqual(report['total']['count'], 3)
            self.assertIn('<strong>200 ₽</strong>', report['html'])
            zero = self.report(date='2026-12-24', metric=metric, branch_ids=[self.b, self.c])
            self.assertNotIn('class="po-branches"', zero['html'])
            self.assertEqual(zero['average_check'], 0)
            self.assertEqual(zero['total']['count'], 2)

    def test_receipt_date_and_type_filters(self):
        report = self.report(branch_ids=[self.a, self.b], time_by='received', type='delivery')
        self.assertEqual(report['total']['amount'], 990)
        self.assertEqual(report['hours'][18]['count'], 1)
        self.assertEqual(report['total']['pickup'], 0)
        pickup = self.report(type='pickup', preorder='1')
        self.assertEqual(pickup['total']['amount'], 320)
        self.assertEqual(pickup['total']['delivery'], 0)
        self.assertEqual(self.report(branch_ids=self.a, preorder='1')['total']['amount'], 150.25)

    def test_unassigned_and_empty_results(self):
        self.assertEqual(self.report()['total']['branches'][None]['amount'], 250)
        self.assertIn('заказов по выбранным условиям нет', self.report(date='2027-01-01')['html'])
        self.assertEqual(self.report(branch_ids='unknown')['total']['count'], 0)

    def test_permissions_and_branch_scope(self):
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.a, self.c])
        self.assertEqual(self.client.get('/reports/preorders').status_code, 302)
        with self.module.get_db() as conn:
            conn.execute("""UPDATE role_menu_permissions SET visible=1, branch_scope='own_only'
                            WHERE role='admin' AND item_code='preorders_report'""")
            conn.commit()
        report = self.report(branch_ids=[self.a, self.b])
        self.assertNotIn('Второй филиал', report['html'])
        self.assertEqual(report['total']['count'], 2)
        self.assertEqual(report['branch_groups'][-1]['branch_ids'], [self.a])
        self.assertEqual(self.report(branch_ids=self.b)['total']['count'], 0)
        self.assertEqual(self.report(branch_ids=self.c)['total']['count'], 0)
        with self.client.session_transaction() as session:
            session.update(branch_ids=[])
        self.assertEqual(self.report()['total']['count'], 0)
        with self.module.get_db() as conn:
            conn.execute("UPDATE role_menu_permissions SET branch_scope='own_default' WHERE item_code='preorders_report'")
            conn.commit()
        self.assertEqual(self.report(branch_ids=self.b)['total']['amount'], 320)
