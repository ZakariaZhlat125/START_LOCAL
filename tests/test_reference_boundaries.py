import unittest

from engines.naming.extraction import extract_number_candidates, select_primary_candidates


class SupplierReferenceBoundaryTests(unittest.TestCase):
    def primary_values(self, text):
        candidates = [item.__dict__ for item in extract_number_candidates(text)]
        return [item["value"] for item in select_primary_candidates(candidates, "purchase_invoice")]

    def test_supplier_invoice_reference_after_invoice_date_is_not_primary(self):
        text = (
            "رقم الفاتوره : تاريخ الفاتوره : 22/01/2026 "
            "رقم فاتوره المورد : 1911"
        )
        self.assertEqual(self.primary_values(text), [])

    def test_primary_invoice_number_is_kept_and_supplier_reference_is_not_selected(self):
        text = (
            "رقم الفاتوره : 258 تاريخ الفاتوره : 22/04/2026 "
            "رقم فاتوره المورد : 1911"
        )
        self.assertEqual(self.primary_values(text), ["258"])

    def test_number_after_date_label_does_not_become_invoice_number(self):
        text = (
            "رقم الفاتوره : QAO تاريخ الفاتوره = 20/01/2026 2 "
            "رقم فاتوره المورد : 3970762"
        )
        self.assertEqual(self.primary_values(text), [])

    def test_page_number_before_label_is_not_invoice_number(self):
        text = "Page 1 of 1 DAR 0 رقم الفاتوره dale all"
        self.assertEqual(self.primary_values(text), [])

    def test_rtl_number_immediately_before_label_is_supported(self):
        self.assertEqual(self.primary_values("258 : رقم الفاتوره"), ["258"])

    def test_spurious_zero_before_real_journal_number_is_ignored(self):
        candidates = extract_number_candidates("رقم القيد : 0 576 تاريخ المستند : 29/06/2026")
        self.assertEqual([item.normalized_value for item in candidates], ["576"])

    def test_supplier_reference_label_itself_is_never_primary(self):
        self.assertEqual(self.primary_values("رقم فاتوره المورد : 024061004 رقم المورد : 3741"), [])

    def test_uploaded_case_228_keeps_258_not_supplier_reference_1911(self):
        text = "رقم الفاتوره : 258 تاريخ الفاتوره : 22/04/2026 رقم فاتوره المورد : 1911"
        self.assertEqual(self.primary_values(text), ["258"])

    def test_uploaded_case_228_missing_invoice_value_does_not_borrow_1911(self):
        text = "رقم الفاتوره : تاريخ الفاتوره : 22/01/2026 رقم فاتوره المورد : 1911"
        self.assertEqual(self.primary_values(text), [])

    def test_uploaded_case_246_does_not_borrow_digit_after_date(self):
        text = "رقم الفاتوره : QAO تاريخ الفاتوره = 20/01/2026 2 رقم فاتوره المورد : 3970762"
        self.assertEqual(self.primary_values(text), [])

    def test_uploaded_case_259_does_not_borrow_supplier_reference_before_rtl_label(self):
        text = "رقم فاتوره المورد : 202601104714 | اشع : اجل رقم الفاتوره"
        self.assertEqual(self.primary_values(text), [])

    def test_uploaded_case_287_does_not_borrow_supplier_reference_after_date(self):
        text = "رقم الفاتوره تاريخ الفاتوره : 17/01/2026 رقم فاتوره المورد : 126012"
        self.assertEqual(self.primary_values(text), [])

    def test_uploaded_case_326_does_not_borrow_supplier_reference_after_date(self):
        text = "رقم الفاتوره : تاريخ الفاتوره : 14/01/2026 رقم فاتوره المورد : 402593600376"
        self.assertEqual(self.primary_values(text), [])


if __name__ == "__main__":
    unittest.main()
