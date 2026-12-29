import multiprocessing
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from events.models import Event

from .forms import FindingTriageForm
from .models import CrawlerLock, Finding
from unittest import mock
from django.core.management import call_command
from django.core.management.base import CommandError
from .alerting.email_alert import EmailAlert
from .plugins.always_finding_crawler import AlwaysFindingCrawler
from .management.commands.run_crawlers import dotted_path, run_scheduled_plugin
from .plugins.base import BaseCrawlerPlugin
from .plugins.data_retention_crawler import DataRetentionCrawler
from .plugins.failed_login_crawler import FailedLoginCrawler
from agent.management.commands.prune_batch_receipts import check_receipt_retention
from .plugins.maintenance_crawler import MaintenanceCrawler, clear_expired_sessions
from agent.models import BatchReceipt
from django.contrib.sessions.models import Session
from SIEMatic.settings import crawler as crawler_settings


class FindingTriageViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.event = Event.objects.create(
            index='security',
            sourcetype='json',
            source='test',
            host='workstation-1',
            data='{"message": "failed login"}',
            extracted_fields={'username': 'analyst'},
        )
        cls.finding = Finding.objects.create(
            event=cls.event,
            rule_name='Repeated failed login',
            description='Several failed logins were observed.',
            severity='high',
            mitre_tactic='Credential Access',
            mitre_technique='Brute Force',
        )
        cls.other_finding = Finding.objects.create(
            event=cls.event,
            rule_name='Benign test',
            description='A low severity test.',
            severity='low',
            status=Finding.Status.RESOLVED,
        )
        cls.viewer = get_user_model().objects.create_user(
            username='viewer',
            password='test-password',
        )
        cls.viewer.groups.clear()
        cls.viewer.user_permissions.add(
            Permission.objects.get(codename='view_finding', content_type__app_label='crawlers'),
        )
        cls.editor = get_user_model().objects.create_user(
            username='editor',
            password='test-password',
        )
        cls.editor.groups.clear()
        cls.editor.user_permissions.add(
            *Permission.objects.filter(
                codename__in=('view_finding', 'change_finding'),
                content_type__app_label='crawlers',
            ),
        )
        cls.unprivileged = get_user_model().objects.create_user(
            username='unprivileged',
            password='test-password',
        )
        cls.unprivileged.groups.clear()
        cls.staff = get_user_model().objects.create_user(
            username='staff',
            password='test-password',
            is_staff=True,
        )
        cls.staff.groups.clear()
        cls.staff.user_permissions.add(
            Permission.objects.get(codename='view_finding', content_type__app_label='crawlers'),
        )

    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(reverse('crawlers:finding_list'))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('crawlers:finding_list')}",
        )

    def test_user_without_view_permission_gets_forbidden(self):
        self.client.force_login(self.unprivileged)

        response = self.client.get(reverse('crawlers:finding_list'))

        self.assertEqual(response.status_code, 403)

    def test_viewer_can_list_and_inspect_finding_and_event(self):
        self.client.force_login(self.viewer)

        list_response = self.client.get(reverse('crawlers:finding_list'))
        detail_response = self.client.get(
            reverse('crawlers:finding_detail', args=(self.finding.pk,)),
        )

        self.assertContains(list_response, self.finding.rule_name)
        self.assertContains(detail_response, self.finding.description)
        self.assertContains(detail_response, 'Credential Access')
        self.assertContains(detail_response, 'failed login')
        self.assertContains(detail_response, 'username')

    def test_list_filters_by_severity_status_rule_and_date(self):
        self.client.force_login(self.viewer)
        today = timezone.localdate()

        response = self.client.get(reverse('crawlers:finding_list'), {
            'severity': 'high',
            'status': Finding.Status.NEW,
            'rule_name': 'failed',
            'date_from': today - timedelta(days=1),
            'date_to': today + timedelta(days=1),
        })

        self.assertContains(response, self.finding.rule_name)
        self.assertNotContains(response, self.other_finding.rule_name)

    def test_viewer_cannot_update_triage(self):
        self.client.force_login(self.viewer)

        response = self.client.post(
            reverse('crawlers:finding_update', args=(self.finding.pk,)),
            {'status': Finding.Status.ACKNOWLEDGED, 'notes': 'Reviewed'},
        )

        self.assertEqual(response.status_code, 403)
        self.finding.refresh_from_db()
        self.assertEqual(self.finding.status, Finding.Status.NEW)

    def test_editor_can_only_update_triage_fields(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse('crawlers:finding_update', args=(self.finding.pk,)),
            {
                'status': Finding.Status.IN_PROGRESS,
                'assignee': self.editor.pk,
                'notes': 'Investigating this host.',
                'rule_name': 'Tampered rule',
                'severity': 'critical',
            },
        )

        self.assertRedirects(
            response,
            reverse('crawlers:finding_detail', args=(self.finding.pk,)),
        )
        self.finding.refresh_from_db()
        self.assertEqual(self.finding.status, Finding.Status.IN_PROGRESS)
        self.assertEqual(self.finding.assignee, self.editor)
        self.assertEqual(self.finding.notes, 'Investigating this host.')
        self.assertEqual(self.finding.rule_name, 'Repeated failed login')
        self.assertEqual(self.finding.severity, 'high')

    def test_editor_can_bulk_update_status(self):
        self.client.force_login(self.editor)

        response = self.client.post(reverse('crawlers:finding_bulk_update'), {
            'finding_ids': [self.finding.pk, self.other_finding.pk],
            'status': Finding.Status.FALSE_POSITIVE,
        })

        self.assertRedirects(response, reverse('crawlers:finding_list'))
        self.assertEqual(
            Finding.objects.filter(status=Finding.Status.FALSE_POSITIVE).count(),
            2,
        )

    def test_non_staff_gets_forbidden_instead_of_admin_login_redirect(self):
        self.client.force_login(self.editor)
        denied = self.client.post(
            reverse('crawlers:finding_delete', args=(self.finding.pk,)),
        )
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn('Location', denied)
        self.assertTrue(Finding.objects.filter(pk=self.finding.pk).exists())

    def test_anonymous_delete_uses_application_login(self):
        delete_url = reverse('crawlers:finding_delete', args=(self.finding.pk,))

        response = self.client.get(delete_url)

        self.assertRedirects(response, f'{reverse("login")}?next={delete_url}')

    def test_staff_can_delete(self):
        self.client.force_login(self.staff)
        deleted = self.client.post(
            reverse('crawlers:finding_delete', args=(self.finding.pk,)),
        )
        self.assertRedirects(deleted, reverse('crawlers:finding_list'))
        self.assertFalse(Finding.objects.filter(pk=self.finding.pk).exists())


class FindingTriageFormTests(TestCase):
    def test_form_exposes_only_triage_fields(self):
        self.assertEqual(
            list(FindingTriageForm().fields),
            ['status', 'assignee', 'notes'],
        )


class CrawlerBehaviorTests(TestCase):
    def setUp(self):
        self.event = Event.objects.create(
            host="target",
            sourcetype="json",
            data='{"message": "test"}',
        )

    def test_crawler_creates_finding_and_honors_realert_cooldown(self):
        crawler = AlwaysFindingCrawler({"realert_cooldown": 300})

        crawler.run()
        crawler.run()

        self.assertEqual(Finding.objects.count(), 1)
        finding = Finding.objects.get()
        self.assertEqual(finding.event, self.event)
        self.assertEqual(finding.rule_name, "always_finding_test")

    def test_retention_deletes_only_old_matching_rows(self):
        old_match = self.event
        old_other = Event.objects.create(host="keep", data="old")
        recent_match = Event.objects.create(host="target", data="recent")
        old_time = timezone.now() - timedelta(days=31)
        Event.objects.filter(pk__in=[old_match.pk, old_other.pk]).update(
            created=old_time,
        )

        crawler = DataRetentionCrawler({
            "retention_days": 30,
            "rules": [{
                "split_by": "host",
                "allow": ["target"],
                "deny": [],
            }],
        })
        crawler.run()

        self.assertFalse(Event.objects.filter(pk=old_match.pk).exists())
        self.assertTrue(Event.objects.filter(pk=old_other.pk).exists())
        self.assertTrue(Event.objects.filter(pk=recent_match.pk).exists())

    def test_retention_preserves_events_with_actionable_findings(self):
        old_time = timezone.now() - timedelta(days=31)
        events = []
        for status in Finding.actionable_statuses():
            event = Event.objects.create(host="target", data=status)
            Event.objects.filter(pk=event.pk).update(created=old_time)
            Finding.objects.create(
                event=event,
                rule_name=f"{status} finding",
                description="This finding requires action.",
                status=status,
            )
            events.append(event)

        DataRetentionCrawler({
            "retention_days": 30,
            "rules": [{}],
        }).run()

        self.assertEqual(
            Event.objects.filter(pk__in=[event.pk for event in events]).count(),
            len(events),
        )
        self.assertEqual(Finding.objects.count(), len(events))

    def test_retention_deletes_old_events_with_only_terminal_findings(self):
        old_time = timezone.now() - timedelta(days=31)
        events = []
        for status in (Finding.Status.RESOLVED, Finding.Status.FALSE_POSITIVE):
            event = Event.objects.create(host="target", data=status)
            Event.objects.filter(pk=event.pk).update(created=old_time)
            Finding.objects.create(
                event=event,
                rule_name=f"{status} finding",
                description="This finding does not require action.",
                status=status,
            )
            events.append(event)

        with self.assertLogs(
            "crawlers.plugins.data_retention_crawler",
            level="INFO",
        ) as logs:
            DataRetentionCrawler({
                "retention_days": 30,
                "rules": [{}],
            }).run()

        self.assertFalse(
            Event.objects.filter(pk__in=[event.pk for event in events]).exists(),
        )
        self.assertFalse(Finding.objects.exists())
        self.assertTrue(any(
            "Total deleted: 2 events and 2 findings" in message
            for message in logs.output
        ))

    def test_retention_preserves_mixed_status_event(self):
        old_time = timezone.now() - timedelta(days=31)
        Event.objects.filter(pk=self.event.pk).update(created=old_time)
        Finding.objects.create(
            event=self.event,
            rule_name="Resolved finding",
            description="This finding is resolved.",
            status=Finding.Status.RESOLVED,
        )
        Finding.objects.create(
            event=self.event,
            rule_name="Active finding",
            description="This finding requires action.",
            status=Finding.Status.IN_PROGRESS,
        )

        DataRetentionCrawler({
            "retention_days": 30,
            "rules": [{}],
        }).run()

        self.assertTrue(Event.objects.filter(pk=self.event.pk).exists())
        self.assertEqual(Finding.objects.filter(event=self.event).count(), 2)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="siematic@example.test",
    )
    def test_email_alert_uses_django_email_backend(self):
        finding = Finding.objects.create(
            event=self.event,
            rule_name="Suspicious process",
            description="A suspicious process started.",
            severity="high",
        )

        EmailAlert({"recipients": ["soc@example.test"]}).send_alert(finding)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["soc@example.test"])
        self.assertIn("Suspicious process", mail.outbox[0].subject)


class DefaultCrawlerConfigTests(TestCase):
    def test_test_crawler_is_off_by_default(self):
        config = crawler_settings.CRAWLER_CONFIGS['always_finding_crawler']
        self.assertFalse(config['enabled'])

    def test_default_30_day_rule_covers_agent_and_added_indexes(self):
        config = crawler_settings.CRAWLER_CONFIGS['30_day_retention_crawler']
        old = timezone.now() - timedelta(days=31)
        covered = ['network_security', 'host_security_posture', 'agents',
                   'sysmon', 'default', 'security', 'my_new_index']
        own_rule = ['windows_events', 'scheduled_tasks', 'watchdog']
        events = {
            name: Event.objects.create(index=name, host='h', data='x')
            for name in covered + own_rule
        }
        Event.objects.update(created=old)
        recent = Event.objects.create(index='network_security', host='h', data='new')

        DataRetentionCrawler(config).run()

        for name in covered:
            self.assertFalse(Event.objects.filter(pk=events[name].pk).exists(), name)
        for name in own_rule:
            self.assertTrue(Event.objects.filter(pk=events[name].pk).exists(), name)
        self.assertTrue(Event.objects.filter(pk=recent.pk).exists())

    def test_failed_login_matches_keycloak_login_error(self):
        config = crawler_settings.CRAWLER_CONFIGS['failed_login_crawler']
        keycloak = Event.objects.create(
            index='keycloak', host='kc', sourcetype='json',
            data='{"type": "LOGIN_ERROR", "error": "invalid_user_credentials"}',
        )
        text = Event.objects.create(index='kube', host='k', data='Failed login for bob')
        other = Event.objects.create(
            index='keycloak', host='kc', sourcetype='json',
            data='{"type": "LOGIN", "userId": "1"}',
        )

        FailedLoginCrawler(config)._scan()

        matched = set(Finding.objects.values_list('event_id', flat=True))
        self.assertEqual(matched, {keycloak.pk, text.pk})
        self.assertNotIn(other.pk, matched)


class MaintenanceCrawlerTests(TestCase):
    def make_receipt(self, name, age_days):
        receipt = BatchReceipt.objects.create(
            target=name, batch_id=name, content_digest='a' * 64, cursor='c', count=1,
        )
        BatchReceipt.objects.filter(pk=receipt.pk).update(
            created=timezone.now() - timedelta(days=age_days)
        )
        return receipt

    def make_session(self, key, expires_in_days):
        return Session.objects.create(
            session_key=key, session_data='x',
            expire_date=timezone.now() + timedelta(days=expires_in_days),
        )

    def test_default_config_is_enabled_and_scheduled(self):
        config = crawler_settings.CRAWLER_CONFIGS['maintenance_crawler']
        self.assertTrue(config['enabled'])
        self.assertEqual(config['type'], 'scheduled')
        self.assertEqual(config['receipt_retention_days'], 30)
        self.assertIn(
            'crawlers.plugins.maintenance_crawler.MaintenanceCrawler',
            crawler_settings.CRAWLER_PLUGINS,
        )

    def test_removes_old_receipts_and_expired_sessions_only(self):
        old_receipt = self.make_receipt('old', 31)
        new_receipt = self.make_receipt('new', 1)
        old_session = self.make_session('oldsession', -2)
        live_session = self.make_session('livesession', 2)

        MaintenanceCrawler(
            crawler_settings.CRAWLER_CONFIGS['maintenance_crawler']
        ).run()

        self.assertEqual(
            list(BatchReceipt.objects.values_list('pk', flat=True)), [new_receipt.pk]
        )
        self.assertFalse(BatchReceipt.objects.filter(pk=old_receipt.pk).exists())
        self.assertEqual(
            list(Session.objects.values_list('pk', flat=True)),
            [live_session.pk],
        )
        self.assertFalse(Session.objects.filter(pk=old_session.pk).exists())

    @override_settings(INDEXER_MAX_BATCH_AGE_DAYS=1)
    def test_retention_setting_is_used(self):
        self.make_receipt('ten-days', 10)
        MaintenanceCrawler({'receipt_retention_days': 5}).run()
        self.assertEqual(BatchReceipt.objects.count(), 0)

    def test_unsafe_retention_does_not_prune_receipts(self):
        self.make_receipt('old', 20)
        # 7 days is not above the default 7 day indexer window plus 1 day.
        with self.assertLogs('crawlers.plugins.maintenance_crawler', 'ERROR'):
            MaintenanceCrawler({'receipt_retention_days': 7}).run()
        self.assertEqual(BatchReceipt.objects.count(), 1)

    def test_check_receipt_retention_rules(self):
        with self.assertRaises(ValueError):
            check_receipt_retention(7, 7)
        with self.assertLogs('agent.management.commands.prune_batch_receipts', 'WARNING'):
            check_receipt_retention(8, 7)  # window plus 1 day is the minimum
        check_receipt_retention(14, 7)

    @override_settings(INDEXER_MAX_BATCH_AGE_DAYS=20)
    def test_retention_is_checked_against_the_indexer_window(self):
        self.make_receipt('old', 40)
        # 30 days is fine for 7 but not for a 30 day indexer window.
        with override_settings(INDEXER_MAX_BATCH_AGE_DAYS=30):
            with self.assertLogs('crawlers.plugins.maintenance_crawler', 'ERROR'):
                MaintenanceCrawler({'receipt_retention_days': 30}).run()
        self.assertEqual(BatchReceipt.objects.count(), 1)
        MaintenanceCrawler({'receipt_retention_days': 30}).run()
        self.assertEqual(BatchReceipt.objects.count(), 0)

    @override_settings(INDEXER_MAX_BATCH_AGE_DAYS=30)
    def test_manual_pruning_enforces_the_same_replay_window(self):
        old = self.make_receipt('old', 40)
        with self.assertRaisesRegex(CommandError, 'shorter than'):
            call_command('prune_batch_receipts', days=30)
        self.assertTrue(BatchReceipt.objects.filter(pk=old.pk).exists())
        call_command('prune_batch_receipts', days=31)
        self.assertFalse(BatchReceipt.objects.exists())

    def test_run_crawlers_refuses_unsafe_retention(self):
        configs = {'m': {'name': 'maintenance_crawler', 'receipt_retention_days': 5}}
        with override_settings(CRAWLER_CONFIGS=configs, CRAWLER_PLUGINS=[]):
            with self.assertRaisesRegex(CommandError, 'shorter than'):
                call_command('run_crawlers')

    def test_deletes_more_rows_than_one_batch(self):
        for i in range(7):
            self.make_receipt(f'old-{i}', 40)
            self.make_session(f'expired-{i}', -3)
        keep = self.make_receipt('new', 1)
        live = self.make_session('live', 2)
        MaintenanceCrawler({'receipt_retention_days': 30, 'batch_size': 3}).run()
        self.assertEqual(list(BatchReceipt.objects.values_list('pk', flat=True)), [keep.pk])
        self.assertEqual(list(Session.objects.values_list('pk', flat=True)), [live.pk])


class CrawlerLockTests(TestCase):
    def test_second_run_is_skipped_while_first_holds_lock(self):
        token = CrawlerLock.acquire('job', 3600)
        self.assertIsNotNone(token)
        self.assertIsNone(CrawlerLock.acquire('job', 3600))
        CrawlerLock.release('job', token)
        self.assertIsNotNone(CrawlerLock.acquire('job', 3600))

    def test_expired_runner_does_not_release_new_owners_lock(self):
        old = CrawlerLock.acquire('job', 3600)
        CrawlerLock.objects.update(locked_at=timezone.now() - timedelta(hours=2))
        new = CrawlerLock.acquire('job', 3600)
        self.assertIsNotNone(new)
        self.assertNotEqual(old, new)

        CrawlerLock.release('job', old)  # the expired runner exits

        self.assertTrue(CrawlerLock.objects.filter(name='job', token=new).exists())
        self.assertIsNone(CrawlerLock.acquire('job', 3600))  # third run is skipped
        self.assertFalse(CrawlerLock.renew('job', old))
        self.assertTrue(CrawlerLock.renew('job', new))

    def test_renew_keeps_lock_from_expiring(self):
        token = CrawlerLock.acquire('job', 3600)
        CrawlerLock.objects.update(locked_at=timezone.now() - timedelta(hours=2))
        self.assertTrue(CrawlerLock.renew('job', token))
        self.assertIsNone(CrawlerLock.acquire('job', 3600))

    @mock.patch('django.setup')
    def test_run_scheduled_plugin_skips_when_locked(self, _setup):
        token = CrawlerLock.acquire('job', 3600)
        with mock.patch.object(NoopCrawler, 'run') as run:
            run_scheduled_plugin(dotted_path(NoopCrawler), {'name': 'noop'}, 'job')
        run.assert_not_called()
        CrawlerLock.release('job', token)
        with mock.patch.object(NoopCrawler, 'run') as run:
            run_scheduled_plugin(dotted_path(NoopCrawler), {'name': 'noop'}, 'job')
        run.assert_called_once()
        self.assertFalse(CrawlerLock.objects.filter(name='job').exists())


class PruneRaceTests(TestCase):
    def test_session_renewed_between_select_and_delete_is_kept(self):
        for key in ('a', 'b', 'c'):
            Session.objects.create(
                session_key=key, session_data='x',
                expire_date=timezone.now() - timedelta(days=1),
            )

        def renew_b(pks):
            Session.objects.filter(session_key='b').update(
                expire_date=timezone.now() + timedelta(days=1)
            )

        deleted = clear_expired_sessions(batch_size=10, _after_select=renew_b)

        self.assertEqual(deleted, 2)
        self.assertEqual(list(Session.objects.values_list('session_key', flat=True)), ['b'])


class NoopCrawler(BaseCrawlerPlugin):
    """Importing this module needs Django's app registry, like a real plugin."""

    def run(self):
        pass


class CrawlerProcessStartTests(SimpleTestCase):
    def test_scheduled_plugin_starts_in_a_spawned_process(self):
        # Python 3.14 starts children with forkserver, and Windows uses spawn. Passing the plugin class
        # made the child import its module before django.setup(), which broke
        # every plugin that imports models, such as the retention crawler.
        context = multiprocessing.get_context('spawn')
        child = context.Process(
            target=run_scheduled_plugin,
            args=(dotted_path(NoopCrawler), {'name': 'noop'}),
        )
        child.start()
        child.join(60)
        self.assertEqual(child.exitcode, 0)
