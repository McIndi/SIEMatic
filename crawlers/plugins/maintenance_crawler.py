"""
Crawler plugin for housekeeping: prunes old batch receipts and expired sessions.

Without this, one receipt row is written for every delivered batch and one
session row for every login, and both tables grow for ever.
"""

import logging

from django.core.management import call_command

from .base import BaseCrawlerPlugin

logger = logging.getLogger(__name__)


class MaintenanceCrawler(BaseCrawlerPlugin):
    """Delete batch receipts older than `receipt_retention_days` and expired sessions."""
    name = 'maintenance_crawler'

    def run(self):
        logger.info("Running %s crawler", self.name)
        days = self.config.get('receipt_retention_days', 30)
        # Each step is separate so a failure in one does not skip the other.
        try:
            call_command('prune_batch_receipts', days=days)
        except Exception:
            logger.exception("Error pruning batch receipts in %s", self.name)
        try:
            call_command('clearsessions')
        except Exception:
            logger.exception("Error clearing sessions in %s", self.name)
