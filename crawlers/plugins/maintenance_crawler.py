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

# A receipt is what stops a replayed batch from being stored twice. The
# indexer refuses a batch older than INDEXER_MAX_BATCH_AGE_DAYS, so a receipt
# only has to outlive that window. Retention must be at least the window plus
# this margin, and a warning is logged below twice the window.
MARGIN_DAYS = 1
WARN_RETENTION_FACTOR = 2


def check_receipt_retention(retention_days, indexer_max_batch_age_days):
    """Raise ValueError if receipts would be deleted while the indexer still accepts replays."""
    window = indexer_max_batch_age_days
    minimum = window + MARGIN_DAYS
    if retention_days < minimum:
        raise ValueError(
            f'BATCH_RECEIPT_RETENTION_DAYS={retention_days} is shorter than '
            f'INDEXER_MAX_BATCH_AGE_DAYS={window} plus {MARGIN_DAYS} day. '
            f'A replayed batch could be stored twice. Use at least {minimum} days.'
        )
    if retention_days < WARN_RETENTION_FACTOR * window:
        logger.warning(
            'BATCH_RECEIPT_RETENTION_DAYS=%s is shorter than 2 times '
            'INDEXER_MAX_BATCH_AGE_DAYS=%s days. Raise it to at least %s days.',
            retention_days, window, WARN_RETENTION_FACTOR * window,
        )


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
        from django.conf import settings
        logger.info("Running %s crawler", self.name)
        days = self.config.get('receipt_retention_days', 30)
        batch_size = self.config.get('batch_size', 5000)
        try:
            check_receipt_retention(days, getattr(settings, 'INDEXER_MAX_BATCH_AGE_DAYS', 7))
            call_command('prune_batch_receipts', days=days, batch_size=batch_size)
        except Exception:
            logger.exception("Error pruning batch receipts in %s", self.name)
        # Separate step so a failure above does not skip session clean-up.
        try:
            deleted = clear_expired_sessions(batch_size)
            logger.info("Deleted %s expired sessions", deleted)
        except Exception:
            logger.exception("Error clearing sessions in %s", self.name)
