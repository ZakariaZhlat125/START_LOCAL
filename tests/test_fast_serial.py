from __future__ import annotations

import io
import tempfile
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import pymupdf as fitz
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image, ImageDraw, ImageFont

from apps.ingestion.models import Upload
from engines.naming.sequences import complete_serial_range, verify_serial_sequence
from engines.ocr import native, supervisor as supervisor_module
from engines.ocr.arabic_serial import _TEMPLATES, read_digits
from engines.ocr.fast_serial import FastRead, erase_rules, read_invoice_serial
from engines.ocr.page_worker import _deserialize_recognition
from engines.ocr.recognition import RecognitionBundle
from engines.ocr.supervisor import OCRSupervisor
from engines.ocr.tesseract import OCRAttempt, recognize_image
from engines.pdf.pipeline import _complete_red_batch, process_upload
from engines.pdf.sections import PageSection
from engines.pdf.renderer import render_page_image
from engines.resource_policy import Hardware, decide


def serial(counter):
    return f"990100000{counter}"


def invoices(*counters):
    return [(True, serial(counter) if counter else "") for counter in counters]


class SerialSequenceTests(SimpleTestCase):
    def test_complete_range_requires_one_prefix_and_no_gaps_or_duplicates(self):
        name = "مبيعات_من_٨٣٩_الي_٨٤١.pdf"
        values = ["2615740000841", "2615740000839", "2615740000840"]
        self.assertTrue(complete_serial_range(name, values))
        for last in ("", values[1], "2615740000842", "2625740000840"):
            self.assertFalse(complete_serial_range(name, [*values[:2], last]))
        self.assertFalse(complete_serial_range("scan.pdf", values))

    def test_receipt_before_invoice_requires_complete_batch(self):
        def red(n):
            number = serial(n)
            attempt = OCRAttempt(300, 7, number, 96, 1, profile="arabic_serial_template")
            return FastRead(True, number, RecognitionBundle("", (attempt,), ()), number)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "batch.pdf"
            with fitz.open() as pdf:
                pdf.new_page(width=420, height=280)
                for _ in range(4):
                    pdf.new_page()
                pdf.save(path)
            sections = [PageSection(0, 1), *(PageSection(i, i) for i in range(2, 5))]
            reads = {0: FastRead(), 2: red(2658), 3: red(2659), 4: red(2661)}
            with patch.object(OCRSupervisor, "read_serials", return_value=[(1, red(2660))]) as scan:
                batch = _complete_red_batch(OCRSupervisor, path, sections, "من 2658 الى 2661", reads)
                scan.assert_called_once_with(path, [1])
                self.assertEqual(batch[0].bundle.page_number, 2)
                self.assertEqual(batch[0].value, serial(2660))
                scan.return_value = [(1, red(2661))]
                self.assertIsNone(_complete_red_batch(OCRSupervisor, path, sections, "من 2658 الى 2661", reads))

    name = "مبيعات من 2658 الى 2878 ملف رقم 15.pdf"

    def test_consecutive_serials_confirm_each_other(self):
        self.assertEqual(verify_serial_sequence(self.name, invoices(2658, 2659, 2660, 2661)), {0, 1, 2, 3})

    def test_descending_scan_order_is_confirmed(self):
        self.assertEqual(verify_serial_sequence(self.name, invoices(2661, 2660, 2659, 2658)), {0, 1, 2, 3})

    def test_misread_digit_is_doubted_and_does_not_spoil_the_rest(self):
        # 2854 read as 2884, as the full recognition did on a real scan.
        self.assertEqual(
            verify_serial_sequence(self.name, invoices(2852, 2853, 2884, 2855, 2856)), {0, 1, 3, 4})

    def test_unread_invoice_keeps_its_place(self):
        self.assertEqual(verify_serial_sequence(self.name, invoices(2658, 2659, None, 2661, 2662)), {0, 1, 3, 4})
        # 2662 misread as 2661 after an unread 2661 does not fit its place.
        self.assertEqual(verify_serial_sequence(self.name, invoices(2658, 2659, 2660, None, 2661)), {0, 1, 2})

    def test_attachments_between_invoices_do_not_break_the_sequence(self):
        reads = [*invoices(2658), (False, ""), (False, ""), *invoices(2659, 2660)]
        self.assertEqual(verify_serial_sequence(self.name, reads), {0, 3, 4})

    def test_duplicates_are_doubted(self):
        self.assertEqual(verify_serial_sequence(self.name, invoices(2658, 2659, 2660, 2660, 2661)), {0, 1, 4})

    def test_value_outside_the_filename_range_is_doubted(self):
        self.assertEqual(verify_serial_sequence(self.name, invoices(2876, 2877, 2878, 2879)), {0, 1, 2})

    def test_uncommon_prefix_is_doubted(self):
        reads = [*invoices(2658, 2659, 2660, 2661), (True, "9902000002662"), (True, "9902000002663")]
        self.assertEqual(verify_serial_sequence(self.name, reads), {0, 1, 2, 3})

    def test_too_few_invoices_prove_nothing(self):
        self.assertEqual(verify_serial_sequence(self.name, invoices(2658, 2659)), set())

    def test_works_without_a_range_in_the_filename(self):
        self.assertEqual(verify_serial_sequence("scan.pdf", invoices(2658, 2659, 2660)), {0, 1, 2})
        self.assertEqual(verify_serial_sequence("scan.pdf", invoices(2658, 2700, 2801)), set())


def scan_page(document, *, text=""):
    page = document.new_page(width=600, height=840)
    buffer = io.BytesIO()
    Image.new("L", (1250, 1750), 255).save(buffer, "PNG")
    page.insert_image(page.rect, stream=buffer.getvalue())
    if text:
        page.insert_text((30, 50), text)
    return page


LABEL = (("Invoice", 95, (430, 240, 490, 255)), ("Serial:", 93, (497, 240, 545, 255)))


def readings(*numbers, words=LABEL):
    """Fake recognizer: the header pass sees numbers[0], the cell pass numbers[1]."""
    def read(image, dpi, psm, profile):
        value, score = numbers[0 if psm == 11 else 1]
        found = (*words, (value, score, (260, 240, 380, 255))) if psm == 11 else ()
        return OCRAttempt(dpi, psm, "Invoice Serial" if psm == 11 else value, score, 5, profile=profile,
                          word_boxes=found, line_word_confidences=(((value, score),),))
    return patch("engines.ocr.fast_serial.recognize_image", side_effect=read)


@override_settings(OCR_MAX_PIXELS=9_000_000, OCR_AUTO_APPROVAL_MIN_RUNS=2, OCR_MIN_WORD_CONFIDENCE=80,
                   OCR_MIN_SUPPORT_CONFIDENCE=40, OCR_DPI_STEPS=[120, 170, 260])
class FastSerialReadTests(SimpleTestCase):
    def test_arabic_templates_preserve_order_and_zeroes(self):
        value = "002345678910"
        line = Image.new("RGB", (16 * len(value) + 32, 40), "white")
        for index, digit in enumerate(value):
            tile = Image.new("RGB", (8, 10))
            tile.putdata([(230, 255 - int(n, 16) * 10, 255 - int(n, 16) * 9)
                          for n in _TEMPLATES[int(digit)]])
            line.paste(tile.resize((16, 20)), (16 + index * 16, 10))
        self.assertEqual(read_digits(line)[0], value)
        self.assertIsNone(read_digits(line.convert("L").convert("RGB")))
        ImageDraw.Draw(line).rectangle((48, 0, 63, 39), fill="white")
        self.assertIsNone(read_digits(line))

    def test_red_digits_require_independent_agreement(self):
        number = ("001234560007", 95)
        for results, expected in (
            ([None, number, number], number[0]),
            ([number, ("001234560008", 96)], ""),
            ([None, number, None, None, None, None], ""),
        ):
            with self.subTest(results=results), patch("engines.ocr.fast_serial.read_digits", side_effect=results):
                result = self.read(("unreadable", 15))
                self.assertEqual(result.value, expected)
                if expected:
                    self.assertIn(expected, result.text)
                    self.assertEqual([a.dpi for a in result.bundle.attempts[1:]], [260, 340])

    def read(self, *numbers, words=LABEL, text=""):
        with fitz.open() as document, readings(*numbers, words=words):
            return read_invoice_serial(scan_page(document, text=text))

    def test_two_agreeing_reads_beside_the_label(self):
        result = self.read((serial(2658), 96), (serial(2658), 90))
        self.assertEqual((result.labelled, result.value), (True, serial(2658)))
        self.assertEqual(result.bundle.document_type, "tax_invoice")

    def test_doubtful_reads_return_no_value(self):
        for first, second in (
            ((serial(2658), 96), (serial(2659), 96)),   # disagree
            ((serial(2658), 60), (serial(2658), 60)),   # neither is strong
            ((serial(2658), 96), (serial(2658), 20)),   # second one is a guess
            (("310156950500003", 96), ("310156950500003", 96)),  # VAT number
        ):
            with self.subTest(first=first, second=second):
                result = self.read(first, second)
                self.assertTrue(result.labelled)
                self.assertEqual(result.value, "")

    def test_number_without_the_label_is_ignored(self):
        self.assertEqual(self.read((serial(2658), 96), (serial(2658), 96), words=()), FastRead())

    def test_label_box_stretched_over_the_line_is_understood(self):
        words = (("sInvoice", 37, (430, 240, 650, 256)), ("Serial", 91, (497, 235, 541, 265)))
        self.assertEqual(self.read((serial(2658), 96), (serial(2658), 96), words=words).value, serial(2658))

    def test_digital_text_is_left_to_the_full_recognition(self):
        self.assertEqual(self.read((serial(2658), 96), (serial(2658), 96), text="Invoice"), FastRead())

    def test_table_rules_are_erased_and_strokes_kept(self):
        image = Image.new("L", (600, 200), 255)
        draw = ImageDraw.Draw(image)
        draw.rectangle((50, 50, 500, 150), outline=0, width=3)
        draw.rectangle((100, 80, 104, 110), fill=0)
        cleaned = erase_rules(image)
        self.assertEqual(cleaned.getpixel((300, 51)), 255)
        self.assertEqual(cleaned.getpixel((51, 100)), 255)
        self.assertEqual(cleaned.getpixel((102, 95)), 0)


TESSERACT = getattr(settings, "TESSERACT_CMD", "")


@skipUnless(TESSERACT and Path(TESSERACT).with_name("libtesseract-5.dll").is_file(), "Tesseract is not installed")
class NativeTesseractTests(SimpleTestCase):
    def test_library_reads_the_same_as_the_executable(self):
        image = Image.new("RGB", (900, 220), "white")
        font = ImageFont.load_default(36)
        ImageDraw.Draw(image).text((40, 40), "Invoice Serial: 9901000002658\nTotal 12,000.00", fill="black", font=font)
        for psm, profile in ((6, "balanced"), (11, "fast_serial"), (3, "sharp"), (6, "note_number")):
            with self.subTest(psm=psm, profile=profile):
                expected = recognize_image(image, 200, psm, profile)
                self.assertTrue(native.enable(TESSERACT))
                try:
                    actual = recognize_image(image, 200, psm, profile)
                finally:
                    native.disable()
                self.assertEqual(expected.error, "")
                for field in ("text", "average_confidence", "line_boxes", "line_word_confidences", "word_boxes"):
                    self.assertEqual(getattr(actual, field), getattr(expected, field), field)


class FakePool:
    """Loses its first worker, as a native crash would."""
    created: list = []

    def __init__(self, *, initargs, **_):
        self.use_library = initargs[1]
        self.created.append(self)

    def submit(self, task, *args):
        future = Future()
        if self.use_library:
            future.set_exception(BrokenProcessPool("worker lost"))
        else:
            future.set_result(task(*args))
        return future

    def shutdown(self, **_):
        pass


class SupervisorRecoveryTests(SimpleTestCase):
    def test_lost_worker_restarts_the_pool_with_the_executable(self):
        FakePool.created = []
        with patch.object(supervisor_module, "ProcessPoolExecutor", FakePool), \
                patch.object(supervisor_module, "read_cached_page", return_value=None), \
                patch.object(supervisor_module, "recognize_task", side_effect=lambda *a: ("bundle", a[1], False)), \
                patch.object(supervisor_module, "read_serial_task", side_effect=lambda path, page: page * 10), \
                OCRSupervisor(2) as pool:
            tickets = [pool.submit("x.pdf", page, "hash") for page in range(4)]
            self.assertEqual([pool.result(ticket)[1] for ticket in tickets], [0, 1, 2, 3])
            self.assertEqual(list(pool.read_serials("x.pdf", [5, 6, 7])), [(5, 50), (6, 60), (7, 70)])
            metrics = pool.metrics()
        self.assertEqual([item.use_library for item in FakePool.created], [True, False])
        self.assertEqual(metrics["ocr_process_results"], 4)
        self.assertEqual(metrics["ocr_sequential_results"], 0)
        self.assertEqual(metrics["ocr_fallback_reason"], "BrokenProcessPool:restarted")


class InlinePool:
    """Runs each task at once, in this process."""

    def __init__(self, **_):
        pass

    def submit(self, task, *args):
        future = Future()
        try:
            future.set_result(task(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future

    def shutdown(self, **_):
        pass


@override_settings(OCR_CACHE_ENABLED=False, OCR_DPI_STEPS=[120, 170, 260], OCR_PSM_MODES=[6, 3],
                   OCR_MAX_PIXELS=9_000_000)
class SharedPageTests(SimpleTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "x.pdf")
        with fitz.open() as document:
            scan_page(document)
            scan_page(document)
            document.save(self.path)

    def recognize(self, share, failing=()):
        calls = []

        def read(image, dpi, psm, profile):
            calls.append((dpi, psm, profile))
            if len(calls) in failing:
                raise RuntimeError("temporary failure")
            return OCRAttempt(dpi, psm, f"page text {dpi} {psm}", 70, 5, profile=profile)

        with patch.object(supervisor_module, "ProcessPoolExecutor", InlinePool), \
                patch("engines.ocr.recognition.recognize_image", side_effect=read), \
                patch("engines.ocr.page_worker.recognize_image", side_effect=read), OCRSupervisor(4) as pool:
            pool.share_pages = share
            tickets = [pool.submit(self.path, page, "hash", False) for page in (0, 1)]
            results = [pool.result(ticket) for ticket in tickets]
            self.assertEqual((pool.pending, pool.metrics()["ocr_process_results"]), (0, 2))
        return results, calls

    def test_shared_readings_give_the_same_result(self):
        expected, usual_calls = self.recognize(False)
        shared, calls = self.recognize(True)
        self.assertEqual(shared, expected)
        self.assertEqual(sorted(calls), sorted(usual_calls))  # nothing is read twice

    def test_failed_shared_reading_is_repeated(self):
        expected, _ = self.recognize(False)
        shared, _ = self.recognize(True, failing=(2, 9))
        self.assertEqual(shared, expected)


class ResourcePolicyTests(SimpleTestCase):
    def workers(self, load, mode="custom"):
        hardware = Hardware(8, 24 * 1024**3, 12 * 1024**3, load, None, "x", "test")
        return decide("ocr", hardware, {"mode": mode, "custom": {"ocr": 6}}, 100)["workers"]

    def test_momentary_load_does_not_leave_one_worker_for_a_whole_stage(self):
        self.assertEqual([self.workers(load) for load in (10, 70, 95)], [6, 6, 4])
        self.assertEqual(self.workers(95, mode="auto"), 1)


class GrayRenderTests(SimpleTestCase):
    def test_gray_matches_the_color_rendering(self):
        source = Image.new("RGB", (1240, 1754), "white")
        ImageDraw.Draw(source).rectangle((200, 300, 700, 900), fill=(150, 30, 60))
        for kind in ("JPEG", "PNG"):
            buffer = io.BytesIO()
            source.save(buffer, kind)
            with self.subTest(kind=kind), fitz.open() as document:
                page = document.new_page(width=595, height=842)
                page.insert_image(page.rect, stream=buffer.getvalue())
                gray = render_page_image(page, 72, 9_000_000, gray=True)
                color = render_page_image(page, 72, 9_000_000)
                self.assertEqual((gray.mode, gray.size), ("L", color.size))
                for point in ((20, 20), (200, 250)):
                    self.assertAlmostEqual(gray.getpixel(point), color.convert("L").getpixel(point), delta=3)


@override_settings(OCR_EXECUTION_MODE="sequential", SEPARATOR_BARCODE="0000111222")
class FastSerialPipelineTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=temp.name, PRIVATE_MEDIA_ROOT=Path(temp.name)))

    def process(self, values, *, enabled=True):
        """Each document is one page; `values` is what the fast pass reads on it."""
        with fitz.open() as pdf:
            for _ in values:
                pdf.new_page(width=280, height=260)
                pdf.new_page(width=280, height=260)
            data = pdf.tobytes()
        owner = get_user_model().objects.create(username="fast")
        upload = Upload.objects.create(
            owner=owner, original_filename="مبيعات من 2658 الى 2878.pdf",
            source_file=SimpleUploadedFile("x.pdf", data, content_type="application/pdf"))
        separators = {index: ["0000111222"] if index % 2 else [] for index in range(2 * len(values))}

        def read(self, path, starts):
            for start in starts:
                value = values[start // 2]
                yield start, FastRead(True, value, self_bundle(value), "Invoice Serial") if value else FastRead(True)

        def self_bundle(value):
            return RecognitionBundle("", (), tuple({
                "source": "tesseract", "run_key": f"tesseract:{dpi}:7:fast_serial", "value": value,
                "display_value": value, "label": "Invoice Serial", "context": value, "confidence": 95,
                "field_key": "invoice_serial", "priority": 114, "line_box": None,
            } for dpi in (200, 260)), "tax_invoice", 0.9)

        empty, text = _deserialize_recognition({"bundle": {}})
        with patch("engines.pdf.pipeline.scan_pdf_barcode_pages", return_value=separators), \
                patch("engines.pdf.pipeline.verify_pdf_separator_pages", side_effect=lambda *a, page_indexes, **k: (
                    {i: (True, {"accepted_as_separator": True}) for i in page_indexes}, "test")), \
                patch.object(OCRSupervisor, "read_serials", read), \
                patch("engines.ocr.supervisor.recognize_task", return_value=(empty, text, False)) as full, \
                self.settings(FAST_SERIAL_ENABLED=enabled):
            report = process_upload(upload.pk)
        numbers = list(upload.documents.order_by("ordinal").values_list("document_number", flat=True))
        return numbers, [call.args[1] for call in full.call_args_list], report

    def test_only_doubtful_documents_get_the_full_recognition(self):
        good = [serial(n) for n in range(2658, 2664)]
        numbers, full, report = self.process([*good[:3], serial(2691), *good[4:]])
        self.assertEqual(numbers, [*good[:3], "", *good[4:]])
        self.assertEqual(full, [6])  # first page of the fourth document
        self.assertEqual(report["needs_review"], 1)
        self.assertEqual(report["phase_metrics"]["fast_serial"]["confirmed"], 5)

    def test_it_can_be_switched_off(self):
        _, full, report = self.process([serial(n) for n in range(2658, 2662)], enabled=False)
        self.assertEqual(full, [0, 2, 4, 6])
        self.assertNotIn("fast_serial", report["phase_metrics"])
