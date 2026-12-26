import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ingestion", "0002_job_metrics_and_upload_size")]

    operations = [
        migrations.AddField(
            model_name="upload",
            name="batch_id",
            field=models.UUIDField(db_index=True, default=uuid.uuid4, editable=False),
        ),
        migrations.AddIndex(
            model_name="upload",
            index=models.Index(fields=["owner", "batch_id"], name="upload_owner_batch_idx"),
        ),
    ]
