""" Main module """
import os
import json
from collections import OrderedDict
from importlib import import_module
from flask import Flask, request, render_template, current_app, session, has_app_context, has_request_context, jsonify, got_request_exception, abort, redirect, url_for
from werkzeug.exceptions import HTTPException
# import flask_monitoringdashboard as dashboard
from flask_login import current_user
from app.core.lib.object import getProperty
from app import commands
from app.exceptions import InvalidUsage
from app.extensions import db, login_manager, cors, bcrypt, toolbar, cache, limiter
from app.core.main.PluginsHelper import registerPlugins
from app.core.utilities.json_encoding import CustomJSONEncoder, CustomJSONProvider
from app.core.intelli import build_intelli_cache
from app.utils import get_current_version

from .logging_config import getLogger, security_audit_log, log_app_exception
from app.authentication.handlers import public_endpoint
_logger = getLogger('flask')
_logger_error_http = getLogger('http_errors')


def _get_client_ip():
    """IP клиента с учётом X-Forwarded-For (за reverse proxy)."""
    if request.headers.getlist("X-Forwarded-For"):
        return request.headers.getlist("X-Forwarded-For")[0]
    return request.remote_addr or '?'


def _get_request_source():
    """Краткое описание источника запроса для логов безопасности."""
    return {
        "ip": _get_client_ip(),
        "referrer": request.referrer or request.headers.get("Referer") or "",
        "origin": request.headers.get("Origin", ""),
        "host": request.host or "",
    }


def _log_http_error(level, message, details=None):
    """Единый расширенный формат для _logger_error_http."""
    source = _get_request_source()
    resource = request.full_path.rstrip('?') or request.path or request.url
    log_method = getattr(_logger_error_http, level, _logger_error_http.warning)
    log_method(
        "%s: resource=%s endpoint=%s source_ip=%s referrer=%s origin=%s host=%s method=%s user=%s details=%s",
        message,
        resource,
        request.endpoint or '?',
        source["ip"],
        source["referrer"],
        source["origin"],
        source["host"],
        request.method,
        getattr(current_user, 'username', '') or 'anonymous',
        details or '',
    )

def createApp(config_object):
    """An application factory, as explained here:
    http://flask.pocoo.org/docs/patterns/appfactories/.

    :param config_object: The configuration object to use.
    """
    if config_object.DEBUG:
        getLogger('werkzeug')
    else:
        getLogger('werkzeug','ERROR')

    _logger.info("Init app")
    app = Flask(__name__.split('.',maxsplit=1)[0])
    app.url_map.strict_slashes = False
    app.config.from_object(config_object)
    _logger.info("DB: %s", config_object.SQLALCHEMY_DATABASE_URI)
    app.config['SQLALCHEMY_DATABASE_URI'] = config_object.SQLALCHEMY_DATABASE_URI
    app.config['SQLALCHEMY_ECHO'] = config_object.SQLALCHEMY_ECHO
    app.config['SQLALCHEMY_POOL_SIZE'] = config_object.SQLALCHEMY_POOL_SIZE
    app.config['PERMANENT_SESSION_LIFETIME'] = config_object.PERMANENT_SESSION_LIFETIME
    app.config['DEBUG_TB_ENABLED'] = config_object.DEBUG and config_object.DEBUG_TOOLS_ENABLED
    app.config['DEBUG_TB_TEMPLATE_EDITOR_ENABLED'] = config_object.DEBUG and config_object.DEBUG_TB_TEMPLATE_EDITOR_ENABLED
    app.config['DEBUG_TB_PROFILER_ENABLED'] = config_object.DEBUG and config_object.DEBUG_TB_PROFILER_ENABLED
    app.config['DEBUG_TB_PROFILER_DUMP_FILENAME'] = config_object.DEBUG_TB_PROFILER_DUMP_FILENAME
    app.config['DEBUG_TB_INTERCEPT_REDIRECTS'] = config_object.DEBUG_TB_INTERCEPT_REDIRECTS
    app.config['SQLALCHEMY_RECORD_QUERIES'] = config_object.DEBUG and config_object.SQLALCHEMY_RECORD_QUERIES

# Установка CustomJSONProvider как JSON-провайдера
    app.json_provider_class = CustomJSONProvider
    app.json = CustomJSONProvider(app)  # Инициализация провайдера

    app.config.update(
        RESTX_JSON={"cls": CustomJSONEncoder},
        # Без «did you mean» в 404 от flask-restx
        RESTX_ERROR_404_HELP=False,
    )

    # from werkzeug.middleware.profiler import ProfilerMiddleware
    # app.wsgi_app = ProfilerMiddleware(app.wsgi_app, restrictions=[5], profile_dir='.')

    # Загрузка переводов
    load_translations(app)

    registerExtensions(app)
    registerBlueprints(app)
    registerErrorHandlers(app)
    registerShellcontext(app)
    registerCommands(app)
    # importlib: "import app.core..." would shadow local Flask variable "app"
    import importlib
    importlib.import_module('app.core.models.CustomFunctions')
    from app.db_tools import sync_db
    sync_db(app)  # sync system tables
    registerPlugins(app)
    sync_db(app)  # sync plugins tables

    # if config_object.DEBUG:
    #   dashboard.bind(app)

    @app.context_processor
    def inject_utils():
        return {
            '_': safe_translate,
            'gettext': safe_translate,  # Дополнительный алиас
            'current_language': get_current_language,
            'LANGUAGES': current_app.config.get('LANGUAGES', []),
            'osysHome_version': get_current_version(),
        }

    @app.context_processor
    def inject_common_data():
        return {
            'project_name': 'osysHome',
            'author': 'Eraser',
        }

    @app.context_processor
    def inject_plugin_flags():
        # Keep this lightweight: used by base templates to hide/show links.
        from app.core.lib.common import getModule
        return {
            'has_docs': getModule("Docs") is not None,
        }

    @app.context_processor
    def inject_config():
        from app.admin.tools import can_restart_system
        from flask_wtf.csrf import generate_csrf
        return {
            'config': config_object,
            'can_restart_system': can_restart_system(),
            'csrf_token': generate_csrf,
        }

    # === Собираем IntelliSense-кэш ПОСЛЕ создания приложения ===
    with app.app_context():
        from app.core.lib import cache, common, object, execute, sql
        # список модулей
        modules_to_scan = [
            cache,
            common,
            object,
            execute,
            sql,
        ]

        plugin_modules = []
        # from app.core.main import ObjectManager, BasePlugin
        # plugin_modules = [ObjectManager, BasePlugin]
        # plugins = getModulesByAction('your_action_name')  # ← замените на ваш способ
        # for plugin in plugins:
        #     if hasattr(plugin, 'get_intelli_module'):
        #         mod = plugin.get_intelli_module()
        #         if mod:
        #             plugin_modules.append(mod)

        all_modules = modules_to_scan + plugin_modules

        cache = build_intelli_cache(all_modules)
        app.extensions['intelli_cache'] = cache

        from app.core.main.CustomFunctionRegistry import custom_function_registry
        custom_function_registry.load_all()
        app.extensions['custom_function_intelli_cache'] = custom_function_registry.get_intelli_cache()

    return app

def load_translations(app):
    """Загружает переводы из JSON файлов"""
    app.translations = {}
    app.translation_files = {}
    app.translation_lru = OrderedDict()
    app.config['TRANSLATION_CACHE_SIZE'] = app.config.get('TRANSLATION_CACHE_SIZE', 3)
    app.config['LANGUAGES'] = []
    base_dir = os.path.dirname(os.path.dirname(__file__))

    # Загрузка основных переводов
    trans_dir = os.path.join(base_dir, 'app', 'translations')
    if os.path.exists(trans_dir):
        load_translation_files(app, trans_dir)

    # Загрузка переводов плагинов
    plugins_dir = os.path.join(base_dir, 'plugins')
    if os.path.exists(plugins_dir):
        for plugin in os.listdir(plugins_dir):
            plugin_dir = os.path.join(plugins_dir, plugin)
            if os.path.isdir(plugin_dir):
                plugin_trans_dir = os.path.join(plugin_dir, 'translations')
                if os.path.exists(plugin_trans_dir):
                    load_translation_files(app, plugin_trans_dir)

    # Стабильный порядок языков во всех шаблонах/формах
    app.config['LANGUAGES'].sort()

def load_translation_files(app, trans_dir):
    for filename in sorted(os.listdir(trans_dir)):
        if filename.endswith('.json'):
            lang = filename[:-5]
            if lang not in app.translations:
                app.translations[lang] = {}
            if lang not in app.translation_files:
                app.translation_files[lang] = []
            filepath = os.path.join(trans_dir, filename)
            app.translation_files[lang].append(filepath)

            # Обновляем список языков
            if lang not in app.config['LANGUAGES']:
                app.config['LANGUAGES'].append(lang)


def ensure_language_loaded(app, lang):
    """Ленивая загрузка переводов для языка + LRU-кэш языков."""
    if lang not in app.translation_files:
        return False

    already_loaded = bool(app.translations.get(lang))
    if not already_loaded:
        for filepath in app.translation_files.get(lang, []):
            # utf-8-sig снимает BOM, если файл сохранён из Windows/редактора с сигнатурой
            with open(filepath, 'r', encoding='utf-8-sig') as f:
                dict_translate = json.load(f)
                for key, value in dict_translate.items():
                    if key not in app.translations[lang]:
                        app.translations[lang][key] = value

    # Обновляем позицию языка в LRU
    if lang in app.translation_lru:
        app.translation_lru.move_to_end(lang)
    else:
        app.translation_lru[lang] = True

    max_cached = app.config.get('TRANSLATION_CACHE_SIZE', 3)
    while len(app.translation_lru) > max_cached:
        old_lang, _ = app.translation_lru.popitem(last=False)
        if old_lang != lang and old_lang in app.translations:
            # Освобождаем память: язык останется известным, но будет перезагружен при обращении.
            app.translations[old_lang] = {}

    return True

def get_current_language():
    """Определяет текущий язык.
    Без request-контекста (фоновые задачи/Scheduler) — Config.DEFAULT_LANGUAGE.
    """
    from app.configuration import Config

    default_lang = getattr(Config, 'DEFAULT_LANGUAGE', 'en') or 'en'

    if not has_app_context() or not has_request_context():
        return default_lang

    # 1. Из параметра URL
    lang = request.args.get('lang')
    if lang in current_app.config['LANGUAGES']:
        session['lang'] = lang
        return lang

    # 2. Из сессии
    if 'lang' in session and session['lang'] in current_app.config['LANGUAGES']:
        return session['lang']

    # 3. Из заголовков браузера
    browser_lang = request.accept_languages.best_match(current_app.config['LANGUAGES'])
    if browser_lang:
        return browser_lang

    # 4. Язык по умолчанию из Config
    return default_lang


def safe_translate(key, lang=None):
    """Безопасный перевод с проверкой контекста.
    Работает при app_context без request (Scheduler, фоновые задачи).
    """
    if not has_app_context():
        return key
    try:
        return translate(key, lang)
    except RuntimeError:
        # На случай обращения к request/session вне контекста
        return key


def translate(key, lang=None):
    """Основная функция перевода"""
    app = current_app._get_current_object()
    lang = lang or get_current_language()

    if lang not in current_app.config['LANGUAGES']:
        lang = current_app.config.get('DEFAULT_LANGUAGE','en')
    ensure_language_loaded(app, lang)

    # Поиск перевода
    if key in app.translations[lang] and app.translations[lang][key] != '':
        return app.translations[lang][key]

    # Логирование отсутствующего перевода
    _logger.debug(f"Missing translation: {key} (lang: {lang})")
    return key

def registerExtensions(app):

    from app.core.lib.object import getProperty
    # Добавляем функцию в контекст шаблона
    app.jinja_env.globals['getProperty'] = getProperty
    app.jinja_env.globals['gettext'] = safe_translate

    """Register Flask extensions."""
    bcrypt.init_app(app)
    cache.init_app(app)
    _logger.debug(f"Cache type: {type(cache.cache)}")
    _logger.debug(f"Cache attributes: {dir(cache.cache)}")
    db.init_app(app)
    cors.init_app(app)
    login_manager.init_app(app)
    if limiter:
        limiter.init_app(app)
    if toolbar:
        toolbar.init_app(app)

def registerBlueprints(app):
    """Register Flask blueprints."""
    from app.api import api_blueprint
    app.register_blueprint(api_blueprint)

    for moduleName in ('authentication','admin','files'):
        module = import_module('app.{}.routes'.format(moduleName))
        app.register_blueprint(module.blueprint)


# Маршруты ядра без view-функции для декоратора (например, Flask static).
_PUBLIC_ENDPOINTS = frozenset({
    'static',
})


def _resolve_public_access(view_func, http_method):
    """Флаг public_access у обычного view и flask-restx Resource."""
    if view_func is None:
        return False
    if getattr(view_func, 'public_access', False) is True:
        return True
    if hasattr(view_func, 'view_class'):
        resource_class = view_func.view_class
        method_name = http_method.lower()
        if hasattr(resource_class, method_name):
            handler = getattr(resource_class, method_name)
            return getattr(handler, 'public_access', False) is True
    return False


def _is_public_endpoint(request):
    if request.endpoint in _PUBLIC_ENDPOINTS:
        return True
    endpoint = request.endpoint or ''
    # Статика плагинов (Blueprint static: "<name>.static") должна быть доступна
    # до авторизации — иначе публичные страницы не получат свои JS/CSS.
    if endpoint.endswith('.static'):
        return True
    view_func = current_app.view_functions.get(request.endpoint)
    return _resolve_public_access(view_func, request.method)


def _resolve_required_roles(view_func, http_method):
    """Роли из декоратора: обычные view и flask-restx Resource."""
    if view_func is None:
        return None
    if hasattr(view_func, 'view_class'):
        resource_class = view_func.view_class
        method_name = http_method.lower()
        if hasattr(resource_class, method_name):
            handler = getattr(resource_class, method_name)
            return getattr(handler, 'required_roles', None)
        return None
    return getattr(view_func, 'required_roles', None)


def check_page_access(request):
    # Извлекаем имя blueprint из endpoint
    parts = request.endpoint.split('.')
    if len(parts) > 1:
        blueprint_name = parts[0]  # Имя blueprint
    else:
        blueprint_name = "Core"  # Маршрут не принадлежит ни к одному blueprint

    # check api key for api и страниц /widget/... (query param или заголовок)
    path = request.path or ''
    if not current_user.is_authenticated and (
        blueprint_name == 'api' or path.startswith('/widget/')
    ):
        api_key = request.args.get('apikey') or request.headers.get('X-API-Key')
        if api_key:
            from app.utils import get_user_by_api_key
            user = get_user_by_api_key(api_key)
            if user:
                from flask_login import login_user
                login_user(user)

    username = getattr(current_user, 'username', None)
    role = getattr(current_user, 'role', None)

    if role == 'root':
        return True

    if _is_public_endpoint(request):
        return True

    endpoint = request.endpoint.replace(".", ":")
    permissions = None

    blueprint_permissions = getProperty("_permissions.blueprint:" + blueprint_name)
    if blueprint_permissions and isinstance(blueprint_permissions, dict):
        permissions = blueprint_permissions

    endpoint_permissions = getProperty("_permissions." + endpoint)
    if endpoint_permissions and isinstance(endpoint_permissions, dict):
        permissions = endpoint_permissions

    if permissions:
        permissions = permissions.get(request.method.lower(), None)

    if permissions:
        denied_users = permissions.get("denied_users",None)
        if denied_users:
            if username in denied_users or "*" in denied_users:
                return False
        access_users = permissions.get("access_users",None)
        if access_users:
            if username in access_users or "*" in access_users:
                return True
        denied_roles = permissions.get("denied_roles",None)
        if denied_roles:
            if role in denied_roles or "*" in denied_roles:
                return False
        access_roles = permissions.get("access_roles",None)
        if access_roles:
            if role in access_roles or "*" in access_roles:
                return True

    view_func = current_app.view_functions.get(request.endpoint)
    required_roles = _resolve_required_roles(view_func, request.method)

    if not current_user.is_authenticated:
        security_audit_log(
            'UNAUTHORIZED', ip=_get_client_ip(), url=request.url, endpoint=request.endpoint or '?',
            reason='not_authenticated', user_agent=request.headers.get('User-Agent', '')
        )
        _logger.warning(f"Unauthorized access attempt from {_get_client_ip()} to {request.url}")
        return None

    if required_roles:
        if role in required_roles:
            return True
        return False

    # Аутентифицирован, роль на маршруте не задана — доступ любому вошедшему пользователю.
    return True

def registerErrorHandlers(app):

    @app.before_request
    def check_access():

        if request.endpoint is None:
            return

        if request.blueprint in ['auth']:
            return

        # Пропускаем аутентификацию для определенных маршрутов
        if request.endpoint in ['static']:
            return

        # Проверяем доступ к странице
        access = check_page_access(request)

        # Неавторизованный доступ
        if access is None:
            if request.blueprint == 'api':
                abort(401)
            return redirect(url_for('auth.login'))

        # Доступ запрещён (недостаточно прав)
        if access is False:
            _log_http_error('warning', "403 Forbidden (pre-check)")
            if request.blueprint == 'api':
                return jsonify({
                    'success': False,
                    'error': 'Forbidden'
                }), 403
            abort(403)  # Возвращаем ошибку "Forbidden" если доступ запрещен

    def errorhandler(error):
        _logger.warning(error)
        response = error.to_json()
        response.status_code = error.status_code
        return response

    app.errorhandler(InvalidUsage)(errorhandler)

    @app.errorhandler(401)
    def unauthorized_error(error):
        _log_http_error('warning', "401 Unauthorized", error)
        if request.blueprint == 'api':
            return jsonify({
                'success': False,
                'error': 'Authentication required',
            }), 401
        return render_template('errors/page-401.html'), 401

    @app.errorhandler(429)
    def too_many_requests_error(error):
        _log_http_error('warning', "429 Too Many Requests", error)
        if request.blueprint == 'api':
            return jsonify({
                'success': False,
                'error': 'Too many requests',
            }), 429
        return render_template('errors/page-429.html'), 429

    # Обработчик ошибки 404
    @app.errorhandler(404)
    def page_not_found(error):
        _log_http_error('info', "404 Not Found", error)
        path = request.path or ''
        if request.blueprint == 'api' or path.startswith('/api'):
            return jsonify({
                'success': False,
                'msg': 'Not Found',
            }), 404
        return render_template('errors/page-404.html'), 404

    @app.errorhandler(403)
    def forbidden_error(error):
        # Логирование в security_audit (доступ запрещён — может быть вызвано из других мест)
        try:
            security_audit_log(
                'FORBIDDEN', ip=_get_client_ip(), url=request.url, endpoint=request.endpoint or '?',
                reason='access_denied', username=getattr(current_user, 'username', '') or 'anonymous',
                user_agent=request.headers.get('User-Agent', '')
            )
        except Exception:
            pass
        _log_http_error('warning', "403 Forbidden", error)
        return render_template('errors/page-403.html'), 403

    @app.route('/forbidden')
    @public_endpoint
    def access_forbidden():
        return render_template('errors/page-403.html'), 403

    @got_request_exception.connect_via(app)
    def _log_unhandled_request_exception(sender, exception, **_extra):
        # Flask 3.1+: сигнал срабатывает только если нет подходящего error handler.
        log_app_exception(exception)

    @app.errorhandler(500)
    def internal_server_error(error):
        log_app_exception(error)
        if current_app.config.get('DEBUG'):
            raise error
        return _render_server_error_response()

    @app.errorhandler(Exception)
    def unhandled_exception(error):
        if isinstance(error, HTTPException):
            return error
        log_app_exception(error)
        if current_app.config.get('DEBUG'):
            raise error
        return _render_server_error_response()


def _render_server_error_response():
    """Ответ 500 для HTML-страниц и API."""
    if request.blueprint == 'api':
        return jsonify({
            'success': False,
            'error': 'Internal server error',
        }), 500
    return render_template('errors/page-500.html'), 500


def registerShellcontext(app):
    """Register shell context objects."""
    def shell_context():
        """Shell context objects."""
        return {
            'db': db,
        }

    app.shell_context_processor(shell_context)


def registerCommands(app):
    """Register Click commands."""
    app.cli.add_command(commands.clean)
    app.cli.add_command(commands.urls)
    app.cli.add_command(commands.create_user)
