import unittest

from engines.pdf.sections import build_sections


class SectionTests(unittest.TestCase):
    def test_separator_pages_are_excluded_and_pages_are_preserved(self):
        sections = build_sections(8, [0, 3, 7])
        self.assertEqual([(item.start_index, item.end_index) for item in sections], [(1, 2), (4, 6)])
        flattened = [page for section in sections for page in range(section.start_index, section.end_index + 1)]
        self.assertEqual(flattened, [1, 2, 4, 5, 6])

    def test_duplicate_and_out_of_range_markers_are_ignored(self):
        sections = build_sections(5, [2, 2, -1, 10])
        self.assertEqual([(item.start_index, item.end_index) for item in sections], [(0, 1), (3, 4)])

    def test_no_markers_returns_whole_document_as_single_section(self):
        sections = build_sections(3, [])
        self.assertEqual([(item.start_index, item.end_index) for item in sections], [(0, 2)])

    def test_only_separator_pages_has_no_sections(self):
        self.assertEqual(build_sections(2, [0, 1]), [])


if __name__ == "__main__":
    unittest.main()
