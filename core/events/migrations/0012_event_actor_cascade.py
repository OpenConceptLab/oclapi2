import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """A hard-deleted user's events go with them: left in place, they stopped the delete."""

    dependencies = [
        ('events', '0011_private_follow_events'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name='event',
            name='actor',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name='actor_events',
                to=settings.AUTH_USER_MODEL),
        ),
    ]
