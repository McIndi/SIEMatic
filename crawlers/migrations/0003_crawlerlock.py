from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('crawlers', '0002_finding_assignee_finding_notes_finding_status'),
    ]

    operations = [
        migrations.CreateModel(
            name='CrawlerLock',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=255, unique=True)),
                ('token', models.CharField(max_length=64)),
                ('locked_at', models.DateTimeField()),
            ],
        ),
    ]
