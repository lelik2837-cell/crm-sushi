"""Сохранение дневных планов в отчёте о выручке на временной базе."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


class RevenuePlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location(
            'plan_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
        cls.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.module
        cls.addClassCleanup(sys.modules.pop, spec.name)
        with patch.dict(os.environ, DATABASE_PATH=str(Path(tmp.name) / 'test.db'), CRM_DISABLE_SCHEDULER='1'):
            spec.loader.exec_module(cls.module)
        cls.module.app.testing = True
        with cls.module.get_db() as conn:
            cls.a = conn.execute('SELECT id FROM branches WHERE is_active=1 LIMIT 1').fetchone()[0]
            cls.b = conn.execute("INSERT INTO branches(name) VALUES('Второй филиал')").lastrowid

    def setUp(self):
        self.client = self.module.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=1, role='owner')
        with self.module.get_db() as conn:
            conn.execute('DELETE FROM revenue_plan')
            conn.executemany('INSERT INTO revenue_plan(branch_id,date,amount) VALUES(?,?,?)', [
                (self.a, '2026-12-03', 100), (self.b, '2026-12-02', 200)])

    def plans(self):
        with self.module.get_db() as conn:
            return {(r[0], r[1]): r[2] for r in conn.execute('SELECT branch_id,date,amount FROM revenue_plan')}

    def save(self, **data):
        return self.client.post('/reports/revenue-plan/save', json=dict(branch_id=self.a, **data))

    def test_column_preserves_gap_and_other_branch(self):
        self.assertTrue(self.save(date='2026-12-04', amount=500).json['ok'])
        response = self.save(items=[dict(date='2026-12-02', amount=12345.67),
                                    dict(date='2026-12-04', amount=0)])
        self.assertTrue(response.json['ok'])
        self.assertEqual(self.plans(), {
            (self.a, '2026-12-02'): 12345.67, (self.a, '2026-12-03'): 100,
            (self.a, '2026-12-04'): 0, (self.b, '2026-12-02'): 200})

    def test_invalid_column_writes_nothing(self):
        before = self.plans()
        for day, amount in [('2026-12-32', 5), ('2026-12-03', 5), ('2026-12-04', 'NaN'),
                            ('2026-12-04', -1), ('2026-12-04', None)]:
            with self.subTest(day=day, amount=amount):
                response = self.save(items=[dict(date='2026-12-03', amount=42), dict(date=day, amount=amount)])
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.plans(), before)

    def test_branch_scope(self):
        before = self.plans()
        with patch.object(self.module, 'get_effective_branch_ids', return_value=[str(self.b)]):
            response = self.save(items=[dict(date='2026-12-03', amount=42)])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.plans(), before)
