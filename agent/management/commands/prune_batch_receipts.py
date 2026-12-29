import logging
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from agent.models import BatchReceipt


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


def delete_in_batches(queryset, batch_size=5000, pause=0.1, _after_select=None):
    """Delete a queryset `batch_size` rows at a time and return the total deleted.

    One huge delete holds locks and bloats the transaction log, so each batch is
    its own short transaction with a pause after it.
    """
    total = 0
    while True:
        pks = list(queryset.values_list('pk', flat=True)[:batch_size])
        if not pks:
            return total
        if _after_select:  # test hook: lets a test change rows between select and delete
            _after_select(pks)
        # Repeat the condition so a row that changed after the select, such as
        # a session renewed meanwhile, is not deleted.
        deleted, _ = queryset.filter(pk__in=pks).delete()
        total += deleted
        if len(pks) < batch_size:
            return total
        time.sleep(pause)


class Command(BaseCommand):
    help = 'Delete expired batch receipts after the configured replay window.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30)
        parser.add_argument('--batch-size', type=int, default=5000)

    def handle(self, *args, **options):
        days = options['days']
        if days < 1:
            raise CommandError('--days must be at least 1')
        if options['batch_size'] < 1:
            raise CommandError('--batch-size must be at least 1')
        try:
            check_receipt_retention(days, settings.INDEXER_MAX_BATCH_AGE_DAYS)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        cutoff = timezone.now() - timedelta(days=days)
        deleted = delete_in_batches(
            BatchReceipt.objects.filter(created__lt=cutoff),
            batch_size=options['batch_size'],
        )
        self.stdout.write(self.style.SUCCESS(f'Deleted {deleted} expired batch receipts.'))
