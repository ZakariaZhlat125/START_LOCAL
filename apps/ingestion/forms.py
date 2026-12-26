from pathlib import Path

from django import forms
from django.conf import settings


class MultiplePDFInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultiplePDFField(forms.FileField):
    widget = MultiplePDFInput

    def clean(self, data, initial=None):
        if not data:
            return []
        files = data if isinstance(data, (list, tuple)) else [data]
        cleaned = []
        errors = []
        max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
        for item in files:
            try:
                file_obj = super().clean(item, initial)
                if file_obj.size > max_bytes:
                    raise forms.ValidationError(
                        f"{file_obj.name}: الحد الأقصى لحجم الملف الواحد {settings.MAX_UPLOAD_SIZE_MB} MB."
                    )
                if Path(file_obj.name).suffix.lower() != ".pdf":
                    raise forms.ValidationError(f"{file_obj.name}: الامتداد يجب أن يكون PDF.")
                header = file_obj.read(5)
                file_obj.seek(0)
                if header != b"%PDF-":
                    raise forms.ValidationError(f"{file_obj.name}: محتوى الملف ليس PDF صالحًا.")
                cleaned.append(file_obj)
            except forms.ValidationError as exc:
                errors.extend(exc.error_list)
        if errors:
            raise forms.ValidationError(errors)
        return cleaned


class UploadForm(forms.Form):
    separator_mode = forms.ChoiceField(
        label="طريقة تقسيم ملفات PDF",
        choices=(
            ("any_barcode", "ملف مستقل لكل باركود مع إزالة الرمز والتسمية الآلية"),
            ("split_only", "فصل سريع لكل باركود مع قراءة رقم الفاتورة فقط"),
            ("barcode", "تقسيم الملف عند باركود الفاصل"),
            ("single_document", "كل ملف PDF مستند واحد — دون البحث عن فاصل"),
        ),
        initial="any_barcode",
        required=True,
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )
    separator_barcode = forms.CharField(
        label="باركود صفحة الفصل",
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"class": "form-control", "dir": "auto", "autocomplete": "off"}),
        help_text="اتركه فارغًا لاستخدام القيمة الافتراضية من إعدادات النظام. لا تضع هنا باركود الفواتير الداخلية.",
    )
    source_files = MultiplePDFField(
        label="ملفات PDF",
        required=True,
        help_text="يمكن اختيار عدة ملفات في دفعة واحدة.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Legacy POST clients predate separator_mode. Preserve the historical
        # barcode-splitting behavior while keeping explicit choices validated.
        if self.is_bound and not self.data.get("separator_mode"):
            self.data = self.data.copy()
            self.data["separator_mode"] = "barcode"

    def clean_source_files(self):
        files = self.cleaned_data["source_files"]
        max_count = int(getattr(settings, "MAX_BATCH_FILES", 25))
        if len(files) > max_count:
            raise forms.ValidationError(f"الحد الأقصى للدفعة الواحدة {max_count} ملفًا.")
        max_total = int(getattr(settings, "MAX_BATCH_SIZE_MB", 2048)) * 1024 * 1024
        total = sum(int(file.size or 0) for file in files)
        if total > max_total:
            raise forms.ValidationError(
                f"إجمالي حجم الدفعة يتجاوز الحد المسموح ({getattr(settings, 'MAX_BATCH_SIZE_MB', 2048)} MB)."
            )
        return files
