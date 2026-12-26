from django.contrib import admin
from .models import ReviewDecision

@admin.register(ReviewDecision)
class ReviewDecisionAdmin(admin.ModelAdmin):
    list_display = ["id", "document", "reviewer", "approved_number", "created_at"]
    search_fields = ["approved_number", "previous_number", "notes"]
    readonly_fields = [field.name for field in ReviewDecision._meta.fields]
