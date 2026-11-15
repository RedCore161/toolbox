from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0003_audiojob"),
    ]

    operations = [
        migrations.AddField(
            model_name="audiojob",
            name="kind",
            field=models.CharField(choices=[("separate", "Separate"), ("voice", "Voice")], default="separate",
                                   max_length=16),
        ),
    ]
