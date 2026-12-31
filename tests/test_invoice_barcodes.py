import io
import tempfile
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
import zxingcpp
from PIL import Image
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.ingestion.constants import ANY_BARCODE_MODE, SPLIT_ONLY_MODE
from apps.ingestion.forms import UploadForm
from apps.ingestion.models import ProcessingJob, Upload
from engines.barcode.invoices import _looks_like_qr, locate_symbols, redact_symbols
from engines.ocr.page_worker import _deserialize_recognition
from engines.ocr.recognition import _english_header, recognize_invoice_header
from engines.ocr.tesseract import OCRAttempt
from engines.pdf.pipeline import process_upload
from engines.pdf.sections import build_invoice_sections


def stamp(page, value, top=130, fmt=zxingcpp.BarcodeFormat.Code128):
    pixels = zxingcpp.write_barcode(fmt, value, 400, 100)
    image = Image.fromarray(pixels)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    width = 90 if fmt == zxingcpp.BarcodeFormat.QRCode else 200
    page.insert_image(fitz.Rect(30, top, 30 + width, top + 90), stream=stream.getvalue())


class InvoiceSectionTests(SimpleTestCase):
    def test_boxed_english_number_requires_label_and_matching_cell_reads(self):
        def verify(first, second, heading="Number", score=95):
            def read(image, dpi, psm, profile):
                if profile == "invoice_roi_focus":
                    return OCRAttempt(dpi, psm, "Invoice " + heading, 94, 1, word_boxes=(
                        ("Invoice", 93, (0, 0, 55, 20)), (heading, 95, (60, 0, 130, 20))))
                value = first if dpi == 300 else second
                return OCRAttempt(dpi, psm, value, score, 1, line_word_confidences=(((value, score),),))

            with patch("engines.ocr.recognition.boxed_number", return_value=(object(), object())), \
                    patch("engines.ocr.recognition.faint_serial", return_value=None), \
                    patch("engines.ocr.recognition.recognize_image", side_effect=read):
                return _english_header(None)

        number = "0012345600015"
        result, _ = verify(number, number)
        self.assertEqual([item["value"] for item in result.candidates], [number, number])
        self.assertEqual({item["field_key"] for item in result.candidates}, {"invoice_number"})
        self.assertEqual(len({item["run_key"] for item in result.candidates}), 2)
        self.assertIsNone(verify(number, "0012345600016"))
        self.assertIsNone(verify(number, number, heading="Date"))
        self.assertIsNone(verify(number, number, score=55))
        self.assertIsNone(verify("310156950500003", "310156950500003"))

    def test_header_requires_two_matching_labelled_reads(self):
        def read(value, dpi, label="الفاتورة"):
            return OCRAttempt(dpi, 6, value, 95, 10, word_boxes=(
                ("رقم", 95, (280, 20, 310, 40)),
                (label, 95, (215, 20, 275, 40)),
                (value, 95, (30, 20, 200, 40)),
            ))

        with fitz.open() as pdf:
            page = pdf.new_page()
            with patch("engines.ocr.recognition.recognize_image", side_effect=[
                read("001234567", 220), read("001234567", 300),
            ]):
                result, _ = recognize_invoice_header(page)
                self.assertEqual([item["value"] for item in result.candidates], ["001234567"] * 2)
            with patch("engines.ocr.recognition.recognize_image", side_effect=[
                read("001234567", 220), read("001234568", 300),
            ]):
                self.assertIsNone(recognize_invoice_header(page))
            for value, label in [("310156950500003", "الفاتورة"), ("123456789", "العميل")]:
                with patch("engines.ocr.recognition.recognize_image", return_value=read(value, 220, label)):
                    self.assertIsNone(recognize_invoice_header(page))

    def test_table_grid_is_not_an_unreadable_qr(self):
        image = Image.new("L", (300, 300), 255)
        for i in range(0, 300, 20):
            image.paste(0, (0, i, 300, i + 2))
            image.paste(0, (i, 0, i + 2, 300))
        self.assertFalse(_looks_like_qr(image, fitz.Rect(0, 0, 300, 300)))
        self.assertFalse(_looks_like_qr(image, fitz.Rect(0, 0, 150, 300)))

    def test_scanned_dividers_and_header_qr_with_attachments(self):
        divider = [{"divider": False, "sheet_candidate": True, "value": "same"}]
        invoice = [{"divider": False, "header_qr": True}]
        unreadable = [{"divider": False, "header_qr": True, "unreadable": True}]
        pages = {0: divider, 1: invoice, 2: [], 3: invoice, 4: [],
                 5: divider, 6: unreadable, 7: []}
        sections, removed = build_invoice_sections(len(pages), pages)
        self.assertEqual(removed, [0, 5])
        self.assertEqual([(s.start_index, s.end_index) for s in sections], [(1, 2), (3, 4), (6, 7)])
        self.assertEqual(sections[-1].review_reason, "unreadable_qr")

    def test_single_noisy_divider_is_preserved(self):
        pages = {0: [{"divider": False, "sheet_candidate": True, "value": "once"}]}
        sections, removed = build_invoice_sections(1, pages)
        self.assertEqual(removed, [])
        self.assertEqual(sections[0].page_count, 1)

    def test_noisy_repeated_sheets_ignore_scanner_border(self):
        with fitz.open() as pdf:
            pages = {}
            for index in range(2):
                page = pdf.new_page()
                stamp(page, "0000111222")
                page.draw_rect((0, 0, 6, 800), fill=(0, 0, 0))
                pages[index] = locate_symbols(page, 9000000)
                self.assertFalse(pages[index][0]["divider"])
            self.assertEqual(build_invoice_sections(2, pages), ([], [0, 1]))

    def test_receipts_and_unmarked_runs(self):
        pages = {i: [] for i in range(18)}
        for i in (0, 5):
            pages[i] = [{"divider": True}]
        for i in range(7, 13):
            pages[i] = [{"divider": False}]
        sections, dividers = build_invoice_sections(18, pages)
        self.assertEqual(dividers, [0, 5])
        self.assertEqual([(s.start_index + 1, s.end_index + 1) for s in sections],
                         [(2, 5), (7, 7), *[(i, i) for i in range(8, 14)], (14, 18)])
        self.assertEqual([s.start_index + 1 for s in sections if s.review_reason], [7, 14])

    def test_no_barcode_preserves_every_page_for_review(self):
        sections, dividers = build_invoice_sections(2, {0: [], 1: []})
        self.assertEqual(dividers, [])
        self.assertEqual(sections[0].page_count, 2)
        self.assertTrue(sections[0].review_reason)

    def test_missing_page_is_an_error(self):
        with self.assertRaises(ValueError):
            build_invoice_sections(2, {0: []})

    def test_rotated_qr_redaction_preserves_text(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((30, 50), "Keep this line")
            stamp(page, "qr-test", fmt=zxingcpp.BarcodeFormat.QRCode)
            page.set_rotation(90)
            symbols = locate_symbols(page, 9000000)
            self.assertEqual([hit["value"] for hit in symbols], ["qr-test"])
            self.assertFalse(symbols[0]["divider"])
            redact_symbols(page, symbols)
            self.assertIn("Keep this line", page.get_text())
            self.assertEqual(locate_symbols(page, 9000000), [])

    def test_two_distinct_positions_with_equal_values(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            stamp(page, "repeat")
            stamp(page, "repeat", top=350)
            hits = locate_symbols(page, 9000000)
            self.assertEqual(len(hits), 2)
            sections, _ = build_invoice_sections(1, {0: hits})
            self.assertEqual([s.symbol_index for s in sections], [0, 1])
            self.assertTrue(all(s.review_reason for s in sections))

    def test_stacked_receipts_only_show_their_own_content(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((40, 50), "First invoice")
            stamp(page, "11112222")
            page.insert_text((40, 315), "Second invoice")
            stamp(page, "33334444", top=350)
            symbols = locate_symbols(page, 9000000)
            self.assertEqual(len(symbols), 2)
            for position, title in enumerate(["First invoice", "Second invoice"]):
                with fitz.open() as output:
                    output.insert_pdf(pdf)
                    redact_symbols(output[0], symbols, position)
                    self.assertEqual(output[0].get_text().strip(), title)
                    self.assertFalse(locate_symbols(output[0], 9000000))

    def test_crop_recovery_when_full_page_decode_fails(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((30, 50), "Receipt")
            pixels = zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code128, "1234567890123456", 400, 100)
            stream = io.BytesIO()
            Image.fromarray(pixels).save(stream, format="PNG")
            page.insert_image(fitz.Rect(120, 200, 220, 225), stream=stream.getvalue())
            decode = zxingcpp.read_barcodes
            with patch.object(zxingcpp, "read_barcodes", side_effect=lambda image, **options: (
                [] if image.height > 1000 else decode(image, **options)
            )):
                hits = locate_symbols(page, 9000000)
            self.assertEqual([hit["value"] for hit in hits], ["1234567890123456"])


class InvoiceUploadTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=temp.name, PRIVATE_MEDIA_ROOT=Path(temp.name),
                                        OCR_EXECUTION_MODE="sequential"))
        self.client.force_login(get_user_model().objects.create_user(username="invoice-test"))

    def upload(self, data, mode="any_barcode"):
        response = self.client.post(reverse("upload_pdf"), {
            "separator_mode": mode,
            "source_files": SimpleUploadedFile("invoices.pdf", data, content_type="application/pdf"),
        })
        self.assertEqual(response.status_code, 302)
        upload = Upload.objects.get()
        expected = SPLIT_ONLY_MODE if mode == "split_only" else ANY_BARCODE_MODE
        self.assertEqual(upload.separator_barcode, expected)
        return upload

    def process(self, upload):
        bundle, text = _deserialize_recognition({"bundle": {}})
        with patch("engines.ocr.supervisor.recognize_task", return_value=(bundle, text, False)):
            return process_upload(upload.pk)

    def test_retry_switches_legacy_job_to_any_barcode(self):
        upload = self.upload(b"%PDF-1.4")
        Upload.objects.filter(pk=upload.pk).update(separator_barcode="1234", status="failed")
        ProcessingJob.objects.filter(upload=upload).update(status="failed")
        response = self.client.post(reverse("retry_upload", args=[upload.pk]), {"separator_mode": "any_barcode"})
        self.assertEqual(response.status_code, 302)
        upload.refresh_from_db()
        self.assertEqual(upload.separator_barcode, ANY_BARCODE_MODE)
        self.assertEqual(upload.status, "queued")

    def test_fast_mode_avoids_full_page_ocr_and_preserves_receipt(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((30, 50), "Receipt")
            stamp(page, "123456")
            upload = self.upload(pdf.tobytes(), mode="split_only")
        with patch("engines.ocr.page_worker.recognize_first_page") as full_page:
            report = process_upload(upload.pk)
        full_page.assert_not_called()
        self.assertEqual(report["phase_metrics"]["ocr_attempts"], 0)
        self.assertTrue(report["phase_metrics"]["header_only"])
        document = upload.documents.get()
        self.assertTrue(document.review_required)
        self.assertEqual(document.display_name, "Pages_1.pdf")
        with fitz.open(document.output_file.path) as output:
            self.assertIn("Receipt", output[0].get_text())
            self.assertEqual(locate_symbols(output[0], 9000000), [])

    def test_printed_number_is_used_in_download_and_zip(self):
        with fitz.open() as pdf:
            page = pdf.new_page()
            stamp(page, "987654321")
            page.draw_rect((25, 30, 200, 90))
            upload = self.upload(pdf.tobytes(), mode="split_only")
        number = "0012356789"
        def read(image, dpi, psm, profile):
            return OCRAttempt(dpi, psm, number, 96, 10, profile=profile, word_boxes=(
                ("رقم", 95, (280, 20, 310, 40)),
                ("الفاتورة", 95, (215, 20, 275, 40)),
                (number, 96, (30, 20, 200, 40)),
            ))
        with patch("engines.ocr.recognition.recognize_image", side_effect=read):
            process_upload(upload.pk)
        document = upload.documents.get()
        self.assertEqual(document.display_name, number + ".pdf")
        response = self.client.get(reverse("download_document", args=[document.pk]))
        self.assertIn(number + ".pdf", response["Content-Disposition"])
        response.close()
        import zipfile
        response = self.client.get(reverse("download_upload_documents_zip", args=[upload.pk]))
        with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as archive:
            self.assertIn(number + ".pdf", archive.namelist())
        response.close()

    def test_worker_reuse_keeps_counts_across_batches(self):
        with fitz.open() as pdf:
            for _ in range(14):
                page = pdf.new_page(width=280, height=260)
                page.insert_text((30, 50), "Invoice")
                stamp(page, "0000123456")
            upload = self.upload(pdf.tobytes())
        plan = {"workers": 2, "calibrated": False, "reasons": []}
        with patch("engines.pdf.pipeline.resource_plan", return_value=plan), \
                patch("engines.pdf.pipeline._FULL_OCR_BATCH", 12):
            report = self.process(upload)
        self.assertEqual(report["documents"], 14)
        self.assertEqual(report["phase_metrics"]["ocr_sequential_results"], 14)
        self.assertEqual(len(report["phase_metrics"]["resource_ocr_batches"]), 2)

    def test_upload_and_saved_receipts(self):
        self.assertEqual(UploadForm()["separator_mode"].value(), "barcode")
        with fitz.open() as pdf:
            stamp(pdf.new_page(), "begin")
            pdf.new_page().insert_text((30, 50), "Attachment")
            stamp(pdf.new_page(), "end")
            for number in range(2):
                page = pdf.new_page()
                page.insert_text((30, 50), f"Invoice {number}")
                stamp(page, "repeat")
            pdf.new_page().insert_text((30, 50), "Trailing")
            data = pdf.tobytes()
        upload = self.upload(data)
        result = self.process(upload)
        self.assertEqual(result["separators"], 2)
        self.assertEqual(result["phase_metrics"]["barcode_audit"]["symbol_count"], 2)
        docs = list(upload.documents.order_by("ordinal"))
        self.assertEqual([d.start_page for d in docs], [2, 4, 5, 6])
        self.assertEqual(docs[-1].review_reason, "unconfirmed_invoice_boundary")
        for number, doc in enumerate(docs[1:3]):
            self.assertEqual(doc.barcode_values, ["repeat"])
            with fitz.open(doc.output_file.path) as output:
                self.assertEqual(len(output), 1)
                self.assertIn(f"Invoice {number}", output[0].get_text())
                self.assertFalse(locate_symbols(output[0], 9000000))
        self.assertEqual(Path(upload.source_file.path).read_bytes(), data)
        self.assertEqual(process_upload(upload.pk)["status"], "already_completed")
        self.assertEqual(upload.documents.count(), 4)
        self.assertEqual(self.client.get(reverse("upload_detail", args=[upload.pk])).status_code, 200)
