from django import forms


class ReviewForm(forms.Form):
    document_number = forms.CharField(
        max_length=100,
        required=True,
        label="رقم المستند المعتمد",
        widget=forms.TextInput(attrs={"class": "form-control", "dir": "auto", "autocomplete": "off"}),
    )
    notes = forms.CharField(
        required=False,
        label="ملاحظات المراجعة",
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
