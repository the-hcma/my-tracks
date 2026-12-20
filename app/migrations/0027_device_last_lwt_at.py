# Generated manually for the MQTT disconnect activity time.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("my_tracks", "0026_pki_key_size_constants"),
    ]

    operations = [
        migrations.AddField(
            model_name="device",
            name="last_lwt_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Activity time of the latest MQTT disconnect stored for this device",
                null=True,
            ),
        ),
    ]
