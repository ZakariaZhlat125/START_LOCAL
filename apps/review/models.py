from django.conf import settings
from django.db import models


class ReviewDecision(models.Model):
    document = models.ForeignKey("documents.Document", on_delete=models.CASCADE, related_name="review_decisions")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="archive_review_decisions")
    previous_number = models.CharField(max_length=100, blank=True)
    approved_number = models.CharField(max_length=100, blank=True)
    decision = models.CharField(max_length=20, default="approved")
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Review {self.pk} · Document {self.document_id}"
