"""LFL на изолированной базе, без запуска планировщика."""
from datetime import date, timedelta
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


class LflTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location(
            'lfl_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        cls.addClassCleanup(sys.modules.pop, spec.name)
        with patch.dict(os.environ, DATABASE_PATH=str(Path(tmp.name) / 'test.db'), CRM_DISABLE_SCHEDULER='1'):
            spec.loader.exec_module(cls.module)
        cls.app = cls.module.app
        cls.app.testing = True

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=1, role='owner')
        today = date.today()
        self.day = today.isoformat()
        with self.module.get_db() as conn:
            self.a, self.b = [conn.execute('INSERT INTO branches(name) VALUES(?)',
                                          (self.id() + name,)).lastrowid for name in ('А', 'Б')]
            for bid, day, amount in [
                (self.a, today, 120), (self.b, today, 80),
                (self.a, today - timedelta(days=1), 600),
                (self.a, today + timedelta(days=1), 700),
            ]:
                conn.execute("""INSERT INTO orders_report
                    (order_number, branch_raw, branch_id, received_at, delivery_at, amount)
                    VALUES ('1', 'raw', ?, ?, ?, ?)""",
                    (bid, str(today - timedelta(days=1)) + ' 12:00:00', str(day) + ' 18:00:00', amount))
            conn.commit()

    def shift(self, bid, amount, status='open'):
        with self.module.get_db() as conn:
            sid = conn.execute('INSERT INTO shifts(branch_id,date,status) VALUES(?,?,?)',
                               (bid, self.day, status)).lastrowid
            conn.execute('INSERT INTO shift_revenue(shift_id,total_revenue) VALUES(?,?)', (sid, amount))
            conn.commit()
            return sid

    def summary(self, metric='revenue'):
        return self.client.get(f'/api/lfl?branch_ids={self.a},{self.b}&metric={metric}').get_json()['months']

    def branches(self):
        data = self.client.get('/api/lfl-branches', query_string={'branch_ids': [self.a, self.b]}).get_json()
        return {b['id']: b['this_year'] for b in data['branches']}

    def test_only_import_today(self):
        self.assertEqual(self.summary()[-1]['this_year'], 200)
        self.assertEqual(self.branches(), {self.a: 120, self.b: 80})
        self.assertEqual(self.summary('orders'), [])

    def test_fill_open_shift_and_compare_with_last_year(self):
        sid = self.shift(self.a, 0)
        self.shift(self.b, 90)
        with self.module.get_db() as conn:
            conn.execute('INSERT INTO revenue_manual(branch_id,date,amount) VALUES(?,?,100)',
                         (self.a, date.today().replace(day=1, year=date.today().year-1).isoformat()))
            conn.commit()
        self.assertEqual(self.summary()[-1]['lfl_pct'], 110)
        self.assertEqual(self.branches(), {self.a: 120, self.b: 90})
        with self.module.get_db() as conn:
            conn.execute('UPDATE shift_revenue SET total_revenue=130 WHERE shift_id=?', (sid,))
            conn.commit()
        self.assertEqual(self.summary()[-1]['this_year'], 220)
        self.assertEqual(self.branches(), {self.a: 130, self.b: 90})

    def test_closed_zero_and_manual(self):
        self.shift(self.a, 0, 'closed')
        with self.module.get_db() as conn:
            conn.execute('INSERT INTO revenue_manual(branch_id,date,amount) VALUES(?,?,95)', (self.b, self.day))
            conn.commit()
        self.assertEqual(self.summary()[-1]['this_year'], 95)
        self.assertEqual(self.branches(), {self.a: 0, self.b: 95})
