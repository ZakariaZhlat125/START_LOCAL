"""Internal ingestion policy markers stored in existing Upload fields."""

ANY_BARCODE_MODE = "__SMARTARCHIVE_ANY_BARCODE__"
SPLIT_ONLY_MODE = "__SMARTARCHIVE_SPLIT_ONLY__"
SINGLE_DOCUMENT_MODE = "__SMARTARCHIVE_SINGLE_DOCUMENT__"

UPLOAD_MODES = {
    "any_barcode": ANY_BARCODE_MODE,
    "split_only": SPLIT_ONLY_MODE,
    "single_document": SINGLE_DOCUMENT_MODE,
}

