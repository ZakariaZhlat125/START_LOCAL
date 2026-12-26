from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("recognition", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="ocrrun",
            name="page_number",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="ocrrun",
            name="preprocessing_profile",
            field=models.CharField(blank=True, max_length=24),
        ),
        migrations.AddField(
            model_name="numbercandidate",
            name="page_number",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="numbercandidate",
            name="field_key",
            field=models.CharField(db_index=True, default="invoice_number", max_length=32),
        ),
        migrations.AddField(
            model_name="numbercandidate",
            name="priority",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddIndex(
            model_name="numbercandidate",
            index=models.Index(fields=["document", "field_key", "normalized_value"], name="candidate_field_value_idx"),
        ),
    ]
