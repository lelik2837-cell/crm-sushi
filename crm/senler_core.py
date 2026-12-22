"""Durable subscribers, bot runs and delivery queue for CRM's Senler section."""
import csv
import hashlib
import io
import json
import os
import re
import secrets
import time
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
import requests

from senler_api import BotAPI, DeliveryError
from senler_templates import DELIVERY_MENU_KEY, delivery_menu_definition, upgrade_delivery_order

KINDS = {'vk': 'ВКонтакте', 'telegram': 'Telegram', 'max': 'MAX'}
STOP_WORDS = {'/stop', 'стоп', 'отписаться', 'unsubscribe'}
START_WORDS = {'/start', 'начать', 'подписаться', 'subscribe'}
BUTTON_COLORS = {'secondary', 'primary', 'positive', 'negative'}
DEFAULT_GREETING_TEXT = ('Здесь можно получать наши новости и предложения. Подписаться на рассылку? '
                         'Отменить подписку можно в любой момент командой /stop.')
DEFAULT_STOP_TEXT = ('Жаль, что вы отписались — теперь вы не будете получать наши новости и акции. '
                     'Если передумаете, можно подписаться снова.')


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def now():
    return int(time.time())


def init_schema(conn):
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS senler_channels (
            id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('vk','telegram','max')),
            name TEXT NOT NULL, external_id TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '',
            token TEXT NOT NULL, webhook_secret TEXT NOT NULL, confirmation TEXT NOT NULL DEFAULT '',
            callback_server_id TEXT NOT NULL DEFAULT '', subscribe_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'configured', last_error TEXT NOT NULL DEFAULT '',
            checked_at INTEGER, webhook_at INTEGER, created_at INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS senler_channel_identity ON senler_channels(kind,external_id) WHERE external_id != '';
        CREATE TABLE IF NOT EXISTS senler_subscribers (
            id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES senler_channels(id),
            external_user_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','active','unsubscribed','blocked')),
            source TEXT NOT NULL DEFAULT '', consent_at INTEGER, created_at INTEGER NOT NULL, last_seen INTEGER,
            bot_paused INTEGER NOT NULL DEFAULT 0, unread INTEGER NOT NULL DEFAULT 0,
            UNIQUE(channel_id,external_user_id)
        );
        CREATE INDEX IF NOT EXISTS senler_subscriber_status ON senler_subscribers(channel_id,status);
        CREATE TABLE IF NOT EXISTS senler_avatars (
            subscriber_id INTEGER PRIMARY KEY REFERENCES senler_subscribers(id),
            url TEXT NOT NULL DEFAULT '', data BLOB, mime TEXT NOT NULL DEFAULT '', checked_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS senler_groups (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL, created_at INTEGER NOT NULL, UNIQUE(owner_id,name));
        CREATE TABLE IF NOT EXISTS senler_group_members (
            group_id INTEGER NOT NULL REFERENCES senler_groups(id), subscriber_id INTEGER NOT NULL REFERENCES senler_subscribers(id),
            PRIMARY KEY(group_id,subscriber_id)
        );
        CREATE TABLE IF NOT EXISTS senler_assets (
            id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, data BLOB NOT NULL, mime TEXT NOT NULL, extension TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS senler_asset_channels (
            asset_id INTEGER NOT NULL REFERENCES senler_assets(id), channel_id INTEGER NOT NULL REFERENCES senler_channels(id),
            payload_json TEXT NOT NULL, PRIMARY KEY(asset_id,channel_id)
        );
        CREATE TABLE IF NOT EXISTS senler_imports (
            id TEXT PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES senler_channels(id), user_id INTEGER NOT NULL,
            rows_json TEXT NOT NULL, summary_json TEXT NOT NULL, created_at INTEGER NOT NULL, applied_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS senler_campaigns (
            id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL, body_json TEXT NOT NULL, audience_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft', scheduled_at INTEGER, created_at INTEGER NOT NULL,
            started_at INTEGER, finished_at INTEGER, created_by INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS senler_bots (
            id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL, channel_id INTEGER NOT NULL REFERENCES senler_channels(id),
            trigger_type TEXT NOT NULL, keywords TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 10,
            draft_json TEXT NOT NULL, published_json TEXT, published_trigger TEXT, published_keywords TEXT,
            version INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'draft', updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS senler_runs (
            id INTEGER PRIMARY KEY, bot_id INTEGER NOT NULL REFERENCES senler_bots(id),
            subscriber_id INTEGER NOT NULL REFERENCES senler_subscribers(id), definition_json TEXT NOT NULL,
            node_id TEXT NOT NULL, nonce TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
            due_at INTEGER NOT NULL, created_at INTEGER NOT NULL, error TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS senler_run_due ON senler_runs(status,due_at);
        CREATE TABLE IF NOT EXISTS senler_outbox (
            id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES senler_channels(id),
            subscriber_id INTEGER NOT NULL REFERENCES senler_subscribers(id), kind TEXT NOT NULL,
            campaign_id INTEGER REFERENCES senler_campaigns(id), run_id INTEGER REFERENCES senler_runs(id), node_id TEXT,
            body_json TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending',
            due_at INTEGER NOT NULL, created_at INTEGER NOT NULL, claimed_at INTEGER, sent_at INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0, external_id TEXT, error TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS senler_outbox_due ON senler_outbox(status,due_at);
        CREATE INDEX IF NOT EXISTS senler_outbox_campaign ON senler_outbox(campaign_id,status);
        CREATE INDEX IF NOT EXISTS senler_outbox_campaign_channel ON senler_outbox(campaign_id,channel_id,status);
        CREATE TABLE IF NOT EXISTS senler_messages (
            id INTEGER PRIMARY KEY, subscriber_id INTEGER NOT NULL REFERENCES senler_subscribers(id),
            direction TEXT NOT NULL, text TEXT NOT NULL, asset_id INTEGER REFERENCES senler_assets(id),
            outbox_id INTEGER UNIQUE REFERENCES senler_outbox(id), created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS senler_message_subscriber ON senler_messages(subscriber_id,id);
        CREATE TABLE IF NOT EXISTS senler_events (
            id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES senler_channels(id),
            event_key TEXT NOT NULL, body_json TEXT NOT NULL, created_at INTEGER NOT NULL, processed_at INTEGER,
            UNIQUE(channel_id,event_key)
        );
        CREATE INDEX IF NOT EXISTS senler_pending_events ON senler_events(channel_id) WHERE processed_at IS NULL;
        CREATE TABLE IF NOT EXISTS senler_telegram_polling (
            channel_id INTEGER PRIMARY KEY REFERENCES senler_channels(id),
            next_offset INTEGER NOT NULL DEFAULT 0,
            polled_at INTEGER, received_at INTEGER,
            last_error TEXT NOT NULL DEFAULT '', retry_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS senler_audit (
            id INTEGER PRIMARY KEY, action TEXT NOT NULL, detail TEXT NOT NULL, user_id INTEGER, created_at INTEGER NOT NULL
        );
    ''')
    # Serialize upgrades when several gunicorn workers start together.
    conn.execute('BEGIN IMMEDIATE')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(senler_channels)')}
    if 'vk_retry_at' not in columns:
        conn.execute('ALTER TABLE senler_channels ADD COLUMN vk_retry_at INTEGER NOT NULL DEFAULT 0')
    if 'vk_slow_until' not in columns:
        conn.execute('ALTER TABLE senler_channels ADD COLUMN vk_slow_until INTEGER NOT NULL DEFAULT 0')
    if 'unsubscribe_label' not in columns:
        conn.execute("ALTER TABLE senler_channels ADD COLUMN unsubscribe_label TEXT NOT NULL DEFAULT 'Отписаться'")
    if 'unsubscribe_enabled' not in columns:
        conn.execute('ALTER TABLE senler_channels ADD COLUMN unsubscribe_enabled INTEGER NOT NULL DEFAULT 1')
    outbox_columns = {row[1] for row in conn.execute('PRAGMA table_info(senler_outbox)')}
    if 'read_at' not in outbox_columns:
        conn.execute('ALTER TABLE senler_outbox ADD COLUMN read_at INTEGER')
    subscriber_columns = {row[1] for row in conn.execute('PRAGMA table_info(senler_subscribers)')}
    if 'reads_checked_at' not in subscriber_columns:
        conn.execute('ALTER TABLE senler_subscribers ADD COLUMN reads_checked_at INTEGER')
    if 'greeting_text' not in columns:
        conn.execute("ALTER TABLE senler_channels ADD COLUMN greeting_text TEXT NOT NULL DEFAULT '{}'".format(
            DEFAULT_GREETING_TEXT.replace("'", "''")))
    if 'greeting_trigger' not in columns:
        conn.execute("ALTER TABLE senler_channels ADD COLUMN greeting_trigger TEXT NOT NULL DEFAULT 'on_message' "
                     "CHECK(greeting_trigger IN ('on_message','off'))")
        # VK mixes bot traffic with regular community messages (support questions, complaints);
        # unlike Telegram/MAX, replying to every message there would be an unwanted auto-upsell.
        conn.execute("UPDATE senler_channels SET greeting_trigger='off' WHERE kind='vk'")
    if 'stop_text' not in columns:
        conn.execute("ALTER TABLE senler_channels ADD COLUMN stop_text TEXT NOT NULL DEFAULT '{}'".format(
            DEFAULT_STOP_TEXT.replace("'", "''")))
    if 'default_button_enabled' not in columns:
        conn.execute('ALTER TABLE senler_channels ADD COLUMN default_button_enabled INTEGER NOT NULL DEFAULT 0')
        conn.execute("ALTER TABLE senler_channels ADD COLUMN default_button_label TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE senler_channels ADD COLUMN default_button_url TEXT NOT NULL DEFAULT ''")
    if 'default_button_action' not in columns:
        # Existing buttons are links; 'menu' instead makes the press show the bot's menu in the chat.
        conn.execute("ALTER TABLE senler_channels ADD COLUMN default_button_action TEXT NOT NULL DEFAULT 'url' "
                     "CHECK(default_button_action IN ('url','menu'))")
    bot_columns = {row[1] for row in conn.execute('PRAGMA table_info(senler_bots)')}
    if 'template_key' not in bot_columns:
        conn.execute("ALTER TABLE senler_bots ADD COLUMN template_key TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS senler_bot_template ON senler_bots(channel_id,template_key) WHERE template_key != ''")
    seed_default_menus(conn)


def seed_default_menus(conn, channel_id=None):
    """Install once per channel and upgrade the untouched legacy order step."""
    conn.execute('''INSERT INTO senler_bots
        (owner_id,name,channel_id,trigger_type,priority,draft_json,updated_at,template_key)
        SELECT c.owner_id,?,c.id,'subscribe',10,?,?,? FROM senler_channels c
        WHERE NOT EXISTS (SELECT 1 FROM senler_bots b WHERE b.channel_id=c.id AND b.template_key=?)'''
        + (' AND c.id=?' if channel_id is not None else ''),
        ['Меню доставки', dumps(delivery_menu_definition()), now(), DELIVERY_MENU_KEY, DELIVERY_MENU_KEY]
        + ([channel_id] if channel_id is not None else []))
    rows = conn.execute('''SELECT id,draft_json,published_json FROM senler_bots
        WHERE template_key=?''' + (' AND channel_id=?' if channel_id is not None else ''),
        [DELIVERY_MENU_KEY] + ([channel_id] if channel_id is not None else [])).fetchall()
    for row in rows:
        draft = json.loads(row['draft_json'])
        published = json.loads(row['published_json']) if row['published_json'] else None
        draft_changed = upgrade_delivery_order(draft)
        published_changed = upgrade_delivery_order(published) if published else False
        if draft_changed or published_changed:
            conn.execute('''UPDATE senler_bots SET draft_json=?,published_json=?,
                version=version+?,updated_at=? WHERE id=?''',
                (dumps(draft), dumps(published) if published else None,
                 int(published_changed), now(), row['id']))


def integer(value, label='Значение', minimum=1, maximum=2147483647):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(label + ': укажите целое число.')
    if not minimum <= parsed <= maximum:
        raise ValueError('{}: допустимо от {} до {}.'.format(label, minimum, maximum))
    return parsed


def validate_body(body, allow_goto=False):
    if not isinstance(body, dict):
        raise ValueError('Сообщение не заполнено.')
    text = str(body.get('text', '')).strip()
    asset_id = integer(body['asset_id']) if body.get('asset_id') else None
    # Telegram photo captions are the shared lower limit. Room for personalization.
    limit = 900 if asset_id else 3500
    if not text or len(text) > limit:
        raise ValueError('Текст сообщения должен содержать от 1 до {} символов.'.format(limit))
    if len(text.replace('{имя}', 'x' * 40).replace('{name}', 'x' * 40)) > (1024 if asset_id else 4000):
        raise ValueError('Слишком много подстановок имени. Сократите сообщение.')
    raw_buttons = body.get('buttons', [])
    if not isinstance(raw_buttons, list) or len(raw_buttons) > 5:
        raise ValueError('В сообщении можно добавить до пяти кнопок.')
    buttons = []
    for raw in raw_buttons:
        label = str(raw.get('label', '')).strip()
        action, value = raw.get('action', 'url'), str(raw.get('value', '')).strip()
        if not label or len(label) > 40:
            raise ValueError('Подпись кнопки: от 1 до 40 символов.')
        button = {'label': label, 'action': action, 'value': value}
        if action == 'url':
            parsed = urlparse(value)
            if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError('В кнопке нужна полная ссылка https://…')
        elif action != 'goto' or not allow_goto or not re.fullmatch(r'[a-zA-Z0-9_-]{1,24}', value):
            raise ValueError('Выберите действие кнопки.')
        else:
            # Colour is VK-only (VK is the only one of the three whose keyboard buttons support
            # it); Telegram/MAX ignore it. Open-link buttons stay uncoloured on VK too.
            color = raw.get('color', 'secondary')
            if color not in BUTTON_COLORS:
                raise ValueError('Недопустимый цвет кнопки.')
            button['color'] = color
        buttons.append(button)
    return {'text': text, 'asset_id': asset_id, 'buttons': buttons}


def validate_definition(raw, conn, owner_id=None):
    if not isinstance(raw, dict) or not isinstance(raw.get('nodes'), list) or not 1 <= len(raw['nodes']) <= 40:
        raise ValueError('Добавьте от 1 до 40 шагов сценария.')
    nodes, ids, edges, automatic = [], set(), {}, {}
    for raw_node in raw['nodes']:
        node_id = str(raw_node.get('id', ''))
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,24}', node_id) or node_id in ids:
            raise ValueError('У шагов должны быть разные идентификаторы.')
        ids.add(node_id)
        kind = raw_node.get('type')
        node = {'id': node_id, 'type': kind, 'title': str(raw_node.get('title', ''))[:80], 'next': str(raw_node.get('next') or '')}
        links, auto_links = [], []
        if kind == 'message':
            node.update(validate_body(raw_node, allow_goto=True))
            if node['asset_id'] and not conn.execute('SELECT 1 FROM senler_assets WHERE id=?' + (' AND owner_id=?' if owner_id is not None else ''),
                    (node['asset_id'], owner_id) if owner_id is not None else (node['asset_id'],)).fetchone():
                raise ValueError('Картинка шага не найдена. Загрузите её заново.')
            links = [b['value'] for b in node['buttons'] if b['action'] == 'goto']
            if links and node['next']:
                raise ValueError('В шаге с кнопками перехода продолжение выбирает подписчик. Уберите автоматический переход.')
        elif kind == 'delay':
            node['minutes'] = integer(raw_node.get('minutes'), 'Задержка в минутах', maximum=43200)
        elif kind in ('condition', 'group'):
            node['group_id'] = integer(raw_node.get('group_id'), 'Группа подписчиков')
            if not conn.execute('SELECT 1 FROM senler_groups WHERE id=?' + (' AND owner_id=?' if owner_id is not None else ''),
                    (node['group_id'], owner_id) if owner_id is not None else (node['group_id'],)).fetchone():
                raise ValueError('Выбранная группа подписчиков не существует.')
            if kind == 'condition':
                node.update(yes=str(raw_node.get('yes') or ''), no=str(raw_node.get('no') or ''), next='')
                auto_links.extend([node['yes'], node['no']])
            else:
                node['mode'] = 'remove' if raw_node.get('mode') == 'remove' else 'add'
        elif kind != 'handoff':
            raise ValueError('Неизвестный тип шага.')
        if node['next']:
            auto_links.append(node['next'])
        edges[node_id] = [link for link in links + auto_links if link]
        automatic[node_id] = [link for link in auto_links if link] if kind != 'handoff' else []
        nodes.append(node)
    if not any(n['type'] == 'message' for n in nodes):
        raise ValueError('В сценарии нужен хотя бы один шаг с сообщением.')
    if any(target not in ids for links in edges.values() for target in links):
        raise ValueError('Один из переходов ведёт к удалённому шагу.')
    entry = str(raw.get('entry') or nodes[0]['id'])
    if entry not in ids:
        raise ValueError('Выберите начальный шаг.')
    def visit(key, stack, done):
        if key in stack:
            raise ValueError('В сценарии получился автоматический цикл. Замкнуть меню можно кнопкой, которую нажимает подписчик.')
        if key in done:
            return
        for target in automatic[key]:
            visit(target, stack | {key}, done)
        done.add(key)
    done = set()
    for key in ids:
        visit(key, set(), done)
    reachable, queue = set(), [entry]
    while queue:
        key = queue.pop()
        if key not in reachable:
            reachable.add(key)
            queue.extend(edges[key])
    if reachable != ids:
        raise ValueError('Есть шаги, до которых нельзя дойти. Добавьте к ним переход или удалите их.')
    return {'entry': entry, 'nodes': nodes}


def parse_import(raw):
    if not raw or len(raw) > 4 * 1024 * 1024:
        raise ValueError('Загрузите TXT или CSV размером до 4 МБ.')
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('cp1251')
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError('Файл пуст.')
    delimiter = ';' if lines[0].count(';') >= lines[0].count(',') else ','
    if '\t' in lines[0]:
        delimiter = '\t'
    table = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    normalize = lambda x: re.sub(r'[^a-zа-я0-9]', '', str(x).lower())
    headers = [normalize(h) for h in table[0]]
    aliases = ['vkuserid', 'userid', 'id', 'externaluserid', 'tguserid', 'maxuserid', 'vkid', 'идентификатор', 'идпользователя']
    has_header = any(h in aliases for h in headers)
    index = next((headers.index(a) for a in aliases if a in headers), 0)
    def field(row, names):
        for name in names:
            if name in headers and headers.index(name) < len(row):
                return row[headers.index(name)].strip()
        return ''
    result, seen, invalid, duplicate, excluded = [], set(), 0, 0, 0
    for row in table[1:] if has_header else table:
        if not row or not any(row):
            continue
        user_id = row[index].strip() if index < len(row) else ''
        user_id = re.sub(r'^https?://(?:www\.)?(?:vk\.com|vk\.ru)/id', '', user_id).strip().rstrip('/')
        if not re.fullmatch(r'[1-9][0-9]{0,18}', user_id):
            invalid += 1
            continue
        if user_id in seen:
            duplicate += 1
            continue
        seen.add(user_id)
        status = field(row, ['status', 'leadstatus', 'статус']).lower() if has_header else ''
        ignore = field(row, ['ignore', 'blacklist', 'черныйсписок']).lower() if has_header else ''
        is_excluded = status in ('2', 'inactive', 'unsubscribed', 'blocked', 'неактивный', 'отписан', 'отписался') or ignore in ('1', 'true', 'да')
        if is_excluded:
            excluded += 1
        name = (field(row, ['name', 'имя', 'фио']) or ' '.join(filter(None, [field(row, ['firstname']), field(row, ['lastname'])]))) if has_header else ''
        result.append({'external_user_id': user_id, 'name': name[:160], 'excluded': is_excluded})
        if len(result) > 50000:
            raise ValueError('За один импорт можно загрузить до 50 000 подписчиков.')
    return result, {'valid': len(result) - excluded, 'invalid': invalid, 'duplicates': duplicate, 'excluded': excluded}


class _DeferCampaign(Exception):
    """A claimed VK job is no longer eligible. No messages.send was issued."""


class SenlerService:
    VK_WORKERS = 4
    VK_REQUESTS_PER_SECOND = 16
    READ_POLL_PEERS = 1000

    def __init__(self, get_db, database_path, api_factory=BotAPI):
        self.get_db, self.database_path, self.api_factory = get_db, database_path, api_factory
        self._send_sessions = threading.local()
        self._vk_lock = threading.Lock()
        self._vk_next_request = 0.0
        self._asset_lock = threading.Lock()

    @contextmanager
    def db(self):
        conn = self.get_db()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def cipher(self):
        key = os.environ.get('SENLER_ENCRYPTION_KEY')
        if not key:
            path = Path(os.environ.get('SENLER_KEY_PATH') or (str(self.database_path) + '.senler-key'))
            if not path.exists():
                with self.db() as conn:
                    if conn.execute('SELECT 1 FROM senler_channels LIMIT 1').fetchone():
                        raise ValueError('Не найден ключ шифрования каналов. Восстановите файл ключа из резервной копии.')
                try:
                    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, 'wb') as handle:
                        handle.write(Fernet.generate_key())
                except FileExistsError:
                    pass
            key = path.read_bytes().strip()
        try:
            return Fernet(key)
        except (ValueError, TypeError):
            raise ValueError('Ключ шифрования каналов повреждён.')

    def api(self, channel, requester=None, reuse_connection=False):
        try:
            token = self.cipher().decrypt(channel['token'].encode()).decode()
        except InvalidToken:
            raise ValueError('Не удалось прочитать ключ канала. Проверьте ключ шифрования CRM.')
        if requester is None and reuse_connection and channel['kind'] in ('telegram', 'vk'):
            # Pool per sending thread, independent of the long-poll connection.
            if not hasattr(self._send_sessions, channel['kind']):
                setattr(self._send_sessions, channel['kind'], requests.Session())
            requester = getattr(self._send_sessions, channel['kind']).request
        if requester is not None:
            return self.api_factory(channel, token, requester=requester)
        return self.api_factory(channel, token)

    def audit(self, conn, action, detail, user_id=None):
        conn.execute('INSERT INTO senler_audit(action,detail,user_id,created_at) VALUES (?,?,?,?)', (action, detail, user_id, now()))

    def audience(self, conn, spec, owner_id):
        channels = spec.get('channels', [])
        groups = spec.get('groups', [])
        if not isinstance(channels, list) or not channels or len(channels) > 50:
            raise ValueError('Выберите хотя бы один канал.')
        channels = list(dict.fromkeys(integer(c, 'Канал') for c in channels))
        groups = list(dict.fromkeys(integer(g, 'Группа') for g in groups))
        if len(groups) > 100:
            raise ValueError('Выбрано слишком много групп.')
        placeholders = ','.join('?' for _ in channels)
        found = conn.execute('SELECT id FROM senler_channels WHERE owner_id=? AND id IN (' + placeholders + ')', [owner_id] + channels).fetchall()
        if len(found) != len(channels):
            raise ValueError('Один из каналов не найден.')
        if groups:
            found_groups = conn.execute('SELECT id FROM senler_groups WHERE owner_id=? AND id IN (' + ','.join('?' for _ in groups) + ')', [owner_id] + groups).fetchall()
            if len(found_groups) != len(groups):
                raise ValueError('Одна из групп не найдена.')
        params = list(channels)
        query = "SELECT s.* FROM senler_subscribers s WHERE s.status='active' AND s.channel_id IN (" + placeholders + ')'
        if groups:
            query += ' AND EXISTS(SELECT 1 FROM senler_group_members m WHERE m.subscriber_id=s.id AND m.group_id IN (' + ','.join('?' for _ in groups) + '))'
            params.extend(groups)
        return conn.execute(query + ' ORDER BY s.id', params).fetchall()

    def queue(self, conn, sub, body, key, kind='bot', campaign_id=None, run_id=None, node_id=None, due_at=None):
        first_name = (sub['name'].split() or ['друг'])[0][:40]
        text = body['text'].replace('{имя}', first_name).replace('{name}', first_name)
        rendered = dict(body, text=text)
        channel = conn.execute('''SELECT unsubscribe_label,unsubscribe_enabled,
                                default_button_enabled,default_button_label,default_button_url,default_button_action
                                FROM senler_channels WHERE id=?''', (sub['channel_id'],)).fetchone()
        rendered['buttons'] = []
        for button in body.get('buttons', []):
            if button.get('action') == 'callback' and button.get('value') == 'unsubscribe':
                if channel['unsubscribe_enabled']:
                    rendered['buttons'].append(dict(button, label=channel['unsubscribe_label']))
            elif button.get('action') == 'callback' and button.get('value') == 'default-button':
                if channel['default_button_enabled']:
                    # 'default': True survives into the rendered/queued body so a campaign's
                    # detail page can later tell this button apart from one the owner added by
                    # hand, even though its action/value no longer look like the placeholder.
                    if channel['default_button_action'] == 'menu':
                        rendered['buttons'].append({'label': channel['default_button_label'], 'action': 'callback', 'value': 'menu', 'default': True})
                    else:
                        rendered['buttons'].append({'label': channel['default_button_label'], 'action': 'url', 'value': channel['default_button_url'], 'default': True})
            else:
                rendered['buttons'].append(dict(button))
        created = now()
        conn.execute('''INSERT OR IGNORE INTO senler_outbox
            (channel_id,subscriber_id,kind,campaign_id,run_id,node_id,body_json,dedupe_key,due_at,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)''', (sub['channel_id'], sub['id'], kind, campaign_id, run_id, node_id, dumps(rendered), key, due_at or created, created))
        return conn.execute('SELECT id FROM senler_outbox WHERE dedupe_key=?', (key,)).fetchone()['id']

    def stop_subscriber(self, conn, sub_id, status='unsubscribed'):
        conn.execute('UPDATE senler_subscribers SET status=?,bot_paused=0 WHERE id=?', (status, sub_id))
        conn.execute("UPDATE senler_outbox SET status='cancelled',error='Подписка отменена' WHERE subscriber_id=? AND status='pending'", (sub_id,))
        conn.execute("UPDATE senler_runs SET status='cancelled' WHERE subscriber_id=? AND status IN ('running','waiting_send','waiting_reply','paused')", (sub_id,))
        self.audit(conn, 'unsubscribe', 'Подписчик №{}'.format(sub_id))

    def _start_bot(self, conn, sub, trigger, text=''):
        if sub['bot_paused'] or sub['status'] != 'active':
            return
        bots = conn.execute("SELECT * FROM senler_bots WHERE channel_id=? AND status='active' ORDER BY priority,id", (sub['channel_id'],)).fetchall()
        matching = None
        for bot in bots:
            kind = bot['published_trigger']
            keywords = [x.strip().casefold() for x in bot['published_keywords'].split(',') if x.strip()]
            if (trigger == 'subscribe' and kind == 'subscribe') or (trigger == 'message' and (kind == 'any' or (kind == 'keyword' and text.casefold().strip() in keywords))):
                matching = bot
                break
        if not matching:
            return
        conn.execute("UPDATE senler_outbox SET status='cancelled' WHERE subscriber_id=? AND run_id IS NOT NULL AND status='pending'", (sub['id'],))
        conn.execute("UPDATE senler_runs SET status='cancelled' WHERE subscriber_id=? AND status IN ('running','waiting_send','waiting_reply')", (sub['id'],))
        definition = json.loads(matching['published_json'])
        conn.execute('''INSERT INTO senler_runs(bot_id,subscriber_id,definition_json,node_id,nonce,due_at,created_at)
                        VALUES (?,?,?,?,?,?,?)''', (matching['id'], sub['id'], matching['published_json'], definition['entry'], secrets.token_hex(4), now(), now()))

    def _handle_event(self, conn, event_row):
        event = json.loads(event_row['body_json'])
        user_id, channel_id = event['user_id'], event_row['channel_id']
        channel = conn.execute('SELECT * FROM senler_channels WHERE id=?', (channel_id,)).fetchone()
        conn.execute('''INSERT OR IGNORE INTO senler_subscribers(channel_id,external_user_id,name,username,source,created_at)
                        VALUES (?,?,?,?,?,?)''', (channel_id, user_id, event['name'][:160], event['username'][:100], 'bot', now()))
        sub = conn.execute('SELECT * FROM senler_subscribers WHERE channel_id=? AND external_user_id=?', (channel_id, user_id)).fetchone()
        conn.execute('''UPDATE senler_subscribers SET last_seen=?,name=CASE WHEN ?!='' THEN ? ELSE name END,
                        username=CASE WHEN ?!='' THEN ? ELSE username END WHERE id=?''',
                     (now(), event['name'][:160], event['name'][:160], event['username'][:100], event['username'][:100], sub['id']))
        text = str(event.get('text') or '').strip()[:10000]
        command = text.casefold().split(' ', 1)[0] if text else ''
        callback = str(event.get('callback') or '')
        if text:
            conn.execute("INSERT INTO senler_messages(subscriber_id,direction,text,created_at) VALUES (?,'in',?,?)", (sub['id'], text, now()))
            conn.execute('UPDATE senler_subscribers SET unread=unread+1 WHERE id=?', (sub['id'],))
        if event['type'] == 'blocked' or command in STOP_WORDS or callback == 'unsubscribe':
            status = 'blocked' if event['type'] == 'blocked' else 'unsubscribed'
            # Already-unsubscribed/blocked stays silent on a repeat "стоп": no re-sending the
            # farewell, and a blocked subscriber can't receive a message anyway.
            changed = sub['status'] not in ('unsubscribed', 'blocked')
            self.stop_subscriber(conn, sub['id'], status)
            if changed and status == 'unsubscribed':
                self.queue(conn, sub, {'text': channel['stop_text'],
                           'buttons': [{'label': 'Подписаться', 'action': 'callback', 'value': 'subscribe'}]},
                           'stopmsg:' + str(event_row['id']), kind='notice')
            return
        if callback == 'subscribe' or command in {'подписаться', 'subscribe'}:
            changed = sub['status'] != 'active'
            conn.execute("UPDATE senler_subscribers SET status='active',consent_at=?,source='button' WHERE id=?", (now(), sub['id']))
            self.audit(conn, 'subscribe', 'Подписчик №{} подтвердил подписку'.format(sub['id']))
            sub = conn.execute('SELECT * FROM senler_subscribers WHERE id=?', (sub['id'],)).fetchone()
            if changed:
                self._start_bot(conn, sub, 'subscribe')
            self.queue(conn, sub, {'text': 'Вы подписались. Чтобы отменить рассылку, отправьте «Стоп» или /stop.',
                       'buttons': [{'label': 'Отписаться', 'action': 'callback', 'value': 'unsubscribe'}]}, 'consent:' + str(event_row['id']), kind='notice')
            return
        if sub['status'] != 'active':
            if channel['greeting_trigger'] != 'off' and event['type'] != 'allow' and (text or event['type'] == 'start'):
                self.queue(conn, sub, {'text': channel['greeting_text'],
                           'buttons': [{'label': 'Подписаться', 'action': 'callback', 'value': 'subscribe'}]},
                           'optin:' + str(event_row['id']), kind='consent')
            return
        if callback == 'menu':
            # The channel's default mailing button in "show the bot's menu" mode: restart the
            # scenario a subscriber gets right after subscribing (the delivery menu, by default).
            # The press is put in the thread for context but not counted as unread: this button is
            # under every mailing, and the bot answers it completely without an operator.
            conn.execute("INSERT INTO senler_messages(subscriber_id,direction,text,created_at) VALUES (?,'in',?,?)",
                         (sub['id'], 'Кнопка: ' + (channel['default_button_label'] or 'Меню'), now()))
            self._start_bot(conn, sub, 'subscribe')
            return
        if callback.startswith('sb:'):
            parts = callback.split(':')
            if len(parts) != 4 or not parts[1].isdigit():
                return
            # By owner's choice: any of the subscriber's own bot messages stays clickable, not
            # only the latest one (people naturally scroll back up in Telegram and tap an older
            # menu). The run just must not have moved past automation (handed off/finished/replaced
            # by a fresh run from re-subscribing). The button is only honoured if the origin node
            # it claims to come from really offered that exact target in the frozen scenario
            # snapshot, so a forged/edited callback can't jump the conversation anywhere else.
            run = conn.execute("SELECT * FROM senler_runs WHERE id=? AND subscriber_id=? AND status NOT IN ('paused','completed','cancelled')", (parts[1], sub['id'])).fetchone()
            if not run or sub['bot_paused']:
                return
            origin_id, target = parts[2], parts[3]
            origin = next((n for n in json.loads(run['definition_json'])['nodes'] if n['id'] == origin_id), None)
            if not origin or target not in [b['value'] for b in origin.get('buttons', []) if b['action'] == 'goto']:
                return
            conn.execute("UPDATE senler_runs SET node_id=?,status='running',due_at=?,nonce=? WHERE id=?", (target, now(), secrets.token_hex(4), run['id']))
            label = next(b['label'] for b in origin['buttons'] if b['value'] == target)
            text = 'Кнопка: ' + label
            conn.execute("INSERT INTO senler_messages(subscriber_id,direction,text,created_at) VALUES (?,'in',?,?)", (sub['id'], text, now()))
            conn.execute('UPDATE senler_subscribers SET unread=unread+1 WHERE id=?', (sub['id'],))
        if text:
            if not callback:
                self._start_bot(conn, sub, 'subscribe' if command in START_WORDS else 'message', text)
        elif event['type'] == 'start':
            self._start_bot(conn, sub, 'subscribe')

    def _advance_run(self, conn, run, next_node, due_at=None):
        # nonce is no longer a security token (see the 'sb:' handler) — it only keeps the outbox
        # dedupe_key unique if the same node is ever visited more than once in one conversation.
        conn.execute('UPDATE senler_runs SET node_id=?,status=?,due_at=?,nonce=? WHERE id=?',
                     (next_node or '', 'running' if next_node else 'completed', due_at or now(), secrets.token_hex(4), run['id']))

    def _step(self, conn, run):
        sub = conn.execute('SELECT * FROM senler_subscribers WHERE id=?', (run['subscriber_id'],)).fetchone()
        if sub['status'] != 'active':
            conn.execute("UPDATE senler_runs SET status='cancelled' WHERE id=?", (run['id'],))
            return
        if sub['bot_paused']:
            return
        node = next((n for n in json.loads(run['definition_json'])['nodes'] if n['id'] == run['node_id']), None)
        if not node:
            self._advance_run(conn, run, '')
            return
        kind = node['type']
        if kind == 'message':
            buttons = [dict(b, action='callback', value='sb:{}:{}:{}'.format(run['id'], node['id'], b['value'])) if b['action'] == 'goto' else b for b in node['buttons']]
            buttons.append({'label': 'Отписаться', 'action': 'callback', 'value': 'unsubscribe'})
            self.queue(conn, sub, dict(node, buttons=buttons), 'run:{}:{}:{}'.format(run['id'], node['id'], run['nonce']), run_id=run['id'], node_id=node['id'])
            conn.execute("UPDATE senler_runs SET status='waiting_send' WHERE id=?", (run['id'],))
        elif kind == 'delay':
            self._advance_run(conn, run, node['next'], now() + node['minutes'] * 60)
        elif kind == 'condition':
            member = conn.execute('SELECT 1 FROM senler_group_members WHERE group_id=? AND subscriber_id=?', (node['group_id'], sub['id'])).fetchone()
            self._advance_run(conn, run, node['yes'] if member else node['no'])
        elif kind == 'group':
            if node['mode'] == 'add':
                conn.execute('INSERT OR IGNORE INTO senler_group_members VALUES (?,?)', (node['group_id'], sub['id']))
            else:
                conn.execute('DELETE FROM senler_group_members WHERE group_id=? AND subscriber_id=?', (node['group_id'], sub['id']))
            self._advance_run(conn, run, node['next'])
        elif kind == 'handoff':
            conn.execute("UPDATE senler_runs SET status='paused',node_id=?,nonce=? WHERE id=?", (node['next'], secrets.token_hex(4), run['id']))
            conn.execute('UPDATE senler_subscribers SET bot_paused=1,unread=MAX(unread,1) WHERE id=?', (sub['id'],))

    def _before_vk_request(self, job, channel):
        # One budget for all sending threads. Never hold a DB transaction while
        # waiting for a slot, or the pacing lock while waiting for the network.
        with self._vk_lock:
            remaining = self._vk_next_request - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            with self.db() as conn:
                ready = conn.execute("""SELECT 1 FROM senler_campaigns p
                    JOIN senler_channels c ON c.id=? JOIN senler_subscribers s ON s.id=?
                    WHERE p.id=? AND p.status='running' AND c.status='connected'
                    AND c.vk_retry_at<=? AND s.status='active'
                    AND NOT EXISTS (SELECT 1 FROM senler_events WHERE channel_id=c.id AND processed_at IS NULL)""",
                    (channel['id'], job['subscriber_id'], job['campaign_id'], now())).fetchone()
            if not ready:
                raise _DeferCampaign
            interval = (2 if channel['vk_slow_until'] > now() else 1) / self.VK_REQUESTS_PER_SECOND
            self._vk_next_request = time.monotonic() + interval

    def _delivery_asset(self, api, channel, asset_id, user_id):
        if not asset_id:
            return None
        # Concurrent recipients share the same upload. On a cache hit skip the
        # image BLOB altogether. The DB connection is closed before uploading.
        with self._asset_lock:
            with self.db() as conn:
                cached = conn.execute('SELECT payload_json FROM senler_asset_channels WHERE asset_id=? AND channel_id=?',
                                      (asset_id, channel['id'])).fetchone()
                if cached:
                    return {'id': asset_id, 'remote_payload': json.loads(cached['payload_json'])}
                row = conn.execute('SELECT * FROM senler_assets WHERE id=?', (asset_id,)).fetchone()
                asset = dict(row) if row else None
            if asset and channel['kind'] in ('vk', 'max'):
                asset['remote_payload'] = api.upload_asset(asset, user_id)
                with self.db() as conn:
                    conn.execute('INSERT OR REPLACE INTO senler_asset_channels VALUES (?,?,?)',
                                 (asset_id, channel['id'], dumps(asset['remote_payload'])))
            return asset

    def _delivery(self, job):
        with self.db() as conn:
            channel = dict(conn.execute('SELECT * FROM senler_channels WHERE id=?', (job['channel_id'],)).fetchone())
            sub = conn.execute('SELECT * FROM senler_subscribers WHERE id=?', (job['subscriber_id'],)).fetchone()
            if channel['status'] != 'connected':
                conn.execute("UPDATE senler_outbox SET status='pending',due_at=? WHERE id=?", (now() + 30, job['id']))
                return
            allowed = sub['status'] == 'active' or job['kind'] in ('consent', 'notice')
            if not allowed or (sub['bot_paused'] and job['kind'] == 'bot'):
                conn.execute("UPDATE senler_outbox SET status=? WHERE id=?", ('pending' if sub['bot_paused'] and sub['status'] == 'active' else 'cancelled', job['id']))
                if sub['bot_paused']:
                    conn.execute('UPDATE senler_outbox SET due_at=? WHERE id=?', (now() + 30, job['id']))
                return
            body = json.loads(job['body_json'])
        state, external_id, error, delay, blocked = 'sent', '', '', 0, False
        vk_campaign = channel['kind'] == 'vk' and job['kind'] == 'campaign'
        throttled = 0
        try:
            api = self.api(channel, reuse_connection=True)
            if vk_campaign:
                api.before_vk_request = lambda: self._before_vk_request(job, channel)
            asset = self._delivery_asset(api, channel, body.get('asset_id'), sub['external_user_id'])
            external_id = api.send(sub['external_user_id'], body, job['id'], asset=asset)
        except _DeferCampaign:
            state = 'pending'
        except DeliveryError as exc:
            if channel['kind'] == 'vk' and exc.api_code in (6, 9, 29, 429):
                throttled = now() + exc.retry_after + 1  # now() rounds down to whole seconds
            error, blocked = str(exc), exc.blocked
            if exc.uncertain:
                # VK random_id is durable and idempotent. Telegram and MAX offer no
                # equivalent: do not blindly repeat an ambiguously successful send.
                state, delay = ('pending', 30) if channel['kind'] == 'vk' and job['attempts'] < 5 else ('unknown', 0)
            elif exc.retry_after and job['attempts'] < 10:
                state, delay = 'pending', exc.retry_after
            else:
                state = 'error'
        except (ValueError, KeyError, TypeError):
            state, error = 'unknown', 'Не удалось подтвердить результат. Проверьте канал и диалог перед повторной отправкой.'
        with self.db() as conn:
            if throttled:
                conn.execute("""UPDATE senler_channels SET vk_retry_at=MAX(vk_retry_at,?),
                    vk_slow_until=MAX(vk_slow_until,?) WHERE id=?""", (throttled, throttled + 120, channel['id']))
            due = now() + delay
            if state == 'pending' and vk_campaign:
                # Cancellation or opt-out may have happened while the row was
                # 'sending', outside the normal cancellation of pending rows.
                conn.execute("""UPDATE senler_outbox SET status=CASE
                    WHEN EXISTS(SELECT 1 FROM senler_campaigns WHERE id=campaign_id AND status='cancelled')
                      OR EXISTS(SELECT 1 FROM senler_subscribers WHERE id=subscriber_id AND status!='active')
                    THEN 'cancelled' ELSE 'pending' END,
                    due_at=MAX(?,(SELECT vk_retry_at FROM senler_channels WHERE id=channel_id)),
                    attempts=attempts-?,claimed_at=NULL,error=? WHERE id=?""",
                    (due, int(not delay), error or job['error'], job['id']))
            else:
                conn.execute('UPDATE senler_outbox SET status=?,external_id=?,error=?,due_at=?,sent_at=? WHERE id=?',
                             (state, external_id, error, due, now() if state == 'sent' else None, job['id']))
            if delay or throttled:
                conn.execute("UPDATE senler_outbox SET due_at=MAX(due_at,?) WHERE channel_id=? AND status='pending'",
                             (max(due, throttled), channel['id']))
            if blocked:
                self.stop_subscriber(conn, sub['id'], 'blocked')
            if state == 'sent':
                conn.execute("INSERT OR IGNORE INTO senler_messages(subscriber_id,direction,text,asset_id,outbox_id,created_at) VALUES (?,'out',?,?,?,?)",
                             (sub['id'], body['text'], body.get('asset_id'), job['id'], now()))
            if job['run_id'] and state in ('sent', 'error', 'unknown'):
                run = conn.execute("SELECT * FROM senler_runs WHERE id=? AND status='waiting_send'", (job['run_id'],)).fetchone()
                if run:
                    if state != 'sent':
                        conn.execute("UPDATE senler_runs SET status='error',error=? WHERE id=?", (error, run['id']))
                    else:
                        node = next(n for n in json.loads(run['definition_json'])['nodes'] if n['id'] == run['node_id'])
                        if any(b['action'] == 'goto' for b in node['buttons']):
                            conn.execute("UPDATE senler_runs SET status='waiting_reply' WHERE id=?", (run['id'],))
                        else:
                            self._advance_run(conn, run, node['next'])

    def _poll_reads(self):
        """Best-effort VK read receipts: the community token can look up, per dialog, the id of the
        last outgoing message the person has read (`out_read`). Telegram and MAX expose no such API
        for bots, so this stays VK-only. Never allowed to interrupt actual message delivery.

        A recipient who has not opened a message stays "unread" for the whole 7-day window, so
        taking simply the first N unread would ask about the same oldest people every minute and
        never reach anyone behind them (the read count for a big mailing then stalls far below the
        truth). Each round instead takes the people asked about longest ago, never-asked first, and
        stamps them as asked up front — so even a failed VK call moves the queue along."""
        with self.db() as conn:
            rows = conn.execute('''SELECT s.id,s.channel_id,s.external_user_id FROM senler_subscribers s
                JOIN senler_channels c ON c.id=s.channel_id WHERE c.kind='vk' AND c.status='connected'
                AND c.vk_retry_at<=? AND s.id IN (
                    SELECT o.subscriber_id FROM senler_outbox o WHERE o.status='sent' AND o.read_at IS NULL
                    AND o.external_id!='' AND o.sent_at>?)
                ORDER BY COALESCE(s.reads_checked_at,0),s.id LIMIT ?''', (now(), now() - 7 * 86400, self.READ_POLL_PEERS)).fetchall()
            if not rows:
                return
            conn.executemany('UPDATE senler_subscribers SET reads_checked_at=? WHERE id=?', [(now(), r['id']) for r in rows])
            peers_by_channel = {}
            for r in rows:
                peers_by_channel.setdefault(r['channel_id'], []).append(r['external_user_id'])
            channels = {cid: dict(conn.execute('SELECT * FROM senler_channels WHERE id=?', (cid,)).fetchone()) for cid in peers_by_channel}
        for channel_id, peers in peers_by_channel.items():
            try:
                api = self.api(channels[channel_id])
            except ValueError:
                continue
            for i in range(0, len(peers), 100):
                # Spread background traffic instead of bursting up to ten
                # read checks on top of the campaign requests.
                if i:
                    time.sleep(0.5)
                    with self.db() as conn:
                        if conn.execute('SELECT 1 FROM senler_channels WHERE id=? AND vk_retry_at>?',
                                        (channel_id, now())).fetchone():
                            break
                try:
                    data = api.vk('messages.getConversationsById', peer_ids=','.join(peers[i:i + 100]))
                except DeliveryError as exc:
                    if exc.retry_after:
                        break
                    continue
                except AttributeError:
                    continue
                items = (data or {}).get('items') or []
                with self.db() as conn:
                    for item in items:
                        conv = item.get('conversation', item) if isinstance(item, dict) else {}
                        peer_id = str((conv.get('peer') or {}).get('id') or '')
                        out_read = conv.get('out_read')
                        if not peer_id or not out_read:
                            continue
                        conn.execute('''UPDATE senler_outbox SET read_at=? WHERE channel_id=? AND status='sent' AND read_at IS NULL
                            AND external_id!='' AND CAST(external_id AS INTEGER)<=? AND subscriber_id IN
                            (SELECT id FROM senler_subscribers WHERE channel_id=? AND external_user_id=?)''',
                            (now(), channel_id, out_read, channel_id, peer_id))

    def _poll_avatars(self):
        """Best-effort subscriber photos (and, for VK, names) for the list. VK's message events
        never carry the sender's name (unlike Telegram/MAX), so it is filled in here from the
        same users.get call as the photo; a blank name is retried every tick regardless of the
        photo's own throttle, since it costs nothing extra to ask again. VK's photo_100 is a
        public CDN link and can be used as-is; Telegram has no such public link (it would embed
        the bot token), so the file is downloaded once and cached, served back through our own
        avatar route. MAX has no documented endpoint to fetch a user's photo outside of chat
        membership, so its subscribers stay without one — just the profile link. Photos are
        refreshed every 30 days so a changed one eventually catches up, never allowed to
        interrupt message delivery."""
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute('''SELECT s.id,s.channel_id,s.external_user_id FROM senler_subscribers s
                JOIN senler_channels c ON c.id=s.channel_id WHERE c.kind IN ('vk','telegram') AND c.status='connected'
                AND c.vk_retry_at<=?
                AND (s.name='' OR NOT EXISTS(SELECT 1 FROM senler_avatars a WHERE a.subscriber_id=s.id AND a.checked_at>?))
                ORDER BY s.id LIMIT 60''', (now(), now() - 30 * 86400)).fetchall()]
            if not rows:
                return
            channel_ids = {r['channel_id'] for r in rows}
            channels = {cid: dict(conn.execute('SELECT * FROM senler_channels WHERE id=?', (cid,)).fetchone()) for cid in channel_ids}
        by_channel = {}
        for r in rows:
            by_channel.setdefault(r['channel_id'], []).append(r)
        for channel_id, subs in by_channel.items():
            channel = channels[channel_id]
            try:
                api = self.api(channel)
            except ValueError:
                continue
            if channel['kind'] == 'vk':
                by_id = {sub['external_user_id']: sub['id'] for sub in subs}
                ids = list(by_id)
                for i in range(0, len(ids), 300):
                    chunk = ids[i:i + 300]
                    try:
                        result = api.vk('users.get', user_ids=','.join(chunk), fields='photo_100,screen_name') or []
                    except (DeliveryError, AttributeError):
                        continue
                    profiles = {str(item['id']): item for item in result if isinstance(item, dict)}
                    with self.db() as conn:
                        for uid in chunk:
                            profile = profiles.get(uid, {})
                            conn.execute('''INSERT INTO senler_avatars(subscriber_id,url,checked_at) VALUES (?,?,?)
                                ON CONFLICT(subscriber_id) DO UPDATE SET url=excluded.url,data=NULL,mime='',checked_at=excluded.checked_at''',
                                (by_id[uid], profile.get('photo_100', ''), now()))
                            name = ' '.join(filter(None, [profile.get('first_name'), profile.get('last_name')]))[:160]
                            username = (profile.get('screen_name') or '')[:100]
                            conn.execute('''UPDATE senler_subscribers SET name=CASE WHEN ?!='' THEN ? ELSE name END,
                                username=CASE WHEN ?!='' THEN ? ELSE username END WHERE id=?''',
                                (name, name, username, username, by_id[uid]))
            else:
                for sub in subs:
                    data, mime = None, ''
                    try:
                        photos = api.telegram('getUserProfilePhotos', {'user_id': int(sub['external_user_id']), 'limit': 1})
                        sizes = (photos or {}).get('photos') or []
                        if sizes:
                            info = api.telegram('getFile', {'file_id': sizes[0][0]['file_id']})
                            file_path = (info or {}).get('file_path', '')
                            if file_path:
                                data, mime = api.telegram_file(file_path)
                    except (DeliveryError, AttributeError, KeyError, IndexError, ValueError, requests.exceptions.RequestException):
                        pass
                    with self.db() as conn:
                        conn.execute('''INSERT INTO senler_avatars(subscriber_id,url,data,mime,checked_at) VALUES (?,'',?,?,?)
                            ON CONFLICT(subscriber_id) DO UPDATE SET url='',data=excluded.data,mime=excluded.mime,checked_at=excluded.checked_at''',
                            (sub['id'], data, mime, now()))

    def tick(self, seconds=18):
        deadline = time.monotonic() + seconds
        # The caller holds a process-shared flock. A claim left by a dead process
        # becomes unknown, never an automatic duplicate on non-idempotent APIs.
        with self.db() as conn:
            conn.execute("UPDATE senler_outbox SET status='unknown',error='Отправка прервалась при перезапуске. Проверьте диалог.' WHERE status='sending' AND claimed_at<?", (now() - 180,))
            conn.execute("""UPDATE senler_runs SET status='error',error='Отправка прервалась. Проверьте диалог.'
                WHERE status='waiting_send' AND EXISTS(SELECT 1 FROM senler_outbox o WHERE o.run_id=senler_runs.id AND o.status='unknown')""")
            conn.execute("UPDATE senler_campaigns SET status='running',started_at=? WHERE status='scheduled' AND scheduled_at<=?", (now(), now()))
        for _ in range(100):
            if time.monotonic() >= deadline:
                break
            with self.db() as conn:
                event = conn.execute('SELECT * FROM senler_events WHERE processed_at IS NULL ORDER BY id LIMIT 1').fetchone()
                if not event:
                    break
                self._handle_event(conn, event)
                conn.execute('UPDATE senler_events SET processed_at=? WHERE id=?', (now(), event['id']))
                channel = conn.execute('SELECT * FROM senler_channels WHERE id=?', (event['channel_id'],)).fetchone()
            if json.loads(event['body_json']).get('callback_id'):
                try:
                    self.api(channel, reuse_connection=True).acknowledge(json.loads(event['body_json']))
                except (DeliveryError, ValueError):
                    pass
        # Drain all in-flight jobs before releasing the scheduler's process lock.
        with ThreadPoolExecutor(max_workers=self.VK_WORKERS, thread_name_prefix='senler-vk') as pool:
            self._send_queue(deadline, pool)
        with self.db() as conn:
            conn.execute("""UPDATE senler_campaigns SET status='completed',finished_at=? WHERE status='running'
                AND NOT EXISTS(SELECT 1 FROM senler_outbox o WHERE o.campaign_id=senler_campaigns.id AND o.status IN ('pending','sending'))""", (now(),))
            conn.execute('DELETE FROM senler_imports WHERE created_at<?', (now() - 86400,))
            conn.execute('DELETE FROM senler_events WHERE processed_at IS NOT NULL AND created_at<?', (now() - 30 * 86400,))

    def _send_queue(self, deadline, pool):
        active = set()
        campaign_id = None
        while time.monotonic() < deadline:
            if active:
                done, active = wait(active, timeout=None if len(active) >= self.VK_WORKERS else 0,
                                    return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
                if time.monotonic() >= deadline:
                    break
            with self.db() as conn:
                # Drain incoming events, including opt-outs, before resuming sends.
                if conn.execute('SELECT 1 FROM senler_events WHERE processed_at IS NULL LIMIT 1').fetchone():
                    break
                runs = conn.execute('''SELECT r.* FROM senler_runs r JOIN senler_bots b ON b.id=r.bot_id
                    JOIN senler_subscribers s ON s.id=r.subscriber_id JOIN senler_channels c ON c.id=s.channel_id
                    WHERE r.status='running' AND r.due_at<=? AND b.status='active' AND s.bot_paused=0 AND c.status='connected'
                    ORDER BY r.id LIMIT 30''', (now(),)).fetchall()
                for run in runs:
                    self._step(conn, run)
                job = conn.execute('''SELECT o.*,c.kind AS channel_kind FROM senler_outbox o JOIN senler_channels c ON c.id=o.channel_id
                    LEFT JOIN senler_campaigns p ON p.id=o.campaign_id LEFT JOIN senler_runs r ON r.id=o.run_id
                    LEFT JOIN senler_bots b ON b.id=r.bot_id
                    WHERE o.status='pending' AND o.due_at<=? AND c.status='connected' AND c.vk_retry_at<=?
                    AND (p.id IS NULL OR p.status='running') AND (r.id IS NULL OR (b.status='active' AND r.status='waiting_send'))
                    ORDER BY CASE WHEN o.kind='campaign' THEN 1 ELSE 0 END,o.id LIMIT 1''', (now(), now())).fetchone()
                parallel = job and job['channel_kind'] == 'vk' and job['kind'] == 'campaign'
                # Keep campaigns ordered and never overlap bot/operator jobs.
                drain = bool(active) and (not parallel or job['campaign_id'] != campaign_id)
                if job and not drain:
                    claimed = conn.execute("""UPDATE senler_outbox SET status='sending',claimed_at=?,attempts=attempts+1
                        WHERE id=? AND status='pending' AND due_at<=?""", (now(), job['id'], now()))
                    if not claimed.rowcount:
                        continue
                    job = dict(job)
                    job['attempts'] += 1
            if drain:
                for future in active:
                    future.result()
                active.clear()
            elif parallel:
                campaign_id = job['campaign_id']
                active.add(pool.submit(self._delivery, job))
            elif job:
                self._delivery(job)
                time.sleep(0.2 if job['channel_kind'] == 'vk' else 0.6)
            elif not runs:
                break
        for future in active:
            future.result()
