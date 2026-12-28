"""
Django settings for SIEMatic crawler role.

For running the crawlers.
"""

from .base import *

CRAWLER_PLUGINS = [
    'crawlers.plugins.failed_login_crawler.FailedLoginCrawler',
    'crawlers.plugins.always_finding_crawler.AlwaysFindingCrawler',
    'crawlers.plugins.data_retention_crawler.DataRetentionCrawler',
    'crawlers.plugins.maintenance_crawler.MaintenanceCrawler',
]

# Oldest batch the indexer stores, in days. Batch receipt retention is checked
# against it. The same setting is read by the indexer; the default matches.
INDEXER_MAX_BATCH_AGE_DAYS = env_int('INDEXER_MAX_BATCH_AGE_DAYS', 7)

CRAWLER_CONFIGS = {
    'failed_login_crawler': {
        'name': 'failed_login_crawler',
        'enabled': True,
        'type': 'daemon',  # 'daemon' or 'scheduled'
        'restart': True,   # True (infinite), False (none), or int (max attempts)
        'interval': 60,    # Scan interval in seconds (for daemon)
        'realert_cooldown': 300,  # Seconds to prevent re-alerting same event
        'db_alias': 'default',
        'alerting_plugins': ['email_alert'],  # Alerting plugins to use for this crawler
        # An event matches if its data contains any of these terms (case-insensitive).
        # 'LOGIN_ERROR' is the Keycloak event type for a failed login.
        'match_terms': ['failed login', 'LOGIN_ERROR'],
    },
    # Test rule. It links a finding to the oldest event on every run and sends an
    # alert, so it is off by default. To try the alert path, set 'enabled' to True
    # and restart the crawler service. Set it back to False when you are done.
    'always_finding_crawler': {
        'name': 'always_finding_crawler',
        'enabled': False,
        'type': 'scheduled',  # Run on schedule
        'schedule': '*/1 * * * *',  # Every minute (cron syntax)
        'db_alias': 'default',
        'alerting_plugins': ['email_alert'],  # Send email alerts
        'realert_cooldown': 60 * 5,  # Cooldown in seconds (5 minutes)
    },
    '30_day_retention_crawler': {
        'name': 'data_retention_crawler',
        'enabled': True,
        'type': 'scheduled',
        'schedule': '0,5,10,15,20,25,30,35,40,45,50,55 * * * *',  # Every 5 minutes
        'retention_days': 30,
        'db_alias': 'default',
        'rules': [
            {
                'split_by': 'index',
                # No allow list: every index not denied here is kept 30 days,
                # including indexes you add. The denied indexes have their own
                # shorter rules below.
                'deny': ['windows_events', 'scheduled_tasks', 'watchdog'],
            },
        ],
    },
    '7_day_retention_crawler': {
        'name': 'data_retention_crawler',
        'enabled': True,
        'type': 'scheduled',
        'schedule': '1,6,11,16,21,26,31,36,41,46,51,56 * * * *',  # Every 5 minutes
        'retention_days': 7,
        'db_alias': 'default',
        'rules': [
            {
                'split_by': 'index',
                'allow': ['windows_events', 'scheduled_tasks'],
                'deny': [],
            },
        ],
    },
    '3_day_retention_crawler': {
        'name': 'data_retention_crawler',
        'enabled': True,
        'type': 'scheduled',
        'schedule': '2,7,12,17,22,27,32,37,42,47,52,57 * * * *',  # Every 5 minutes
        'retention_days': 3,
        'db_alias': 'default',
        'rules': [
            {
                'split_by': 'index',
                'allow': ['watchdog'],
                'deny': [],
            },
        ],
    },
    # Deletes batch receipts older than BATCH_RECEIPT_RETENTION_DAYS (default 30)
    # and expired login sessions. Runs once a day at 03:17.
    'maintenance_crawler': {
        'name': 'maintenance_crawler',
        'enabled': True,
        'type': 'scheduled',
        'schedule': '17 3 * * *',
        'receipt_retention_days': env_int('BATCH_RECEIPT_RETENTION_DAYS', 30),
        'db_alias': 'default',
    },
}

ALERTING_PLUGINS = [
    'crawlers.alerting.email_alert.EmailAlert',
    'crawlers.alerting.webhook_alert.WebhookAlert',
]

ALERTING_CONFIGS = {
    'email_alert': {
        'recipients': ['admin@example.com'],  # List of email addresses
        'from_email': DEFAULT_FROM_EMAIL,  # Optional, defaults to DEFAULT_FROM_EMAIL
    },
    # Sends nothing until 'urls' is filled in and a crawler lists 'webhook_alert'.
    'webhook_alert': {
        'urls': [],  # e.g. ['https://soar.example.com/hooks/siematic']
        # 'secret_env': 'SIEMATIC_WEBHOOK_SECRET',  # env var holding the HMAC key
        # 'base_url': 'https://siematic.example.com',  # for the finding link
        # 'allowed_hosts': ['soar.example.com'],
        # 'timeout': 10,
    },
}
