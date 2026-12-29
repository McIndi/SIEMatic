"""
Crawler plugin for housekeeping: prunes old batch receipts and expired sessions.

Without this, one receipt row is written for every delivered batch and one
session row for every login, and both tables grow for ever.
"""

import logging

from django.core.management import call_command
from django.utils import timezone

from .base import BaseCrawlerPlugin

logger = logging.getLogger(__name__)

def clear_expired_sessions(batch_size=5000, _after_select=None):
    """Delete expired sessions in batches and return how many went."""
    from django.contrib.sessions.models import Session
    from agent.management.commands.prune_batch_receipts import delete_in_batches
    return delete_in_batches(
        Session.objects.filter(expire_date__lt=timezone.now()), batch_size=batch_size,
        _after_select=_after_select,
    )


class MaintenanceCrawler(BaseCrawlerPlugin):
    """Delete batch receipts older than `receipt_retention_days` and expired sessions."""
    name = 'maintenance_crawler'

    def run(self):
        logger.info("Running %s crawler", self.name)
        days = self.config.get('receipt_retention_days', 30)
        batch_size = self.config.get('batch_size', 5000)
        try:
            call_command('prune_batch_receipts', days=days, batch_size=batch_size)
        except Exception:
            logger.exception("Error pruning batch receipts in %s", self.name)
        # Separate step so a failure above does not skip session clean-up.
        try:
            deleted = clear_expired_sessions(batch_size)
            logger.info("Deleted %s expired sessions", deleted)
        except Exception:
            logger.exception("Error clearing sessions in %s", self.name)
