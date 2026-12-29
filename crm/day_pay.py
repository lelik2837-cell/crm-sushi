"""Повышенная оплата на дату смены для конкретного сотрудника или всей роли."""
import json
import re
from datetime import date
from math import isfinite


def rule_key(role, employee_id=None):
    return f'{employee_id}:{role}' if employee_id else role


def effective_rule(rules, role, employee_id):
    """Персональная ставка заменяет ставку роли, коэффициенты не перемножаются."""
    return rules.get(rule_key(role, employee_id)) or rules.get(role)


def shift_rules(conn, shift_id):
    shift = conn.execute("""
        SELECT s.branch_id, s.date, s.import_batch_id, f.day_rules
        FROM shifts s LEFT JOIN closed_shift_pay_settings f ON f.shift_id=s.id WHERE s.id=?
    """, (shift_id,)).fetchone()
    if not shift or shift['import_batch_id'] is not None:
        return {}
    if shift['day_rules']:
        return json.loads(shift['day_rules'])
    return day_rules(conn, shift['branch_id'], shift['date'])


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
    return base_pay(effective_rule(rules, row['role_snapshot'], row['employee_id']), row['rate_snapshot'],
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
    rules = {r['role']: dict(r) for r in conn.execute("""
        SELECT role, factor, multiply_km, multiply_orders FROM day_pay_rules
        WHERE branch_id=? AND date=?
    """, (branch_id, day))}
    for r in conn.execute("""
        SELECT role, employee_id, employee_name, factor, multiply_km, multiply_orders
        FROM day_pay_employee_rules WHERE branch_id=? AND date=?
    """, (branch_id, day)):
        rules[rule_key(r['role'], r['employee_id'])] = dict(r)
    return rules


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


def groups(conn):
    result = {}
    for row in conn.execute("""
        SELECT g.id, g.name, g.abbr, b.id AS branch_id
        FROM branch_groups g
        LEFT JOIN branch_group_members m ON m.group_id=g.id
        LEFT JOIN branches b ON b.id=m.branch_id AND b.is_active=1
        ORDER BY g.sort_order, g.name, b.name
    """):
        group = result.setdefault(row['id'], dict(name=row['name'], abbr=row['abbr'], branch_ids=[]))
        if row['branch_id'] is not None:
            group['branch_ids'].append(row['branch_id'])
    return list(result.values())


def directory(conn, branch_groups):
    """Те же филиалы группы и дополнительные должности, что в листе смены."""
    shared = {}
    for group in branch_groups:
        for bid in group['branch_ids']:
            shared.setdefault(bid, set()).update(group['branch_ids'])
    employees = {}
    for row in conn.execute("""
        WITH roles AS (
            SELECT id AS employee_id, role FROM employees
            UNION ALL SELECT employee_id, role FROM employee_roles WHERE is_active=1
        )
        SELECT e.id, e.full_name, roles.role, eb.branch_id
        FROM roles JOIN employees e ON e.id=roles.employee_id
        JOIN employee_branches eb ON eb.employee_id=e.id
        JOIN positions p ON p.code=roles.role AND p.is_active=1
        WHERE e.is_active=1 AND COALESCE(e.is_fired,0)=0
        ORDER BY e.full_name, e.id, roles.role
    """):
        key = rule_key(row['role'], row['id'])
        emp = employees.setdefault(key, dict(employee_id=row['id'], name=row['full_name'],
                                              role=row['role'], branches=set()))
        emp['branches'].update(shared.get(row['branch_id'], {row['branch_id']}))
    for emp in employees.values():
        emp['branches'] = sorted(emp['branches'])
    return employees


def assignments(conn):
    """Один запрос для списка и состава смен, без отдельных запросов на каждую дату."""
    rows = conn.execute("""
        WITH rules AS (
            SELECT branch_id,date,role,NULL employee_id,NULL employee_name,factor,multiply_km,multiply_orders
            FROM day_pay_rules
            UNION ALL
            SELECT branch_id,date,role,employee_id,employee_name,factor,multiply_km,multiply_orders
            FROM day_pay_employee_rules
        )
        SELECT r.*, b.name AS branch, b.is_active, s.status, s.import_batch_id,
               es.employee_id AS staff_id, es.full_name_snapshot AS staff_name,
               es.is_paid OR es.paid_amount>0 OR EXISTS (
                   SELECT 1 FROM salary_payments sp WHERE sp.employee_shift_id=es.id AND sp.amount>0
               ) AS paid
        FROM rules r JOIN branches b ON b.id=r.branch_id
        LEFT JOIN shifts s ON s.branch_id=r.branch_id AND s.date=r.date
        LEFT JOIN employee_shifts es ON es.shift_id=s.id AND es.role_snapshot=r.role
        ORDER BY r.date DESC,b.name,r.role,r.employee_name,es.full_name_snapshot
    """)
    result = {}
    for r in rows:
        key = rule_key(r['role'], r['employee_id'])
        index = (r['date'], r['branch_id'], key)
        if index not in result:
            locked = ''
            if r['import_batch_id'] is not None or r['status'] == 'closed':
                locked = 'Смена закрыта'
            elif not r['is_active']:
                locked = 'Филиал отключён'
            result[index] = dict(day=r['date'], branch_id=r['branch_id'], branch=r['branch'],
                                 role=r['role'], employee_id=r['employee_id'], name=r['employee_name'],
                                 key=key, factor=r['factor'], multiply_km=bool(r['multiply_km']),
                                 multiply_orders=bool(r['multiply_orders']), locked=locked, staff=[])
        item = result[index]
        if r['paid'] and not item['locked']:
            item['locked'] = 'Есть выплаты'
        if not item['employee_id'] and r['staff_name']:
            item['staff'].append([r['staff_id'], r['staff_name']])
    # В строке роли показываем только тех, для кого не задано личное правило.
    for (day, bid, key), item in result.items():
        if not item['employee_id']:
            item['staff'] = [[eid, name] for eid, name in item['staff']
                             if not eid or (day, bid, rule_key(key, eid)) not in result]
    return list(result.values())


class Conflict(ValueError):
    pass


def prepare(conn, data):
    """Проверить весь набор филиалов до первой записи. Старый формат меняет только роли."""
    day = data.get('day')
    bids = data.get('branch_ids', [data.get('branch_id')])
    if (not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d', day)
            or not isinstance(bids, list) or not bids or any(type(b) is not int for b in bids)):
        raise ValueError('Проверьте филиалы и дату.')
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError('Проверьте дату.')
    branches = dict(conn.execute('SELECT id, name FROM branches WHERE is_active=1'))
    if not set(bids) <= branches.keys():
        raise ValueError('Филиал недоступен.')
    roles = dict(conn.execute('SELECT code, name FROM positions WHERE is_active=1'))
    action = data.get('action')
    targets = data.get('changes')
    if action not in (None, 'add', 'edit', 'delete') or not isinstance(targets, dict) or not targets:
        raise ValueError('Выберите роли или сотрудников.')
    people = {}
    if action == 'add' and any(':' in key for key in targets):
        people = directory(conn, groups(conn))
    if action in ('edit', 'delete') and (len(bids) != 1 or len(targets) != 1):
        raise ValueError('Изменяйте по одному назначению.')
    if action and any((v is None) != (action == 'delete') for v in targets.values()):
        raise ValueError('Проверьте назначение.')
    allowed = targets.keys() if action in ('edit', 'delete') else roles.keys() | people.keys()
    parsed = parse_changes(targets, allowed)
    plans = []
    matched = set()
    for bid in dict.fromkeys(bids):
        previous = day_rules(conn, bid, day)
        current = {}
        for key in targets:
            if action in ('edit', 'delete'):
                old = previous.get(key)
                if not old or data.get('previous') != [old['factor'], old['multiply_km'], old['multiply_orders']]:
                    raise Conflict('Назначение уже изменено. Обновите страницу.')
                current[key] = (old['role'], old.get('employee_id'), old.get('employee_name'))
            elif key in roles:
                current[key] = (key, None, None)
            elif bid in people[key]['branches']:
                emp = people[key]
                current[key] = (emp['role'], emp['employee_id'], emp['name'])
        if not current:
            continue
        matched.update(current)
        label = branches[bid]
        shift, locked, paid_roles = shift_state(conn, bid, day)
        if locked:
            raise Conflict(f'{label} — смена закрыта или импортирована. Изменения не сохранены.')
        if any(role in paid_roles for role, _, _ in current.values()):
            raise Conflict(f'{label} — по выбранной роли уже есть выплаты.')
        if action == 'add' and current.keys() & previous.keys():
            raise Conflict(f'{label} — такое назначение уже есть. Измените его в списке.')
        if not action and 'previous' in data and data['previous'] != previous:
            raise Conflict('Настройки на этот день уже изменены. Обновите страницу.')
        plans.append((bid, label, shift['id'] if shift else None, current, parsed))
    if matched != targets.keys():
        raise ValueError('Сотрудник недоступен в выбранных филиалах. Проверьте список.')
    return plans, roles


def update_rules(conn, bid, day, current, changes, roles):
    summary = []
    affected = set()
    for key, (role, eid, name) in current.items():
        affected.add(role)
        rule = changes[key]
        if eid:
            conn.execute('DELETE FROM day_pay_employee_rules WHERE branch_id=? AND date=? AND role=? AND employee_id=?',
                         (bid, day, role, eid))
            if rule:
                conn.execute("""INSERT INTO day_pay_employee_rules
                    (branch_id,date,role,employee_id,employee_name,factor,multiply_km,multiply_orders)
                    VALUES (?,?,?,?,?,?,?,?)""", (bid, day, role, eid, name, *rule))
        else:
            conn.execute('DELETE FROM day_pay_rules WHERE branch_id=? AND date=? AND role=?', (bid, day, role))
            if rule:
                conn.execute("""INSERT INTO day_pay_rules
                    (branch_id,date,role,factor,multiply_km,multiply_orders) VALUES (?,?,?,?,?,?)""",
                             (bid, day, role, *rule))
        target = roles.get(role, role)
        if eid:
            target = f'{name} ({target})'
        detail = 'назначение удалено'
        if rule:
            parts = ['часы'] + (['км'] if rule[1] else []) + (['заказы'] if rule[2] else [])
            detail = f'×{rule[0]:g} ({", ".join(parts)})'
        summary.append(f'{target} — {detail}')
    return affected, ', '.join(summary)
