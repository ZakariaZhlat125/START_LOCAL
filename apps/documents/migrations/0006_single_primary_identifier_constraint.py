from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0005_single_primary_identifier"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="documentidentifier",
            constraint=models.UniqueConstraint(
                fields=("document",),
                condition=Q(is_primary=True),
                name="uniq_doc_single_primary",
            ),
        ),
    ]
