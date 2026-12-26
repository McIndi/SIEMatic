"""
Example crawler plugin: Detects failed login attempts.
"""

import logging
import time
from datetime import timedelta
from django.db.models import Q
from django.utils import timezone
from .base import BaseCrawlerPlugin

logger = logging.getLogger(__name__)

class FailedLoginCrawler(BaseCrawlerPlugin):
    """
    Crawler that detects failed login events.
    Looks for any of the configured `match_terms` in the data field. The
    default terms are 'failed login' and 'LOGIN_ERROR' (Keycloak).
    """
    name = 'failed_login_crawler'
    default_match_terms = ('failed login', 'LOGIN_ERROR')

    def run(self):
        logger.info(f"Running {self.name} crawler")
        plugin_type = self.config.get('type', 'scheduled')
        if plugin_type == 'daemon':
            interval = self.config.get('interval', 60)
            while True:
                self._scan()
                time.sleep(interval)
        else:
            self._scan()

    def _scan(self):
        # Limit to events created within 1.5x the interval ago
        interval = self.config.get('interval', 60)
        since = timezone.now() - timedelta(seconds=interval * 1.5)
        terms = self.config.get('match_terms') or self.default_match_terms
        match = Q()
        for term in terms:
            match |= Q(data__icontains=term)
        queryset = self.get_queryset().filter(match, created__gte=since)
        for event in queryset:
            self.create_finding(
                event=event,
                rule_name=self.name,
                description="Failed login detected in event data: %s..." % event.data[:100],
                severity='medium',
                mitre_tactic='Credential Access',
                mitre_technique='Brute Force',
            )
        logger.info("%s crawler scan completed", self.name)
