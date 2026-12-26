from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from engines.naming.normalization import normalize_number
from .models import Document, DocumentIdentifier
from .primary_policy import PRIMARY_FIELD_BY_TYPE


@transaction.atomic
def set_primary_identifier(
    document: Document,
    *,
    value: str,
    field_key: str | None = None,
    source: str = DocumentIdentifier.Source.MANUAL,
    label: str = "",
    confidence=None,
    verified: bool = True,
) -> DocumentIdentifier | None:
    """Set zero or one primary identifier for a document.

    The parent Document row is locked first. Existing identifier rows are
    demoted before a replacement is promoted, keeping the operation compatible
    with the partial unique database constraint.
    """
    Document.objects.select_for_update().only("pk").get(pk=document.pk)
    rows = DocumentIdentifier.objects.filter(document_id=document.pk)
    rows.filter(is_primary=True).update(is_primary=False)

    display_value = str(value or "").strip()[:100]
    normalized = normalize_number(display_value)[:100]
    if not normalized:
        return None

    field_key = (field_key or PRIMARY_FIELD_BY_TYPE.get(document.document_type, "document_number"))[:48]
    source = str(source or DocumentIdentifier.Source.MANUAL)
    label = str(label or field_key)[:120]

    candidates = list(rows.filter(field_key=field_key, source=source))
    # Prefer an exact normalized-key match. A legacy row may have an older
    # normalization format; only update it when no canonical row already exists.
    target = next((item for item in candidates if item.normalized_value == normalized), None)
    if target is None:
        target = next(
            (item for item in candidates
             if normalize_number(item.normalized_value) == normalized
             or normalize_number(item.value) == normalized),
            None,
        )

    if target is None:
        target = DocumentIdentifier.objects.create(
            document_id=document.pk,
            field_key=field_key,
            label=label,
            value=display_value,
            normalized_value=normalized,
            source=source,
            confidence=confidence,
            is_primary=False,
            is_verified=bool(verified),
        )
    else:
        target.label = label
        target.value = display_value
        target.normalized_value = normalized
        target.confidence = confidence
        target.is_verified = bool(verified)
        target.updated_at = timezone.now()
        target.save(update_fields=["label", "value", "normalized_value", "confidence", "is_verified", "updated_at"])

    # A single row is promoted only after all previous primary flags are cleared.
    DocumentIdentifier.objects.filter(pk=target.pk).update(
        is_primary=True,
        is_verified=bool(verified),
        updated_at=timezone.now(),
    )
    target.refresh_from_db()
    return target
