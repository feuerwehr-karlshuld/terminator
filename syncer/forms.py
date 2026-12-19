"""Django forms for EventProfile, Appointment overrides, and pass-through target login."""
from __future__ import annotations

from django import forms

from .images import extract_filer_id
from .models import (
    DJANGO_CMS_POOL_CHOICES,
    DJANGO_CMS_TAG_CHOICES,
    HEIMAT_INFO_TARGET_CHOICES,
    Appointment,
    EventProfile,
)


class EventProfileForm(forms.ModelForm):
    django_cms_tags = forms.MultipleChoiceField(
        choices=DJANGO_CMS_TAG_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Feuerwehr Karlshuld Tags",
    )
    django_cms_pool = forms.MultipleChoiceField(
        choices=DJANGO_CMS_POOL_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Feuerwehr Karlshuld Pool / Category",
    )

    class Meta:
        model = EventProfile
        fields = [
            "name",
            "subtitle",
            "location",
            "text",
            "default_duration_minutes",
            "image_url",
            "django_cms_filer_id",
            "image_text",
            "heimat_info_target",
            "heimat_info_push",
            "match_mode",
            "match_pattern",
            "is_default_for_series",
        ]
        labels = {
            "sync_enabled": "Sync enabled",
        }
        help_texts = {
            "sync_enabled": "Uncheck to mark as 'Don't sync' (ignored by all syncs until re-enabled).",
        }
        widgets = {
            "subtitle": forms.TextInput(
                attrs={
                    "placeholder": "Headline / brief description",
                }
            ),
            "location": forms.TextInput(
                attrs={
                    "placeholder": "Default short address / venue (e.g. Gerätehaus Karlshuld)",
                }
            ),
            "text": forms.Textarea(
                attrs={
                    "rows": 7,
                    "placeholder": "Rich text description.",
                    "class": "rich-text",
                }
            ),
            "image_url": forms.URLInput(
                attrs={
                    "placeholder": "https://www.feuerwehr-karlshuld.de/admin/filer/image/1204/change/",
                }
            ),
            "django_cms_filer_id": forms.TextInput(
                attrs={
                    "placeholder": "Auto-extracted from admin URL (e.g. 1204)",
                }
            ),
            "image_text": forms.TextInput(
                attrs={
                    "placeholder": "Optional image caption / alt text",
                }
            ),
            "match_pattern": forms.TextInput(
                attrs={"placeholder": "e.g. Monatsübung (optional auto-link rule)"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.initial["django_cms_tags"] = self.instance.django_cms_tags
            self.initial["django_cms_pool"] = self.instance.django_cms_pool

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("match_mode")
        pattern = (cleaned.get("match_pattern") or "").strip()
        if mode != "none" and not pattern:
            self.add_error("match_pattern", "Enter a pattern or set match mode to Manual only.")
        image_url = (cleaned.get("image_url") or "").strip()
        extracted_id = extract_filer_id(image_url)
        if extracted_id and not (cleaned.get("django_cms_filer_id") or "").strip():
            cleaned["django_cms_filer_id"] = extracted_id
        return cleaned

    def save(self, commit: bool = True) -> EventProfile:
        instance = super().save(commit=False)
        meta = dict(instance.target_meta or {})
        meta["django_cms_tags"] = list(self.cleaned_data.get("django_cms_tags") or [])
        meta["django_cms_pool"] = list(self.cleaned_data.get("django_cms_pool") or [])
        instance.target_meta = meta
        if commit:
            instance.save()
        return instance


class AppointmentEditForm(forms.ModelForm):
    override_heimat_info_push = forms.TypedChoiceField(
        choices=[
            ("", "— Use profile / default —"),
            ("true", "Push on"),
            ("false", "Push off"),
        ],
        coerce=lambda val: None if val in ("", None) else (val == "true" or val is True),
        empty_value=None,
        required=False,
        label="heimat-info.de push notification",
        help_text="Leave unset to use profile setting (default: off).",
    )

    class Meta:
        model = Appointment
        fields = [
            "profile",
            "override_title",
            "override_start_time",
            "override_end_time",
            "override_location",
            "override_subtitle",
            "override_text",
            "override_image_url",
            "override_django_cms_filer_id",
            "override_image_text",
            "override_heimat_info_target",
            "override_heimat_info_push",
            "sync_enabled",
        ]
        labels = {
            "sync_enabled": "Sync enabled",
        }
        help_texts = {
            "sync_enabled": "Uncheck to mark as 'Don't sync' (ignored by all syncs until re-enabled).",
        }
        widgets = {
            "override_title": forms.TextInput(attrs={"placeholder": "Leave blank to use Google Calendar title"}),
            "override_start_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "override_end_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "override_location": forms.TextInput(
                attrs={"placeholder": "Overrides profile or Google Calendar location"}
            ),
            "override_subtitle": forms.TextInput(attrs={"placeholder": "Overrides the profile subtitle"}),
            "override_text": forms.Textarea(
                attrs={
                    "rows": 4,
                    "placeholder": "Overrides the profile or Google text.",
                    "class": "rich-text",
                }
            ),
            "override_image_url": forms.URLInput(
                attrs={
                    "placeholder": "https://www.feuerwehr-karlshuld.de/admin/filer/image/1204/change/",
                }
            ),
            "override_django_cms_filer_id": forms.TextInput(
                attrs={"placeholder": "Auto-extracted from admin URL (e.g. 1204)"}
            ),
            "override_image_text": forms.TextInput(
                attrs={"placeholder": "Optional image caption / alt text"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["profile"].required = False
        self.fields["profile"].empty_label = "— No profile (use Google description) —"
        self.fields["override_start_time"].input_formats = ["%H:%M", "%H:%M:%S"]
        self.fields["override_end_time"].input_formats = ["%H:%M", "%H:%M:%S"]
        self.fields["override_heimat_info_target"].required = False
        self.fields["override_heimat_info_target"].choices = [
            ("", "— Use profile / default —"),
            *HEIMAT_INFO_TARGET_CHOICES,
        ]
        if self.instance and self.instance.pk:
            if self.instance.override_heimat_info_push is True:
                self.initial["override_heimat_info_push"] = "true"
            elif self.instance.override_heimat_info_push is False:
                self.initial["override_heimat_info_push"] = "false"
            else:
                self.initial["override_heimat_info_push"] = ""
        if (
            not self.is_bound
            and self.instance
            and self.instance.pk
            and self.instance.profile
        ):
            if not self.instance.override_subtitle.strip():
                self.initial["override_subtitle"] = self.instance.profile.subtitle
            if not self.instance.override_location.strip():
                self.initial["override_location"] = self.instance.profile.location
            if not self.instance.override_text.strip():
                self.initial["override_text"] = self.instance.profile.text
            if not self.instance.has_override_image:
                self.initial["override_image_url"] = self.instance.profile.image_url
                self.initial["override_django_cms_filer_id"] = self.instance.profile.django_cms_filer_id
            if not self.instance.override_image_text.strip():
                self.initial["override_image_text"] = self.instance.profile.image_text

    def clean(self):
        cleaned = super().clean()
        image_url = (cleaned.get("override_image_url") or "").strip()
        extracted_id = extract_filer_id(image_url)
        if extracted_id and not (cleaned.get("override_django_cms_filer_id") or "").strip():
            cleaned["override_django_cms_filer_id"] = extracted_id
        return cleaned


class TargetLoginForm(forms.Form):
    username = forms.CharField(
        max_length=160,
        label="Username / Email",
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Account username or email"}),
    )
    password = forms.CharField(
        label="Password",
        widget=forms.PasswordInput(
            render_value=False, attrs={"autocomplete": "new-password", "placeholder": "Used once in memory, never saved"}
        ),
    )
