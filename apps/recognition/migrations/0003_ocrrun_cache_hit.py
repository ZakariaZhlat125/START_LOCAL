from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("recognition", "0002_candidate_context_and_ocr_profiles"),
        ("recognition", "0003_numbercandidate_line_box"),
    ]
    operations = [
        migrations.AddField(
            model_name="ocrrun",
            name="cache_hit",
            field=models.BooleanField(db_index=True, default=False),
        ),
    ]
