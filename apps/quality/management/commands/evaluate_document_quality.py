from django.core.management.base import BaseCommand, CommandError

from apps.ingestion.models import Upload
from engines.quality.evaluator import evaluate_upload


class Command(BaseCommand):
    help = (
        "Evaluate OCR evidence, PDF/source-page integrity, and internal business checks. "
        "Dry-run by default; use --apply to store quality reports."
    )

    def add_arguments(self, parser):
        parser.add_argument("--upload-id", type=int, required=True)
        parser.add_argument("--apply", action="store_true", help="Persist reports; without this option, preview only.")
        parser.add_argument("--skip-pdf-check", action="store_true", help="Skip opening each generated PDF to compare page counts.")

    def handle(self, *args, **options):
        try:
            upload = Upload.objects.get(pk=options["upload_id"])
        except Upload.DoesNotExist as exc:
            raise CommandError(f"Upload {options['upload_id']} does not exist.") from exc

        result = evaluate_upload(
            upload,
            persist=bool(options["apply"]),
            verify_pdf=not bool(options["skip_pdf_check"]),
        )
        self.stdout.write(f"Upload: {upload.pk} — {upload.original_filename}")
        self.stdout.write(f"Documents evaluated: {result['documents_evaluated']}")
        self.stdout.write(f"PDF page-count check: {'enabled' if result['verify_pdf_page_count'] else 'skipped'}")
        self.stdout.write(f"Mode: {'SAVED' if result['persisted'] else 'DRY RUN'}")
        self.stdout.write("Overall statuses:")
        for key in ("verified", "warning", "review", "failed"):
            self.stdout.write(f"  {key}: {result['counts'].get(key, 0)}")
        self.stdout.write("Component statuses:")
        for key, value in sorted(result["counts"].items()):
            if key.startswith(("ocr_", "integrity_", "business_")):
                self.stdout.write(f"  {key}: {value}")
        self.stdout.write("Document findings:")
        for row in result["documents"]:
            if row["findings"]:
                self.stdout.write(
                    f"  document={row['document_id']} ordinal={row['ordinal']} "
                    f"overall={row['overall_status']} ocr={row['ocr_status']} "
                    f"integrity={row['integrity_status']} business={row['business_status']}"
                )
                for finding in row["findings"]:
                    if finding["severity"] != "info":
                        self.stdout.write(
                            f"    [{finding['severity']}] {finding['code']}: {finding['detail']}"
                        )
        if not options["apply"]:
            self.stdout.write(self.style.WARNING("DRY RUN ONLY. No quality-report rows were changed. Re-run with --apply to save reports."))
        else:
            self.stdout.write(self.style.SUCCESS("Quality reports saved. Document numbers and PDF files were not modified."))
