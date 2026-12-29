"""
Management command to run crawler plugins as a service.
"""

import logging
import importlib
import multiprocessing
import threading
import time
from datetime import datetime, timedelta
from django.core.management.base import BaseCommand, CommandError
from django.utils.module_loading import import_string
from django.conf import settings
import django

logger = logging.getLogger(__name__)

try:
    from croniter import croniter
except ImportError:
    croniter = None
    logger.warning("croniter not installed, scheduled plugins will use simple intervals")

def dotted_path(plugin_class):
    """Return the dotted path a child process can import the plugin from."""
    return f'{plugin_class.__module__}.{plugin_class.__qualname__}'


def run_daemon_plugin(plugin_path, config):
    """
    Run a daemon plugin (plugin handles its own loop).

    The plugin is passed by dotted path, not as a class. Python 3.14 starts
    child processes with forkserver, which imports the class before this
    function runs. A plugin module that imports models would then fail with
    AppRegistryNotReady, so the import happens after django.setup().
    """
    django.setup()  # Initialize Django in child process
    plugin_class = import_string(plugin_path)
    plugin = plugin_class(config)
    logger.info("Starting daemon plugin: %s", plugin.name)
    plugin.run()

DEFAULT_LOCK_TIMEOUT = 3600


def run_scheduled_plugin(plugin_path, config, lock_key=None):
    """
    Run a scheduled plugin once. See run_daemon_plugin for why this takes a path.

    With a lock_key, only one run per key happens at a time, across processes
    and hosts. A run that finds the lock held is skipped. The lock expires after
    config['lock_timeout'] seconds (default 3600) in case a run crashed.
    """
    django.setup()  # Initialize Django in child process
    if lock_key is None:
        _run_scheduled(plugin_path, config)
        return
    from crawlers.models import CrawlerLock
    timeout = config.get('lock_timeout', DEFAULT_LOCK_TIMEOUT)
    token = CrawlerLock.acquire(lock_key, timeout)
    if token is None:
        logger.warning("Skipping %s: the previous run is still going", lock_key)
        return
    # Renew the lease while the plugin runs, so a long run keeps its lock.
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_renew_lock, args=(lock_key, token, timeout, stop), daemon=True,
    )
    heartbeat.start()
    try:
        _run_scheduled(plugin_path, config)
    finally:
        stop.set()
        heartbeat.join()
        CrawlerLock.release(lock_key, token)


def _renew_lock(lock_key, token, timeout, stop):
    from django.db import connection
    from crawlers.models import CrawlerLock
    try:
        while not stop.wait(max(timeout / 3, 0.05)):
            if not CrawlerLock.renew(lock_key, token):
                logger.error("Lost the lock for %s: another run took over", lock_key)
                return
    finally:
        connection.close()


def _run_scheduled(plugin_path, config):
    plugin_class = import_string(plugin_path)
    plugin = plugin_class(config)
    logger.info("Running scheduled plugin: %s", plugin.name)
    plugin.run()

class Command(BaseCommand):
    help = 'Run crawler plugins as a service with daemon and scheduled modes'

    def add_arguments(self, parser):
        parser.add_argument(
            '--plugin',
            type=str,
            help='Specific plugin to run (for testing, not service mode)',
        )

    def handle(self, *args, **options):
        # Spawned children import this module before django.setup().
        from agent.management.commands.prune_batch_receipts import check_receipt_retention

        plugin_name = options.get('plugin')
        if plugin_name:
            # Run specific plugin once for testing
            self.run_single_plugin(plugin_name)
            return

        # Service mode
        crawler_plugins = getattr(settings, 'CRAWLER_PLUGINS', [])
        crawler_configs = getattr(settings, 'CRAWLER_CONFIGS', {})

        # Refuse to start with a receipt retention that is unsafe for agent replays.
        for instance_name, config in crawler_configs.items():
            if config.get('enabled', True) and config.get('name') == 'maintenance_crawler':
                try:
                    check_receipt_retention(
                        config.get('receipt_retention_days', 30),
                        settings.INDEXER_MAX_BATCH_AGE_DAYS,
                    )
                except ValueError as exc:
                    raise CommandError(f'{instance_name}: {exc}')

        # Load plugin classes dynamically from configs
        plugins = {}  # plugin_name -> plugin_class
        instances = {}  # instance_name -> (plugin_class, config)
        
        for instance_name, config in crawler_configs.items():
            if not config.get('enabled', True):
                continue
            plugin_name = config.get('name', instance_name)  # Default to instance_name if no 'name'
            if plugin_name not in plugins:
                # Find the plugin path
                plugin_path = None
                for path in crawler_plugins:
                    if plugin_name in path.lower():
                        plugin_path = path
                        break
                if not plugin_path:
                    # Try to construct path
                    plugin_path = f'crawlers.plugins.{plugin_name}.{plugin_name.title().replace("_", "")}'
                
                try:
                    module_path, class_name = plugin_path.rsplit('.', 1)
                    module = importlib.import_module(module_path)
                    plugin_class = getattr(module, class_name)
                    plugins[plugin_name] = plugin_class
                except Exception as e:
                    logger.error("Failed to load plugin %s: %s", plugin_path, e)
                    continue
            
            instances[instance_name] = (plugins[plugin_name], config)

        # Track processes and schedules
        daemon_processes = {}  # instance_name: {'process': proc, 'restart_count': 0}
        scheduled_last_runs = {}
        scheduled_next_runs = {}

        # Initialize schedules
        for instance_name, (plugin_class, config) in instances.items():
            plugin_type = config.get('type', 'scheduled')
            if plugin_type == 'scheduled':
                schedule = config.get('schedule')
                if schedule and croniter:
                    cron = croniter(schedule, datetime.now())
                    scheduled_next_runs[instance_name] = cron.get_next(datetime)
                    scheduled_last_runs[instance_name] = None
                else:
                    # Default to every 5 minutes if no cron
                    scheduled_next_runs[instance_name] = datetime.now()
                    scheduled_last_runs[instance_name] = None

        logger.info("Starting crawler service")
        try:
            while True:
                # Start/monitor daemon plugins
                for instance_name, (plugin_class, config) in instances.items():
                    plugin_type = config.get('type', 'scheduled')
                    if plugin_type == 'daemon':
                        restart = config.get('restart', False)
                        max_restarts = float('inf') if restart is True else (restart if isinstance(restart, int) else 0)
                        
                        if instance_name not in daemon_processes:
                            # Start new
                            proc = multiprocessing.Process(target=run_daemon_plugin, args=(dotted_path(plugin_class), config))
                            proc.start()
                            daemon_processes[instance_name] = {'process': proc, 'restart_count': 0}
                            logger.info("Started daemon process for %s", instance_name)
                        else:
                            proc_info = daemon_processes[instance_name]
                            if not proc_info['process'].is_alive():
                                if proc_info['restart_count'] < max_restarts:
                                    # Restart
                                    proc = multiprocessing.Process(target=run_daemon_plugin, args=(dotted_path(plugin_class), config))
                                    proc.start()
                                    proc_info['process'] = proc
                                    proc_info['restart_count'] += 1
                                    logger.info("Restarted daemon process for %s (attempt %s)", instance_name, proc_info['restart_count'])
                                else:
                                    logger.warning("Daemon process for %s died, restart limit reached (%s)", instance_name, max_restarts)
                                    del daemon_processes[instance_name]

                # Check scheduled plugins
                now = datetime.now()
                for instance_name, (plugin_class, config) in instances.items():
                    plugin_type = config.get('type', 'scheduled')
                    if plugin_type == 'scheduled':
                        next_run = scheduled_next_runs.get(instance_name)
                        if next_run and now >= next_run:
                            # Spawn process for scheduled run
                            proc = multiprocessing.Process(target=run_scheduled_plugin, args=(dotted_path(plugin_class), config, instance_name))
                            proc.start()
                            scheduled_last_runs[instance_name] = now
                            # Update next run
                            schedule = config.get('schedule')
                            if schedule and croniter:
                                cron = croniter(schedule, now)
                                scheduled_next_runs[instance_name] = cron.get_next(datetime)
                            else:
                                # Default interval
                                interval = config.get('interval', 300)  # 5 minutes
                                scheduled_next_runs[instance_name] = now + timedelta(seconds=interval)
                            logger.info("Scheduled run for %s at %s", instance_name, now)

                time.sleep(10)  # Check every 10 seconds

        except KeyboardInterrupt:
            logger.info("Stopping crawler service")
            for proc_info in daemon_processes.values():
                proc = proc_info['process']
                if proc.is_alive():
                    proc.terminate()
                    proc.join()
            self.stdout.write("Service stopped")

    def run_single_plugin(self, instance_name):
        crawler_plugins = getattr(settings, 'CRAWLER_PLUGINS', [])
        crawler_configs = getattr(settings, 'CRAWLER_CONFIGS', {})

        if instance_name not in crawler_configs:
            self.stderr.write("Unknown instance: %s" % instance_name)
            return
        
        config = crawler_configs[instance_name]
        plugin_name = config.get('name', instance_name)
        
        # Load the plugin class
        plugin_path = None
        for path in crawler_plugins:
            if plugin_name in path.lower():
                plugin_path = path
                break
        if not plugin_path:
            plugin_path = 'crawlers.plugins.%s.%s' % (plugin_name, plugin_name.title().replace('_', ''))
        
        try:
            module_path, class_name = plugin_path.rsplit('.', 1)
            module = importlib.import_module(module_path)
            plugin_class = getattr(module, class_name)
        except Exception as e:
            self.stderr.write("Failed to load plugin %s: %s" % (plugin_path, e))
            return
        
        plugin = plugin_class(config)
        plugin.run()
        self.stdout.write("Ran instance: %s" % instance_name)
