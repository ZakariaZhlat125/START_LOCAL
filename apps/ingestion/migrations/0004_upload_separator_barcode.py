from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("ingestion", "0003_upload_batch_grouping"),
        ("ingestion", "0004_alter_processingjob_status"),
    ]
    operations = [
        migrations.AddField(
            model_name="upload",
            name="separator_barcode",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
    ]
