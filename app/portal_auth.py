"""Общий middleware авторизации для всех бэкенд-сервисов портала.

Этот файл копируется в каждый Flask-сервис (flask-app, task-app, task_on_day).
Он читает заголовки X-User-Id / X-User-Role, установленные Nginx после auth_request,
и проверяет права пользователя на конкретный модуль через таблицу user_permissions в PostgreSQL.

Использование:
    from portal_auth import require_read, require_write, require_admin, get_current_user

    @app.route('/api/upload', methods=['POST'])
    @require_write('fuel')
    def upload_file():
        user = get_current_user()  # {'user_id': 1, 'role': 'admin', 'username': 'admin'}
        ...
"""
import os
import logging
import threading
import time
from functools import wraps
from flask import request, jsonify, g, make_response

logger = logging.getLogger('portal_auth')

_PERM_CACHE_TTL = float(os.getenv('PORTAL_AUTH_CACHE_TTL', '15'))
_perm_cache = {}
_perm_lock = threading.Lock()
_pool = None
_pool_lock = threading.Lock()

DEV_AUTH_BYPASS = os.getenv('PORTAL_AUTH_DEV_BYPASS', 'false').lower() in ('1', 'true', 'yes')

if DEV_AUTH_BYPASS:
    logging.getLogger('portal_auth').warning(
        'PORTAL_AUTH_DEV_BYPASS включён — запросы без заголовков nginx проходят без RBAC'
    )

_db_url = None


def _get_db_url():
    global _db_url
    if _db_url is None:
        raw = os.getenv('DATABASE_URL', '')
        # psycopg2.connect() не понимает диалект SQLAlchemy «postgresql+psycopg2://»
        _db_url = raw.replace('+psycopg2', '', 1) if '+psycopg2' in raw else raw
    return _db_url


def _get_pool():
    """Один пул на процесс вместо нового соединения на каждый запрос."""
    global _pool
    db_url = _get_db_url()
    if not db_url:
        return None
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                from psycopg2.pool import ThreadedConnectionPool
                _pool = ThreadedConnectionPool(1, 4, db_url)
    return _pool


def _check_permission(user_id, module, permission_type='can_read'):
    if permission_type not in ('can_read', 'can_write', 'can_admin'):
        return False
    db_url = _get_db_url()
    if not db_url:
        logger.warning('DATABASE_URL не задан — пропускаем проверку прав')
        return True

    cache_key = (int(user_id), str(module), permission_type)
    now = time.monotonic()
    with _perm_lock:
        hit = _perm_cache.get(cache_key)
        if hit and hit[1] > now:
            return hit[0]

    conn = None
    try:
        pool = _get_pool()
        conn = pool.getconn()
        cur = conn.cursor()
        sql = {
            'can_read': 'SELECT can_read FROM user_permissions WHERE user_id = %s AND module = %s',
            'can_write': 'SELECT can_write FROM user_permissions WHERE user_id = %s AND module = %s',
            'can_admin': 'SELECT can_admin FROM user_permissions WHERE user_id = %s AND module = %s',
        }[permission_type]
        cur.execute(sql, (int(user_id), module))
        row = cur.fetchone()
        cur.close()
        allowed = bool(row and row[0])
    except Exception as e:
        logger.error('Ошибка проверки прав: %s', e)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return False
    finally:
        if conn is not None:
            try:
                _get_pool().putconn(conn)
            except Exception:
                pass

    with _perm_lock:
        if len(_perm_cache) > 4000:
            _perm_cache.clear()
        _perm_cache[cache_key] = (allowed, now + _PERM_CACHE_TTL)
    return allowed


def get_current_user():
    if hasattr(g, '_portal_user'):
        return g._portal_user

    from urllib.parse import unquote

    user_id = request.headers.get('X-User-Id')
    # Роль/логин могут быть percent-encoded (кириллица в кастомных ролях)
    user_role = unquote(request.headers.get('X-User-Role', 'viewer') or 'viewer')
    user_name = unquote(request.headers.get('X-User-Name', '') or '')

    if not user_id:
        return None

    g._portal_user = {
        'user_id': int(user_id),
        'role': user_role,
        'username': user_name,
    }
    return g._portal_user


def _wants_json_response():
    path = request.path or ''
    if '/api/' in path:
        return True
    if request.is_json:
        return True
    accept = request.accept_mimetypes
    return accept['application/json'] >= accept['text/html'] and accept['application/json'] > 0


def _forbidden_response(error_msg, module, permission_type):
    if _wants_json_response():
        return jsonify({
            'error': error_msg,
            'module': module,
            'required': permission_type,
        }), 403

    # Nginx (proxy_intercept_errors) serves branded /403.html for UI.
    # Fallback without Jinja template — landing/ is not in app containers.
    html = (
        "<!DOCTYPE html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta http-equiv=\"refresh\" content=\"0;url=/403.html\">"
        "<title>403</title></head><body>"
        f"<p>{error_msg}</p>"
        "<p><a href=\"/403.html\">403</a> · "
        "<a href=\"/dashboard.html\">Dashboard</a></p>"
        "</body></html>"
    )
    return make_response(html, 403, {"Content-Type": "text/html; charset=utf-8"})


def _require_permission(module, permission_type, error_msg):
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            user = get_current_user()

            if not user:
                if DEV_AUTH_BYPASS:
                    logger.debug('Нет X-User-Id — PORTAL_AUTH_DEV_BYPASS включён')
                    return f(*args, **kwargs)
                logger.warning('Запрос без авторизации: %s %s', request.method, request.path)
                return _forbidden_response('Требуется авторизация', module, permission_type)

            if user['role'] == 'admin':
                return f(*args, **kwargs)

            if not _check_permission(user['user_id'], module, permission_type):
                return _forbidden_response(error_msg, module, permission_type)

            return f(*args, **kwargs)
        return decorated
    return decorator


def require_read(module):
    return _require_permission(module, 'can_read', 'Нет доступа на чтение этого раздела')


def require_read_if_authenticated(module):
    """can_read только для уже авторизованных. Аноним и внутренний бот не блокируются.

    Нужно планеру (task_on_day). В остальных сервисах функция просто доступна,
    чтобы копии portal_auth не расходились.
    """
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            user = get_current_user()
            if not user or user['role'] == 'admin':
                return f(*args, **kwargs)
            if not _check_permission(user['user_id'], module, 'can_read'):
                return _forbidden_response(
                    'Нет доступа на чтение этого раздела', module, 'can_read'
                )
            return f(*args, **kwargs)
        return decorated
    return decorator


def require_write(module):
    return _require_permission(module, 'can_write', 'Нет доступа на изменение данных в этом разделе')


def require_admin(module):
    return _require_permission(module, 'can_admin', 'Нет административного доступа к этому разделу')
