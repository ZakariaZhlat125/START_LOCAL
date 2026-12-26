from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from io import StringIO
from django.test import TestCase
from django.urls import reverse

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from apps.ingestion.models import Upload
from apps.review.models import ReviewDecision
from apps.review.center import _wilson_interval


class PrecisionReviewCenterTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="reviewer", password="test-password-123")
        self.other_user = user_model.objects.create_user(username="other", password="test-password-123")
        self.client.login(username="reviewer", password="test-password-123")

    def make_upload(self, owner, name="source.pdf"):
        return Upload.objects.create(
            owner=owner,
            original_filename=name,
            source_file=SimpleUploadedFile(name, b"%PDF-1.4\n% test\n"),
            status=Upload.Status.PARTIAL,
            total_pages=5,
        )

    def make_document(self, upload, **kwargs):
        defaults = dict(
            ordinal=1,
            start_page=1,
            end_page=2,
            status=Document.Status.NEEDS_REVIEW,
            review_required=True,
            review_reason="conflicting_candidates",
            document_number="",
        )
        defaults.update(kwargs)
        return Document.objects.create(upload=upload, **defaults)

    def test_review_center_is_login_protected(self):
        self.client.logout()
        response = self.client.get(reverse("review_center"))
        self.assertEqual(response.status_code, 302)

    def test_queue_is_owner_scoped_and_shows_only_review_required_documents(self):
        own_upload = self.make_upload(self.user, "my invoices.pdf")
        other_upload = self.make_upload(self.other_user, "other invoices.pdf")
        pending = self.make_document(own_upload)
        self.make_document(own_upload, ordinal=2, status=Document.Status.IDENTIFIED, review_required=False, review_reason="")
        self.make_document(other_upload)

        response = self.client.get(reverse("review_center"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "my invoices.pdf")
        self.assertNotContains(response, "other invoices.pdf")
        self.assertEqual(response.context["queue_total"], 1)
        self.assertEqual(response.context["page_obj"].object_list[0].pk, pending.pk)

    def test_filter_by_upload_returns_only_matching_upload(self):
        first = self.make_upload(self.user, "first.pdf")
        second = self.make_upload(self.user, "second.pdf")
        first_doc = self.make_document(first)
        self.make_document(second, review_reason="no_labelled_number")

        response = self.client.get(reverse("review_center"), {"upload": str(first.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["queue_total"], 1)
        self.assertEqual(response.context["page_obj"].object_list[0].pk, first_doc.pk)

    def test_sample_confirmation_writes_review_decision_and_audit_event(self):
        upload = self.make_upload(self.user, "auto.pdf")
        document = self.make_document(
            upload,
            status=Document.Status.IDENTIFIED,
            review_required=False,
            review_reason="",
            document_number="INV-9001",
        )
        AuditEvent.objects.create(
            action="precision_audit_sampled",
            entity_type="Document",
            entity_id=str(document.pk),
            metadata={"sample_batch": "batch-test"},
        )

        response = self.client.post(reverse("confirm_precision_sample", args=[document.pk]))
        self.assertRedirects(response, reverse("review_center") + "?tab=samples")
        decision = ReviewDecision.objects.get(document=document)
        self.assertEqual(decision.decision, "audit_ok")
        self.assertEqual(decision.previous_number, "INV-9001")
        self.assertEqual(decision.approved_number, "INV-9001")
        self.assertTrue(AuditEvent.objects.filter(
            action="precision_audit_confirmed", entity_type="Document", entity_id=str(document.pk)
        ).exists())

    def test_other_owner_cannot_confirm_sample(self):
        upload = self.make_upload(self.other_user, "private.pdf")
        document = self.make_document(
            upload,
            status=Document.Status.IDENTIFIED,
            review_required=False,
            review_reason="",
            document_number="INV-100",
        )
        AuditEvent.objects.create(
            action="precision_audit_sampled", entity_type="Document", entity_id=str(document.pk), metadata={}
        )
        response = self.client.post(reverse("confirm_precision_sample", args=[document.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertFalse(ReviewDecision.objects.filter(document=document).exists())

    def test_metadata_only_save_does_not_complete_precision_sample(self):
        upload = self.make_upload(self.user, "auto-metadata.pdf")
        document = self.make_document(
            upload,
            status=Document.Status.IDENTIFIED,
            review_required=False,
            review_reason="",
            document_number="INV-500",
        )
        AuditEvent.objects.create(
            action="precision_audit_sampled", entity_type="Document",
            entity_id=str(document.pk), metadata={"sample_batch": "batch-test"},
        )
        ReviewDecision.objects.create(
            document=document, reviewer=self.user,
            previous_number="INV-500", approved_number="INV-500",
            decision="manual_edit", notes="Changed supplier metadata only.",
        )
        response = self.client.get(reverse("review_center"), {"tab": "samples"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["sample_pending_count"], 1)

    def test_random_sample_command_dry_run_does_not_write_events(self):
        upload = self.make_upload(self.user, "auto-sample.pdf")
        document = self.make_document(
            upload,
            status=Document.Status.IDENTIFIED,
            review_required=False,
            review_reason="",
            document_number="INV-700",
            output_file=SimpleUploadedFile("INV-700.pdf", b"%PDF-1.4\n% sample\n"),
        )
        output = StringIO()
        call_command("sample_auto_identification_audit", sample_size=1, days=30, dry_run=True, stdout=output, seed=7)
        self.assertIn("DRY RUN", output.getvalue())
        self.assertFalse(AuditEvent.objects.filter(
            action="precision_audit_sampled", entity_id=str(document.pk)
        ).exists())

    def test_wilson_interval_is_bounded_and_wide_for_tiny_samples(self):
        low, high = _wilson_interval(1, 1)
        self.assertGreaterEqual(low, 0.0)
        self.assertLessEqual(high, 1.0)
        self.assertLess(low, 1.0)
        self.assertGreater(high, 0.0)
