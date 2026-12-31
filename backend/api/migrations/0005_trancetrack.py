from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0004_audiojob_kind"),
    ]

    operations = [
        migrations.CreateModel(
            name="TranceTrack",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("song", models.JSONField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["-updated_at"],
            },
        ),
    ]
