"""Заказы по чекам на временной базе, включая повторный импорт из отчёта."""
import importlib.util
import io
from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


class OrderReceiptsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location(
            'receipt_test_app', Path(__file__).resolve().parents[1] / 'crm/app.py')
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

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=1, role='owner')
        with self.module.get_db() as conn:
            conn.execute('DELETE FROM orders_report')
            conn.execute('DELETE FROM cancelled_receipts')
            conn.execute('DELETE FROM shift_sheet_buttons')
            conn.execute("UPDATE role_menu_permissions SET visible=0, branch_scope='own_only' "
                         "WHERE role='admin' AND item_code='order_receipts'")
        self.ingest('В пути')

    def ingest(self, status, amount='1250,50'):
        csv = f"""Номер заказа;Подразделение;Время приема;Тип заказа;К оплате;Статус;Дата и время доставки;Телефон
1012;Центр;29.12.2026 12:00;Доставка такси;{amount};{status};30.12.2026 14:45;79000000001
1013;Север;30.12.2026 08:10;С собой;980;Приготовлен;30.12.2026 09:15;79000000002
1014;Другой;30.12.2026 09:20;Доставка;640;Отложен;30.12.2026 15:10;
1012;Центр;30.12.2026 23:30;Доставка;540;Принят;31.12.2026 00:00;79000000003
"""
        rows, excluded = self.module._parse_orders_csv(csv.encode())
        with self.module.get_db() as conn:
            existing = set(map(tuple, conn.execute('SELECT order_number, substr(received_at,1,10) FROM orders_report')))
            self.module._ingest_orders_rows(conn, rows, {'Центр': self.a, 'Север': self.b},
                                            existing, 'test.csv', excluded_keys=excluded)
            self.ids = [r[0] for r in conn.execute('SELECT id FROM orders_report ORDER BY order_number, received_at')]

    def report(self, **filters):
        response = self.client.get('/reports/order-receipts', query_string={'date': '2026-12-30', **filters})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def mark(self, index, printed, **extra):
        return self.client.post(f'/reports/order-receipts/{self.ids[index]}/printed', json={'printed': printed, **extra})

    def prepare(self, index, prepared):
        return self.client.post(f'/reports/order-receipts/{self.ids[index]}/prepared', json={'prepared': prepared})

    def phone_search(self, phone, **filters):
        response = self.client.post('/reports/order-receipts',
                                    query_string={'date': '2026-12-30', 'list': 1, **filters},
                                    data={'phone': phone})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_phone_search_with_partial_and_formatted_numbers(self):
        with self.module.get_db() as conn:
            conn.execute("UPDATE orders_report SET phone='8 (913) 123-45-67' WHERE id=?", (self.ids[2],))
            conn.execute("UPDATE orders_report SET phone='900-000-00-01' WHERE id=?", (self.ids[0],))
        self.assertIn('placeholder="900-000-00-00"', self.report())
        for value in ('913', '913-123', '+7 (913) 123-45-67', '89131234567'):
            html = self.phone_search(value)
            self.assertEqual(html.count('<article '), 1)
            self.assertIn('>1013</strong>', html)
            self.assertIn('data-count="active">1</b>', html)
            self.assertIn('data-count="transit">0</b>', html)
        self.assertIn('>1012</strong>', self.phone_search('900-000-00-01', number='12'))
        self.assertNotIn('<article ', self.phone_search('900', number='13'))
        self.assertNotIn('<article ', self.phone_search('913', status='transit'))
        self.assertEqual(self.phone_search('').count('<article '), 3)
        self.assertEqual(self.phone_search('', number='13').count('<article '), 1)

    def history(self, index):
        return self.client.get(f'/reports/order-receipts/{self.ids[index]}/history')

    def test_reprint_after_changed_amount_and_repeated_imports(self):
        self.ingest('В пути', '1000')
        self.assertNotIn('Перепечатать', self.report())
        self.assertEqual(self.mark(0, True, amount_cents=100000).status_code, 200)
        self.ingest('В пути', '1000,00')
        self.assertNotIn('Заменить чек!', self.report())
        self.ingest('В пути', '1000,01')
        self.ingest('В пути', '1000,01')
        html = self.report(list=1)
        self.assertEqual(html.count('Заменить чек!'), 1)
        self.assertIn('>Перепечатать</span>', html)
        self.assertIn('data-cents="100001"', html)
        self.assertIn('1 000 ₽ → 1 000,01 ₽', self.history(0).get_data(as_text=True))
        self.assertNotIn('Заменить чек!', self.report(date='2026-12-31'))
        self.ingest('Выполнен', '820')
        self.assertIn('Заменить чек!', self.report(status='done'))
        self.assertEqual(self.mark(0, True, amount_cents=100001).status_code, 409)
        self.assertEqual(self.mark(0, False).status_code, 409)
        self.assertEqual(self.mark(0, True).status_code, 409)
        self.assertIn('Заменить чек!', self.report(status='done'))
        for _ in range(2):
            self.assertEqual(self.mark(0, True, amount_cents=82000).status_code, 200)
        self.ingest('Выполнен', '820')
        html = self.report(status='done')
        self.assertNotIn('Заменить чек!', html)
        self.assertIn('aria-pressed="true"', html)
        history = self.history(0).get_data(as_text=True)
        self.assertEqual(history.count('Чек перепечатан'), 1)
        self.assertIn('1 000 ₽ → 820 ₽', history)
        self.ingest('Выполнен', '0')
        self.assertIn('Заменить чек!', self.report(status='done'))
        self.ingest('Выполнен', '820')
        self.assertNotIn('Заменить чек!', self.report(status='done'))
        self.assertEqual(self.mark(0, False, amount_cents=82000).status_code, 200)
        self.ingest('Выполнен', '850')
        self.assertNotIn('Заменить чек!', self.report(status='done'))

    def progress_at(self, timestamp, **filters):
        with patch.object(self.module, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(timestamp + '+07:00')
            response = self.client.get('/order-progress', query_string={'date': '2026-12-30', **filters})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_dashboard_separate_menu_and_scope(self):
        html = self.report()
        self.assertEqual(html.count('href="/order-progress"'), 2)
        self.assertNotIn('class="receipt-hours', html)
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.a])
        self.assertEqual(self.client.get('/order-progress').status_code, 302)
        self.assertEqual(self.client.get('/order-progress?partial=1').status_code, 302)
        with self.module.get_db() as conn:
            conn.execute("""UPDATE role_menu_permissions SET visible=1, branch_scope='own_only'
                            WHERE role='admin' AND item_code='order_progress_dashboard'""")
        html = self.progress_at('2026-12-30 14:30:00', branch_ids=[self.a, self.b])
        self.assertIn('1 250,50 ₽', html)
        self.assertNotIn('Второй филиал', html)
        self.assertNotIn('Без привязки к филиалу', html)
        self.assertNotIn('980 ₽', html)
        self.assertIn('заказов нет', self.progress_at('2026-12-30 14:30:00', branch_ids=self.b, partial=1))
        self.assertEqual(self.client.get('/reports/order-receipts').status_code, 302)

    def test_dashboard_revenue_by_hour_and_branch(self):
        with self.module.get_db() as conn:
            conn.execute("""UPDATE orders_report SET delivery_at='2026-12-30 14:01:00',
                            status='Выполнен', amount=300 WHERE id=?""", (self.ids[2],))
            conn.execute("UPDATE orders_report SET amount=100 WHERE id=?", (self.ids[0],))
        html = self.progress_at('2026-12-30 14:30:00')
        self.assertIn('14:00–14:59 · Выполнено 1 из 2 · 300 из 400 ₽ · 75% по сумме', html)
        self.assertIn('class="receipt-bar" style="height:62.5%"', html)
        self.assertIn('style="height:75.0%"', html)
        self.assertIn('В работе <b>740 ₽</b>', html)
        self.assertIn('Выполнено <b>300 ₽</b>', html)
        self.assertIn('aria-current="time"', html)
        self.assertIn('Успеваем', html)
        self.assertIn('Ближайший заказ к 14:45', html)
        self.assertIn('Без привязки к филиалу', html)
        self.assertIn('Второй филиал', html)
        filtered = self.progress_at('2026-12-30 14:30:00', branch_ids=self.b, partial=1)
        self.assertIn('300 из 300 ₽ · 100% по сумме', filtered)
        self.assertIn('Все заказы выполнены', filtered)
        self.assertNotIn('740 ₽', filtered)
        self.assertNotIn('op-branches', filtered)

    def test_dashboard_prepared_includes_completed_orders_by_hour(self):
        with self.module.get_db() as conn:
            conn.execute("UPDATE orders_report SET delivery_at='2026-12-30 14:15:00' WHERE id IN (?, ?)",
                         (self.ids[2], self.ids[3]))
            conn.execute("UPDATE orders_report SET status='Выполнен' WHERE id=?", (self.ids[3],))
        at = '2026-12-30 14:50:00'
        html = self.progress_at(at, status='prepared')
        self.assertIn('value="prepared" checked', html)
        self.assertIn('Приготовлено за день <b>2 из 3</b>', html)
        self.assertIn('На 14:00–14:59 · приготовлено <b>2 из 3</b>', html)
        self.assertIn('14:00–14:59 · Приготовлено 2 из 3 · 1 620 из 2 870,50 ₽ · 56,4% по сумме', html)
        self.assertIn('Другие статусы <b>1 250,50 ₽</b>', html)
        self.assertNotIn('Просрочено', html)
        self.assertIn('Все заказы прошли кухню', html)
        for status in ('done', 'unknown'):
            done = self.progress_at(at, status=status, partial=1)
            self.assertIn('14:00–14:59 · Выполнено 1 из 3 · 640 из 2 870,50 ₽', done)
        self.assertIn('Приготовлено 0 из 1', self.progress_at(at, status='prepared', branch_ids=self.a, partial=1))
        for status in ('Приготовлен', 'Выполнен'):
            self.ingest(status)
            branch = self.progress_at(at, status='prepared', branch_ids=self.a, partial=1)
            self.assertIn('14:00–14:59 · Приготовлено 1 из 1 · 1 250,50 из 1 250,50 ₽', branch)

    def test_dashboard_prepared_manual_changes_and_free_orders(self):
        self.ingest('Принят', '0')
        filters = dict(branch_ids=self.a, status='prepared', partial=1)
        at = '2026-12-30 15:00:00'
        for marked, percent in ((True, 100), (False, 0)):
            self.assertEqual(self.prepare(0, marked).status_code, 200)
            html = self.progress_at(at, **filters)
            self.assertIn(f'14:00–14:59 · Приготовлено {int(marked)} из 1 · 0 из 0 ₽ · {percent}% по количеству', html)
            self.assertEqual('Просрочено 1 · с 14:45' in html, not marked)
            self.assertIn('На 15:00–15:59 · приготовлено <b>0 из 0</b>', html)
        self.assertIn('заказов нет', self.progress_at(at, date='2020-01-01', **filters))

    def test_dashboard_deadline_uses_planned_minute_across_dates(self):
        self.mark(0, True)
        self.assertIn('Успеваем', self.progress_at('2026-12-30 14:44:59', branch_ids=self.a))
        late = self.progress_at('2026-12-30 14:45:00', branch_ids=self.a)
        self.assertIn('Не успеваем', late)
        self.assertIn('Просрочено 1 · с 14:45', late)
        self.assertIn('Просрочено 2 · с 09:15', self.progress_at('2026-12-30 14:45:01'))
        self.assertIn('Просрочено 3 · с 09:15', self.progress_at('2026-12-31 00:00:01'))
        self.assertIn('Успеваем', self.progress_at('2026-12-29 23:59:59'))
        self.ingest('Выполнен')
        self.assertIn('Успеваем', self.progress_at('2026-12-30 14:45:01', branch_ids=self.a))
        self.assertIn('заказов нет', self.progress_at('2026-12-30 14:45:01', date='2020-01-01'))
        midnight = self.progress_at('2026-12-31 00:00:01', date='2026-12-31')
        self.assertIn('00:00–00:59', midnight)
        self.assertIn('Просрочено 1 · с 00:00', midnight)

    def test_history_records_changes_once_in_reverse_order(self):
        self.assertEqual(self.report().count('class="receipt-history"'), 3)
        with self.client.session_transaction() as session:
            session['full_name'] = 'Первый сотрудник'
        self.mark(0, True)
        self.mark(0, True)
        self.ingest('В пути')
        self.ingest('Выполнен')
        self.ingest('Выполнен')
        with self.client.session_transaction() as session:
            session['full_name'] = 'Второй сотрудник'
        self.mark(0, False)
        with self.module.get_db() as conn:
            conn.execute("""UPDATE order_receipt_history SET created_at='2026-12-30 18:23:45'
                            WHERE order_id=? AND kind='unprinted'""", (self.ids[0],))
        html = self.history(0).get_data(as_text=True)
        self.assertEqual(html.count('<li class="event-'), 4)
        self.assertEqual(html.count('event-status'), 2)
        self.assertIn('01:23:45<small>31.12.2026', html)
        labels = ['Отметка «Распечатано» снята', 'Второй сотрудник', 'В пути → Выполнен',
                  'Отметка «Распечатано» поставлена', 'Первый сотрудник', '<strong>В пути</strong>']
        positions = [html.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions))
        other = self.history(1).get_data(as_text=True)
        self.assertIn('Принят', other)
        self.assertNotIn('Выполнен', other)
        self.assertNotIn('сотрудник', other)

    def test_order_without_history_and_first_status_change(self):
        with self.module.get_db() as conn:
            conn.execute('DELETE FROM order_receipt_history WHERE order_id=?', (self.ids[0],))
        html = self.history(0).get_data(as_text=True)
        self.assertIn('Пока нет записей', html)
        self.assertIn('В пути', html)
        self.assertNotIn('<time>', html)
        self.ingest('Выполнен')
        self.assertIn('В пути → Выполнен', self.history(0).get_data(as_text=True))
        deleted = self.ids[0]
        self.ingest('Отмена')
        self.assertEqual(self.client.get(f'/reports/order-receipts/{deleted}/history').status_code, 404)
        with self.module.get_db() as conn:
            self.assertFalse(conn.execute('SELECT 1 FROM order_receipt_history WHERE order_id=?', (deleted,)).fetchone())

    def test_cancelled_receipt_history_filters_and_reactivation(self):
        old_id = self.ids[0]
        self.mark(0, True)
        self.ingest('Отмена')
        self.ingest(' ОТМЕНЁН ', '1100')
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM cancelled_receipts').fetchone()[0], 1)
            cancelled_id = conn.execute('SELECT id FROM cancelled_receipts').fetchone()[0]
            self.assertIsNone(conn.execute('SELECT 1 FROM orders_report WHERE id=?', (old_id,)).fetchone())
        self.assertEqual(self.client.post(f'/reports/order-receipts/{old_id}/printed', json={'printed': True}).status_code, 404)
        for status in ('active', 'prepared', 'transit', 'done', 'unprinted'):
            html = self.report(status=status)
            self.assertIn('Отменено <b>1</b>', html)
            self.assertIn('Не распечатано <b>2</b>', html)
            self.assertNotIn('>1012</strong>', html)
        html = self.report(status='cancelled', return_status='transit', type='delivery', list=1)
        self.assertEqual(html.count('<article '), 1)
        self.assertIn('>1012</strong>', html)
        self.assertIn('data-target="transit"', html)
        self.assertIn('>Отменён</span>', html)
        self.assertIn('>Отмена</span>', html)
        self.assertIn('>Убрать чек!</strong>', html)
        self.assertNotIn('/printed"', html)
        self.assertNotIn('Заменить чек!', html)
        history = f'/reports/order-receipts/{cancelled_id}/history?cancelled=1'
        self.assertIn(history, html)
        events = self.client.get(history).get_data(as_text=True)
        self.assertEqual(events.count('В пути → Отменён'), 1)
        self.assertIn('Отметка «Распечатано» поставлена', events)
        self.assertNotIn('Заменить чек!', events)
        for extra in ({'type': 'pickup'}, {'branch_ids': self.b}, {'number': '13'}, {'date': '2026-12-31'}):
            self.assertNotIn('<article ', self.report(status='cancelled', **extra))
        self.assertIn('>1012</strong>', self.phone_search('9000000001', status='cancelled'))
        self.assertNotIn('<article ', self.phone_search('9000000002', status='cancelled'))
        self.ingest('Принят', '1100')
        self.assertNotIn('<article ', self.report(status='cancelled'))
        self.assertIn('Перепечатать', self.report(number='1012'))
        events = self.history(0).get_data(as_text=True)
        self.assertIn('Отменён → Принят', events)
        self.assertEqual(events.count('В пути → Отменён'), 1)
        self.assertEqual(self.client.get(history).status_code, 404)

    def test_cancelled_receipt_requires_print_and_removal_survives_import(self):
        self.mark(0, True)
        self.mark(0, False)
        self.ingest('Отмена')
        self.assertIn('Отменено <b>0</b>', self.report())
        self.assertNotIn('<article ', self.report(status='cancelled'))
        with self.module.get_db() as conn:
            unseen = conn.execute('SELECT id FROM cancelled_receipts').fetchone()[0]
        self.assertEqual(self.client.post(f'/reports/order-receipts/cancelled/{unseen}/removed',
                                          json={'removed': True}).status_code, 404)
        self.ingest('Принят')
        self.mark(0, True)
        self.ingest('Отмена')
        with self.module.get_db() as conn:
            cancelled = conn.execute('SELECT id FROM cancelled_receipts').fetchone()[0]
        url = f'/reports/order-receipts/cancelled/{cancelled}/removed'
        self.assertIn(url, self.report(status='cancelled'))
        for value in [False, 'true', 1, None]:
            self.assertEqual(self.client.post(url, json={'removed': value}).status_code, 400)
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.b])
        self.assertEqual(self.client.post(url, json={'removed': True}).status_code, 302)
        with self.module.get_db() as conn:
            conn.execute("UPDATE role_menu_permissions SET visible=1 WHERE role='admin' AND item_code='order_receipts'")
        self.assertEqual(self.client.post(url, json={'removed': True}).status_code, 404)
        with self.client.session_transaction() as session:
            session.update(role='owner', full_name='Анна')
        for _ in range(2):
            self.assertEqual(self.client.post(url, json={'removed': True}).get_json(), {'removed': True})
        self.ingest('Отмена')
        self.assertIn('Отменено <b>0</b>', self.report())
        self.assertNotIn('<article ', self.report(status='cancelled'))
        history = self.client.get(f'/reports/order-receipts/{cancelled}/history?cancelled=1').get_data(as_text=True)
        self.assertEqual(history.count('Чек убран после отмены'), 1)
        self.assertIn('Анна', history)
        self.ingest('В пути')
        self.assertIn('>1012</strong>', self.report(status='unprinted'))
        self.assertIn('Чек убран после отмены', self.history(0).get_data(as_text=True))
        self.assertEqual(self.client.post(url, json={'removed': True}).status_code, 404)

    def test_manual_cancelled_import_is_paginated_and_not_in_sales(self):
        with self.module.get_db() as conn:
            conn.execute("INSERT INTO branch_raw_map(branch_raw,branch_id) VALUES('Запад',?)", (self.b,))
        csv = 'Номер заказа;Подразделение;Время приема;Тип заказа;К оплате;Статус;Дата и время доставки\n'
        csv += ''.join(f'{num};Запад;29.12.2026 12:00;Доставка;100;Отмена;30.12.2026 15:00\n'
                       for num in range(3000, 3151))
        live = csv.replace(';Отмена;', ';Принят;')
        self.client.post('/orders-report/import', data={'orders_file': (io.BytesIO(live.encode()), 'live.csv')})
        with self.module.get_db() as conn:
            conn.execute("UPDATE orders_report SET receipt_printed=1, receipt_printed_cents=10000 WHERE branch_raw='Запад'")
        response = self.client.post('/orders-report/import', data={'orders_file': (io.BytesIO(csv.encode()), 'test.csv')})
        self.assertEqual(response.status_code, 302)
        self.assertIn('Отменено <b>151</b>', self.report(branch_ids=self.b))
        page = self.report(status='cancelled', page=2)
        self.assertEqual(page.count('<article '), 1)
        self.assertIn('>3150</strong>', page)
        with self.module.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM orders_report').fetchone()[0], 4)
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.a])
        with self.module.get_db() as conn:
            conn.execute("UPDATE role_menu_permissions SET visible=1 WHERE role='admin' AND item_code='order_receipts'")
        self.assertIn('Отменено <b>0</b>', self.report(status='cancelled', branch_ids=self.b))

    def test_webhook_new_cancellations_only_and_incomplete_data(self):
        self.mark(0, True)
        with self.module.get_db() as conn:
            conn.execute("INSERT INTO api_orders_tokens(token) VALUES('test-cancel')")
            conn.execute("INSERT INTO branch_raw_map(branch_raw,branch_id) VALUES('Центр',?)", (self.a,))
        url = '/api/orders-webhook/test-cancel'
        data = """Номер заказа;Подразделение;Время приема;Тип заказа;К оплате;Статус;Дата и время доставки;Телефон
T1012;;29.12.2026 12:00;;;Отмена;;
9999;Центр;30.12.2026 09:00;С собой;500;Отменен;30.12.2026 13:30;79000000008
9998;Центр;30.12.2026 09:00;С собой;500;Возврат;30.12.2026 13:30;
9997;Центр;30.12.2026 09:00;С собой;500;Выполнен (завершён);30.12.2026 13:30;
""".encode()
        with patch.object(self.module, '_archive_cancelled_receipt', side_effect=ValueError('test')):
            self.assertEqual(self.client.post(url, data=data).status_code, 400)
        self.assertIn('>1012</strong>', self.report())
        for removed in (1, 0):
            result = self.client.post(url, data=data).get_json()
            self.assertTrue(result['ok'])
            self.assertEqual(result['removed'], removed)
        html = self.report(status='cancelled', branch_ids=self.a)
        self.assertEqual(html.count('<article '), 1)
        self.assertIn('Отменено <b>1</b>', html)
        self.assertNotIn('>9999</strong>', html)
        self.assertIn('>1012</strong>', html)
        self.assertIn('Убрать чек!', html)
        self.assertIn('1 250,50 ₽', html)
        self.assertIn('14:45', html)
        self.assertIn('+7-900-000-0001', html)
        self.assertNotIn('<article ', self.report(status='unprinted', branch_ids=self.a))
        self.assertNotIn('>9999</strong>', self.report())
        with self.module.get_db() as conn:
            batch = conn.execute('SELECT import_batch_id FROM cancelled_receipts LIMIT 1').fetchone()[0]
            conn.execute('DELETE FROM orders_import_batches WHERE id=?', (batch,))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM cancelled_receipt_history').fetchone()[0], 0)
        self.assertNotIn('<article ', self.report(status='cancelled'))

    def test_delivery_day_order_and_filters(self):
        html = self.report()
        self.assertIn('href="/reports/order-receipts"', html)
        self.assertEqual(html.count('class="receipt-grid receipt-row"'), 3)
        self.assertLess(html.index('>1013</strong>'), html.index('>1012</strong>'))
        self.assertIn('+7-900-000-0001', html)
        self.assertIn('1 250,50 ₽', html)
        self.assertIn('14:45', html)
        self.assertNotIn('+7-900-000-0003', html)
        self.assertIn('class="sn-badge ready">Приготовлен</span>', html)
        self.assertIn('class="sn-badge transit">В пути</span>', html)
        self.assertIn('class="sn-badge orange">Отложен</span>', html)
        pickup = self.report(type='pickup', list=1)
        self.assertIn('Самовывоз', pickup)
        self.assertNotIn('Доставка', pickup)
        self.assertIn('class="sn-badge ready">Приготовлен</span>', pickup)
        self.assertNotIn('class="sn-badge ready"', self.report(type='delivery'))
        self.assertNotIn('>1012</strong>', self.report(number='13'))
        self.assertIn('Заказов по выбранным условиям нет', self.report(branch_ids='unknown'))

    def test_manual_prepared_status_sync_undo_and_history(self):
        self.ingest('Принят')
        with self.client.session_transaction() as session:
            session['full_name'] = 'Анна'
        self.mark(0, True)
        for value in (None, 1, 'true'):
            self.assertEqual(self.prepare(0, value).status_code, 400)
        for _ in range(2):
            self.assertEqual(self.prepare(0, True).get_json(), {'prepared': True})
        self.ingest('Принят', '1500')
        html = self.report(number='1012', list=1)
        self.assertIn('class="sn-badge ready">Приготовлен</span>', html)
        self.assertRegex(html, rf'id="prepared-{self.ids[0]}"[^>]*checked\s*>')
        self.assertIn('Перепечатать', html)
        self.assertNotIn('<article ', self.report(status='transit'))
        events = self.history(0).get_data(as_text=True)
        self.assertEqual(events.count('Принят → Приготовлен'), 1)
        self.assertIn('Статус заказа · Анна', events)
        self.assertNotIn('→ Приготовлен', self.history(1).get_data(as_text=True))
        self.ingest('В работе')
        self.assertEqual(self.prepare(0, False).get_json(), {'prepared': False})
        self.assertIn('Приготовлен → В работе', self.history(0).get_data(as_text=True))
        self.assertIn('class="sn-badge blue">В работе</span>', self.report(number='1012'))
        self.prepare(0, True)
        self.ingest('В пути')
        self.assertIn('Приготовлен → В пути', self.history(0).get_data(as_text=True))
        self.assertIn('>1012</strong>', self.report(status='transit'))

    def test_prepared_cannot_override_imported_progress_or_cancelled_orders(self):
        self.ingest('')
        self.assertEqual(self.prepare(0, True).status_code, 200)
        self.assertEqual(self.prepare(0, False).status_code, 200)
        self.assertIn('Нет статуса', self.report(number='1012'))
        self.prepare(0, True)
        self.ingest('Приготовлен')
        self.assertEqual(self.prepare(0, False).status_code, 409)
        for status, tab in [('В  ПУТИ', 'transit'), ('Выполнен', 'done')]:
            self.ingest(status)
            self.assertEqual(self.prepare(0, True).status_code, 409)
            self.assertEqual(self.prepare(0, False).status_code, 409)
            html = self.report(status=tab)
            self.assertRegex(html, rf'id="prepared-{self.ids[0]}"[^>]*checked disabled')
            self.assertIn('>1012</strong>', html)
        self.mark(0, True)
        order_id = self.ids[0]
        self.ingest('Отмена')
        self.assertNotIn('/prepared"', self.report(status='cancelled'))
        self.assertEqual(self.client.post(f'/reports/order-receipts/{order_id}/prepared',
                                          json={'prepared': True}).status_code, 404)

    def test_prepared_filter_counts_current_status_and_preserves_search(self):
        html = self.report(status='prepared', list=1)
        self.assertRegex(html, r'id="status-prepared"[^>]* checked')
        tabs = [html.index(f'for="status-{key}"') for key in ('active', 'prepared', 'transit', 'done')]
        self.assertEqual(tabs, sorted(tabs))
        self.assertIn('data-count="active">3</b>', html)
        self.assertIn('data-count="prepared">1</b>', html)
        self.assertEqual(html.count('<article '), 1)
        self.assertIn('>1013</strong>', html)
        self.assertIn('Приготовленных заказов пока нет', self.report(status='prepared', branch_ids=self.a))
        self.ingest('Принят')
        self.prepare(0, True)
        self.assertIn('data-count="prepared">2</b>', self.report())
        self.assertEqual(self.report(status='prepared').count('<article '), 2)
        by_phone = self.phone_search('9000000001', status='prepared')
        self.assertIn('data-count="prepared">1</b>', by_phone)
        self.assertIn('>1012</strong>', by_phone)
        self.assertNotIn('>1013</strong>', by_phone)
        for tab in ('unprinted', 'cancelled'):
            self.assertIn('data-target="prepared"', self.report(status=tab, return_status='prepared'))
        for status in ('В пути', 'Выполнен'):
            self.ingest(status)
            self.assertIn('data-count="prepared">0</b>', self.report(number='1012'))
            self.assertNotIn('>1012</strong>', self.report(status='prepared'))

    def test_status_categories_include_transit_in_active(self):
        with self.module.get_db() as conn:
            conn.execute("UPDATE orders_report SET status='ВЫПОЛНЕН' WHERE id=?", (self.ids[2],))
            conn.execute("UPDATE orders_report SET status='В  ПУТИ' WHERE id=?", (self.ids[0],))
        self.mark(0, True)
        for filters in ({}, {'status': 'active'}, {'status': 'bad'}, {'print': 'printed'}):
            html = self.report(**filters)
            self.assertRegex(html, r'id="status-active"[^>]* checked')
            self.assertIn('>1012</strong>', html)
            self.assertIn('>1014</strong>', html)
            self.assertNotIn('>1013</strong>', html)
            self.assertIn('data-count="active">2</b>', html)
            self.assertIn('data-count="transit">1</b>', html)
            self.assertIn('data-count="done">1</b>', html)
        transit = self.report(status='transit', list=1)
        self.assertIn('>1012</strong>', transit)
        self.assertEqual(transit.count('<article '), 1)
        self.assertIn('aria-pressed="true"', transit)
        completed = self.report(status='done')
        self.assertIn('>1013</strong>', completed)
        self.assertEqual(completed.count('<article '), 1)
        self.assertIn('Все заказы выполнены', self.report(branch_ids=self.b))
        self.assertIn('Выполненных заказов пока нет', self.report(branch_ids=self.a, status='done'))
        self.assertIn('Заказов в пути нет', self.report(number='1014', status='transit'))

    def test_receipt_check_includes_missing_and_changed_checks_across_statuses(self):
        self.assertIn('Не распечатано <b>3</b>', self.report(status='transit'))
        self.ingest('Выполнен')
        self.assertIn('>1012</strong>', self.report(status='unprinted'))
        self.mark(0, True)
        self.mark(2, True)
        self.ingest('Выполнен', '1250,51')
        self.assertIn('Не распечатано <b>2</b>', self.report(status='done'))
        pending = self.report(status='unprinted', return_status='done', list=1)
        self.assertIn('data-target="done"', pending)
        self.assertIn('>1012</strong>', pending)
        self.assertIn('Перепечатать', pending)
        self.assertNotIn('>1013</strong>', pending)
        self.assertIn('>1014</strong>', pending)
        self.assertIn('Не распечатано <b>1</b>', self.phone_search('900', status='unprinted'))
        self.assertIn('Всё распечатано', self.report(number='1013'))
        self.assertIn('receipt-check empty', self.report(number='9999'))
        self.mark(0, True, amount_cents=125051)
        self.mark(3, True)
        ready = self.report(status='unprinted', return_status='invalid')
        self.assertIn('Всё распечатано', ready)
        self.assertIn('data-target="active"', ready)
        self.assertNotIn('<article ', ready)
        self.assertNotIn('receipt-check-toggle', self.report())
        self.mark(2, False)
        self.assertIn('Не распечатано <b>1</b>', self.report())

    def test_active_pages_include_orders_without_status(self):
        with self.module.get_db() as conn:
            conn.executemany("""INSERT INTO orders_report
                (order_number, branch_raw, branch_id, received_at, delivery_at, order_type)
                VALUES (?, 'Центр', ?, '2026-12-30 12:30:00', '2026-12-30 19:00:00', 'Самовывоз')""",
                [(str(2000 + i), self.a) for i in range(151)])
        self.mark(2, True)
        html = self.report(status='active', type='pickup', page=2)
        self.assertEqual(html.count('class="receipt-grid receipt-row"'), 2)
        self.assertIn('>2150</strong>', html)
        self.assertIn('data-count="active">152</b>', html)
        self.assertIn('data-count="done">0</b>', html)
        self.assertIn('data-count="transit">0</b>', html)
        pending = self.report(status='unprinted', type='pickup', page=2)
        self.assertIn('Не распечатано <b>151</b>', pending)
        self.assertEqual(pending.count('<article '), 1)
        self.assertIn('>2150</strong>', pending)
        self.assertIn('0 из 151 · 0 из 0 ₽ · 0% по количеству', self.progress_at('2026-12-30 14:30:00'))

    def test_mark_survives_sync_and_is_specific_to_order(self):
        self.assertEqual(self.mark(0, True).get_json(), {'printed': True})
        self.assertEqual(self.mark(0, True).status_code, 200)
        self.ingest('Выполнен')
        printed = self.report(status='done')
        self.assertIn('aria-pressed="true"', printed)
        self.assertIn('Выполнен', printed)
        self.assertNotIn('>1013</strong>', printed)
        self.assertNotIn('>1012</strong>', self.report())
        self.assertNotIn('>1012</strong>', self.report(status='transit'))
        self.assertIn('aria-pressed="false"', self.report(date='2026-12-31'))
        self.assertEqual(self.mark(0, False).get_json(), {'printed': False})
        self.assertIn('aria-pressed="false"', self.report(status='done'))
        self.ingest('Отмена')
        self.assertNotIn('>1012</strong>', self.report(status='done'))

    def test_shift_button_grants_only_its_delivery_day_and_shift_branch(self):
        self.ingest('Принят')
        with self.module.get_db() as conn:
            shifts = [conn.execute("INSERT INTO shifts(branch_id,date) VALUES(?,'2026-12-22')",
                                   (branch,)).lastrowid for branch in (self.a, self.b)]
        saved = self.client.post('/settings/shift-sheet', data=dict(
            kind='receipts', receipt_date='2026-12-30', title='Чеки', branch_ids=[self.a, self.b]))
        self.assertEqual(saved.status_code, 302)
        with self.module.get_db() as conn:
            key = conn.execute('SELECT id FROM shift_sheet_buttons').fetchone()[0]
        first, second = [f'/shift/{shift}/receipts/{key}/2026-12-30' for shift in shifts]
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.a, self.b])
        self.assertEqual(self.client.get('/reports/order-receipts').status_code, 302)
        self.assertEqual(self.history(0).status_code, 302)
        self.assertEqual(self.mark(0, True).status_code, 302)
        html = self.client.get(first, query_string={'branch_ids': self.b, 'date': '2026-12-31'}).get_data(as_text=True)
        self.assertNotIn('id="po-day"', html)
        self.assertNotIn('id="po-branch-btn"', html)
        self.assertIn('Не распечатано <b>1</b>', html)
        self.assertEqual(html.count('<article '), 1)
        self.assertIn('>1012</strong>', html)
        self.assertIn(f'{first}/{self.ids[0]}/history', html)
        self.assertIn(f'{first}/{self.ids[0]}/printed', html)
        self.assertIn(f'{first}/{self.ids[0]}/prepared', html)
        self.assertEqual(self.prepare(0, True).status_code, 302)
        other = self.client.get(second + '?list=1&status=unprinted').get_data(as_text=True)
        self.assertIn('>1013</strong>', other)
        self.assertEqual(other.count('<article '), 1)
        self.assertNotIn('<article ', self.client.post(first + '?list=1', data={'phone': '9000000002'}).get_data(as_text=True))
        for order in self.ids[1:]:
            self.assertEqual(self.client.post(f'{first}/{order}/prepared', json={'prepared': True}).status_code, 404)
            self.assertEqual(self.client.get(f'{first}/{order}/history').status_code, 404)
            self.assertEqual(self.client.post(f'{first}/{order}/printed', json={'printed': True}).status_code, 404)
        order = self.ids[0]
        self.assertEqual(self.client.post(f'{first}/{order}/prepared', json={'prepared': True}).status_code, 200)
        self.assertIn('class="sn-badge ready">Приготовлен</span>', self.client.get(first).get_data(as_text=True))
        prepared = self.client.get(first + '?status=prepared&list=1').get_data(as_text=True)
        self.assertIn('data-count="prepared">1</b>', prepared)
        self.assertIn('>1012</strong>', prepared)
        self.assertNotIn('>1013</strong>', prepared)
        self.assertEqual(self.client.post(f'{first}/{order}/printed', json={'printed': True}).status_code, 200)
        self.assertEqual(self.client.get(f'{first}/{order}/history').status_code, 200)
        self.assertIn('Всё распечатано', self.client.get(first).get_data(as_text=True))
        self.ingest('Отмена')
        html = self.client.get(first + '?status=cancelled').get_data(as_text=True)
        self.assertIn('>1012</strong>', html)
        self.assertNotIn('<article ', self.client.get(second + '?status=cancelled').get_data(as_text=True))
        with self.module.get_db() as conn:
            archive_id = conn.execute('SELECT id FROM cancelled_receipts').fetchone()[0]
        archived = f'/{archive_id}/history?cancelled=1'
        self.assertIn(first + archived, html)
        self.assertEqual(self.client.get(first + archived).status_code, 200)
        self.assertEqual(self.client.get(second + archived).status_code, 404)
        self.assertEqual(self.client.get('/reports/order-receipts' + archived).status_code, 302)
        removal = f'/cancelled/{archive_id}/removed'
        self.assertIn(first + removal, html)
        self.assertEqual(self.client.post(second + removal, json={'removed': True}).status_code, 404)
        self.assertEqual(self.client.post(first.replace('12-30', '12-31') + removal, json={'removed': True}).status_code, 404)
        self.assertEqual(self.client.post(first + removal, json={'removed': True}).status_code, 200)
        self.assertIn('Чек убран после отмены', self.client.get(first + archived).get_data(as_text=True))
        self.ingest('В пути')
        order = self.ids[0]
        self.assertEqual(self.client.get(first.replace('12-30', '12-31')).status_code, 404)
        with self.client.session_transaction() as session:
            session['branch_ids'] = [self.a]
        self.assertEqual(self.client.get(second).status_code, 404)
        with self.module.get_db() as conn:
            conn.execute('DELETE FROM shift_sheet_buttons WHERE id=?', (key,))
        self.assertEqual(self.client.get(first).status_code, 404)
        self.assertEqual(self.client.get(f'{first}/{order}/history').status_code, 404)
        self.assertEqual(self.client.post(f'{first}/{order}/printed', json={'printed': False}).status_code, 404)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn('/login', self.client.get(first).location)

    def test_permissions_cover_read_and_write(self):
        with self.client.session_transaction() as session:
            session.update(role='admin', branch_ids=[self.a])
        self.assertEqual(self.client.get('/reports/order-receipts').status_code, 302)
        self.assertEqual(self.mark(0, True).status_code, 302)
        self.assertEqual(self.history(0).status_code, 302)
        with self.module.get_db() as conn:
            conn.execute("UPDATE role_menu_permissions SET visible=1 WHERE role='admin' AND item_code='order_receipts'")
        html = self.report(branch_ids=[self.a, self.b])
        self.assertIn('>1012</strong>', html)
        self.assertNotIn('Второй филиал', html)
        self.assertNotIn('>1013</strong>', html)
        self.assertNotIn('>1014</strong>', html)
        self.assertNotIn('<article ', self.phone_search('9000000002', branch_ids=self.b))
        self.assertEqual(self.mark(0, 'false').status_code, 400)
        self.assertEqual(self.mark(0, True).status_code, 200)
        self.assertIn('Всё распечатано', self.report(status='unprinted', branch_ids=[self.a, self.b]))
        self.assertEqual(self.history(0).status_code, 200)
        self.assertEqual(self.history(2).status_code, 404)
        self.assertEqual(self.prepare(2, True).status_code, 404)
        self.assertEqual(self.history(3).status_code, 404)
        self.assertEqual(self.mark(2, True).status_code, 404)
        self.assertEqual(self.mark(3, True).status_code, 404)
        with self.module.get_db() as conn:
            conn.execute("UPDATE role_menu_permissions SET branch_scope='own_default' "
                         "WHERE role='admin' AND item_code='order_receipts'")
        self.assertIn('>1013</strong>', self.report(branch_ids=self.b))
        self.assertEqual(self.mark(2, True).status_code, 200)
        self.assertEqual(self.mark(3, True).status_code, 404)
