"""Base class plugin"""

import os
import json
from threading import Thread, Event
from flask import Blueprint, request, render_template
from app.configuration import Config
from app.core.models.Plugins import Plugin
from app.core.lib.common import sendDataToWebsocket
from app.database import session_scope, get_now_to_utc
from app.authentication.handlers import handle_admin_required
from app.logging_config import getLogger


class BasePlugin:
    """
    Base class for all osysHome plugins providing core functionality for plugin lifecycle management.

    This abstract base class handles Flask blueprint registration, threading for background tasks,
    configuration management, and standard plugin lifecycle operations. All plugins must inherit
    from this class and implement the required abstract methods.

    The BasePlugin automatically:
    - Creates and registers a Flask Blueprint with proper static/template directories
    - Discovers and registers route methods (methods starting with 'route_')
    - Manages plugin configuration loading/saving from database
    - Provides threading support for cyclic background tasks
    - Handles logging with configurable levels
    - Integrates with the WebSocket system for real-time communication

    Attributes:
        name (str): Unique plugin identifier, set during initialization
        title (str): Human-readable plugin title for UI display
        description (str): Plugin description text
        category (str): Plugin category for UI grouping
        author (str): Plugin author name
        version (int): Plugin version number
        system (bool): Whether this is a system plugin
        actions (list): List of supported actions (e.g., ['cycle', 'proxy'])
        config (dict): Plugin configuration dictionary loaded from database
        thread (Thread): Background thread for cyclic tasks (if applicable)
        event (Event): Threading event for stopping cyclic tasks
        logger (Logger): Plugin-specific logger instance
        blueprint (Blueprint): Flask blueprint for web routes

    Abstract Methods:
        initialization(): Called during plugin startup, must be implemented by subclasses
        admin(request): Handles admin interface requests, must be implemented by subclasses

    Example:
        class MyPlugin(BasePlugin):
            def __init__(self, app):
                super().__init__(app, 'MyPlugin')
                self.title = "My Custom Plugin"
                self.description = "Example plugin implementation"
                self.category = "Custom"
                self.actions = ['cycle']

            def initialization(self):
                self.logger.info("Plugin initialized")

            def admin(self, request):
                return self.render('admin.html', {'status': 'active'})

            def cyclic_task(self):
                # Background task logic here
                pass
    """

    def __init__(self, app, name):
        self._app = app
        self.name = name
        self.title = "Undefined"
        self.description = "Undefined"
        self.category = "Undefined"
        self.author = "Undefined"
        self.version = 0

        self.system = False
        self.thread = None
        self.dtUpdated = get_now_to_utc()
        self.config = {}

        # Supported Action Types:
        # "cycle": Cyclic background task
        #     - Handler: cyclic_task()
        # "search": Object search functionality
        #     - Handler: search(query: str) -> list[dict]
        #     - Returns formatted results for UI display
        # "widget": Dashboard widget generation
        #     - Handler: widget() -> str
        #     - Returns rendered HTML for control panel
        # "say": Notification/TTS output
        #     - Handler: say(message: str, level: int=0)
        #     - Handles system messages and alerts
        # "proxy": Property change monitoring
        #     - Handler: changeProperty(obj, prop, value)
        #     - Receives all system property changes
        # "playsound": Audio playback
        #     - Handler: playSound(file_name: str, level: int=0)
        #     - Manages sound effects output
        # "notify": System notification handling
        #     - Handler: notify(data: dict)
        #     - Receives addNotify / readNotify / readNotifyAll ({operation, data})
        self.actions = []  # list support actions

        self.event = None

        self.logger = getLogger(name)

        self.loadConfig()

        self.blueprint = Blueprint(
            name,
            __name__,
            root_path=Config.PLUGINS_FOLDER,
            template_folder=os.path.join(name, "templates"),
            static_folder=os.path.join(name, "static"),
            static_url_path="/" + name + "/static",
        )
        self.register_routes()
        app.register_blueprint(self.blueprint)

    def register_routes(self):
        """Discover route_* methods and register them on the plugin blueprint.

        Use ``@public_endpoint`` on a route handler when the endpoint should bypass
        global session/API-key checks (e.g. custom token auth in the handler).
        """
        for attr_name in dir(self):
            if attr_name.startswith("route_"):
                method = getattr(self, attr_name)
                method()

    def route_admin(self):
        @self.blueprint.route("/admin/" + self.name, methods=["GET", "POST"])
        @handle_admin_required
        def module():
            return self.admin(request)

    def admin(self, request):
        raise NotImplementedError(
            "Subclasses must implement generate_web_content method"
        )
    
    def route_page(self):
        @self.blueprint.route("/page/" + self.name, methods=["GET", "POST"])
        @handle_admin_required
        def module_page():
            return self.page(request)
        
    def page(self, request):
        raise NotImplementedError(
            "Subclasses must implement generate_web_content method"
        )

    def render(self, template, content):
        content["segment"] = self.name
        return render_template(template, **content)

    def initialization(self):
        raise NotImplementedError("Subclasses must implement initialization method")

    def is_alive(self):
        if self.thread:
            return self.thread.is_alive()
        return False

    def start_cycle(self):
        """Start cycle"""
        self.logger.info("Starting cycle...")
        if self.thread:
            return
        self.event = Event()
        self.thread = Thread(
            name=f"Thread_{self.name}_cycle", target=self._cyclic_task, daemon=True
        )
        self.thread.start()
        self.logger.info("Started cycle")

    def stop_cycle(self):
        """Stop cycle"""
        self.logger.info("Stopping cycle...")
        self.event.set()
        if self.thread:
            # Без таймаута зависший cyclic_task блокирует весь graceful_shutdown
            self.thread.join(timeout=5.0)
            if self.thread.is_alive():
                self.logger.warning(
                    "Cycle thread did not stop within 5s (daemon, will die on exit)"
                )
            self.thread = None
        self.logger.info("Stopped cycle")

    def _cyclic_task(self):
        while True:
            # check for stop
            if self.event.is_set():
                break

            try:
                self.cyclic_task()
            except Exception as ex:
                self.logger.error(f"Error in cyclic task: {ex}", exc_info=True)

            self.dtUpdated = get_now_to_utc()

    def cyclic_task(self):
        """
        Execute cyclic background task for the plugin.

        This method is called repeatedly in a loop by the plugin's background thread
        when 'cycle' is included in the plugin's actions list. The method runs
        continuously until the plugin is stopped via stop_cycle().

        The cyclic task execution is managed by _cyclic_task() which:
        - Calls this method in an infinite loop
        - Handles exceptions and logs errors
        - Updates dtUpdated timestamp after each execution
        - Checks for stop events between iterations

        Override this method in plugin subclasses to implement custom background
        processing such as:
        - Periodic data collection from external sources
        - Regular status checks and monitoring
        - Scheduled maintenance operations
        - Continuous sensor reading or device polling

        Note:
            - This method should not contain infinite loops or blocking operations
            - Long-running operations should check self.event.is_set() periodically
            - Exceptions are automatically caught and logged by the framework
            - The method is called from a daemon thread named 'Thread_{plugin_name}_cycle'

        Example:
            def cyclic_task(self):
                # Check sensor every cycle
                sensor_value = self.read_sensor()
                if sensor_value > threshold:
                    self.logger.warning(f"Sensor value high: {sensor_value}")
                    # Update object property
                    setProperty("MySensor.value", sensor_value)
        """
        pass

    def say(self, message: str, level: int = 0, args=None) -> None:
        """Handles system TTS/output when the module has ``action="say"``.

        Args:
            message (str): Text to speak or display.
            level (int, optional): Priority / importance level.
            args (dict, optional): Extra options:
                - ``source``: caller id (e.g. ``Assist``, ``osysHome``)
                - ``destination``: where to play — if set, handle **only** when
                  it matches this plugin (or ``Plugin:id``). Use
                  ``destination_matches(args, self.name, ...)`` from
                  ``app.core.lib.common``. No destination = broadcast.
                - ``speech_url``: optional pre-synthesized audio URL
                - plugin-specific keys (``voice``, ``image``, …)
                - legacy alias: ``target`` (same as ``destination``)

        Notes:
            Ignore calls whose ``destination`` is meant for another channel
            (browser vs Telegram vs house speakers vs voice terminal).
        """
        pass

    def notify(self, data: dict) -> None:
        """Handles a system notification when the module has `action="notify"`.

        Called from ``addNotify()`` / ``readNotify()`` / ``readNotifyAll()`` /
        ``deleteNotify()`` for plugins that list ``"notify"`` in ``self.actions``.

        Args:
            data (dict): Event payload:
                - ``operation``: ``new_notify`` | ``read_notify`` | ``read_notify_all``
                  | ``delete_notify``
                - ``data``: event fields (id, name, description, category, source, count, params)
        """
        pass

    def changeLinkedProperty(self, obj, prop, val):
        """Modifies a specified property of a linked object and updates any related dependencies.

        This function safely changes the given property (prop) of an object (obj) while ensuring
        that all connected elements (e.g., UI widgets, computed fields, or dependent objects)
        are automatically updated.

        Args:
            obj (object): The target object whose property will be modified.
            prop (str): The name of the property to change.
            val (any): The new value to assign to the property.

        Notes:
            - May include validation checks for the new value.
            - Can trigger additional updates or callback functions.
            - May emit property-change events for observers.
            - Handles cases where the property does not exist or is read-only.

        """
        pass

    def playSound(self, file_name: str, level: int = 0):
        """Plays the specified audio file with optional volume control.

        Designed for modules with `action="playsound"`, this function loads and plays a sound file
        at the given volume level (if supported by the system).

        Args:
            file_name (str): Path to the audio file (e.g., "click.wav").
                Supports common formats (WAV, MP3, etc.; system-dependent).
            level (int, optional): Volume level (0-100, where 0 = default/system volume).
                Values outside this range are clamped. Defaults to 0.

        Raises:
            FileNotFoundError: If `file_name` does not exist.
            RuntimeError: If audio playback fails (e.g., missing codecs or permissions).

        Notes:
            - Non-blocking: Sound plays in the background.
            - Caching: Frequently used files may be cached for performance.
            - Volume: Not all systems support software volume control (level may be ignored).

        """
        pass

    def changeProperty(self, obj: str, prop: str, value) -> None:
        """Receives and processes all property changes from system objects when module has `actions="proxy"`.

        This function serves as a universal property change handler for proxy modules,
        receiving notifications about all property modifications in the system.
        The module must have `actions="proxy"` configuration to activate this functionality.

        Args:
            obj (str): The object whose property was changed
            prop (str): The name of the modified property
            value (Any): The new value of the property

        Notes:
            - This is a read-only observer - modifying properties here may cause infinite loops
            - For performance reasons, frequent property changes may be batched
            - The function should return quickly to avoid system delays
            - Use filters or conditions inside the function to handle only relevant changes

        Typical usage patterns:
            1. Logging/auditing property changes
            2. Synchronizing with external systems
            3. Implementing complex reactive behaviors
            4. Debugging and monitoring object states

        Example:
            >>> def changeProperty(self, obj, prop, value):
            ...     if prop == "temperature" and value > 100:
            ...         self.logWarning(f"High temperature in {obj}: {value}°C")
            ...     # Add custom handling logic here
        """
        pass

    def changeObject(self, event: str, object_name: str, property_name: str = None, method_name: str = None, new_value: str = None) -> None:
        """Handles object structure change notifications propagated through the system.

        This method receives notifications about structural changes to objects, properties,
        and methods in the system. Modules implementing this handler can react to these changes.

        Args:
            event (str): Type of change event
            object_name (str): Name of the affected object
            property_name (Optional[str]):
                - For property events: name of the property
                - None for object/method events
            method_name (Optional[str]):
                - For method events: name of the method
                - None for object/property events
            new_value (Optional[str]):
                - For rename events: new name
                - None for delete events

        Notes:
            - This is a notification handler, not a mutator
            - Changes have already been applied when this is called
            - Implementations should be fast and non-blocking
            - Notifications are system-wide broadcasts

        Typical Usage:
            1. Maintain internal caches of object structures
            2. Update dependent configurations
            3. Log structural changes
            4. Validate changes against module requirements
        """
        pass

    def search(self, query: str) -> list:
        """Searches for linked objects within the module (requires `action="search"` configuration).

        Returns a list of formatted result dictionaries matching the search query, specifically
        designed for integration with web interfaces and object relationship visualization.

        Args:
            query (str): Search string to match against object properties. Supports:
                - Basic text matching
                - Field-specific searches (e.g., "title:router*")
                - Logical operators (AND/OR) when supported

        Returns:
            list: Each item is a dictionary with the following structure:
                {
                    "url": str,    # Direct link to edit/view the object
                    "title": str,  # Display title of the found object
                    "tags": list[dict]  # Contextual tags with colors
                }
            Example:
                [{
                    "url": "Objects?op=edit&device=123",
                    "title": "Relay01",
                    "tags": [{"name": "Objects", "color": "warning"}]
                }]

        Notes:
            - Only active in modules with `action="search"` configuration
            - URL formats are system-dependent
            - Tags support standard color classes (warning, danger, success, etc.)
            - Empty list returned when no matches found

        Typical workflow:
            1. System calls search() when user enters query
            2. Module scans its linked objects
            3. Formats results for UI consumption
            4. Returns structured data for display

        Example:
            >>> results = self.search("main router")
            >>> print(results[0]["title"])  # "Device: Main Router"
        """
        pass

    def widgets(self):
        # [
        # {"name":"info", "description":"Get information"}
        # ]
        return []

    def widget(self, name:str=None) -> str:
        """Generates a dashboard widget for modules with `actions="widget"` configuration.

        This function is automatically called by the system to render a widget component
        that will be embedded in the main control panel interface.

        Returns:
            str: Rendered HTML content of the widget
            name: Name widget

        Key Features:
            - Displays essential module information in compact form
            - Provides real-time status overview
            - Supports automatic periodic refreshing
            - Integrates seamlessly with dashboard styling

        Typical Content:
            - Key metrics and statistics
            - Status indicators
            - Activity summaries
            - Quick action links

        Technical Specifications:
            - Uses system's template engine (Jinja2 by default)
            - Data is typically fetched within a database session
            - Output HTML must conform to dashboard styling
            - Must implement responsive design for various panel sizes

        Common Use Cases:
            - Displaying operational statistics
            - Showing system alerts/notifications
            - Presenting status overviews
            - Providing quick access to frequent actions

        Implementation Notes:
            1. Widget template should be stored in module's templates/ directory
            2. Keep content concise - widgets have limited space
            3. Include refresh logic if real-time data is critical
            4. Follow platform's widget styling guidelines

        Security Considerations:
            - All data should be properly sanitized
            - Database queries must use proper scoping
            - HTML output should enable auto-escaping
        """
        pass

    def loadConfig(self):
        """Load plugin configuration"""
        with session_scope() as session:
            rec = session.query(Plugin).filter_by(name=self.name).one_or_none()
            if rec and rec.config:
                self.config = json.loads(rec.config)

                level = self.config.get("level_logging", None)
                if level is None or level == "None":
                    # Как getLogger: DEBUG при Config.DEBUG, иначе logging.min_level
                    if Config.DEBUG:
                        level = "DEBUG"
                    else:
                        level = str(
                            getattr(Config, 'LOG_MIN_LEVEL', 'INFO') or 'INFO'
                        ).upper()
                import logging

                log_level = logging.getLevelName(level)
                self.logger.setLevel(log_level)
                self.logger.info(f"Logger level: {level}")
                self.logger.debug("Config: %s", rec.config)

    def saveConfig(self):
        """Save plugin configuration"""
        with session_scope() as session:
            rec = session.query(Plugin).filter_by(name=self.name).one_or_none()
            if rec:
                rec.config = json.dumps(self.config)
                session.commit()

                level = self.config.get("level_logging", None)
                if level is None or level == "None":
                    if Config.DEBUG:
                        level = "DEBUG"
                    else:
                        level = str(
                            getattr(Config, 'LOG_MIN_LEVEL', 'INFO') or 'INFO'
                        ).upper()
                import logging

                log_level = logging.getLevelName(level)
                self.logger.setLevel(log_level)
                self.logger.info(f"Logger level: {level}")

    def sendDataToWebsocket(self, operation: str, data: dict):
        """Send data to websocket"""
        payload = {"operation": operation, "data": data}
        sendDataToWebsocket(self.name, payload)

    # --- Optional MCP integration contract (plugins override as needed) ---

    def mcp_capabilities(self) -> dict:
        """Describe MCP-managed collections and operations for this plugin."""
        return {
            "mcp_version": 1,
            "entities": False,
            "config_schema": False,
            "collections": [],
            "operations": [],
        }

    def mcp_config_schema(self) -> dict:
        """JSON Schema for Plugin.config keys managed by this plugin."""
        return {}

    def mcp_entity_schema(self, collection: str) -> dict:
        """JSON Schema for one entity collection."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_list_entities(self, collection: str, query: str = None, limit: int = 100) -> list:
        """List entities for a collection."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_get_entity(self, collection: str, entity_id) -> dict:
        """Get one entity from a collection."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_upsert_entity(self, collection: str, payload: dict, entity_id=None) -> dict:
        """Create or update an entity in a collection."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_entity_revision(self, collection: str, entity_id) -> str:
        """Return optimistic-lock revision for one entity."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_delete_entity(self, collection: str, entity_id) -> bool:
        """Delete an entity from a collection."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_validate_entity(self, collection: str, payload: dict, entity_id=None) -> dict:
        """Validate full entity payload before upsert/import/diff operations."""
        _ = (collection, payload, entity_id)
        return {"ok": True, "errors": []}

    def mcp_validate_entity_code(self, collection: str, code: str) -> dict:
        """Validate Python code for code-bearing entities."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_run_entity_dry(self, collection: str, code: str, context: dict = None) -> dict:
        """Dry-run entity handler code."""
        raise NotImplementedError(f"Collection not supported: {collection}")

    def mcp_invoke(self, operation: str, params: dict = None) -> dict:
        """Run a plugin-specific operation exposed to MCP."""
        raise NotImplementedError(f"Operation not supported: {operation}")

    def mcp_tools(self) -> list:
        """Optional declarative MCP tools descriptor list provided by plugin."""
        return []

    def mcp_resources(self) -> list:
        """Optional declarative MCP resources descriptor list provided by plugin."""
        return []

    def mcp_prompts(self) -> list:
        """Optional declarative MCP prompts descriptor list provided by plugin."""
        return []

    def mcp_read_resource(self, path: str):
        """Read plugin-owned MCP resource by path relative to osys://plugin/{name}/."""
        raise NotImplementedError(f"Resource not supported: {path}")

    def mcp_get_prompt(self, name: str, arguments: dict = None) -> dict:
        """Build MCP prompt payload for a prompt owned by this plugin."""
        raise NotImplementedError(f"Prompt not supported: {name}")

    def mcp_supported(self) -> bool:
        """Return True when plugin exposes declarative MCP surface."""
        try:
            return bool(self.mcp_tools() or self.mcp_resources() or self.mcp_prompts())
        except Exception:
            return False
