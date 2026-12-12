from flask import Flask, render_template, request, jsonify, redirect, url_for, session, g
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timedelta
import json
import os
import uuid
import secrets
import base64
import re
import time
import threading
import shutil


# ===============================================================
#  SETTINGS YOU CAN CHANGE
# ===============================================================

# The public web address customers use to reach the POS from their own
# phone (mobile data). This is the address printed inside every table QR.
#   - Put your tunnel / domain address here, for example:
#         PUBLIC_BASE_URL = 'https://order.onekee.my'
#   - No slash at the end.
#   - Leave it as '' to use whatever address the staff device is using
#     (only works for customers on the shop Wi-Fi).
#   - After changing it: restart app.py, then press Generate QR -> New QR
#     on every table and print the new QRs.
PUBLIC_BASE_URL = 'https://4w71g7rg-5001.asse.devtunnels.ms/'

# True  = people coming in through the internet tunnel can ONLY open the
#         customer ordering page. The staff screen only works on shop Wi-Fi.
# False = the staff screen also works through the tunnel (not recommended).
STAFF_LOCAL_ONLY = True

# ===============================================================

# Lets you override the address with an environment variable too.
PUBLIC_BASE_URL = os.environ.get('PUBLIC_BASE_URL', PUBLIC_BASE_URL).strip().rstrip('/')

app = Flask(__name__)

# ===============================================================
#  ACCOUNTS (one per restaurant)
# ===============================================================
# Every restaurant signs up for its own account. Each account gets its
# own folder:   data/accounts/<account id>/
# and EVERYTHING the POS saves (menu, tables, orders, drawer, settings,
# language, QR codes, PINs, history...) lives inside that folder. A
# tablet signs into one account once and stays signed in, so it only
# ever sees and changes that restaurant's data. The printer queue is
# also kept per account, so each restaurant's tablets only print to
# their own Bluetooth printer.
DATA_DIR = 'data'
ACCOUNTS_DIR = os.path.join(DATA_DIR, 'accounts')
ACCOUNTS_FILE = os.path.join(DATA_DIR, 'accounts.json')
SECRET_KEY_FILE = os.path.join(DATA_DIR, 'secret_key.txt')

# Leave '' so any restaurant can create an account on the sign-up page.
# Put a code here (e.g. 'OKPOS-2026') to only let people you give the
# code to sign up.
SIGNUP_CODE = ''

os.makedirs(ACCOUNTS_DIR, exist_ok=True)

def _load_secret_key():
    """The secret key signs the login cookie that says which account a
    tablet belongs to, so it must be secret and must not be in the code.
    Made once at random and kept in data/secret_key.txt."""
    env_key = os.environ.get('POS_SECRET_KEY', '').strip()
    if env_key:
        return env_key
    if os.path.exists(SECRET_KEY_FILE):
        with open(SECRET_KEY_FILE, 'r', encoding='utf-8') as f:
            key = f.read().strip()
            if key:
                return key
    key = secrets.token_hex(32)
    with open(SECRET_KEY_FILE, 'w', encoding='utf-8') as f:
        f.write(key)
    return key

app.secret_key = _load_secret_key()
# A tablet stays signed into its account for a year (until someone
# signs it out from the Admin tab).
app.permanent_session_lifetime = timedelta(days=365)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True

def current_account_id():
    return getattr(g, 'account_id', None)

def account_dir(account_id):
    return os.path.join(ACCOUNTS_DIR, account_id)

def P(filename):
    """Path of one of the POS data files INSIDE the current account's
    folder. Refuses to work with no account, so data can never be read
    from or written to the wrong place by mistake."""
    account_id = current_account_id()
    if not account_id:
        raise RuntimeError('No account selected for this request')
    return os.path.join(account_dir(account_id), filename)

# Footer printed at the bottom of every receipt (customer + kitchen).
# Kept as a constant, not a setting, so it can't be removed from the admin panel.
POWERED_BY_TEXT = 'Powered by OK POS'

# Prevent any intermediary (VS Code dev tunnel, browser, corporate proxy,
# etc.) from caching API responses. Without this, a proxy sitting between
# the devices and this server can cache a GET response (e.g. an early
# "offline" answer from /api/printer-host-status) and keep serving that
# same stale answer forever, even though the real state on the server has
# long since changed.
@app.after_request
def add_no_cache_headers(response):
    if request.path.startswith('/api/') or request.path.startswith('/order/') or request.path == '/' or request.path.endswith('.html'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response

# ---------------------------------------------------------------
# KEEP THE STAFF SCREEN OFF THE PUBLIC INTERNET
# ---------------------------------------------------------------
# When the POS is put online with a tunnel (Cloudflare Tunnel, ngrok,
# VS Code dev tunnel) so customers can order on their own mobile data,
# the tunnel adds one of the headers below to every request it passes
# along. Those visitors are only allowed into the customer ordering
# pages. Staff devices on the shop Wi-Fi (192.168.x.x) don't go through
# the tunnel, so they can still use everything as normal.
TUNNEL_HEADERS = ('CF-Connecting-IP', 'X-Forwarded-For', 'X-Forwarded-Host', 'X-Real-IP')
PUBLIC_PATH_PREFIXES = ('/order/', '/api/customer/', '/static/', '/einvoice/', '/api/einvoice-request/')

@app.before_request
def block_staff_pages_from_internet():
    if not STAFF_LOCAL_ONLY:
        return None
    came_through_tunnel = any(request.headers.get(h) for h in TUNNEL_HEADERS)
    if came_through_tunnel and not request.path.startswith(PUBLIC_PATH_PREFIXES):
        return "Not found", 404
    return None

# ---------------------------------------------------------------
# PICK THE ACCOUNT FOR EVERY REQUEST
# ---------------------------------------------------------------
#   - Customer QR pages: the account comes from the QR token.
#   - Sign-in / sign-up pages and photos: no account needed.
#   - Everything else (the whole staff POS): the tablet must be signed
#     into an account. Not signed in -> sent to the sign-in page.
ACCOUNT_FREE_PREFIXES = ('/account/', '/static/', '/favicon.ico', '/apple-touch-icon', '/owner/')

@app.before_request
def select_account():
    g.account_id = None
    path = request.path

    if path.startswith('/order/') or path.startswith('/api/customer/'):
        token = (request.view_args or {}).get('token')
        g.account_id = account_for_token(token)
        acc = find_account(account_id=g.account_id) if g.account_id else None
        if acc and account_is_suspended(acc):
            # Customers just see that ordering is closed - never the reason.
            if path.startswith('/api/'):
                return jsonify({"error": "Ordering is not available right now. Please order at the counter.",
                                "suspended": True}), 403
            return render_template('suspended.html', customer=True, info={}), 403
        return None

    if path.startswith('/einvoice/') or path.startswith('/api/einvoice-request/'):
        # e-invoice request tokens start with the account id: "<account>-<random>"
        token = str((request.view_args or {}).get('token') or '')
        account_id = token.split('-', 1)[0]
        g.account_id = account_id if account_id and find_account(account_id=account_id) else None
        return None

    if path.startswith(ACCOUNT_FREE_PREFIXES):
        return None

    account_id = session.get('account_id')
    acc = find_account(account_id=account_id) if account_id else None
    if acc:
        g.account_id = account_id
        note_account_seen(account_id)
        if account_is_suspended(acc):
            info = suspension_info(acc)
            if path.startswith('/api/') or request.method != 'GET' or path == '/admin-data':
                return jsonify({"error": info['message'].get('en', 'This account is suspended.'),
                                "suspended": True}), 403
            return render_template('suspended.html', customer=False, info=info), 403
        return None

    # Signed out, or the account was removed.
    session.clear()
    if request.method == 'GET' and not path.startswith('/api/') and path != '/admin-data':
        return redirect(url_for('account_page'))
    return jsonify({"error": "This device is not signed in to an account.", "account_required": True}), 401

# ---------------------------------------------------------------
# PRINTER RELAY (multi-device printing)
# ---------------------------------------------------------------
# The Bluetooth thermal printer can only hold one active connection
# at a time, but multiple devices (tablets, PCs) need to print to it.
# Whichever device is actually Bluetooth-connected becomes the
# "printer host" — other devices submit print jobs here, and the host
# polls for pending jobs and relays them over its own connection.
# In-memory is fine since this runs as a single Flask process.
# Kept PER ACCOUNT: { account_id: [jobs] } and { account_id: datetime }.
# Restaurant A's tablets never see restaurant B's print jobs.
print_queues = {}
printer_host_last_seen = {}
print_queue_lock = threading.Lock()

def print_queue_for():
    return print_queues.setdefault(current_account_id(), [])
PRINTER_HOST_TIMEOUT_SECONDS = 12

# ---------------------------------------------------------------
# BILLED-TABLE NOTIFICATIONS (multi-device awareness)
# ---------------------------------------------------------------
# When one device finalizes a table's bill, every other device polling
# the POS should see a "Table X has been billed" toast, so two staff
# members don't both try to bill/re-bill the same table at once.
# In-memory is fine since this runs as a single Flask process.
billed_events_by_account = {}   # { account_id: [ {id, table, timestamp} ] }

def billed_events_for():
    return billed_events_by_account.setdefault(current_account_id(), [])
billed_event_counter = 0
BILLED_EVENT_TTL_SECONDS = 30

# ---------------------------------------------------------------
# SCHEDULED ORDERS (the "Scheduled" button on the main tables page)
# ---------------------------------------------------------------
# A scheduled order is taken now but held back — nothing is sent to the
# kitchen and nothing is added to the table's bill until the alarm time
# is reached. A background thread checks every few seconds for due
# orders; when one fires, it's merged into the table's live order (same
# as a normal "Dispatch to Kitchen"), a kitchen receipt print job is
# queued automatically, and an in-memory alarm is raised so every open
# screen shows the full-screen "get this order ready" warning.
SCHEDULED_ORDERS_FILE = 'scheduled_orders.json'
scheduled_alarms_by_account = {}   # { account_id: [ {id, table, scheduled_order_id, fired_at, items} ] }

def scheduled_alarms_for():
    return scheduled_alarms_by_account.setdefault(current_account_id(), [])
scheduled_alarms_lock = threading.Lock()

ORDERS_FILE = 'orders.txt'
RECEIPT_HISTORY_FILE = 'receipt_history.json'
# Separate, append-only log of every finalized bill — kept independent of
# RECEIPT_HISTORY_FILE so that clearing the order history (which is meant
# to just tidy up the admin "recent orders" list) never wipes out the data
# the Earnings Report depends on.
EARNINGS_LOG_FILE = 'earnings_log.json'
# Permanent archive of every "Close Day" summary (one entry per close).
CLOSE_DAY_LOG_FILE = 'close_day_log.json'
MENU_FILE = 'menu.json'
TABLES_FILE = 'tables.json'
TABLE_ORDERS_FILE = 'table_orders.json'
PIN_FILE = 'pin.txt'
STAFF_PIN_FILE = 'staff_pin.txt'
SETTINGS_FILE = 'settings.json'
DRAWER_FILE = 'drawer.json'
TAX_FILE = 'tax.json'
CATEGORIES_FILE = 'categories.json'   # stores list of category names
DISCOUNTS_FILE = 'discounts.json'     # discount / voucher codes (per account)
EINVOICE_FILE = 'einvoice.json'                 # restaurant's e-invoice details (TIN, SSM...)
EINVOICE_REQUESTS_FILE = 'einvoice_requests.json'  # customers asking for their own e-invoice
# Offline mode: every order a tablet sends carries its own random id. If the
# same order arrives twice (sent offline, then synced again), it is only
# added once. The last few thousand ids are remembered here.
SYNCED_ORDER_IDS_FILE = 'synced_order_ids.json'
SYNCED_ORDER_IDS_KEEP = 3000
synced_ids_lock = threading.Lock()

# Food photos shown on the customer QR ordering page. The browser shrinks
# each photo to a small JPEG before uploading, so no extra Python library
# is needed. Files live in static/menu_photos/ and the file name is saved
# on the menu item as "photo".
MENU_PHOTO_DIR = os.path.join('static', 'menu_photos')
MENU_PHOTO_MAX_BYTES = 3 * 1024 * 1024

# ---------------------------------------------------------------
# QR SELF-ORDERING
# ---------------------------------------------------------------
# Each table gets its own secret token. The QR printed for a table holds
# a link with that token, so a customer can only ever order for the
# table their QR belongs to. Orders sent from a phone wait in
# PENDING_ORDERS_FILE until staff press "Send to Kitchen & Print".
TABLE_QR_FILE = 'table_qr.json'              # table number -> secret token inside its QR
PENDING_ORDERS_FILE = 'pending_orders.json'  # customer orders waiting for staff
MAX_PENDING_PER_TABLE = 5
MAX_LINES_PER_ORDER = 30
MAX_QTY_PER_LINE = 20
pending_lock = threading.Lock()
qr_order_status = {}  # order id -> 'accepted' / 'rejected'

def atomic_write_json(filepath, data):
    """
    Writes JSON to disk safely: write to a temp file first, then rename it
    into place. os.replace() is atomic on both POSIX and Windows, so any
    process reading this file will only ever see either the fully-old or
    fully-new content — never a half-written/truncated file. Without this,
    a crash, restart, or the debug reloader kicking in mid-write can leave
    the file empty or malformed.
    """
    directory = os.path.dirname(os.path.abspath(filepath)) or '.'
    tmp_path = os.path.join(directory, f'.{os.path.basename(filepath)}.tmp-{uuid.uuid4().hex}')
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
    _replace_with_retry(tmp_path, filepath)

def _replace_with_retry(tmp_path, filepath):
    # On Windows, os.replace() fails with "Access is denied" if another
    # request is reading the same file at that exact moment (busy lunch
    # hour, many tablets polling). That used to make a save fail halfway
    # through billing - e.g. the bill was recorded but the cash drawer
    # never got the money. Wait a moment and try again instead.
    for attempt in range(40):
        try:
            os.replace(tmp_path, filepath)
            return
        except PermissionError:
            if attempt == 39:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                raise
            time.sleep(0.025)

def atomic_write_text(filepath, text):
    """Same atomic write-then-rename approach as atomic_write_json, for the
    one plain-text file (the admin PIN) instead of JSON."""
    directory = os.path.dirname(os.path.abspath(filepath)) or '.'
    tmp_path = os.path.join(directory, f'.{os.path.basename(filepath)}.tmp-{uuid.uuid4().hex}')
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(text)
    _replace_with_retry(tmp_path, filepath)

# --------------------- Accounts ---------------------
accounts_lock = threading.Lock()
USERNAME_RE = re.compile(r'^[a-z0-9._-]{3,32}$')

# Files the POS used to keep straight in the app folder (before
# accounts existed). The FIRST account created takes a copy of them, so
# an existing restaurant (One Kee) keeps its menu, tables, history and
# printed QR codes.
LEGACY_DATA_FILES = [
    'orders.txt', 'receipt_history.json', 'earnings_log.json', 'close_day_log.json',
    'menu.json', 'tables.json', 'table_orders.json', 'settings.json', 'drawer.json',
    'tax.json', 'categories.json', 'scheduled_orders.json', 'table_qr.json',
    'pending_orders.json', 'history_clear_log.txt'
]

def load_accounts():
    if not os.path.exists(ACCOUNTS_FILE):
        return []
    try:
        with open(ACCOUNTS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        print(f"[WARNING] {ACCOUNTS_FILE} could not be read.")
        return []

def save_accounts(accounts):
    atomic_write_json(ACCOUNTS_FILE, accounts)

def find_account(account_id=None, username=None):
    for a in load_accounts():
        if account_id and a.get('id') == account_id:
            return a
        if username and a.get('username') == username:
            return a
    return None

def legacy_data_waiting():
    """True when old single-restaurant data is sitting in the app folder
    and no account has been created yet to take it over."""
    return not load_accounts() and os.path.exists('menu.json')

def import_legacy_data(account_id):
    folder = account_dir(account_id)
    copied = []
    for name in LEGACY_DATA_FILES:
        if os.path.exists(name):
            shutil.copy2(name, os.path.join(folder, name))
            copied.append(name)
    return copied

# Simple lockout so passwords and PINs can't be guessed by a script:
# 5 wrong tries -> locked for 5 minutes.
LOGIN_MAX_TRIES = 5
LOGIN_LOCK_SECONDS = 300
failed_logins = {}   # key -> {'count': n, 'until': timestamp}
failed_logins_lock = threading.Lock()

def login_locked_seconds(key):
    with failed_logins_lock:
        entry = failed_logins.get(key)
        if entry and entry.get('until', 0) > time.time():
            return int(entry['until'] - time.time()) + 1
    return 0

def record_failed_login(key):
    with failed_logins_lock:
        entry = failed_logins.setdefault(key, {'count': 0, 'until': 0})
        if entry.get('until', 0) and entry['until'] <= time.time():
            entry['count'] = 0
            entry['until'] = 0
        entry['count'] += 1
        if entry['count'] >= LOGIN_MAX_TRIES:
            entry['until'] = time.time() + LOGIN_LOCK_SECONDS
            entry['count'] = 0

def clear_failed_logins(key):
    with failed_logins_lock:
        failed_logins.pop(key, None)

# --------------------- Helper functions ---------------------
def get_pin():
    if not os.path.exists(P(PIN_FILE)):
        atomic_write_text(P(PIN_FILE), '1234')
        return '1234'
    with open(P(PIN_FILE), 'r', encoding='utf-8') as f:
        return f.read().strip()

def set_pin(new_pin):
    atomic_write_text(P(PIN_FILE), new_pin)

def get_staff_pin():
    if not os.path.exists(P(STAFF_PIN_FILE)):
        atomic_write_text(P(STAFF_PIN_FILE), '0000')
        return '0000'
    with open(P(STAFF_PIN_FILE), 'r', encoding='utf-8') as f:
        return f.read().strip()

def set_staff_pin(new_pin):
    atomic_write_text(P(STAFF_PIN_FILE), new_pin)

def is_valid_action_pin(pin):
    """Used to gate sensitive but non-admin-login actions (cancelling an
    order, removing an item, etc). Either the admin PIN or the staff PIN
    is accepted -- whichever the person entering it happens to know."""
    return pin == get_pin() or pin == get_staff_pin()

def safe_json_load(filepath, default_data):
    if not os.path.exists(filepath):
        atomic_write_json(filepath, default_data)
        return default_data
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read().strip()
            if not content:
                # File exists but is empty — almost always a sign of an
                # interrupted write (crash/restart mid-save), not genuinely
                # empty data. Return the default for THIS read only, but do
                # NOT overwrite the file: if it was a fluke read (or the
                # file recovers on the next write), we don't want to have
                # permanently destroyed whatever was really in there.
                print(f"[WARNING] {filepath} is empty — returning default without overwriting the file. If this persists, the file may need manual recovery.")
                return default_data
            return json.loads(content)
    except json.JSONDecodeError:
        print(f"[WARNING] {filepath} contains invalid JSON — returning default without overwriting the file. If this persists, the file may need manual recovery.")
        return default_data

def init_account_files():
    """Creates the default files inside the CURRENT account's folder."""
    os.makedirs(account_dir(current_account_id()), exist_ok=True)
    default_tables = [str(i) for i in range(1, 13)]
    safe_json_load(P(TABLES_FILE), default_tables)
    
    # Default menu items with 'type' and 'category'
    default_menu = [
        {"code": "CUR001", "name": "Signature Curry Mee", "type": "food", "category": "Food", "noodles": ["Yellow Mee", "Bihun", "Kway Teow"], "sizes": {"Small": 8.50, "Large": 11.50}, "toppings": [{"name": "Poached Egg", "price": 1.50}, {"name": "Fish Cake", "price": 2.00}]},
        {"code": "CHI002", "name": "Hainanese Chicken Rice", "type": "food", "category": "Food", "noodles": [], "sizes": {"Small": 9.50, "Large": 12.50}, "toppings": [{"name": "Extra Chicken", "price": 3.00}, {"name": "Bean Sprouts", "price": 1.00}]},
        {"code": "LAK003", "name": "Laksa Sarawak", "type": "food", "category": "Food", "noodles": ["Bihun", "Yellow Mee"], "sizes": {"Small": 9.00, "Large": 12.00}, "toppings": [{"name": "Prawns", "price": 2.50}, {"name": "Egg", "price": 1.50}]},
        {"code": "BEV001", "name": "Fresh Lemonade", "type": "beverage", "category": "Beverage", "noodles": [], "sizes": {"Standard": 4.50}, "toppings": [{"name": "Mint", "price": 0.50}]}
    ]
    safe_json_load(P(MENU_FILE), default_menu)
    safe_json_load(P(TABLE_ORDERS_FILE), {})
    
    if not os.path.exists(P(ORDERS_FILE)):
        open(P(ORDERS_FILE), 'w', encoding='utf-8').close()
    
    default_settings = {
        "restaurant_name": "GRAND VELVET",
        "restaurant_description": "Fine Dining Experience",
        "currency": "$",
        "ssm_registration": "",
        "service_tax_registration": "",
        "show_item_code_kitchen": True,
        "show_item_name_kitchen": True,
        "receipt_format": "classic",
        "language": "en"
    }
    safe_json_load(P(SETTINGS_FILE), default_settings)
    
    default_drawer = {
        "is_open": False,
        "initial_amount": 0.0,
        "current_balance": 0.0,
        "adjustments": [],
        "opened_at": None
    }
    safe_json_load(P(DRAWER_FILE), default_drawer)
    safe_json_load(P(EARNINGS_LOG_FILE), [])
    safe_json_load(P(CLOSE_DAY_LOG_FILE), [])
    
    default_tax = {
        "enabled": False,
        "taxes": []
    }
    safe_json_load(P(TAX_FILE), default_tax)
    
    # Initialize categories: "Food" and "Beverage"
    default_categories = ["Food", "Beverage"]
    safe_json_load(P(CATEGORIES_FILE), default_categories)

    safe_json_load(P(SCHEDULED_ORDERS_FILE), [])
    safe_json_load(P(TABLE_QR_FILE), {})
    safe_json_load(P(PENDING_ORDERS_FILE), {})

    get_pin()
    get_staff_pin()

os.makedirs(MENU_PHOTO_DIR, exist_ok=True)

def get_tables():
    return safe_json_load(P(TABLES_FILE), [str(i) for i in range(1, 13)])

def get_menu():
    default = [{"code": "CUR001", "name": "Signature Curry Mee", "type": "food", "category": "Food", "noodles": ["Yellow Mee", "Bihun", "Kway Teow"], "sizes": {"Small": 8.50, "Large": 11.50}, "toppings": [{"name": "Poached Egg", "price": 1.50}, {"name": "Fish Cake", "price": 2.00}]}]
    return safe_json_load(P(MENU_FILE), default)

def get_table_orders():
    return safe_json_load(P(TABLE_ORDERS_FILE), {})

def save_table_orders(orders):
    atomic_write_json(P(TABLE_ORDERS_FILE), orders)

def get_receipt_history():
    return safe_json_load(P(RECEIPT_HISTORY_FILE), [])

def save_receipt_history(history):
    atomic_write_json(P(RECEIPT_HISTORY_FILE), history)

def get_earnings_log():
    return safe_json_load(P(EARNINGS_LOG_FILE), [])

def save_earnings_log(log):
    atomic_write_json(P(EARNINGS_LOG_FILE), log)

def append_earnings_log(receipt):
    log = get_earnings_log()
    log.append(receipt)
    save_earnings_log(log)

def get_settings():
    default = {"restaurant_name": "GRAND VELVET", "restaurant_description": "Fine Dining Experience", "currency": "$", "ssm_registration": "", "service_tax_registration": "", "show_item_code_kitchen": True, "show_item_name_kitchen": True, "receipt_format": "classic", "language": "en"}
    settings = safe_json_load(P(SETTINGS_FILE), default)
    if 'receipt_format' not in settings:
        settings['receipt_format'] = 'classic'
    if settings.get('language') not in ('en', 'zh', 'ms'):
        settings['language'] = 'en'
    settings['powered_by'] = POWERED_BY_TEXT
    return settings

def get_drawer():
    default = {"is_open": False, "initial_amount": 0.0, "current_balance": 0.0, "adjustments": [], "opened_at": None}
    drawer = safe_json_load(P(DRAWER_FILE), default)
    if 'adjustments' not in drawer:
        drawer['adjustments'] = []
    if 'opened_at' not in drawer:
        drawer['opened_at'] = None
    return drawer

def save_drawer(drawer_data):
    atomic_write_json(P(DRAWER_FILE), drawer_data)

def get_tax():
    default = {"enabled": False, "taxes": []}
    return safe_json_load(P(TAX_FILE), default)

def save_tax(tax_data):
    atomic_write_json(P(TAX_FILE), tax_data)

def get_categories():
    default = ["Food", "Beverage"]
    return safe_json_load(P(CATEGORIES_FILE), default)

def save_categories(categories):
    atomic_write_json(P(CATEGORIES_FILE), categories)

def get_scheduled_orders():
    return safe_json_load(P(SCHEDULED_ORDERS_FILE), [])

def save_scheduled_orders(orders):
    atomic_write_json(P(SCHEDULED_ORDERS_FILE), orders)

# --------------------- QR self-ordering helpers ---------------------
def get_table_qr():
    return safe_json_load(P(TABLE_QR_FILE), {})

def save_table_qr(data):
    atomic_write_json(P(TABLE_QR_FILE), data)

def get_pending_orders():
    return safe_json_load(P(PENDING_ORDERS_FILE), {})

def save_pending_orders(data):
    atomic_write_json(P(PENDING_ORDERS_FILE), data)

def account_for_token(token):
    """Which restaurant account a customer QR token belongs to (or None).
    Tokens are random, so they are unique across all accounts."""
    if not token:
        return None
    for account_id in all_account_ids():
        path = os.path.join(account_dir(account_id), TABLE_QR_FILE)
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as f:
                tokens = json.load(f)
        except (OSError, ValueError):
            continue
        for saved in tokens.values():
            if secrets.compare_digest(str(saved), str(token)):
                return account_id
    return None

def table_for_token(token):
    """Returns the table a QR token belongs to, or None if the token is
    wrong, was replaced with a new QR, or the table was deleted."""
    if not token or not current_account_id():
        return None
    tables = get_tables()
    for table_num, saved in get_table_qr().items():
        if secrets.compare_digest(str(saved), str(token)) and table_num in tables:
            return table_num
    return None

def build_order_url(token):
    base = PUBLIC_BASE_URL or request.host_url.rstrip('/')
    return f"{base}/order/{token}"

def build_customer_item(raw, menu_by_code):
    """Turns what the customer picked into the same item shape the staff
    screen builds. Prices always come from menu.json, never from the phone."""
    if not isinstance(raw, dict):
        raise ValueError('Something is wrong with your order. Please try again.')
    menu_item = menu_by_code.get(str(raw.get('code', '')))
    if not menu_item:
        raise ValueError('An item in your order is no longer on the menu. Please remove it and try again.')
    name = menu_item.get('name', '')

    sizes = menu_item.get('sizes') or {}
    size = raw.get('size')
    if not isinstance(size, str) or size not in sizes:
        raise ValueError(f'Please choose a size for {name}.')

    try:
        qty = int(raw.get('qty', 1))
    except (TypeError, ValueError):
        raise ValueError(f'Invalid quantity for {name}.')
    if qty < 1 or qty > MAX_QTY_PER_LINE:
        raise ValueError(f'Quantity for {name} must be between 1 and {MAX_QTY_PER_LINE}.')

    allowed_noodles = menu_item.get('noodles') or []
    picked = raw.get('noodles') if isinstance(raw.get('noodles'), list) else []
    if menu_item.get('type', 'food') != 'beverage' and allowed_noodles:
        picked_set = {n for n in picked if isinstance(n, str)}
        if not picked_set or len(picked_set) > 2 or not picked_set.issubset(allowed_noodles):
            raise ValueError(f'Please choose 1 or 2 noodle types for {name}.')
        # Same order as the menu, so it matches orders typed in by staff
        noodle_str = ' + '.join(n for n in allowed_noodles if n in picked_set)
    else:
        noodle_str = 'Default'

    topping_prices = {}
    for t in (menu_item.get('toppings') or []):
        topping_prices[t.get('name')] = float(t.get('price', 0) or 0)
    picked_toppings = raw.get('toppings') if isinstance(raw.get('toppings'), list) else []
    toppings = []
    for t in picked_toppings:
        if not isinstance(t, str) or t not in topping_prices:
            raise ValueError(f'An add-on for {name} is no longer available. Please pick again.')
        if t not in toppings:
            toppings.append(t)
    if menu_item.get('type') == 'beverage' and topping_prices and not toppings:
        raise ValueError(f'Please choose at least one add-on for {name}.')

    price = float(sizes[size]) + sum(topping_prices[t] for t in toppings)
    return {
        'name': name,
        'code': menu_item.get('code'),
        'noodle': noodle_str,
        'size': size,
        'price': round(price, 2),
        'toppings': (' [+' + ' + '.join(toppings) + ']') if toppings else '',
        'qty': qty
    }

def merge_items_into_table(table_num, items, total_price, log_tag=''):
    """Adds items to a table's live bill, same as 'Dispatch to Kitchen'."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    table_orders = get_table_orders()
    current = table_orders.get(table_num, {})
    table_orders[table_num] = {
        'items': current.get('items', []) + items,
        'total': round(current.get('total', 0) + total_price, 2),
        'last_order_time': timestamp,
        'order_history': current.get('order_history', []) + [{
            'timestamp': timestamp,
            'items': items,
            'subtotal': total_price
        }]
    }
    save_table_orders(table_orders)

    item_strings = [f"{i['name']} ({i['noodle']}/{i['size']}){i['toppings']} x{i['qty']}" for i in items]
    items_line = ' | '.join(item_strings)
    with open(P(ORDERS_FILE), 'a', encoding='utf-8') as f:
        f.write(f"{timestamp} , Table {table_num} , ${total_price:.2f} , [{items_line}]{log_tag}\n")
    return table_orders[table_num]

def build_kitchen_job_data(table_num, items):
    """Builds the same {table, time, items, totalItemsText} shape the
    front end sends to /api/print-queue for a normal kitchen receipt, so
    a scheduled order that fires on the server prints identically to one
    dispatched by hand."""
    settings = get_settings()
    menu = get_menu()
    show_code = settings.get('show_item_code_kitchen', True) is not False
    show_name = settings.get('show_item_name_kitchen', True) is not False

    rows = []
    total_qty = 0
    first = True
    for item in items:
        if not first:
            rows.append({'kind': 'sep'})
        first = False
        total_qty += item.get('qty', 0)

        is_custom = item.get('code') == 'CUSTOM'
        parts = []
        if show_code and not is_custom:
            parts.append(item.get('code', ''))
        if show_name or is_custom:
            parts.append(item.get('name', ''))
        name_display = ' '.join(p for p in parts if p) or item.get('name', '')
        rows.append({'kind': 'row', 'text': f"x{item.get('qty', 1)} {name_display}"})

        if not is_custom:
            rows.append({'kind': 'detail', 'text': f"{item.get('noodle', '')} ({item.get('size', '')})"})

        toppings_raw = (item.get('toppings') or '').strip()
        if toppings_raw and toppings_raw != '[]':
            cleaned = toppings_raw
            if cleaned.startswith('[') and cleaned.endswith(']'):
                cleaned = cleaned[1:-1]
            cleaned = cleaned.strip()
            if cleaned.startswith('+'):
                cleaned = cleaned[1:].strip()
            for topping in [t.strip() for t in cleaned.split(' + ') if t.strip()]:
                t = topping[1:].strip() if topping.startswith('+') else topping
                rows.append({'kind': 'detail', 'text': f"- {t}"})

    return {
        'table': str(table_num),
        'time': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'items': rows,
        'totalItemsText': f"Total items: {total_qty}",
        'footerText': POWERED_BY_TEXT
    }

def _fire_scheduled_order(order):
    """Merges a due scheduled order into the table's live order, queues
    its kitchen receipt for automatic printing, and raises an alarm for
    every screen to pick up. Mirrors /submit-order's merge logic."""
    table_num = order['table']
    items = order['items']
    total_price = order.get('total', 0) or 0
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    table_orders = get_table_orders()
    existing_total = table_orders.get(table_num, {}).get('total', 0)
    new_total = existing_total + total_price
    existing_items = table_orders.get(table_num, {}).get('items', [])
    all_items = existing_items + items

    table_orders[table_num] = {
        'items': all_items,
        'total': new_total,
        'last_order_time': timestamp,
        'order_history': table_orders.get(table_num, {}).get('order_history', []) + [{
            'timestamp': timestamp,
            'items': items,
            'subtotal': total_price
        }]
    }
    save_table_orders(table_orders)

    item_strings = []
    for i in items:
        item_str = f"{i['name']} ({i['noodle']}/{i['size']}){i['toppings']} x{i['qty']}"
        item_strings.append(item_str)
    items_line = " | ".join(item_strings)
    with open(P(ORDERS_FILE), 'a', encoding='utf-8') as f:
        f.write(f"{timestamp} , Table {table_num} , ${total_price:.2f} , [{items_line}] (scheduled)\n")

    print_queue_for().append({
        'id': str(uuid.uuid4()),
        'created_at': time.time(),
        'kind': 'kitchen',
        'data': build_kitchen_job_data(table_num, items)
    })

    with scheduled_alarms_lock:
        scheduled_alarms_for().append({
            'id': str(uuid.uuid4()),
            'scheduled_order_id': order['id'],
            'table': table_num,
            'items': items,
            'fired_at': time.time()
        })

def all_account_ids():
    return [a['id'] for a in load_accounts()]

# ---------- One change at a time per restaurant ----------
# Saving works as "read file -> change it -> write it back". When two
# tablets finalise bills at the same moment, both read the same drawer
# balance and the second save wipes out the first one's money (and the
# same can happen to table orders / receipt history). So every request
# that changes data for a restaurant waits its turn - each one takes a
# few milliseconds, so nobody notices the wait. Reads are not blocked.
_account_locks = {}
_account_locks_guard = threading.Lock()

def account_data_lock(account_id):
    with _account_locks_guard:
        lock = _account_locks.get(account_id)
        if lock is None:
            lock = _account_locks[account_id] = threading.RLock()
        return lock

@app.before_request
def lock_account_for_changes():
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return None
    account_id = getattr(g, 'account_id', None)
    if not account_id:
        return None
    lock = account_data_lock(account_id)
    if not lock.acquire(timeout=20):
        return jsonify({"error": "The system is busy, please try again."}), 503
    g._account_lock = lock
    return None

@app.teardown_request
def unlock_account_after_changes(exc=None):
    lock = g.pop('_account_lock', None)
    if lock is not None:
        lock.release()

def run_for_each_account(job):
    """Background threads have no logged-in tablet, so they go through
    every account one by one, with that account selected."""
    for account_id in all_account_ids():
        with app.app_context():
            g.account_id = account_id
            try:
                with account_data_lock(account_id):
                    job()
            except Exception as e:
                print(f"[WARNING] background job failed for account {account_id}: {e}")

def _check_scheduled_orders_once():
    if account_is_suspended(find_account(account_id=current_account_id())):
        return
    now = datetime.now()
    orders = get_scheduled_orders()
    changed = False
    for order in orders:
        if order.get('status') != 'pending':
            continue
        try:
            sched_dt = datetime.strptime(order['scheduled_time'], "%Y-%m-%d %H:%M:%S")
        except (KeyError, ValueError):
            continue
        if now >= sched_dt:
            _fire_scheduled_order(order)
            order['status'] = 'fired'
            order['fired_at'] = now.strftime("%Y-%m-%d %H:%M:%S")
            changed = True
    if changed:
        save_scheduled_orders(orders)

def _scheduled_order_watcher():
    """Background daemon thread: every few seconds, checks for scheduled
    orders whose alarm time has arrived and fires them automatically —
    this is what makes the 3pm alarm work even if nobody is looking at
    the screen at the moment it hits."""
    while True:
        try:
            run_for_each_account(_check_scheduled_orders_once)
        except Exception as e:
            print(f"[WARNING] scheduled order watcher error: {e}")
        time.sleep(5)

threading.Thread(target=_scheduled_order_watcher, daemon=True).start()

# ---------------------------------------------------------------
# AUTOMATIC HISTORY CLEAR (every 7 days, at 3 AM, only when closed)
# ---------------------------------------------------------------
# Replaces the old manual "Clear History" button. A background thread
# checks every 30 seconds. The order history is cleared only when ALL
# of these are true:
#   1. At least 7 days (by calendar date) have passed since the last
#      clear written in HISTORY_CLEAR_LOG_FILE.
#   2. The time is 3 AM (anywhere from 3:00 to 3:59, so a restart or a
#      slow check at 3:00 doesn't make it miss the day).
#   3. The business is closed (drawer not open). If the shop is still
#      "Open for Business" at 3 AM, it waits and tries again the next
#      day at 3 AM, after Close Day has been pressed.
# Every clear is written into the .txt file, and the 7-day countdown
# always starts again from the latest CLEARED (or TIMER STARTED) line.
# Only receipt_history.json and orders.txt are cleared. Unbilled live
# tables, the earnings log and the close-day log are never touched.
HISTORY_CLEAR_LOG_FILE = 'history_clear_log.txt'
HISTORY_CLEAR_LOCK_FILE = '.history_clear.lock'
HISTORY_CLEAR_INTERVAL_DAYS = 7
HISTORY_CLEAR_HOUR = 3
LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

def _read_clear_log_lines():
    if not os.path.exists(P(HISTORY_CLEAR_LOG_FILE)):
        return []
    with open(P(HISTORY_CLEAR_LOG_FILE), 'r', encoding='utf-8') as f:
        return [line.strip() for line in f if line.strip()]

def _write_clear_log(when, tag, message):
    with open(P(HISTORY_CLEAR_LOG_FILE), 'a', encoding='utf-8') as f:
        f.write(f"{when.strftime(LOG_TIME_FORMAT)} | {tag} | {message}\n")

def get_last_history_clear_time():
    """Newest CLEARED / TIMER STARTED time in the log. SKIPPED lines are
    ignored so they never reset the 7-day countdown."""
    for line in reversed(_read_clear_log_lines()):
        parts = [p.strip() for p in line.split('|')]
        if len(parts) >= 2 and parts[1] in ('CLEARED', 'TIMER STARTED'):
            try:
                return datetime.strptime(parts[0], LOG_TIME_FORMAT)
            except ValueError:
                continue
    return None

def get_history_clear_due_date(last_clear):
    return last_clear.date() + timedelta(days=HISTORY_CLEAR_INTERVAL_DAYS)

def _acquire_history_clear_lock():
    """File lock so only one process clears at a time. Needed because
    debug=True runs the app in two processes (the reloader), which means
    this watcher thread runs twice."""
    try:
        if os.path.exists(P(HISTORY_CLEAR_LOCK_FILE)) and time.time() - os.path.getmtime(P(HISTORY_CLEAR_LOCK_FILE)) > 120:
            os.remove(P(HISTORY_CLEAR_LOCK_FILE))   # leftover from a crash
        fd = os.open(P(HISTORY_CLEAR_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return True
    except (FileExistsError, OSError):
        return False

def _release_history_clear_lock():
    try:
        os.remove(P(HISTORY_CLEAR_LOCK_FILE))
    except OSError:
        pass

def _try_auto_clear_history():
    if not _acquire_history_clear_lock():
        return
    try:
        now = datetime.now()
        last_clear = get_last_history_clear_time()

        # First run ever: no record yet, so start the 7-day countdown now.
        if last_clear is None:
            _write_clear_log(now, 'TIMER STARTED', f'First automatic clear after {HISTORY_CLEAR_INTERVAL_DAYS} days')
            return

        if now.date() < get_history_clear_due_date(last_clear):
            return                      # 7 days not up yet
        if now.hour != HISTORY_CLEAR_HOUR:
            return                      # only allowed at 3 AM

        if get_drawer().get('is_open'):
            # Business still running — note it once for today, try tomorrow.
            today = now.strftime("%Y-%m-%d")
            lines = _read_clear_log_lines()
            already_noted = lines and lines[-1].startswith(today) and '| SKIPPED |' in lines[-1]
            if not already_noted:
                _write_clear_log(now, 'SKIPPED', 'Business still open at 3 AM - will retry tomorrow at 3 AM')
            return

        cleared_count = len(get_receipt_history())
        with open(P(ORDERS_FILE), 'w', encoding='utf-8') as f:
            f.write('')
        save_receipt_history([])
        _write_clear_log(now, 'CLEARED', f'Automatic clear - {cleared_count} receipt(s) removed')
        print(f"[INFO] Order history auto-cleared at {now.strftime(LOG_TIME_FORMAT)}")
    finally:
        _release_history_clear_lock()

def _history_auto_clear_watcher():
    while True:
        try:
            run_for_each_account(_try_auto_clear_history)
        except Exception as e:
            print(f"[WARNING] history auto-clear watcher error: {e}")
        time.sleep(30)

def get_history_clear_status():
    now = datetime.now()
    last_clear = get_last_history_clear_time()
    business_open = bool(get_drawer().get('is_open'))
    if last_clear is None:
        return {"last_cleared": None, "next_clear": None, "business_open": business_open, "overdue": False}

    due_date = get_history_clear_due_date(last_clear)
    next_clear = datetime(due_date.year, due_date.month, due_date.day, HISTORY_CLEAR_HOUR, 0, 0)
    overdue = False
    if now >= next_clear:
        # Due date has passed but it hasn't cleared yet (business was open
        # at 3 AM, or the server was off). Next try is the next 3 AM.
        overdue = True
        today_3am = now.replace(hour=HISTORY_CLEAR_HOUR, minute=0, second=0, microsecond=0)
        if now.hour < HISTORY_CLEAR_HOUR:
            next_clear = today_3am
        elif now.hour == HISTORY_CLEAR_HOUR:
            next_clear = now.replace(second=0, microsecond=0)
        else:
            next_clear = today_3am + timedelta(days=1)

    return {
        "last_cleared": last_clear.strftime(LOG_TIME_FORMAT),
        "next_clear": next_clear.strftime(LOG_TIME_FORMAT),
        "business_open": business_open,
        "overdue": overdue
    }

threading.Thread(target=_history_auto_clear_watcher, daemon=True).start()

# Fingerprint of the staff page (templates/index.html). Devices compare it
# with the version they loaded to spot old cached JS (which used to print
# with old formatting). It only changes when index.html itself changes, so
# a plain restart of the server no longer makes every tablet refresh (a
# refresh drops the Bluetooth printer connection).
def _compute_build_version():
    import hashlib
    h = hashlib.sha1()
    try:
        with open(os.path.join(app.root_path, 'templates', 'index.html'), 'rb') as f:
            h.update(f.read())
    except OSError:
        h.update(datetime.now().isoformat().encode())
    return h.hexdigest()[:12]

BUILD_VERSION = _compute_build_version()

# ---------- Existing API Routes ----------
@app.route('/')
def index():
    account = find_account(account_id=current_account_id()) or {}
    return render_template('index.html', build_version=BUILD_VERSION,
                           account_username=account.get('username', ''),
                           account_restaurant=account.get('restaurant_name', ''))

# ===============================================================
# ACCOUNT ROUTES (sign up / sign in / sign out)
# ===============================================================
@app.route('/account/')
def account_page():
    if session.get('account_id') and find_account(account_id=session.get('account_id')):
        return redirect(url_for('index'))
    return render_template('account.html',
                           signup_code_required=bool(SIGNUP_CODE),
                           legacy_waiting=legacy_data_waiting())

def _valid_pin(pin):
    return isinstance(pin, str) and len(pin) == 4 and pin.isdigit()

@app.route('/account/signup', methods=['POST'])
def account_signup():
    data = request.json or {}
    restaurant_name = str(data.get('restaurant_name', '')).strip()
    username = str(data.get('username', '')).strip().lower()
    password = str(data.get('password', ''))
    admin_pin = str(data.get('admin_pin', '')).strip()
    staff_pin = str(data.get('staff_pin', '')).strip()

    if SIGNUP_CODE and str(data.get('signup_code', '')).strip() != SIGNUP_CODE:
        return jsonify({"error": "The sign-up code is wrong."}), 403
    if not restaurant_name or len(restaurant_name) > 60:
        return jsonify({"error": "Please enter your restaurant name (up to 60 characters)."}), 400
    if not USERNAME_RE.match(username):
        return jsonify({"error": "Username must be 3-32 characters: letters, numbers, dot, dash or underscore."}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters."}), 400
    if not _valid_pin(admin_pin) or not _valid_pin(staff_pin):
        return jsonify({"error": "Admin PIN and Staff PIN must be 4 digits each."}), 400
    if admin_pin == staff_pin:
        return jsonify({"error": "Admin PIN and Staff PIN must be different."}), 400

    with accounts_lock:
        accounts = load_accounts()
        if any(a.get('username') == username for a in accounts):
            return jsonify({"error": "That username is already taken."}), 400
        is_first_account = not accounts
        account = {
            'id': uuid.uuid4().hex[:12],
            'username': username,
            'restaurant_name': restaurant_name,
            'password_hash': generate_password_hash(password),
            'created_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            'status': 'active',
            'billing': {'plan': 'trial', 'price': 0,
                        'paid_until': (datetime.now() + timedelta(days=TRIAL_DAYS)).strftime('%Y-%m-%d')}
        }
        os.makedirs(account_dir(account['id']), exist_ok=True)

        g.account_id = account['id']
        imported = []
        if is_first_account and os.path.exists('menu.json'):
            # Existing restaurant on this server (One Kee): its data moves in.
            imported = import_legacy_data(account['id'])
        init_account_files()

        settings = safe_json_load(P(SETTINGS_FILE), {})
        settings['restaurant_name'] = restaurant_name
        atomic_write_json(P(SETTINGS_FILE), settings)
        set_pin(admin_pin)
        set_staff_pin(staff_pin)

        accounts.append(account)
        save_accounts(accounts)
    owner_log(account, 'signup', f"New account ({TRIAL_DAYS}-day trial)")

    session.clear()
    session.permanent = True
    session['account_id'] = account['id']
    return jsonify({"status": "success", "imported": imported})

@app.route('/account/login', methods=['POST'])
def account_login():
    data = request.json or {}
    username = str(data.get('username', '')).strip().lower()
    password = str(data.get('password', ''))
    lock_key = 'account:' + username
    wait = login_locked_seconds(lock_key)
    if wait:
        return jsonify({"error": f"Too many wrong tries. Try again in {wait} seconds."}), 429
    account = find_account(username=username)
    if not account or not check_password_hash(account.get('password_hash', ''), password):
        record_failed_login(lock_key)
        return jsonify({"error": "Wrong username or password."}), 401
    clear_failed_logins(lock_key)
    session.clear()
    session.permanent = True
    session['account_id'] = account['id']
    return jsonify({"status": "success"})

@app.route('/account/logout', methods=['POST'])
def account_logout():
    # Only from the Admin tab (admin PIN already entered on this device),
    # so staff can't sign a tablet out of the restaurant by accident.
    # The admin PIN must be typed again to confirm, so a tablet can't be
    # signed out by someone who just walked up to an open Admin tab.
    account_id = session.get('account_id')
    if not account_id or not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    g.account_id = account_id
    lock_key = 'admin-pin:' + account_id
    wait = login_locked_seconds(lock_key)
    if wait:
        return jsonify({"error": f"Too many wrong tries. Try again in {wait} seconds."}), 429
    pin = str((request.json or {}).get('pin', '')).strip()
    if pin != get_pin():
        record_failed_login(lock_key)
        return jsonify({"error": "Wrong admin PIN."}), 403
    clear_failed_logins(lock_key)
    session.clear()
    return jsonify({"status": "success"})


# ===============================================================
#  OWNER CONSOLE  (you, the creator of OK POS)  ->  /owner/
# ===============================================================
# One login just for you, separate from every restaurant's account.
# You can see all accounts, record payments, send notices and
# suspend / unsuspend a restaurant. A suspended restaurant's tablets
# show a full-screen message (in their language) with the reason you
# picked, and nothing else in the POS works until you unsuspend it.
# Their data is NOT deleted - unsuspending brings everything back.
#
# First time: open  http://<server>:5001/owner/  and enter the setup
# code printed in the server window, then pick your owner password.
OWNER_FILE = os.path.join(DATA_DIR, 'owner.json')
OWNER_LOG_FILE = os.path.join(DATA_DIR, 'owner_log.json')
ACCOUNT_ACTIVITY_FILE = os.path.join(DATA_DIR, 'account_activity.json')
OWNER_LOG_KEEP = 3000
TRIAL_DAYS = 14
owner_lock = threading.Lock()
SERVER_STARTED_AT = time.time()

PLANS = {
    'trial': 'Free trial',
    'founding': 'Founding price',
    'monthly': 'Monthly',
    'yearly': 'Yearly',
    'free': 'Free / partner',
}

# Pre-written suspension reasons. {contact} becomes your support number.
SUSPEND_REASONS = {
    'payment_overdue': {
        'label': 'Payment overdue',
        'title': {'en': 'Subscription payment overdue', 'zh': '订阅费用逾期未付', 'ms': 'Bayaran langganan tertunggak'},
        'message': {
            'en': 'Your OK POS subscription payment is overdue, so this account has been paused. Your menu, sales and settings are safe. Please make payment and your POS will be switched back on right away.{contact_en}',
            'zh': '您的 OK POS 订阅费用已逾期，此账户已暂停使用。您的菜单、营业记录和设置都安全保存。付款后系统会马上恢复。{contact_zh}',
            'ms': 'Bayaran langganan OK POS anda telah tertunggak, jadi akaun ini dihentikan sementara. Menu, jualan dan tetapan anda selamat. Sila buat bayaran dan POS anda akan dihidupkan semula serta-merta.{contact_ms}'}},
    'trial_ended': {
        'label': 'Free trial ended',
        'title': {'en': 'Your free trial has ended', 'zh': '免费试用已结束', 'ms': 'Percubaan percuma telah tamat'},
        'message': {
            'en': 'Thank you for trying OK POS! Your free trial has ended. Subscribe to keep using the POS - everything you set up is still here.{contact_en}',
            'zh': '感谢试用 OK POS！免费试用期已结束。订阅后即可继续使用，您之前的设置都还在。{contact_zh}',
            'ms': 'Terima kasih kerana mencuba OK POS! Percubaan percuma anda telah tamat. Langgan untuk terus menggunakan POS - semua tetapan anda masih ada.{contact_ms}'}},
    'payment_failed': {
        'label': 'Payment failed / bounced',
        'title': {'en': 'Payment unsuccessful', 'zh': '付款未成功', 'ms': 'Bayaran tidak berjaya'},
        'message': {
            'en': 'Your last payment for OK POS did not go through, so this account has been paused. Please make the payment again or contact us.{contact_en}',
            'zh': '您上一次的 OK POS 付款未成功，此账户已暂停。请重新付款或联系我们。{contact_zh}',
            'ms': 'Bayaran terakhir anda untuk OK POS tidak berjaya, jadi akaun ini dihentikan sementara. Sila bayar semula atau hubungi kami.{contact_ms}'}},
    'terms_violation': {
        'label': 'Terms of use violation',
        'title': {'en': 'Account suspended', 'zh': '账户已被停用', 'ms': 'Akaun digantung'},
        'message': {
            'en': 'This account has been suspended because of a breach of the OK POS terms of use. Please contact us to resolve this.{contact_en}',
            'zh': '此账户因违反 OK POS 使用条款而被停用。请联系我们处理。{contact_zh}',
            'ms': 'Akaun ini telah digantung kerana melanggar terma penggunaan OK POS. Sila hubungi kami untuk menyelesaikannya.{contact_ms}'}},
    'security': {
        'label': 'Security check (unusual activity)',
        'title': {'en': 'Temporarily locked for your safety', 'zh': '为了您的安全，账户暂时锁定', 'ms': 'Dikunci sementara untuk keselamatan anda'},
        'message': {
            'en': 'We noticed unusual activity on this account and locked it to keep your data safe. Please contact us to confirm it is you.{contact_en}',
            'zh': '我们发现此账户有异常活动，为保护您的资料已暂时锁定。请联系我们确认身份。{contact_zh}',
            'ms': 'Kami mengesan aktiviti luar biasa pada akaun ini dan menguncinya untuk melindungi data anda. Sila hubungi kami untuk pengesahan.{contact_ms}'}},
    'owner_request': {
        'label': 'Shop asked to pause',
        'title': {'en': 'Account paused', 'zh': '账户已暂停', 'ms': 'Akaun dijeda'},
        'message': {
            'en': 'This account has been paused as requested by the restaurant owner. Contact us when you are ready to start again.{contact_en}',
            'zh': '应餐厅老板要求，此账户已暂停。准备好重新开始时请联系我们。{contact_zh}',
            'ms': 'Akaun ini dijeda atas permintaan pemilik restoran. Hubungi kami apabila anda bersedia untuk mula semula.{contact_ms}'}},
    'maintenance': {
        'label': 'Maintenance / moving servers',
        'title': {'en': 'Under maintenance', 'zh': '系统维护中', 'ms': 'Dalam penyelenggaraan'},
        'message': {
            'en': 'OK POS is doing maintenance on this account. It will be back shortly - no data will be lost.{contact_en}',
            'zh': 'OK POS 正在维护此账户，很快就会恢复，资料不会丢失。{contact_zh}',
            'ms': 'OK POS sedang menyelenggara akaun ini. Ia akan kembali tidak lama lagi - tiada data akan hilang.{contact_ms}'}},
    'other': {
        'label': 'Other (write your own message)',
        'title': {'en': 'Account suspended', 'zh': '账户已被停用', 'ms': 'Akaun digantung'},
        'message': {'en': '', 'zh': '', 'ms': ''}},
}

# Pre-written notices: a small yellow card on the POS, nothing is blocked.
NOTICE_TYPES = {
    'payment_due_soon': {
        'label': 'Payment due soon (reminder)',
        'message': {
            'en': 'Friendly reminder: your OK POS subscription is due on {due}. Please make payment to avoid any interruption.{contact_en}',
            'zh': '温馨提醒：您的 OK POS 订阅将于 {due} 到期，请及时付款以免影响使用。{contact_zh}',
            'ms': 'Peringatan mesra: langganan OK POS anda perlu dibayar pada {due}. Sila buat bayaran untuk mengelakkan gangguan.{contact_ms}'}},
    'payment_overdue_grace': {
        'label': 'Overdue - last warning before suspension',
        'message': {
            'en': 'Your OK POS payment is overdue (due {due}). Please pay within 3 days or the POS will be paused.{contact_en}',
            'zh': '您的 OK POS 费用已逾期（到期日 {due}）。请在 3 天内付款，否则系统将会暂停。{contact_zh}',
            'ms': 'Bayaran OK POS anda telah tertunggak (tarikh akhir {due}). Sila bayar dalam 3 hari atau POS akan dihentikan sementara.{contact_ms}'}},
    'trial_ending': {
        'label': 'Free trial ending soon',
        'message': {
            'en': 'Your free trial ends on {due}. Subscribe to keep using OK POS without interruption.{contact_en}',
            'zh': '您的免费试用将于 {due} 结束。订阅即可继续使用 OK POS。{contact_zh}',
            'ms': 'Percubaan percuma anda tamat pada {due}. Langgan untuk terus menggunakan OK POS tanpa gangguan.{contact_ms}'}},
    'maintenance_planned': {
        'label': 'Planned maintenance',
        'message': {
            'en': 'Heads up: OK POS will have short maintenance soon. Orders will keep working on the tablets (offline mode).',
            'zh': '提醒：OK POS 即将进行短暂维护，平板仍可继续点单（离线模式）。',
            'ms': 'Makluman: OK POS akan diselenggara sebentar nanti. Pesanan masih boleh diambil di tablet (mod luar talian).'}},
    'custom': {'label': 'Custom message', 'message': {'en': '', 'zh': '', 'ms': ''}},
}

def load_owner():
    try:
        with open(OWNER_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def save_owner(data):
    atomic_write_json(OWNER_FILE, data)

# First-time setup code: shown in the server window only, so nobody
# else can claim the owner login before you do.
OWNER_SETUP_CODE = None
if not load_owner().get('password_hash'):
    OWNER_SETUP_CODE = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(8))
    print('=' * 60)
    print(f'  OK POS owner console: open /owner/ and use setup code  {OWNER_SETUP_CODE}')
    print('=' * 60)

def owner_settings():
    o = load_owner()
    return {'support_name': o.get('support_name', 'OK POS'),
            'support_whatsapp': o.get('support_whatsapp', ''),
            'default_price': o.get('default_price', 39)}

def _contact_lines():
    st = owner_settings()
    num = st['support_whatsapp'].strip()
    if not num:
        return {'contact_en': '', 'contact_zh': '', 'contact_ms': ''}
    return {'contact_en': f' Contact {st["support_name"]}: {num}',
            'contact_zh': f' 联系 {st["support_name"]}：{num}',
            'contact_ms': f' Hubungi {st["support_name"]}: {num}'}

def _fill(template, **extra):
    vals = dict(_contact_lines()); vals.update(extra)
    try:
        return template.format(**vals)
    except (KeyError, IndexError, ValueError):
        return template

def account_is_suspended(acc):
    return bool(acc) and acc.get('status') == 'suspended'

def suspension_info(acc):
    susp = acc.get('suspension') or {}
    reason = SUSPEND_REASONS.get(susp.get('reason'), SUSPEND_REASONS['other'])
    custom = (susp.get('custom_message') or '').strip()
    message = {}
    for lang in ('en', 'zh', 'ms'):
        if susp.get('reason') == 'other' or susp.get('reason') not in SUSPEND_REASONS:
            text = (custom or 'This account is suspended.') + _fill('{contact_' + lang + '}')
        else:
            text = _fill(reason['message'][lang])
        message[lang] = text.strip()
    settings = safe_read_json(os.path.join(account_dir(acc['id']), SETTINGS_FILE), {})
    st = owner_settings()
    digits = re.sub(r'\D', '', st['support_whatsapp'])
    if digits.startswith('0'):
        digits = '6' + digits            # Malaysian number 01x -> 601x for WhatsApp
    return {'title': reason['title'], 'message': message, 'since': susp.get('since', ''),
            'restaurant': acc.get('restaurant_name', ''), 'lang': settings.get('language', 'en'),
            'whatsapp': digits, 'support_name': st['support_name']}

def account_notice(acc):
    n = (acc or {}).get('notice') or {}
    code = n.get('code')
    if not code or code not in NOTICE_TYPES:
        return None
    due = (acc.get('billing') or {}).get('paid_until', '') or ''
    try:
        due = datetime.strptime(due, '%Y-%m-%d').strftime('%d %b %Y')
    except ValueError:
        pass
    msg = {}
    for lang in ('en', 'zh', 'ms'):
        if code == 'custom':
            msg[lang] = (n.get('custom_message') or '').strip()
        else:
            msg[lang] = _fill(NOTICE_TYPES[code]['message'][lang], due=due)
    return {'id': n.get('id', ''), 'message': msg}

def safe_read_json(path, default):
    """Read without creating the file (unlike safe_json_load)."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default

# ---------- activity log (what you did, and new sign-ups) ----------
def owner_log(acc, action, detail=''):
    with owner_lock:
        log = safe_read_json(OWNER_LOG_FILE, [])
        log.append({'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'account_id': (acc or {}).get('id', ''), 'restaurant': (acc or {}).get('restaurant_name', ''),
                    'action': action, 'detail': detail})
        atomic_write_json(OWNER_LOG_FILE, log[-OWNER_LOG_KEEP:])

# ---------- last time each shop's tablets talked to the server ----------
account_last_seen = safe_read_json(ACCOUNT_ACTIVITY_FILE, {})
_last_seen_saved = [0.0]
def note_account_seen(account_id):
    now = time.time()
    account_last_seen[account_id] = now
    if now - _last_seen_saved[0] > 60:          # write to disk at most once a minute
        _last_seen_saved[0] = now
        try:
            atomic_write_json(ACCOUNT_ACTIVITY_FILE, dict(account_last_seen))
        except OSError:
            pass

# ---------- per-shop sales numbers (read-only, cached by file time) ----------
_stats_cache = {}
def _bill_amount(r):
    total = float(r.get('total', 0) or 0)
    lines = r.get('tax_lines') or []
    return round(total + sum(float(l.get('amount', 0) or 0) for l in lines), 2)

def account_stats(account_id):
    path = os.path.join(account_dir(account_id), EARNINGS_LOG_FILE)
    today = datetime.now().strftime('%Y-%m-%d'); month = today[:7]
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {'bills_today': 0, 'sales_today': 0, 'sales_month': 0, 'bills_month': 0, 'last_bill': ''}
    cached = _stats_cache.get(account_id)
    if cached and cached[0] == mtime and cached[1] == today:
        return cached[2]
    log = safe_read_json(path, [])
    st = {'bills_today': 0, 'sales_today': 0.0, 'sales_month': 0.0, 'bills_month': 0, 'last_bill': ''}
    for r in log if isinstance(log, list) else []:
        ts = str(r.get('timestamp', ''))
        if ts > st['last_bill']:
            st['last_bill'] = ts
        if ts.startswith(month):
            amt = _bill_amount(r)
            st['sales_month'] += amt; st['bills_month'] += 1
            if ts.startswith(today):
                st['sales_today'] += amt; st['bills_today'] += 1
    st['sales_today'] = round(st['sales_today'], 2); st['sales_month'] = round(st['sales_month'], 2)
    _stats_cache[account_id] = (mtime, today, st)
    return st

def _days_left(paid_until):
    try:
        return (datetime.strptime(paid_until, '%Y-%m-%d').date() - datetime.now().date()).days
    except (TypeError, ValueError):
        return None

def account_summary(acc):
    b = acc.get('billing') or {}
    seen = account_last_seen.get(acc['id'])
    days = _days_left(b.get('paid_until'))
    plan = b.get('plan', '')
    return {
        'id': acc['id'], 'username': acc.get('username', ''), 'restaurant': acc.get('restaurant_name', ''),
        'created_at': acc.get('created_at', ''), 'status': acc.get('status', 'active'),
        'suspension': acc.get('suspension') or None,
        'suspension_label': SUSPEND_REASONS.get((acc.get('suspension') or {}).get('reason'), {}).get('label', ''),
        'notice': acc.get('notice') or None,
        'notice_label': NOTICE_TYPES.get((acc.get('notice') or {}).get('code'), {}).get('label', ''),
        'plan': plan, 'plan_label': PLANS.get(plan, 'Not set'), 'price': b.get('price', 0),
        'paid_until': b.get('paid_until', ''), 'days_left': days if plan != 'free' else None,
        'contact_name': b.get('contact_name', ''), 'phone': b.get('phone', ''), 'email': b.get('email', ''),
        'notes': b.get('notes', ''), 'payments': (b.get('payments') or [])[-12:],
        'last_seen': datetime.fromtimestamp(seen).strftime('%Y-%m-%d %H:%M:%S') if seen else '',
        'online': bool(seen and time.time() - seen < 120),
        'stats': account_stats(acc['id']),
    }

def owner_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get('owner'):
            return jsonify({"error": "Please sign in to the owner console.", "owner_required": True}), 401
        return fn(*args, **kwargs)
    return wrapper

def _edit_account(account_id, change):
    """Load accounts, apply change(acc) to one of them, save. Returns the account."""
    with accounts_lock:
        accounts = load_accounts()
        acc = next((a for a in accounts if a.get('id') == account_id), None)
        if not acc:
            return None
        change(acc)
        save_accounts(accounts)
        return acc

def _server_health():
    h = {'uptime_hours': round((time.time() - SERVER_STARTED_AT) / 3600, 1)}
    try:
        du = shutil.disk_usage(os.path.abspath(DATA_DIR))
        h['disk_free_gb'] = round(du.free / 1e9, 1); h['disk_used_pct'] = round(du.used / du.total * 100)
    except OSError:
        pass
    try:
        import psutil
        vm = psutil.virtual_memory()
        h['ram_pct'] = round(vm.percent); h['ram_total_gb'] = round(vm.total / 1e9, 1)
        h['cpu_pct'] = round(psutil.cpu_percent(interval=0.2))
        h['pos_ram_mb'] = round(psutil.Process().memory_info().rss / 1e6)
    except Exception:
        h['ram_note'] = 'Install psutil (pip install psutil) to see RAM and CPU here.'
    return h

# ---------------- pages + sign in ----------------
@app.route('/owner/')
def owner_page():
    return render_template('owner.html', setup_needed=not load_owner().get('password_hash'),
                           signed_in=bool(session.get('owner')),
                           reasons={k: {'label': v['label'], 'title': v['title'], 'message': {l: _fill(m) for l, m in v['message'].items()}} for k, v in SUSPEND_REASONS.items()},
                           notices={k: {'label': v['label'], 'message': v['message']} for k, v in NOTICE_TYPES.items()},
                           contact=_contact_lines(), plans=PLANS)

@app.route('/owner/api/setup', methods=['POST'])
def owner_setup():
    global OWNER_SETUP_CODE
    data = request.json or {}
    with owner_lock:
        if load_owner().get('password_hash'):
            return jsonify({"error": "The owner login is already set up."}), 400
        if not OWNER_SETUP_CODE or str(data.get('code', '')).strip().upper() != OWNER_SETUP_CODE:
            return jsonify({"error": "Wrong setup code. Look in the server window for the code."}), 403
        username = str(data.get('username', '')).strip().lower()
        password = str(data.get('password', ''))
        if not USERNAME_RE.match(username):
            return jsonify({"error": "Username must be 3-32 letters, numbers, dot, dash or underscore."}), 400
        if len(password) < 10:
            return jsonify({"error": "Use at least 10 characters for the owner password."}), 400
        o = load_owner()
        o.update({'username': username, 'password_hash': generate_password_hash(password),
                  'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
        save_owner(o)
        OWNER_SETUP_CODE = None
    session.permanent = True
    session['owner'] = username
    return jsonify({"status": "success"})

@app.route('/owner/api/login', methods=['POST'])
def owner_login():
    data = request.json or {}
    lock_key = 'owner-login'
    wait = login_locked_seconds(lock_key)
    if wait:
        return jsonify({"error": f"Too many wrong tries. Try again in {wait} seconds."}), 429
    o = load_owner()
    username = str(data.get('username', '')).strip().lower()
    if not o.get('password_hash') or username != o.get('username') or \
            not check_password_hash(o['password_hash'], str(data.get('password', ''))):
        record_failed_login(lock_key)
        return jsonify({"error": "Wrong username or password."}), 401
    clear_failed_logins(lock_key)
    session.permanent = True
    session['owner'] = username
    return jsonify({"status": "success"})

@app.route('/owner/api/logout', methods=['POST'])
def owner_logout():
    session.pop('owner', None)
    return jsonify({"status": "success"})

# ---------------- dashboard + accounts ----------------
@app.route('/owner/api/overview')
@owner_required
def owner_overview():
    accounts = [account_summary(a) for a in load_accounts()]
    month = datetime.now().strftime('%Y-%m')
    paying = [a for a in accounts if a['status'] == 'active' and a['plan'] in ('monthly', 'yearly', 'founding')]
    mrr = sum((float(a['price'] or 0) / 12 if a['plan'] == 'yearly' else float(a['price'] or 0)) for a in paying)
    log = safe_read_json(OWNER_LOG_FILE, [])
    received_month = 0.0
    for a in load_accounts():
        for pmt in (a.get('billing') or {}).get('payments') or []:
            if str(pmt.get('date', '')).startswith(month):
                received_month += float(pmt.get('amount', 0) or 0)
    return jsonify({
        'counts': {
            'total': len(accounts),
            'active': sum(1 for a in accounts if a['status'] != 'suspended'),
            'suspended': sum(1 for a in accounts if a['status'] == 'suspended'),
            'trial': sum(1 for a in accounts if a['plan'] == 'trial' and a['status'] != 'suspended'),
            'paying': len(paying),
            'online': sum(1 for a in accounts if a['online']),
            'new_month': sum(1 for a in accounts if a['created_at'].startswith(month)),
            'overdue': sum(1 for a in accounts if a['status'] != 'suspended' and a['days_left'] is not None and a['days_left'] < 0),
            'due_soon': sum(1 for a in accounts if a['status'] != 'suspended' and a['days_left'] is not None and 0 <= a['days_left'] <= 7),
        },
        'money': {'mrr': round(mrr, 2), 'received_month': round(received_month, 2),
                  'platform_sales_today': round(sum(a['stats']['sales_today'] for a in accounts), 2),
                  'platform_bills_today': sum(a['stats']['bills_today'] for a in accounts)},
        'accounts': accounts,
        'recent': list(reversed(log[-12:])),
        'server': _server_health(),
        'settings': owner_settings(),
    })

@app.route('/owner/api/log')
@owner_required
def owner_get_log():
    return jsonify({'log': list(reversed(safe_read_json(OWNER_LOG_FILE, [])[-500:]))})

@app.route('/owner/api/accounts/<account_id>/suspend', methods=['POST'])
@owner_required
def owner_suspend(account_id):
    data = request.json or {}
    reason = str(data.get('reason', ''))
    custom = str(data.get('custom_message', '')).strip()[:500]
    note = str(data.get('note', '')).strip()[:300]
    if reason not in SUSPEND_REASONS:
        return jsonify({"error": "Pick a reason."}), 400
    if reason == 'other' and not custom:
        return jsonify({"error": "Write the message the restaurant will see."}), 400
    def change(acc):
        acc['status'] = 'suspended'
        acc['suspension'] = {'reason': reason, 'custom_message': custom, 'note': note,
                             'since': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    acc = _edit_account(account_id, change)
    if not acc:
        return jsonify({"error": "Account not found."}), 404
    owner_log(acc, 'suspended', SUSPEND_REASONS[reason]['label'] + (f' - {note}' if note else ''))
    return jsonify({"status": "success"})

@app.route('/owner/api/accounts/<account_id>/unsuspend', methods=['POST'])
@owner_required
def owner_unsuspend(account_id):
    note = str((request.json or {}).get('note', '')).strip()[:300]
    def change(acc):
        acc['status'] = 'active'
        acc.pop('suspension', None)
    acc = _edit_account(account_id, change)
    if not acc:
        return jsonify({"error": "Account not found."}), 404
    owner_log(acc, 'unsuspended', note)
    return jsonify({"status": "success"})

@app.route('/owner/api/accounts/<account_id>/billing', methods=['POST'])
@owner_required
def owner_billing(account_id):
    data = request.json or {}
    plan = str(data.get('plan', ''))
    if plan and plan not in PLANS:
        return jsonify({"error": "Unknown plan."}), 400
    paid_until = str(data.get('paid_until', '')).strip()
    if paid_until and _days_left(paid_until) is None:
        return jsonify({"error": "Paid-until date must look like 2026-12-31."}), 400
    try:
        price = round(float(data.get('price', 0) or 0), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Price must be a number."}), 400
    def change(acc):
        b = acc.setdefault('billing', {})
        b.update({'plan': plan, 'price': price, 'paid_until': paid_until,
                  'contact_name': str(data.get('contact_name', '')).strip()[:80],
                  'phone': str(data.get('phone', '')).strip()[:30],
                  'email': str(data.get('email', '')).strip()[:120],
                  'notes': str(data.get('notes', '')).strip()[:1000]})
    acc = _edit_account(account_id, change)
    if not acc:
        return jsonify({"error": "Account not found."}), 404
    owner_log(acc, 'billing updated', f"{PLANS.get(plan, '-')} · RM{price:.2f} · paid until {paid_until or '-'}")
    return jsonify({"status": "success"})

@app.route('/owner/api/accounts/<account_id>/payment', methods=['POST'])
@owner_required
def owner_payment(account_id):
    data = request.json or {}
    try:
        months = int(data.get('months', 1)); amount = round(float(data.get('amount', 0) or 0), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Check the months and amount."}), 400
    if months < 1 or months > 36 or amount < 0:
        return jsonify({"error": "Check the months and amount."}), 400
    method = str(data.get('method', '')).strip()[:40]
    unsuspend = bool(data.get('unsuspend', True))
    result = {}
    def change(acc):
        b = acc.setdefault('billing', {})
        start = datetime.now().date()
        try:
            cur = datetime.strptime(b.get('paid_until', ''), '%Y-%m-%d').date()
            if cur > start:
                start = cur                   # paying early adds on top of what's left
        except ValueError:
            pass
        m = start.month - 1 + months
        y = start.year + m // 12; m = m % 12 + 1
        import calendar
        d = min(start.day, calendar.monthrange(y, m)[1])
        b['paid_until'] = f'{y:04d}-{m:02d}-{d:02d}'
        if b.get('plan') in (None, '', 'trial'):
            b['plan'] = 'yearly' if months >= 12 else 'monthly'
        b.setdefault('payments', []).append({'date': datetime.now().strftime('%Y-%m-%d'), 'amount': amount,
                                             'months': months, 'method': method})
        b['payments'] = b['payments'][-60:]
        if unsuspend and acc.get('status') == 'suspended' and \
                (acc.get('suspension') or {}).get('reason') in ('payment_overdue', 'trial_ended', 'payment_failed'):
            acc['status'] = 'active'; acc.pop('suspension', None); result['unsuspended'] = True
        n = acc.get('notice') or {}
        if n.get('code') in ('payment_due_soon', 'payment_overdue_grace', 'trial_ending'):
            acc.pop('notice', None)           # paid: remove the payment reminder
        result['paid_until'] = b['paid_until']
    acc = _edit_account(account_id, change)
    if not acc:
        return jsonify({"error": "Account not found."}), 404
    owner_log(acc, 'payment', f"RM{amount:.2f} for {months} month(s){' via ' + method if method else ''} · paid until {result['paid_until']}"
              + (' · unsuspended' if result.get('unsuspended') else ''))
    return jsonify({"status": "success", **result})

@app.route('/owner/api/accounts/<account_id>/notice', methods=['POST'])
@owner_required
def owner_notice(account_id):
    data = request.json or {}
    code = str(data.get('code', ''))
    custom = str(data.get('custom_message', '')).strip()[:400]
    if code and code not in NOTICE_TYPES:
        return jsonify({"error": "Unknown notice."}), 400
    if code == 'custom' and not custom:
        return jsonify({"error": "Write the notice message."}), 400
    def change(acc):
        if code:
            acc['notice'] = {'code': code, 'custom_message': custom, 'id': uuid.uuid4().hex[:8],
                             'sent_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        else:
            acc.pop('notice', None)
    acc = _edit_account(account_id, change)
    if not acc:
        return jsonify({"error": "Account not found."}), 404
    owner_log(acc, 'notice sent' if code else 'notice removed', NOTICE_TYPES[code]['label'] if code else '')
    return jsonify({"status": "success"})

@app.route('/owner/api/accounts/<account_id>/reset-password', methods=['POST'])
@owner_required
def owner_reset_password(account_id):
    temp = ''.join(secrets.choice('abcdefghjkmnpqrstuvwxyz23456789') for _ in range(10))
    def change(acc):
        acc['password_hash'] = generate_password_hash(temp)
    acc = _edit_account(account_id, change)
    if not acc:
        return jsonify({"error": "Account not found."}), 404
    owner_log(acc, 'password reset', 'Temporary password created')
    return jsonify({"status": "success", "temp_password": temp})

@app.route('/owner/api/settings', methods=['POST'])
@owner_required
def owner_save_settings():
    data = request.json or {}
    with owner_lock:
        o = load_owner()
        o['support_name'] = str(data.get('support_name', 'OK POS')).strip()[:40] or 'OK POS'
        o['support_whatsapp'] = str(data.get('support_whatsapp', '')).strip()[:30]
        try:
            o['default_price'] = round(float(data.get('default_price', 39) or 39), 2)
        except (TypeError, ValueError):
            o['default_price'] = 39
        save_owner(o)
    return jsonify({"status": "success"})

@app.route('/owner/api/password', methods=['POST'])
@owner_required
def owner_change_password():
    data = request.json or {}
    o = load_owner()
    if not check_password_hash(o.get('password_hash', ''), str(data.get('current', ''))):
        return jsonify({"error": "Current password is wrong."}), 403
    new = str(data.get('new', ''))
    if len(new) < 10:
        return jsonify({"error": "Use at least 10 characters."}), 400
    with owner_lock:
        o = load_owner(); o['password_hash'] = generate_password_hash(new); save_owner(o)
    return jsonify({"status": "success"})

# Browsers (Edge especially) also ask for the tab icon at the site root.
# Serve the OK POS logo there too, before sign-in, so every page shows it.
@app.route('/favicon.ico')
def favicon_root():
    return app.send_static_file('favicon.ico')

@app.route('/apple-touch-icon.png')
@app.route('/apple-touch-icon-precomposed.png')
def apple_touch_icon_root():
    return app.send_static_file('favicon-180.png')

@app.route('/api/build')
def api_build():
    acc = find_account(account_id=current_account_id()) or {}
    return jsonify({'version': BUILD_VERSION, 'notice': account_notice(acc)})

@app.route('/api/tables')
def api_tables():
    return jsonify({
        'tables': get_tables(),
        'table_orders': get_table_orders(),
        'pending_orders': get_pending_orders()
    })

@app.route('/api/menu')
def api_menu():
    return jsonify({'menu': get_menu()})

@app.route('/api/settings', methods=['GET'])
def api_settings():
    data = get_settings()
    # Extra info for the screens only (never written into settings.json).
    data['public_base_url'] = PUBLIC_BASE_URL or request.host_url.rstrip('/')
    data['einvoice_enabled'] = bool(get_einvoice_settings().get('enabled'))
    return jsonify(data)

@app.route('/api/settings', methods=['POST'])
def update_settings():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    name = data.get('restaurant_name', '').strip()
    desc = data.get('restaurant_description', '').strip()
    currency = data.get('currency', '$').strip()
    ssm = data.get('ssm_registration', '').strip()
    stax = data.get('service_tax_registration', '').strip()
    show_item_code_kitchen = data.get('show_item_code_kitchen', True)
    show_item_name_kitchen = data.get('show_item_name_kitchen', True)
    receipt_format = data.get('receipt_format', 'classic')
    if receipt_format not in ('classic', 'chinese'):
        receipt_format = 'classic'
    if not isinstance(show_item_code_kitchen, bool):
        show_item_code_kitchen = True
    if not isinstance(show_item_name_kitchen, bool):
        show_item_name_kitchen = True

    if not name:
        return jsonify({"error": "Restaurant name is required"}), 400
    if not currency:
        currency = '$'
    
    settings = get_settings()
    settings['restaurant_name'] = name
    settings['restaurant_description'] = desc
    settings['currency'] = currency
    settings['ssm_registration'] = ssm
    settings['service_tax_registration'] = stax
    settings['show_item_code_kitchen'] = show_item_code_kitchen
    settings['show_item_name_kitchen'] = show_item_name_kitchen
    settings['receipt_format'] = receipt_format
    
    atomic_write_json(P(SETTINGS_FILE), settings)
    return jsonify({"status": "success"})

@app.route('/api/settings/language', methods=['POST'])
def update_language():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    language = data.get('language', 'en')
    if language not in ('en', 'zh', 'ms'):
        return jsonify({"error": "Invalid data"}), 400
    settings = get_settings()
    settings['language'] = language
    atomic_write_json(P(SETTINGS_FILE), settings)
    return jsonify({"status": "success"})

@app.route('/admin-data')
def admin_data():
    if not session.get('authenticated'):
        return jsonify({'error': 'Unauthorized'}), 401
    orders = []
    if os.path.exists(P(ORDERS_FILE)):
        with open(P(ORDERS_FILE), 'r', encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    parts = line.strip().split(' , ')
                    if len(parts) == 4:
                        orders.append({
                            "datetime": parts[0],
                            "table": parts[1],
                            "price": parts[2],
                            "items": parts[3].strip('[]')
                        })
    return jsonify({
        'orders': orders[::-1],
        'tables': get_tables(),
        'menu': get_menu(),
        'table_orders': get_table_orders(),
        'receipt_history': list(reversed(get_receipt_history()))
    })

@app.route('/submit-order', methods=['POST'])
def submit_order():
    data = request.json or {}
    client_id = str(data.get('client_id') or '')[:64]
    # Sent while the tablet was offline and synced now: it was taken while
    # the shop was open, so it is always kept.
    from_offline = bool(data.get('offline'))

    # The POS is locked while the shop is not open for business. The
    # screen already shows the lock screen, but this also stops an old,
    # still-open tab on another device from sending orders after Close Day.
    if not from_offline and not get_drawer().get('is_open'):
        return jsonify({
            "status": "error",
            "closed": True,
            "error": "The shop is not open for business. Please open for business in the Admin tab first."
        }), 403
    table_num = data.get('table')
    items = data.get('items')
    total_price = data.get('total')
    if not table_num or not isinstance(items, list) or not items:
        return jsonify({"status": "error", "error": "Missing table or items"}), 400
    try:
        total_price = float(total_price)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "error": "Invalid total"}), 400
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with synced_ids_lock:
        seen = safe_json_load(P(SYNCED_ORDER_IDS_FILE), [])
        if client_id and client_id in seen:
            # Already added (the first send got through but the tablet
            # never heard back). Don't add it a second time.
            existing = get_table_orders().get(table_num, {})
            return jsonify({"status": "success", "duplicate": True, "new_total": existing.get('total', 0)})
        result = _save_submitted_order(table_num, items, total_price, timestamp,
                                       ' (offline)' if from_offline else '')
        if client_id:
            seen.append(client_id)
            atomic_write_json(P(SYNCED_ORDER_IDS_FILE), seen[-SYNCED_ORDER_IDS_KEEP:])
    return jsonify({"status": "success", "new_total": result})

def _save_submitted_order(table_num, items, total_price, timestamp, log_tag=''):

    table_orders = get_table_orders()
    existing_total = table_orders.get(table_num, {}).get('total', 0)
    new_total = existing_total + total_price
    existing_items = table_orders.get(table_num, {}).get('items', [])
    all_items = existing_items + items

    table_orders[table_num] = {
        'items': all_items,
        'total': new_total,
        'last_order_time': timestamp,
        'order_history': table_orders.get(table_num, {}).get('order_history', []) + [{
            'timestamp': timestamp,
            'items': items,
            'subtotal': total_price
        }]
    }
    save_table_orders(table_orders)

    item_strings = []
    for i in items:
        item_str = f"{i['name']} ({i['noodle']}/{i['size']}){i['toppings']} x{i['qty']}"
        item_strings.append(item_str)
    items_line = " | ".join(item_strings)
    with open(P(ORDERS_FILE), 'a', encoding='utf-8') as f:
        f.write(f"{timestamp} , Table {table_num} , ${total_price:.2f} , [{items_line}]{log_tag}\n")
    return new_total

@app.route('/api/scheduled-orders', methods=['POST'])
def create_scheduled_order():
    data = request.json or {}
    table_num = data.get('table')
    items = data.get('items')
    total_price = data.get('total', 0)
    scheduled_time = data.get('scheduled_time')  # "YYYY-MM-DD HH:MM:SS"

    if not table_num or not items:
        return jsonify({"status": "error", "message": "Missing table or items"}), 400
    try:
        datetime.strptime(scheduled_time, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid scheduled_time"}), 400

    order = {
        'id': str(uuid.uuid4()),
        'table': table_num,
        'items': items,
        'total': total_price,
        'scheduled_time': scheduled_time,
        'created_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'status': 'pending'
    }
    orders = get_scheduled_orders()
    orders.append(order)
    save_scheduled_orders(orders)
    return jsonify({"status": "success", "order": order})

@app.route('/api/scheduled-orders', methods=['GET'])
def list_scheduled_orders():
    orders = get_scheduled_orders()
    # Keep the file from growing forever — drop fired orders older than a day.
    cutoff = datetime.now() - timedelta(days=1)
    pruned = []
    changed = False
    for o in orders:
        if o.get('status') == 'fired':
            try:
                if datetime.strptime(o.get('fired_at', o['scheduled_time']), "%Y-%m-%d %H:%M:%S") < cutoff:
                    changed = True
                    continue
            except ValueError:
                pass
        pruned.append(o)
    if changed:
        save_scheduled_orders(pruned)
    pending_only = [o for o in pruned if o.get('status') == 'pending']
    return jsonify({"orders": sorted(pending_only, key=lambda o: o['scheduled_time'])})

@app.route('/api/scheduled-orders/cancel', methods=['POST'])
def cancel_scheduled_order():
    data = request.json or {}
    order_id = data.get('id')
    orders = get_scheduled_orders()
    remaining = [o for o in orders if o['id'] != order_id]
    if len(remaining) == len(orders):
        return jsonify({"status": "error", "message": "Scheduled order not found"}), 404
    save_scheduled_orders(remaining)
    return jsonify({"status": "success"})

@app.route('/api/scheduled-alarms', methods=['GET'])
def get_scheduled_alarms():
    with scheduled_alarms_lock:
        return jsonify({"alarms": list(scheduled_alarms_for())})

@app.route('/api/scheduled-alarms/acknowledge', methods=['POST'])
def acknowledge_scheduled_alarm():
    data = request.json or {}
    alarm_id = data.get('id')
    with scheduled_alarms_lock:
        alarms = scheduled_alarms_for()
        alarms[:] = [a for a in alarms if a['id'] != alarm_id]
    return jsonify({"status": "success"})

UNFINISHED_BILLS_FILE = 'unfinished_bills.json'

def _save_unfinished_bill(receipt, step, error):
    """Last-resort record of a bill whose save step failed, so no money or
    sale is ever silently lost. Retried automatically on the next bill."""
    print(f"[WARNING] bill {receipt.get('id')} could not save {step}: {error}")
    try:
        items = safe_read_json(P(UNFINISHED_BILLS_FILE), [])
        items.append({'step': step, 'receipt': receipt, 'error': str(error),
                      'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
        atomic_write_json(P(UNFINISHED_BILLS_FILE), items)
    except Exception as e2:
        print(f"[ERROR] could not keep unfinished bill {receipt.get('id')}: {e2} -- receipt: {json.dumps(receipt)}")

def _retry_unfinished_bills():
    """Finish any bill step that failed earlier (called before each new bill)."""
    path = P(UNFINISHED_BILLS_FILE)
    items = safe_read_json(path, [])
    if not items:
        return
    left = []
    for it in items:
        r, step = it.get('receipt') or {}, it.get('step')
        try:
            if step == 'drawer':
                drawer = get_drawer()
                if drawer['is_open']:
                    drawer['current_balance'] += float(r.get('total', 0) or 0)
                    save_drawer(drawer)
            elif step == 'receipt_history':
                history = get_receipt_history()
                if not any(h.get('id') == r.get('id') for h in history):
                    history.append(r); save_receipt_history(history)
            elif step == 'earnings_log':
                log = get_earnings_log()
                if not any(h.get('id') == r.get('id') for h in log):
                    log.append(r); save_earnings_log(log)
        except Exception:
            left.append(it)
    try:
        atomic_write_json(path, left)
    except Exception:
        pass

@app.route('/bill-table', methods=['POST'])
def bill_table():
    data = request.json
    table_num = data.get('table')
    try:
        _retry_unfinished_bills()
    except Exception as e:
        print(f"[WARNING] retry of unfinished bills failed: {e}")
    table_orders = get_table_orders()
    if table_num in table_orders:
        order_data = table_orders[table_num]
        total = order_data['total']
        receipt = {
            'id': datetime.now().strftime('%Y%m%d%H%M%S%f') + '-' + str(table_num),
            'table': table_num,
            'items': order_data['items'],
            'total': total,
            'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            # Tax as it was at billing time (needed later for e-invoices).
            'tax_lines': compute_tax_lines(total),
            # Secret code in the "Request e-Invoice" QR printed on the bill.
            'einvoice_token': current_account_id() + '-' + secrets.token_urlsafe(9)
        }
        del table_orders[table_num]
        save_table_orders(table_orders)   # if this fails nothing has changed - staff can simply try again

        # From here the table is cleared, so the rest must never stop halfway:
        # money into the drawer first, then the records. If a record can't be
        # saved (e.g. Windows briefly locks the file), it is kept in a
        # recovery file and the bill screen still opens normally.
        try:
            drawer = get_drawer()
            if drawer['is_open']:
                drawer['current_balance'] += total
                save_drawer(drawer)
        except Exception as e:
            _save_unfinished_bill(receipt, 'drawer', e)

        # Persist the full structured receipt (not just a flattened display
        # string) so admin history can reconstruct add-ons/toppings exactly
        # for "Re-enter" and render a real printable copy for "View Receipt".
        try:
            history = get_receipt_history()
            history.append(receipt)
            save_receipt_history(history)
        except Exception as e:
            _save_unfinished_bill(receipt, 'receipt_history', e)

        # Permanent copy for the Earnings Report — survives "Clear History".
        try:
            append_earnings_log(receipt)
        except Exception as e:
            _save_unfinished_bill(receipt, 'earnings_log', e)

        global billed_event_counter
        billed_event_counter += 1
        now = time.time()
        billed_events = billed_events_for()
        billed_events.append({
            "id": billed_event_counter,
            "table": table_num,
            "timestamp": now,
            "receipt": receipt
        })
        # Keep the list small — drop anything older than the TTL.
        billed_events[:] = [e for e in billed_events if now - e["timestamp"] <= BILLED_EVENT_TTL_SECONDS]

        return jsonify({"status": "success", "receipt": receipt})
    return jsonify({"status": "error", "message": "No order found for this table"}), 400

@app.route('/api/earnings-log', methods=['GET'])
def api_earnings_log():
    # Separate from receipt_history so "Clear History" never affects it —
    # this is what the Earnings Report reads from.
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"earnings_log": get_earnings_log()})

@app.route('/api/billed-events', methods=['GET'])
def api_billed_events():
    since = request.args.get('since', default=0, type=int)
    now = time.time()
    billed_events = billed_events_for()
    # Always drop stale entries first so long-idle devices don't get a
    # backlog of old notifications dumped on them all at once.
    billed_events[:] = [e for e in billed_events if now - e["timestamp"] <= BILLED_EVENT_TTL_SECONDS]
    new_events = [e for e in billed_events if e["id"] > since]
    latest_id = billed_events[-1]["id"] if billed_events else since
    return jsonify({"events": new_events, "latest_id": latest_id})

@app.route('/change-table', methods=['POST'])
def change_table():
    data = request.json
    current_table = data.get('current_table')
    new_table = data.get('new_table')
    cart_items = data.get('cart_items', [])
    
    if not current_table or not new_table:
        return jsonify({"error": "Missing table numbers"}), 400
    if current_table == new_table:
        return jsonify({"error": "Cannot change to the same table"}), 400
    
    table_orders = get_table_orders()
    if new_table in table_orders:
        return jsonify({"error": "New table already has an active order"}), 400
    
    current_order = table_orders.get(current_table)
    if current_order:
        existing_items = current_order.get('items', [])
        existing_total = current_order.get('total', 0)
        del table_orders[current_table]
    else:
        existing_items = []
        existing_total = 0
    
    combined_items = existing_items + cart_items
    combined_total = existing_total + sum(item['price'] * item['qty'] for item in cart_items)
    
    table_orders[new_table] = {
        'items': combined_items,
        'total': combined_total,
        'last_order_time': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'order_history': current_order.get('order_history', []) if current_order else []
    }
    save_table_orders(table_orders)
    
    return jsonify({
        "status": "success",
        "new_table": new_table,
        "existing_items": combined_items,
        "existing_total": combined_total
    })

# ---------- Remove existing item ----------
@app.route('/api/remove-existing-item', methods=['POST'])
def remove_existing_item():
    # NOTE: this route is protected by the admin/staff PIN entered in the
    # on-screen PIN pad (checked below via is_valid_action_pin), not by the
    # admin/settings login session. Session cookies are per-device, so
    # requiring session['authenticated'] here meant only whichever device
    # had previously logged into Settings could ever use this — a correct
    # PIN typed on any other device was always rejected as "Unauthorized"
    # before it even got checked.
    data = request.json
    table = data.get('table')
    item_index = data.get('item_index')
    pin = data.get('pin', '').strip()

    if not table or item_index is None:
        return jsonify({"error": "Missing table or item index"}), 400

    if not is_valid_action_pin(pin):
        return jsonify({"error": "Invalid PIN"}), 403

    table_orders = get_table_orders()
    if table not in table_orders:
        return jsonify({"error": "No order for this table"}), 404

    order = table_orders[table]
    items = order.get('items', [])
    if item_index < 0 or item_index >= len(items):
        return jsonify({"error": "Invalid item index"}), 400

    removed_item = items.pop(item_index)
    new_total = sum(item['price'] * item['qty'] for item in items)
    order['total'] = new_total

    if not items:
        del table_orders[table]
    else:
        table_orders[table] = order

    save_table_orders(table_orders)

    return jsonify({
        "status": "success",
        "table": table,
        "removed_item": removed_item,
        "new_total": new_total,
        "items": items
    })

# ---------- Cancel entire table order ----------
@app.route('/api/cancel-table', methods=['POST'])
def cancel_table():
    # Same fix as /api/remove-existing-item above: authorize on the
    # admin/staff PIN typed into the dialog, not on a per-device
    # admin/settings login session.
    data = request.json
    table = data.get('table')
    pin = data.get('pin', '').strip()

    if not table:
        return jsonify({"error": "Table number required"}), 400

    if not is_valid_action_pin(pin):
        return jsonify({"error": "Invalid PIN"}), 403

    table_orders = get_table_orders()
    if table not in table_orders:
        return jsonify({"error": "No order found for this table"}), 404

    # Remove the table order entirely (no drawer addition)
    del table_orders[table]
    save_table_orders(table_orders)

    return jsonify({
        "status": "success",
        "message": f"Table {table} order cancelled successfully"
    })

# ---------- Categories API ----------
@app.route('/api/categories', methods=['GET'])
def api_get_categories():
    return jsonify(get_categories())

@app.route('/api/categories/add', methods=['POST'])
def api_add_category():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    name = data.get('name', '').strip()
    if not name:
        return jsonify({"error": "Category name is required"}), 400
    categories = get_categories()
    if name in categories:
        return jsonify({"error": "Category already exists"}), 400
    categories.append(name)
    save_categories(categories)
    return jsonify({"status": "success", "categories": categories})

@app.route('/api/categories/delete', methods=['POST'])
def api_delete_category():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    name = data.get('name', '').strip()
    if not name:
        return jsonify({"error": "Category name is required"}), 400
    categories = get_categories()
    if name not in categories:
        return jsonify({"error": "Category not found"}), 404
    # Check if any menu item uses this category
    menu = get_menu()
    for item in menu:
        if item.get('category') == name:
            return jsonify({"error": f"Cannot delete '{name}' – menu items still use this category."}), 400
    categories.remove(name)
    save_categories(categories)
    return jsonify({"status": "success", "categories": categories})

# ---------- Admin routes ----------
@app.route('/login', methods=['POST'])
def login_post():
    lock_key = 'admin-pin:' + current_account_id()
    wait = login_locked_seconds(lock_key)
    if wait:
        return jsonify({"status": "error", "message": f"Too many wrong tries. Try again in {wait} seconds.", "locked": True}), 429
    entered_pin = request.form.get('pin', '').strip()
    if entered_pin == get_pin():
        clear_failed_logins(lock_key)
        session['authenticated'] = True
        return jsonify({"status": "success"})
    record_failed_login(lock_key)
    return jsonify({"status": "error", "message": "Invalid PIN"}), 401

@app.route('/logout-admin', methods=['POST'])
def logout_admin():
    # Leaving the Admin tab (Lock button / lock screen) ends admin access
    # on this device. The device stays signed into its account.
    session.pop('authenticated', None)
    return jsonify({"status": "success"})

@app.route('/change-pin', methods=['POST'])
def change_pin():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    old_pin = data.get('old_pin', '').strip()
    new_pin = data.get('new_pin', '').strip()
    if old_pin == get_pin() and len(new_pin) == 4 and new_pin.isdigit():
        set_pin(new_pin)
        return jsonify({"status": "success"})
    return jsonify({"error": "Invalid PIN"}), 400

@app.route('/change-staff-pin', methods=['POST'])
def change_staff_pin():
    # Only an admin (already logged in with the admin PIN) can set the
    # staff/worker PIN -- staff themselves shouldn't be able to change it.
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    admin_pin = data.get('admin_pin', '').strip()
    new_staff_pin = data.get('new_staff_pin', '').strip()
    if admin_pin == get_pin() and len(new_staff_pin) == 4 and new_staff_pin.isdigit():
        set_staff_pin(new_staff_pin)
        return jsonify({"status": "success"})
    return jsonify({"error": "Invalid admin PIN"}), 400

@app.route('/admin/add-table', methods=['POST'])
def add_table():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        data = request.json
        if not data:
            return jsonify({"error": "No data provided"}), 400
        table_num = data.get('table_num')
        if not table_num:
            return jsonify({"error": "Missing table number"}), 400
        table_num = str(table_num).strip()
        if not table_num:
            return jsonify({"error": "Table number cannot be empty"}), 400
        
        tables = get_tables()
        if table_num in tables:
            return jsonify({"error": "Table already exists"}), 400
        
        tables.append(table_num)
        tables.sort(key=lambda x: x.zfill(10))
        atomic_write_json(P(TABLES_FILE), tables)
        return jsonify({"status": "success"})
    except Exception as e:
        app.logger.error(f"Error adding table: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/admin/delete-table', methods=['POST'])
def delete_table():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    table_num = request.json.get('table_num')
    tables = get_tables()
    if table_num in tables:
        tables.remove(table_num)
        atomic_write_json(P(TABLES_FILE), tables)
        # An old printed QR for a deleted table must stop working
        with pending_lock:
            qr = get_table_qr()
            if qr.pop(table_num, None) is not None:
                save_table_qr(qr)
    return jsonify({"status": "success"})

@app.route('/admin/add-food', methods=['POST'])
def add_food():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    menu = get_menu()
    
    original_code = data.get('original_code')
    old_photo = None
    # Where the item sits in the menu now. An edited item goes back into
    # this same spot; a brand new item (None) goes to the bottom.
    original_index = None
    if original_code:
        for i, item in enumerate(menu):
            if item['code'] == original_code:
                original_index = i
                old_photo = item.get('photo')
                break
        menu = [item for item in menu if item['code'] != original_code]
    
    new_code = data['code']
    if any(item['code'].lower() == new_code.lower() for item in menu):
        return jsonify({"error": "Item with this code already exists"}), 400
    
    # Get the new fields
    item_type = data.get('type', 'food')  # 'food' or 'beverage'
    category = data.get('category', '').strip()
    if not category:
        return jsonify({"error": "Category is required"}), 400
    
    # Validate that the category exists
    categories = get_categories()
    if category not in categories:
        return jsonify({"error": f"Category '{category}' does not exist"}), 400
    
    if item_type == 'beverage':
        price = data.get('price')
        if price is None or price == '':
            return jsonify({"error": "Price is required for beverage"}), 400
        try:
            price = float(price)
        except ValueError:
            return jsonify({"error": "Invalid price"}), 400
        sizes = {"Standard": price}
        noodles = []
    else:  # food
        sizes = {}
        if data.get('price_s') is not None and data['price_s'] != '':
            sizes['Small'] = float(data['price_s'])
        if data.get('price_m') is not None and data['price_m'] != '':
            sizes['Medium'] = float(data['price_m'])
        if data.get('price_l') is not None and data['price_l'] != '':
            sizes['Large'] = float(data['price_l'])
        if not sizes:
            return jsonify({"error": "At least one size must be provided"}), 400
        noodles = data.get('noodles', [])
    
    new_item = {
        "code": new_code,
        "name": data['name'],
        "type": item_type,
        "category": category,
        "noodles": noodles,
        "sizes": sizes,
        "toppings": data.get('toppings', [])
    }
    if old_photo:
        new_item['photo'] = old_photo
    if original_index is not None:
        menu.insert(original_index, new_item)   # edit: stay in the same place
    else:
        menu.append(new_item)                   # new item: add at the bottom
    atomic_write_json(P(MENU_FILE), menu)
    return jsonify({"status": "success"})

@app.route('/admin/delete-food', methods=['POST'])
def delete_food():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    code = request.json.get('code')
    menu = get_menu()
    removed = next((item for item in menu if item['code'] == code), None)
    menu = [item for item in menu if item['code'] != code]
    atomic_write_json(P(MENU_FILE), menu)
    if removed:
        remove_menu_photo_file(removed.get('photo'))
    return jsonify({"status": "success"})

# ---------- Menu photos ----------
def remove_menu_photo_file(filename):
    if not filename:
        return
    path = os.path.join(MENU_PHOTO_DIR, os.path.basename(filename))
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass

@app.route('/admin/menu-photo', methods=['POST'])
def upload_menu_photo():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    code = str(data.get('code', ''))
    image = str(data.get('image', ''))

    menu = get_menu()
    item = next((m for m in menu if m['code'] == code), None)
    if not item:
        return jsonify({"error": "Menu item not found"}), 404

    match = re.match(r'^data:image/jpeg;base64,(.+)$', image, re.S)
    if not match:
        return jsonify({"error": "Photo must be a JPEG image"}), 400
    try:
        raw = base64.b64decode(match.group(1), validate=True)
    except (ValueError, base64.binascii.Error):
        return jsonify({"error": "Photo file is damaged"}), 400
    if len(raw) > MENU_PHOTO_MAX_BYTES:
        return jsonify({"error": "Photo is too big"}), 400
    if not raw.startswith(b'\xff\xd8'):
        return jsonify({"error": "Photo must be a JPEG image"}), 400

    os.makedirs(MENU_PHOTO_DIR, exist_ok=True)
    # New file name every upload, so phones never show an old cached photo
    safe_code = re.sub(r'[^A-Za-z0-9_-]', '', code) or 'item'
    filename = f"{safe_code}-{uuid.uuid4().hex[:8]}.jpg"
    with open(os.path.join(MENU_PHOTO_DIR, filename), 'wb') as f:
        f.write(raw)

    old = item.get('photo')
    item['photo'] = filename
    atomic_write_json(P(MENU_FILE), menu)
    remove_menu_photo_file(old)
    return jsonify({"status": "success", "photo": filename})

@app.route('/admin/menu-photo/delete', methods=['POST'])
def delete_menu_photo():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    code = str((request.json or {}).get('code', ''))
    menu = get_menu()
    item = next((m for m in menu if m['code'] == code), None)
    if not item:
        return jsonify({"error": "Menu item not found"}), 404
    old = item.pop('photo', None)
    atomic_write_json(P(MENU_FILE), menu)
    remove_menu_photo_file(old)
    return jsonify({"status": "success"})

# ---------- Payment QR (shown at the bottom of the bill) ----------
# Each restaurant uploads its own DuitNow / e-wallet QR in Settings. It is
# kept inside the account's own folder (not in static/), so only devices
# signed into that restaurant can load it.
PAYMENT_QR_MAX_BYTES = 4 * 1024 * 1024
PAYMENT_QR_TYPES = {'png': b'\x89PNG', 'jpeg': b'\xff\xd8'}

def payment_qr_path():
    settings = get_settings()
    name = settings.get('payment_qr_file')
    if not name:
        return None
    path = P(os.path.basename(name))
    return path if os.path.exists(path) else None

@app.route('/api/payment-qr')
def get_payment_qr():
    path = payment_qr_path()
    if not path:
        return jsonify({"error": "No payment QR uploaded"}), 404
    mimetype = 'image/png' if path.endswith('.png') else 'image/jpeg'
    with open(path, 'rb') as f:
        data = f.read()
    return app.response_class(data, mimetype=mimetype)

@app.route('/admin/payment-qr', methods=['POST'])
def upload_payment_qr():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    image = str((request.json or {}).get('image', ''))
    match = re.match(r'^data:image/(png|jpeg);base64,(.+)$', image, re.S)
    if not match:
        return jsonify({"error": "Please choose a PNG or JPG image."}), 400
    kind = match.group(1)
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except (ValueError, base64.binascii.Error):
        return jsonify({"error": "This image file is damaged."}), 400
    if len(raw) > PAYMENT_QR_MAX_BYTES:
        return jsonify({"error": "This image is too big. Please use one under 4 MB."}), 400
    if not raw.startswith(PAYMENT_QR_TYPES[kind]):
        return jsonify({"error": "Please choose a PNG or JPG image."}), 400

    old = payment_qr_path()
    filename = 'payment_qr.png' if kind == 'png' else 'payment_qr.jpg'
    tmp = P('.' + filename + '.tmp')
    with open(tmp, 'wb') as f:
        f.write(raw)
    os.replace(tmp, P(filename))
    if old and os.path.basename(old) != filename:
        try:
            os.remove(old)
        except OSError:
            pass

    settings = get_settings()
    settings['payment_qr_file'] = filename
    settings['payment_qr_version'] = uuid.uuid4().hex[:8]   # makes screens load the new image
    settings.pop('powered_by', None)
    atomic_write_json(P(SETTINGS_FILE), settings)
    return jsonify({"status": "success", "payment_qr_version": settings['payment_qr_version']})

@app.route('/admin/payment-qr/delete', methods=['POST'])
def delete_payment_qr():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    old = payment_qr_path()
    if old:
        try:
            os.remove(old)
        except OSError:
            pass
    settings = get_settings()
    settings.pop('payment_qr_file', None)
    settings.pop('payment_qr_version', None)
    settings.pop('powered_by', None)
    atomic_write_json(P(SETTINGS_FILE), settings)
    return jsonify({"status": "success"})

# ---------- Discounts / vouchers ----------
# The admin creates codes (e.g. MEMBER10 = 10% off, CNY5 = RM5 off) in
# Admin > + > Discounts & Vouchers. At the bill window the cashier types a
# code and the bill is reduced. Each account has its own codes.
DISCOUNT_CODE_RE = re.compile(r'^[A-Z0-9_-]{3,20}$')

def get_discounts():
    return safe_json_load(P(DISCOUNTS_FILE), [])

def save_discounts(discounts):
    atomic_write_json(P(DISCOUNTS_FILE), discounts)

@app.route('/api/discounts', methods=['GET'])
def list_discounts():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"discounts": get_discounts()})

@app.route('/api/discounts', methods=['POST'])
def create_discount():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    name = str(data.get('name', '')).strip()
    code = str(data.get('code', '')).strip().upper()
    kind = data.get('type')
    try:
        value = round(float(data.get('value')), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Please enter a discount amount."}), 400

    if not name or len(name) > 40:
        return jsonify({"error": "Please enter a name (up to 40 characters)."}), 400
    if not DISCOUNT_CODE_RE.match(code):
        return jsonify({"error": "Code must be 3-20 letters or numbers (no spaces)."}), 400
    if kind not in ('percent', 'amount'):
        return jsonify({"error": "Please choose % off or amount off."}), 400
    if kind == 'percent' and not (0 < value <= 100):
        return jsonify({"error": "Percent off must be between 1 and 100."}), 400
    if kind == 'amount' and value <= 0:
        return jsonify({"error": "Amount off must be more than 0."}), 400

    discounts = get_discounts()
    if any(d.get('code') == code for d in discounts):
        return jsonify({"error": "That code already exists."}), 400
    discount = {
        'id': uuid.uuid4().hex[:10],
        'name': name,
        'code': code,
        'type': kind,
        'value': value,
        'uses': 0,
        'created_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }
    discounts.append(discount)
    save_discounts(discounts)
    return jsonify({"status": "success", "discount": discount})

@app.route('/api/discounts/delete', methods=['POST'])
def delete_discount():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    discount_id = (request.json or {}).get('id')
    discounts = get_discounts()
    remaining = [d for d in discounts if d.get('id') != discount_id]
    if len(remaining) == len(discounts):
        return jsonify({"error": "Discount not found."}), 404
    save_discounts(remaining)
    return jsonify({"status": "success"})

def _update_saved_receipt(receipt_id, change):
    """Applies change(receipt) to the bill in both the order history and
    the earnings log, so reports and history both see the discount."""
    found = None
    history = get_receipt_history()
    for r in history:
        if r.get('id') == receipt_id:
            change(r)
            found = r
    if found:
        save_receipt_history(history)
    log = get_earnings_log()
    log_hit = False
    for r in log:
        if r.get('id') == receipt_id:
            change(r)
            log_hit = True
            found = found or r
    if log_hit:
        save_earnings_log(log)
    for e in billed_events_for():
        if e.get('receipt', {}).get('id') == receipt_id:
            change(e['receipt'])
    return found

@app.route('/api/apply-discount', methods=['POST'])
def apply_discount():
    """Puts a discount code on a bill that was just finalized (or takes it
    off when code is empty). Any staff tablet on the account can do this."""
    data = request.json or {}
    receipt_id = data.get('receipt_id')
    code = str(data.get('code', '')).strip().upper()

    receipt = next((r for r in get_receipt_history() if r.get('id') == receipt_id), None)
    if not receipt:
        receipt = next((r for r in get_earnings_log() if r.get('id') == receipt_id), None)
    if not receipt:
        return jsonify({"error": "This bill could not be found."}), 404

    subtotal = round(float(receipt.get('subtotal', receipt.get('total', 0)) or 0), 2)
    old_amount = round(float((receipt.get('discount') or {}).get('amount', 0) or 0), 2)

    discount_info = None
    discounts = get_discounts()
    if code:
        match = next((d for d in discounts if d.get('code') == code), None)
        if not match:
            return jsonify({"error": "This code doesn't exist."}), 404
        if match['type'] == 'percent':
            amount = round(subtotal * match['value'] / 100, 2)
        else:
            amount = round(min(match['value'], subtotal), 2)
        discount_info = {
            'code': match['code'],
            'name': match['name'],
            'type': match['type'],
            'value': match['value'],
            'amount': amount
        }
        if (receipt.get('discount') or {}).get('code') != match['code']:
            match['uses'] = int(match.get('uses', 0)) + 1
            save_discounts(discounts)
    new_amount = discount_info['amount'] if discount_info else 0.0

    new_tax_lines = compute_tax_lines(round(subtotal - new_amount, 2))

    def change(r):
        r['subtotal'] = subtotal
        r['total'] = round(subtotal - new_amount, 2)
        r['tax_lines'] = new_tax_lines
        if discount_info:
            r['discount'] = dict(discount_info)
        else:
            r.pop('discount', None)

    updated = _update_saved_receipt(receipt_id, change)

    # The drawer got the full amount when the bill was finalized; adjust it
    # by the difference (same rule as billing: only while the drawer is open).
    drawer = get_drawer()
    if drawer.get('is_open') and new_amount != old_amount:
        drawer['current_balance'] = round(drawer['current_balance'] - (new_amount - old_amount), 2)
        save_drawer(drawer)

    return jsonify({"status": "success", "receipt": updated})

# ---------- E-Invoice (Phase 1: collect + export, no LHDN connection yet) ----------
# Every bill gets a "Request e-Invoice" QR. A customer who needs their own
# e-invoice scans it (same month only) and fills in their details. At month
# end the restaurant downloads:
#   - the consolidated list (all bills nobody asked for), and
#   - the individual requests,
# and submits them in the MyInvois portal. Phase 2 will send them by API.
import csv
import io

MALAYSIA_STATES = {
    '01': 'Johor', '02': 'Kedah', '03': 'Kelantan', '04': 'Melaka', '05': 'Negeri Sembilan',
    '06': 'Pahang', '07': 'Pulau Pinang', '08': 'Perak', '09': 'Perlis', '10': 'Selangor',
    '11': 'Terengganu', '12': 'Sabah', '13': 'Sarawak', '14': 'Wilayah Persekutuan Kuala Lumpur',
    '15': 'Wilayah Persekutuan Labuan', '16': 'Wilayah Persekutuan Putrajaya'
}
EINVOICE_ID_TYPES = ('NRIC', 'BRN', 'PASSPORT', 'ARMY')
EINVOICE_FIELDS = ('tin', 'brn', 'sst_no', 'msic', 'activity', 'address', 'postcode',
                   'city', 'state', 'phone', 'email')
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

def compute_tax_lines(taxable):
    """Same sum the bill screen shows: each enabled tax on the amount
    after discount, rounded to 2 decimals."""
    tax = get_tax()
    if not tax.get('enabled'):
        return []
    lines = []
    for t in tax.get('taxes', []):
        try:
            pct = float(t.get('percentage', 0))
        except (TypeError, ValueError):
            continue
        lines.append({'name': t.get('name', 'Tax'), 'percentage': pct,
                      'amount': round(float(taxable or 0) * pct / 100, 2)})
    return lines

def get_einvoice_settings():
    return safe_json_load(P(EINVOICE_FILE), {'enabled': False})

def get_einvoice_requests():
    return safe_json_load(P(EINVOICE_REQUESTS_FILE), [])

def save_einvoice_requests(reqs):
    atomic_write_json(P(EINVOICE_REQUESTS_FILE), reqs)

def receipt_amounts(r):
    """subtotal (before discount), discount, taxable, tax, grand total."""
    subtotal = round(float(r.get('subtotal', r.get('total', 0)) or 0), 2)
    discount = round(float((r.get('discount') or {}).get('amount', 0) or 0), 2)
    taxable = round(float(r.get('total', 0) or 0), 2)
    lines = r.get('tax_lines')
    if lines is None:                      # bills from before this update
        lines = compute_tax_lines(taxable)
    tax = round(sum(float(l.get('amount', 0) or 0) for l in lines), 2)
    return {'subtotal': subtotal, 'discount': discount, 'taxable': taxable,
            'tax': tax, 'grand_total': round(taxable + tax, 2), 'tax_lines': lines}

def find_receipt_by_einvoice_token(token):
    for r in get_earnings_log():
        if r.get('einvoice_token') and secrets.compare_digest(str(r['einvoice_token']), str(token)):
            return r
    return None

# --- Admin: restaurant's e-invoice details ---
@app.route('/api/einvoice/settings', methods=['GET'])
def einvoice_settings_get():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"settings": get_einvoice_settings(), "states": MALAYSIA_STATES})

@app.route('/api/einvoice/settings', methods=['POST'])
def einvoice_settings_save():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    cfg = get_einvoice_settings()
    for key in EINVOICE_FIELDS:
        cfg[key] = str(data.get(key, '') or '').strip()[:200]
    cfg['tin'] = cfg['tin'].upper().replace(' ', '')
    cfg['enabled'] = bool(data.get('enabled'))
    if cfg['enabled']:
        missing = [label for key, label in (('tin', 'TIN'), ('brn', 'SSM / BRN number'),
                   ('msic', 'MSIC code'), ('address', 'Address'), ('postcode', 'Postcode'),
                   ('city', 'City'), ('state', 'State'), ('phone', 'Phone'), ('email', 'Email'))
                   if not cfg.get(key)]
        if missing:
            return jsonify({"error": "Please fill in: " + ', '.join(missing)}), 400
        if cfg['state'] not in MALAYSIA_STATES:
            return jsonify({"error": "Please choose a state."}), 400
        if not EMAIL_RE.match(cfg['email']):
            return jsonify({"error": "Please enter a valid email."}), 400
    atomic_write_json(P(EINVOICE_FILE), cfg)
    return jsonify({"status": "success", "settings": cfg})

# --- Admin: month summary, requests, CSV downloads ---
def _month_arg():
    month = str(request.args.get('month') or datetime.now().strftime('%Y-%m'))
    if not re.match(r'^\d{4}-\d{2}$', month):
        month = datetime.now().strftime('%Y-%m')
    return month

def _month_data(month):
    receipts = [r for r in get_earnings_log() if str(r.get('timestamp', '')).startswith(month)]
    reqs = [q for q in get_einvoice_requests() if str(q.get('bill_date', '')).startswith(month)]
    requested_ids = {q.get('receipt_id') for q in reqs}
    consolidated = [r for r in receipts if r.get('id') not in requested_ids]
    return receipts, reqs, consolidated

@app.route('/api/einvoice/summary', methods=['GET'])
def einvoice_summary():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    month = _month_arg()
    receipts, reqs, consolidated = _month_data(month)
    cons_total = round(sum(receipt_amounts(r)['grand_total'] for r in consolidated), 2)
    y, m = map(int, month.split('-'))
    nxt = datetime(y + (m == 12), (m % 12) + 1, 7)
    return jsonify({
        "month": month,
        "bills": len(receipts),
        "consolidated_count": len(consolidated),
        "consolidated_total": cons_total,
        "deadline": nxt.strftime('%Y-%m-%d'),
        "requests": sorted(reqs, key=lambda q: q.get('requested_at', ''), reverse=True)
    })

@app.route('/api/einvoice/requests/status', methods=['POST'])
def einvoice_request_status():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    reqs = get_einvoice_requests()
    for q in reqs:
        if q.get('id') == data.get('id'):
            q['status'] = 'submitted' if data.get('status') == 'submitted' else 'pending'
            q['lhdn_uuid'] = str(data.get('lhdn_uuid', q.get('lhdn_uuid', '')) or '').strip()[:60]
            save_einvoice_requests(reqs)
            return jsonify({"status": "success", "request": q})
    return jsonify({"error": "Request not found."}), 404

def _csv_response(rows, filename):
    buf = io.StringIO()
    buf.write('﻿')                    # so Excel opens it with the right characters
    csv.writer(buf).writerows(rows)
    resp = app.response_class(buf.getvalue(), mimetype='text/csv')
    resp.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp

@app.route('/api/einvoice/export', methods=['GET'])
def einvoice_export():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    month = _month_arg()
    kind = request.args.get('kind', 'consolidated')
    receipts, reqs, consolidated = _month_data(month)
    cfg = get_einvoice_settings()
    name = get_settings().get('restaurant_name', '')

    if kind == 'requests':
        rows = [['Requested At', 'Receipt No', 'Bill Date', 'Buyer Type', 'Buyer Name', 'Buyer TIN',
                 'ID Type', 'ID Number', 'Buyer SST No', 'Email', 'Phone', 'Address', 'Postcode',
                 'City', 'State', 'Subtotal', 'Discount', 'Tax', 'Total', 'Items', 'Status', 'LHDN UUID']]
        for q in sorted(reqs, key=lambda q: q.get('requested_at', '')):
            b = q.get('buyer', {})
            a = q.get('amounts', {})
            rows.append([q.get('requested_at'), q.get('receipt_id'), q.get('bill_date'), b.get('type'),
                         b.get('name'), b.get('tin'), b.get('id_type'), b.get('id_no'), b.get('sst_no'),
                         b.get('email'), b.get('phone'), b.get('address'), b.get('postcode'), b.get('city'),
                         MALAYSIA_STATES.get(b.get('state'), b.get('state')),
                         f"{a.get('subtotal', 0):.2f}", f"{a.get('discount', 0):.2f}", f"{a.get('tax', 0):.2f}",
                         f"{a.get('grand_total', 0):.2f}", q.get('items_text', ''), q.get('status'),
                         q.get('lhdn_uuid', '')])
        return _csv_response(rows, f"einvoice-requests-{month}.csv")

    # Consolidated: one line per bill nobody asked an e-invoice for.
    rows = [['Consolidated e-Invoice', month],
            ['Supplier', name],
            ['Supplier TIN', cfg.get('tin', '')],
            ['Supplier SSM / BRN', cfg.get('brn', '')],
            ['Buyer', 'General Public'],
            ['Buyer TIN', 'EI00000000010'],
            [],
            ['Receipt No', 'Date', 'Table', 'Subtotal', 'Discount', 'Taxable Amount', 'Tax', 'Total']]
    totals = {'subtotal': 0, 'discount': 0, 'taxable': 0, 'tax': 0, 'grand_total': 0}
    for r in sorted(consolidated, key=lambda r: r.get('timestamp', '')):
        a = receipt_amounts(r)
        for k in totals:
            totals[k] += a[k]
        rows.append([r.get('id'), r.get('timestamp'), r.get('table'), f"{a['subtotal']:.2f}",
                     f"{a['discount']:.2f}", f"{a['taxable']:.2f}", f"{a['tax']:.2f}", f"{a['grand_total']:.2f}"])
    rows.append(['TOTAL', f"{len(consolidated)} bills", '', f"{totals['subtotal']:.2f}",
                 f"{totals['discount']:.2f}", f"{totals['taxable']:.2f}", f"{totals['tax']:.2f}",
                 f"{totals['grand_total']:.2f}"])
    return _csv_response(rows, f"einvoice-consolidated-{month}.csv")

# --- Customer: request page (public, opened from the QR on the bill) ---
@app.route('/einvoice/<token>')
def einvoice_request_page(token):
    return render_template('einvoice.html', token=token)

def _request_state(receipt):
    if not current_account_id() or not receipt:
        return 'invalid'
    if not get_einvoice_settings().get('enabled'):
        return 'disabled'
    if any(q.get('receipt_id') == receipt.get('id') for q in get_einvoice_requests()):
        return 'requested'
    if not str(receipt.get('timestamp', '')).startswith(datetime.now().strftime('%Y-%m')):
        return 'expired'
    return 'open'

@app.route('/api/einvoice-request/<token>', methods=['GET'])
def einvoice_request_info(token):
    receipt = find_receipt_by_einvoice_token(token) if current_account_id() else None
    state = _request_state(receipt)
    if state == 'invalid':
        return jsonify({"state": state}), 404
    settings = get_settings()
    a = receipt_amounts(receipt)
    return jsonify({
        "state": state,
        "restaurant_name": settings.get('restaurant_name', ''),
        "currency": settings.get('currency', 'RM'),
        "receipt_no": receipt.get('id'),
        "bill_date": receipt.get('timestamp'),
        "total": a['grand_total'],
        "states": MALAYSIA_STATES
    })

@app.route('/api/einvoice-request/<token>', methods=['POST'])
def einvoice_request_submit(token):
    receipt = find_receipt_by_einvoice_token(token) if current_account_id() else None
    state = _request_state(receipt)
    if state != 'open':
        return jsonify({"error": state}), 400
    d = request.json or {}
    get = lambda k, n=150: str(d.get(k, '') or '').strip()[:n]
    buyer = {
        'type': 'company' if d.get('type') == 'company' else 'individual',
        'name': get('name'), 'tin': get('tin', 20).upper().replace(' ', ''),
        'id_type': get('id_type', 10).upper(), 'id_no': get('id_no', 30).replace(' ', ''),
        'sst_no': get('sst_no', 40), 'email': get('email', 120), 'phone': get('phone', 20),
        'address': get('address', 200), 'postcode': get('postcode', 10), 'city': get('city', 60),
        'state': get('state', 2)
    }
    if not buyer['name']:
        return jsonify({"error": "name"}), 400
    if buyer['type'] == 'company' and not buyer['tin']:
        return jsonify({"error": "tin_required"}), 400
    if buyer['tin'] and not re.match(r'^[A-Z0-9]{5,20}$', buyer['tin']):
        return jsonify({"error": "tin"}), 400
    if buyer['id_type'] not in EINVOICE_ID_TYPES or not buyer['id_no']:
        return jsonify({"error": "id"}), 400
    if not EMAIL_RE.match(buyer['email']):
        return jsonify({"error": "email"}), 400
    if not re.match(r'^[0-9+\- ]{7,20}$', buyer['phone']):
        return jsonify({"error": "phone"}), 400
    if not buyer['address'] or not buyer['city'] or buyer['state'] not in MALAYSIA_STATES or not re.match(r'^\d{5}$', buyer['postcode']):
        return jsonify({"error": "address"}), 400

    items_text = ' | '.join(f"{i.get('name')} ({i.get('size')}) x{i.get('qty')} @ {float(i.get('price', 0)):.2f}"
                            for i in receipt.get('items', []))
    reqs = get_einvoice_requests()
    reqs.append({
        'id': uuid.uuid4().hex[:12],
        'receipt_id': receipt.get('id'),
        'bill_date': receipt.get('timestamp'),
        'requested_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'buyer': buyer,
        'amounts': receipt_amounts(receipt),
        'items_text': items_text,
        'status': 'pending',
        'lhdn_uuid': ''
    })
    save_einvoice_requests(reqs)
    return jsonify({"status": "success"})

@app.route('/admin/reorder-menu', methods=['POST'])
def reorder_menu():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    category = data.get('category')
    codes = data.get('codes') or []
    if not category or not codes:
        return jsonify({"error": "Missing category or codes"}), 400

    menu = get_menu()
    order_map = {code: i for i, code in enumerate(codes)}

    # Only reorder items within this category — pull them out, sort by the
    # order the admin dragged them into, then drop them back into the same
    # positions in the overall list so other categories are untouched.
    positions = [i for i, item in enumerate(menu) if item.get('category') == category]
    items_in_cat = [menu[i] for i in positions]
    items_in_cat.sort(key=lambda it: order_map.get(it['code'], len(codes)))

    for pos, item in zip(positions, items_in_cat):
        menu[pos] = item

    atomic_write_json(P(MENU_FILE), menu)
    return jsonify({"status": "success"})

# ---------- Drawer and Clear History ----------
def compute_session_sales_total(drawer):
    """Total of every sale rung up since the drawer was opened. This is the
    figure "Today's Earnings" should reflect — it deliberately ignores manual
    cash-drawer adjustments (add/deduct), since those are corrections to the
    physical cash count, not profit from selling anything."""
    opened_at = drawer.get('opened_at')
    earnings_log = get_earnings_log()
    session_sales = [r for r in earnings_log if not opened_at or r.get('timestamp', '') >= opened_at]
    total_sales = sum(r.get('total', 0) or 0 for r in session_sales)
    return total_sales, session_sales

@app.route('/api/drawer', methods=['GET'])
def get_drawer_status():
    drawer = get_drawer()
    result = dict(drawer)
    if drawer.get('is_open'):
        total_sales, session_sales = compute_session_sales_total(drawer)
        result['total_sales'] = total_sales
        result['earnings'] = total_sales
        result['sales_count'] = len(session_sales)
    return jsonify(result)

@app.route('/api/drawer/open', methods=['POST'])
def open_drawer():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    initial_amount = data.get('initial_amount', 0.0)
    try:
        initial_amount = float(initial_amount)
        if initial_amount < 0:
            return jsonify({"error": "Initial amount cannot be negative"}), 400
    except ValueError:
        return jsonify({"error": "Invalid amount"}), 400

    drawer = get_drawer()
    if drawer['is_open']:
        return jsonify({"error": "Drawer is already open"}), 400

    drawer['is_open'] = True
    drawer['initial_amount'] = initial_amount
    drawer['current_balance'] = initial_amount
    # Marks the start of this business-day session, so Close Day can report
    # only the adjustments/sales that happened since this open (not ones
    # left over from a previous day).
    drawer['opened_at'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_drawer(drawer)
    return jsonify({"status": "success", "drawer": drawer})

@app.route('/api/drawer/close', methods=['POST'])
def close_drawer():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    drawer = get_drawer()
    if not drawer['is_open']:
        return jsonify({"error": "Drawer is already closed"}), 400

    opened_at = drawer.get('opened_at')

    # Only the adjustments made during this session (since the drawer was
    # opened) belong in today's summary — anything older is a previous day.
    all_adjustments = drawer.get('adjustments', [])
    session_adjustments = [a for a in all_adjustments if not opened_at or a.get('timestamp', '') >= opened_at]
    added = [a for a in session_adjustments if a.get('type') == 'add']
    deducted = [a for a in session_adjustments if a.get('type') == 'subtract']

    # Total sales = every bill finalized since the drawer was opened.
    # "Today's Earnings" is this figure and this figure only — manual cash
    # adjustments change the drawer's cash balance but are not sales, so
    # they must never move earnings/profit up or down.
    total_sales, session_sales = compute_session_sales_total(drawer)
    earnings = total_sales

    result = {
        "status": "success",
        "opened_at": opened_at,
        "closed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "initial_amount": drawer['initial_amount'],
        "current_balance": drawer['current_balance'],
        "earnings": earnings,
        "total_sales": total_sales,
        "order_count": len(session_sales),
        "added": added,
        "deducted": deducted
    }

    # Archive every close-day summary permanently so past day-end reports
    # can be looked back on later, independent of receipt/order history.
    close_log = safe_json_load(P(CLOSE_DAY_LOG_FILE), [])
    close_log.append(result)
    atomic_write_json(P(CLOSE_DAY_LOG_FILE), close_log)

    drawer['initial_amount'] = 0.0
    drawer['current_balance'] = 0.0
    drawer['is_open'] = False
    drawer['opened_at'] = None
    save_drawer(drawer)
    return jsonify(result)

@app.route('/api/drawer/adjust', methods=['POST'])
def adjust_drawer():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}

    try:
        amount = float(data.get('amount', 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount"}), 400
    if amount <= 0:
        return jsonify({"error": "Amount must be a positive number"}), 400

    reason = (data.get('reason') or '').strip()

    adjust_type = (data.get('type') or 'subtract').strip().lower()
    if adjust_type not in ('add', 'subtract'):
        return jsonify({"error": "Invalid adjustment type"}), 400

    drawer = get_drawer()
    if not drawer['is_open']:
        return jsonify({"error": "Drawer is closed — open it first"}), 400

    if adjust_type == 'subtract':
        if amount > drawer['current_balance']:
            return jsonify({"error": f"Amount exceeds current drawer balance ({drawer['current_balance']:.2f})"}), 400
        drawer['current_balance'] -= amount
        # The initial (opening) amount is never touched by adjustments —
        # add/subtract corrections only affect the current balance, so the
        # opening float stays exactly what the user entered when they
        # opened the drawer.
        signed_amount = -amount
    else:
        drawer['current_balance'] += amount
        signed_amount = amount

    drawer.setdefault('adjustments', []).append({
        'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'amount': signed_amount,
        'type': adjust_type,
        'reason': reason,
        'resulting_balance': drawer['current_balance']
    })
    save_drawer(drawer)
    result_drawer = dict(drawer)
    total_sales, session_sales = compute_session_sales_total(drawer)
    result_drawer['total_sales'] = total_sales
    # "Today's Earnings" reflects sales only — an add/subtract adjustment
    # changes current_balance above but must never move this figure.
    result_drawer['earnings'] = total_sales
    result_drawer['sales_count'] = len(session_sales)
    return jsonify({"status": "success", "drawer": result_drawer})

@app.route('/api/re-enter-order', methods=['POST'])
def re_enter_order():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    receipt_id = data.get('receipt_id')

    history = get_receipt_history()
    receipt = next((r for r in history if r.get('id') == receipt_id), None)
    if not receipt:
        return jsonify({"status": "error", "message": "Receipt not found"}), 404

    table_num = receipt['table']
    table_orders = get_table_orders()

    # Block re-entering into a table that already has an active order —
    # the person needs to bill/clear that order first. This is checked
    # here (not just client-side) so a race condition can't silently
    # merge two unrelated orders together.
    existing = table_orders.get(table_num)
    is_active = existing and ((existing.get('items') and len(existing['items']) > 0) or existing.get('total', 0) > 0)
    if is_active:
        return jsonify({
            "status": "table_active",
            "message": f"Table {table_num} already has an active order. Please bill or clear that order first before re-entering this one."
        }), 409

    # A discounted bill goes back on the table at its full price; the
    # discount can be entered again when it's billed again.
    full_total = receipt.get('subtotal', receipt['total'])
    table_orders[table_num] = {
        'items': receipt['items'],
        'total': full_total,
        'last_order_time': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'order_history': [{
            'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            'items': receipt['items'],
            'subtotal': full_total
        }]
    }
    save_table_orders(table_orders)

    # The order is going back on the table to be re-processed, so it's no
    # longer a completed sale — remove it from history and back its total
    # out of the drawer (same as deleting it) so it isn't double-counted
    # in the drawer when it gets billed again.
    history = [r for r in history if r.get('id') != receipt_id]
    save_receipt_history(history)

    # Also remove it from the permanent earnings log. Without this, the
    # ORIGINAL bill stays logged as a sale AND a second entry gets appended
    # when the re-entered order is billed again — silently inflating
    # "Total Sales" / "Today's Earnings" by the order's amount every time
    # it's re-entered and re-billed.
    earnings_log = get_earnings_log()
    earnings_log = [r for r in earnings_log if r.get('id') != receipt_id]
    save_earnings_log(earnings_log)

    total = receipt.get('total', 0) or 0
    drawer = get_drawer()
    # Only touch the drawer if it's currently open — mirrors the guard in
    # /bill-table (which only adds a sale's total `if drawer['is_open']`).
    # Previously this subtracted unconditionally: if the drawer happened to
    # be closed at the moment of re-entering, current_balance still got
    # lowered behind the scenes. Then when the order was billed again later
    # (drawer now open), bill_table's addition just cancelled out that
    # earlier phantom subtraction instead of actually growing the balance —
    # which looked like "the final bill amount never gets added".
    if drawer['is_open']:
        drawer['current_balance'] -= total
        save_drawer(drawer)

    return jsonify({"status": "success", "table": table_num, "resulting_balance": drawer['current_balance']})

@app.route('/api/printer-host-status', methods=['GET'])
def printer_host_status():
    online = False
    last_seen = printer_host_last_seen.get(current_account_id())
    if last_seen is not None:
        online = (datetime.now() - last_seen) < timedelta(seconds=PRINTER_HOST_TIMEOUT_SECONDS)
    return jsonify({"online": online})

@app.route('/api/print-queue', methods=['POST'])
def submit_print_job():
    payload = request.json or {}
    bytes_b64 = payload.get('bytes_b64')
    kind = payload.get('kind')
    receipt_data = payload.get('data')

    if not bytes_b64 and not (kind and receipt_data is not None):
        return jsonify({"status": "error", "message": "Missing bytes_b64 or kind/data"}), 400

    job = {
        'id': str(uuid.uuid4()),
        'created_at': time.time()
    }
    if bytes_b64:
        job['bytes_b64'] = bytes_b64
    else:
        job['kind'] = kind
        job['data'] = receipt_data

    with print_queue_lock:
        print_queue_for().append(job)
    return jsonify({"status": "success", "job_id": job['id']})

@app.route('/api/print-queue', methods=['GET'])
def get_print_queue():
    # Only the printer host device should be calling this — treat every
    # poll as a heartbeat so other devices can tell if a host is online.
    printer_host_last_seen[current_account_id()] = datetime.now()

    # Drop jobs older than 2 minutes so a crashed/offline host doesn't
    # leave a huge backlog that all fires at once when it reconnects.
    cutoff = time.time() - 120
    with print_queue_lock:
        queue = print_queue_for()
        queue[:] = [j for j in queue if j['created_at'] >= cutoff]
        jobs = list(queue)

    return jsonify({"jobs": jobs})

@app.route('/api/print-queue/complete', methods=['POST'])
def complete_print_job():
    data = request.json
    job_id = data.get('id')
    with print_queue_lock:
        queue = print_queue_for()
        queue[:] = [j for j in queue if j['id'] != job_id]
    return jsonify({"status": "success"})

@app.route('/api/delete-receipt', methods=['POST'])
def delete_receipt():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json or {}
    receipt_id = data.get('receipt_id')
    if not receipt_id:
        return jsonify({"status": "error", "message": "Missing receipt_id"}), 400

    history = get_receipt_history()
    receipt = next((r for r in history if r.get('id') == receipt_id), None)
    if not receipt:
        return jsonify({"status": "error", "message": "Receipt not found"}), 404

    history = [r for r in history if r.get('id') != receipt_id]
    save_receipt_history(history)

    # Also remove it from the permanent earnings log — a deleted/voided
    # receipt's amount is backed out of the drawer below, so it must not
    # keep counting toward "Total Sales" / "Today's Earnings" either.
    earnings_log = get_earnings_log()
    earnings_log = [r for r in earnings_log if r.get('id') != receipt_id]
    save_earnings_log(earnings_log)

    total = receipt.get('total', 0) or 0
    drawer = get_drawer()
    # Same guard as re-enter-order/bill-table: don't touch the balance if
    # the drawer isn't currently open, so a delete can't quietly create a
    # phantom adjustment that later cancels out a real one.
    if drawer['is_open']:
        drawer['current_balance'] -= total
        save_drawer(drawer)

    return jsonify({"status": "success", "resulting_balance": drawer['current_balance']})

# Manual "Clear History" button. Works any time (same as before), and it
# also writes a CLEARED line into history_clear_log.txt, so the automatic
# 7-day countdown restarts from the moment the button was pressed.
@app.route('/api/clear-history', methods=['POST'])
def clear_history():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401

    # Wait briefly if the background auto-clear is running right now.
    got_lock = False
    for _ in range(20):
        if _acquire_history_clear_lock():
            got_lock = True
            break
        time.sleep(0.25)
    if not got_lock:
        return jsonify({"error": "History is being cleared right now, try again"}), 409

    try:
        now = datetime.now()
        cleared_count = len(get_receipt_history())
        with open(P(ORDERS_FILE), 'w', encoding='utf-8') as f:
            f.write('')
        save_receipt_history([])
        save_table_orders({})
        _write_clear_log(now, 'CLEARED', f'Manual clear (button) - {cleared_count} receipt(s) removed')
    finally:
        _release_history_clear_lock()
    return jsonify({"status": "success"})

# ---------- Tax API ----------
@app.route('/api/tax', methods=['GET'])
def api_get_tax():
    return jsonify(get_tax())

@app.route('/api/tax', methods=['POST'])
def api_update_tax():
    if not session.get('authenticated'):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid data"}), 400
    enabled = data.get('enabled')
    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled must be boolean"}), 400
    taxes = data.get('taxes', [])
    if not isinstance(taxes, list):
        return jsonify({"error": "taxes must be an array"}), 400
    for tax in taxes:
        if not isinstance(tax, dict) or 'name' not in tax or 'percentage' not in tax:
            return jsonify({"error": "Each tax must have 'name' and 'percentage'"}), 400
        if not isinstance(tax['percentage'], (int, float)) or tax['percentage'] <= 0:
            return jsonify({"error": "Tax percentage must be a positive number"}), 400
    save_tax({"enabled": enabled, "taxes": taxes})
    return jsonify({"status": "success"})
    

# ===============================================================
# QR SELF-ORDERING ROUTES
# ===============================================================

# ---------- Staff: get / replace a table's QR ----------
@app.route('/api/table-qr/<table_num>', methods=['GET'])
def api_get_table_qr(table_num):
    if table_num not in get_tables():
        return jsonify({"error": "Table not found"}), 404
    with pending_lock:
        qr = get_table_qr()
        if not qr.get(table_num):
            qr[table_num] = secrets.token_urlsafe(9)
            save_table_qr(qr)
        token = qr[table_num]
    return jsonify({"table": table_num, "token": token, "url": build_order_url(token)})

@app.route('/api/table-qr/<table_num>/regenerate', methods=['POST'])
def api_regenerate_table_qr(table_num):
    # Makes a brand new code. The old printed QR stops working.
    if table_num not in get_tables():
        return jsonify({"error": "Table not found"}), 404
    with pending_lock:
        qr = get_table_qr()
        qr[table_num] = secrets.token_urlsafe(9)
        save_table_qr(qr)
        token = qr[table_num]
    return jsonify({"table": table_num, "token": token, "url": build_order_url(token)})

# ---------- Customer: menu page ----------
@app.route('/order/<token>')
def customer_order_page(token):
    if not table_for_token(token):
        return render_template('customer.html', token=''), 404
    return render_template('customer.html', token=token)

@app.route('/api/customer/<token>/menu')
def customer_menu(token):
    table_num = table_for_token(token)
    if not table_num:
        return jsonify({"error": "This QR code is no longer valid."}), 404
    settings = get_settings()
    return jsonify({
        "table": table_num,
        "restaurant_name": settings.get('restaurant_name', ''),
        "currency": settings.get('currency', '$'),
        "categories": get_categories(),
        "menu": get_menu(),
        "open": bool(get_drawer().get('is_open')),
        # The staff system's language. The customer page starts in this
        # language until the customer picks another one with the globe.
        "language": settings.get('language', 'en')
    })

@app.route('/api/customer/<token>/submit', methods=['POST'])
def customer_submit(token):
    table_num = table_for_token(token)
    if not table_num:
        return jsonify({"error": "This QR code is no longer valid. Please ask our staff for help."}), 404
    if not get_drawer().get('is_open'):
        return jsonify({"error": "Sorry, we're not taking orders right now. Please ask our staff."}), 403

    data = request.json or {}
    raw_items = data.get('items')
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({"error": "Your order is empty."}), 400
    if len(raw_items) > MAX_LINES_PER_ORDER:
        return jsonify({"error": "That's a very big order. Please split it or ask our staff."}), 400

    menu_by_code = {m.get('code'): m for m in get_menu()}
    try:
        items = [build_customer_item(r, menu_by_code) for r in raw_items]
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    total = round(sum(i['price'] * i['qty'] for i in items), 2)

    with pending_lock:
        pending = get_pending_orders()
        waiting = pending.get(table_num, [])
        if len(waiting) >= MAX_PENDING_PER_TABLE:
            return jsonify({"error": "You already have orders waiting. Please wait for our staff to confirm them."}), 429
        order = {
            'id': uuid.uuid4().hex,
            'items': items,
            'total': total,
            'submitted_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        waiting.append(order)
        pending[table_num] = waiting
        save_pending_orders(pending)

    return jsonify({"status": "success", "order_id": order['id'], "total": total})

@app.route('/api/customer/<token>/status')
def customer_order_status(token):
    table_num = table_for_token(token)
    if not table_num:
        return jsonify({"error": "This QR code is no longer valid."}), 404
    ids = [i for i in request.args.get('ids', '').split(',') if i][:20]
    waiting_ids = {o.get('id') for o in get_pending_orders().get(table_num, [])}
    statuses = {}
    for order_id in ids:
        if order_id in waiting_ids:
            statuses[order_id] = 'pending'
        else:
            statuses[order_id] = qr_order_status.get(order_id, 'done')
    return jsonify({"statuses": statuses})

# ---------- Staff: see / accept / reject customer orders ----------
@app.route('/api/pending-orders', methods=['GET'])
def api_pending_orders():
    return jsonify({"pending_orders": get_pending_orders()})

@app.route('/api/pending-orders/accept', methods=['POST'])
def accept_pending_orders():
    table_num = str((request.json or {}).get('table', ''))
    with pending_lock:
        pending = get_pending_orders()
        orders = pending.pop(table_num, [])
        if not orders:
            return jsonify({"error": "There is no customer order waiting for this table. Another device may have sent it already."}), 404
        save_pending_orders(pending)

        items = []
        for o in orders:
            items.extend(o.get('items', []))
            qr_order_status[o.get('id')] = 'accepted'
        total = round(sum(i['price'] * i['qty'] for i in items), 2)
        table_order = merge_items_into_table(table_num, items, total, ' (QR)')

    return jsonify({
        "status": "success",
        "items": items,
        "table_order": table_order,
        "order_ids": [o.get('id') for o in orders]
    })

@app.route('/api/pending-orders/reject', methods=['POST'])
def reject_pending_orders():
    table_num = str((request.json or {}).get('table', ''))
    with pending_lock:
        pending = get_pending_orders()
        orders = pending.pop(table_num, [])
        if not orders:
            return jsonify({"error": "There is no customer order waiting for this table."}), 404
        save_pending_orders(pending)
        for o in orders:
            qr_order_status[o.get('id')] = 'rejected'
    return jsonify({"status": "success"})


if __name__ == '__main__':
    # host='0.0.0.0' makes this reachable from other devices on your WiFi
    # (like the tablet) -- 'debug=True' is fine for local use, but consider
    # turning it off once everything is working, for production stability.
    app.run(host='0.0.0.0', port=5001, debug=True)