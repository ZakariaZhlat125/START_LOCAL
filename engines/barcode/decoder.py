"""Single entry point to ZXing that survives its DataBarLimited crash."""
import logging

import zxingcpp

logger = logging.getLogger(__name__)


def _formats_without_databar_limited():
    members = zxingcpp.BarcodeFormat.__members__
    selected = None
    for name, member in members.items():
        # NONE means "every format"; the two groups include DataBarLimited.
        if name in ("NONE", "LinearCodes", "MatrixCodes", "DataBarLimited"):
            continue
        selected = member if selected is None else selected | member
    return selected


def read_barcodes(image, **options):
    """Decode normally; on a native decoder crash retry without DataBarLimited.

    zxing-cpp 2.3.0 raises "Caught an unknown exception!" when its
    DataBarLimited reader meets some ruled tables, losing the whole page. A
    second failure still propagates: a page is never reported as empty because
    it could not be decoded.
    """
    try:
        return zxingcpp.read_barcodes(image, **options)
    except RuntimeError as exc:
        if "formats" in options:
            raise
        logger.warning("Barcode decoder crashed (%s); retrying without DataBarLimited", exc)
        return zxingcpp.read_barcodes(image, formats=_formats_without_databar_limited(), **options)
