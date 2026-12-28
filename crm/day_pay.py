"""Коэффициенты оплаты по дате смены, филиалу и роли сотрудника."""
import calendar
import json
import re
from datetime import date, timedelta
from math import isfinite


def shift_rules(conn, shift_id):
    frozen = conn.execute('SELECT day_rules FROM closed_shift_pay_settings WHERE shift_id=?', (shift_id,)).fetchone()
    if frozen:
        return json.loads(frozen[0])
    rows = conn.execute('''
        SELECT r.role, r.factor, r.multiply_km, r.multiply_orders
        FROM shifts s JOIN day_pay_rules r ON r.branch_id=s.branch_id AND r.date=s.date
        WHERE s.id=? AND s.import_batch_id IS NULL
    ''', (shift_id,))
    return {row['role']: dict(row) for row in rows}


def rates(rule, hourly, per_km=0, per_order=0):
    """Вернуть ставки на конкретный день, не меняя исходный тариф."""
    factor = rule['factor'] if rule else 1
    return (float(hourly or 0) * factor,
            float(per_km or 0) * (factor if rule and rule['multiply_km'] else 1),
            float(per_order or 0) * (factor if rule and rule['multiply_orders'] else 1))


def base_pay(rule, hourly, per_km, per_order, hours, km, orders):
    hour_rate, km_rate, order_rate = rates(rule, hourly, per_km, per_order)
    return (hours or 0) * hour_rate + (km or 0) * km_rate + (orders or 0) * order_rate


def row_pay(row, rules, km, orders):
    return base_pay(rules.get(row['role_snapshot']), row['rate_snapshot'],
                    row['rate_per_km_snapshot'], row['rate_per_order_snapshot'],
                    row['hours_worked'], km, orders)


def parse_changes(changes, roles):
    if not isinstance(changes, dict) or not changes or not changes.keys() <= roles:
        raise ValueError('Выберите действующие роли.')
    result = {}
    for role, rule in changes.items():
        if rule is None:
            result[role] = None
            continue
        if not isinstance(rule, dict) or any(type(rule.get(k)) is not bool
                                            for k in ('multiply_km', 'multiply_orders')):
            raise ValueError('Проверьте параметры оплаты.')
        raw = str(rule.get('factor')).strip().replace(',', '.')
        factor = float(raw) if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', raw) else 0
        if not isfinite(factor) or factor <= 1:
            raise ValueError('Укажите коэффициент больше 1, например 1,5 или 2.')
        result[role] = (factor, rule['multiply_km'], rule['multiply_orders'])
    return result


def shift_state(conn, branch_id, day):
    shift = conn.execute('SELECT id, status, import_batch_id FROM shifts WHERE branch_id=? AND date=?',
                         (branch_id, day)).fetchone()
    locked = bool(shift and (shift['status'] != 'open' or shift['import_batch_id'] is not None))
    paid_roles = set()
    if shift and not locked:
        paid_roles = {r[0] for r in conn.execute('''
            SELECT DISTINCT es.role_snapshot FROM employee_shifts es
            WHERE es.shift_id=? AND (es.is_paid=1 OR es.paid_amount>0 OR EXISTS (
                SELECT 1 FROM salary_payments sp WHERE sp.employee_shift_id=es.id AND sp.amount>0
            ))
        ''', (shift['id'],))}
    return shift, locked, paid_roles


def day_rules(conn, branch_id, day):
    return {r['role']: dict(r) for r in conn.execute('''
        SELECT role, factor, multiply_km, multiply_orders FROM day_pay_rules
        WHERE branch_id=? AND date=?
    ''', (branch_id, day))}


def calendar_context(conn, branches, branch_id, day):
    if not branches:
        return None
    if branch_id not in {b['id'] for b in branches}:
        branch_id = branches[0]['id']
    try:
        selected = date.fromisoformat(day)
        if not 1 < selected.year < 9999:
            raise ValueError
    except (TypeError, ValueError):
        selected = date.today()
    day = selected.isoformat()
    first = selected.replace(day=1)
    last = selected.replace(day=calendar.monthrange(selected.year, selected.month)[1])
    marked = {r[0] for r in conn.execute('''
        SELECT DISTINCT date FROM day_pay_rules WHERE branch_id=? AND date BETWEEN ? AND ?
    ''', (branch_id, first.isoformat(), last.isoformat()))}
    closed = {r[0] for r in conn.execute('''
        SELECT date FROM shifts WHERE branch_id=? AND date BETWEEN ? AND ?
        AND (status!='open' OR import_batch_id IS NOT NULL)
    ''', (branch_id, first.isoformat(), last.isoformat()))}
    shift, locked, paid_roles = shift_state(conn, branch_id, day)
    return dict(branch_id=branch_id, day=day, selected=selected, marked=marked, closed=closed,
                prev=(first - timedelta(days=1)).replace(day=1), next=last + timedelta(days=1),
                weeks=calendar.Calendar().monthdatescalendar(selected.year, selected.month),
                rules=shift_rules(conn, shift['id']) if locked else day_rules(conn, branch_id, day),
                paid_roles=paid_roles, locked=locked,
                has_shift=bool(shift))


def freeze_payment_modes(conn, shift_id=None):
    """Сохранить режим выплаты на дату смены, включая ограничение по филиалам.
    При установке заполняется только отдельная таблица режимов, без правок начислений.
    """
    scope = 'AND s.id=?' if shift_id is not None else ''
    conn.execute(f'''
        INSERT OR IGNORE INTO closed_staff_payment_modes(staff_id, pay_monthly)
        SELECT es.id, CASE WHEN es.is_paid=1 THEN 0 ELSE
            COALESCE(
                (SELECT h.pay_monthly FROM employee_pay_monthly_history h
                 WHERE h.employee_id=es.employee_id AND h.role=es.role_snapshot AND h.effective_from<=s.date
                 ORDER BY h.effective_from DESC, h.id DESC LIMIT 1),
                CASE WHEN es.role_snapshot=e.role THEN e.pay_monthly ELSE er.pay_monthly END, 0)
            AND (NOT EXISTS (SELECT 1 FROM employee_pay_monthly_branches p
                             WHERE p.employee_id=es.employee_id AND p.role=es.role_snapshot)
                 OR EXISTS (SELECT 1 FROM employee_pay_monthly_branches p
                            WHERE p.employee_id=es.employee_id AND p.role=es.role_snapshot
                              AND p.branch_id=s.branch_id))
            END
        FROM shifts s JOIN employee_shifts es ON es.shift_id=s.id
        LEFT JOIN employees e ON e.id=es.employee_id
        LEFT JOIN employee_roles er ON er.employee_id=es.employee_id AND er.role=es.role_snapshot
        WHERE s.status='closed' AND s.import_batch_id IS NULL AND es.employee_id IS NOT NULL {scope}
    ''', (shift_id,) if shift_id is not None else ())


def freeze_settings(conn, shift_id, hints):
    rules = shift_rules(conn, shift_id)
    conn.execute('''INSERT INTO closed_shift_pay_settings(shift_id, day_rules, bonus_hints)
                    VALUES (?,?,?)''', (shift_id, json.dumps(rules), json.dumps(hints)))
    freeze_payment_modes(conn, shift_id)


def reopen(conn, shift_id):
    conn.execute('DELETE FROM closed_shift_pay_settings WHERE shift_id=?', (shift_id,))
    conn.execute('''DELETE FROM closed_staff_payment_modes
                    WHERE staff_id IN (SELECT id FROM employee_shifts WHERE shift_id=?)''', (shift_id,))
