import time
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from agent.models import BatchReceipt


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
        cutoff = timezone.now() - timedelta(days=days)
        deleted = delete_in_batches(
            BatchReceipt.objects.filter(created__lt=cutoff),
            batch_size=options['batch_size'],
        )
        self.stdout.write(self.style.SUCCESS(f'Deleted {deleted} expired batch receipts.'))
