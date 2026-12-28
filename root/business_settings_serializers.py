"""Serializers for the Business settings page (plans/invoice-personalization.md
3.7): business details, invoice look, and the terms schedule."""
import io
import os

from django.core.files.uploadedfile import InMemoryUploadedFile
from django.db import transaction
from PIL import Image, UnidentifiedImageError
from rest_framework import serializers

from .business_settings import MIN_CONTRAST, contrast_ratio, HEX_COLOR, logo_data_uri, terms_range
from .models import MAX_TERMS_LENGTH, InvoiceSettings, InvoiceTerms

MAX_LOGO_BYTES = 2 * 1024 * 1024
MAX_LOGO_SIDE = 600


def shrink_logo(upload):
    """Check an uploaded logo is a PNG or JPEG of at most 2 MB, and shrink it
    to at most 600 px on its longer side. Returns the file to store."""
    if upload.size > MAX_LOGO_BYTES:
        raise serializers.ValidationError('The logo must be 2 MB or smaller.')
    try:
        image = Image.open(upload)
        image.load()
    except (UnidentifiedImageError, OSError):
        raise serializers.ValidationError('The logo must be a PNG or JPEG image.')
    if image.format not in ('PNG', 'JPEG'):
        raise serializers.ValidationError('The logo must be a PNG or JPEG image.')

    kind = image.format
    if max(image.size) > MAX_LOGO_SIDE:
        image.thumbnail((MAX_LOGO_SIDE, MAX_LOGO_SIDE))
    if kind == 'JPEG' and image.mode not in ('RGB', 'L'):
        image = image.convert('RGB')
    out = io.BytesIO()
    image.save(out, format=kind, **({'quality': 90} if kind == 'JPEG' else {'optimize': True}))
    extension = 'png' if kind == 'PNG' else 'jpg'
    base = os.path.splitext(os.path.basename(upload.name or 'logo'))[0][:60] or 'logo'
    return InMemoryUploadedFile(
        out, 'logo', f'{base}.{extension}', f'image/{kind.lower()}',
        out.getbuffer().nbytes, None)


class BusinessSettingsSerializer(serializers.Serializer):
    """One flat record for the page: the business's details and its invoice
    settings. Sent as multipart when a logo is attached."""

    # business details
    name = serializers.CharField(max_length=256)
    phone = serializers.CharField(max_length=256)
    address = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    logo = serializers.ImageField(required=False, write_only=True)
    remove_logo = serializers.BooleanField(required=False, write_only=True)
    # invoice settings
    brand_color = serializers.CharField(max_length=7, required=False)
    show_logo = serializers.BooleanField(required=False)

    def to_representation(self, business):
        settings_row = InvoiceSettings.for_business(business)
        return {
            'name': business.name,
            'phone': business.phone,
            'address': business.address or '',
            'has_logo': bool(business.logo),
            # shown on the page as "<file name> added" in place of the picture
            'logo_name': os.path.basename(business.logo.name) if business.logo else '',
            # drawn by the live preview the same way as by the PDF
            'logo_data': logo_data_uri(business),
            'brand_color': settings_row.brand_color,
            'show_logo': settings_row.show_logo,
            'updated_at': settings_row.updated_at,
        }

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('The business name cannot be empty.')
        return value

    def validate_address(self, value):
        # An empty box is stored as no address, as a business without one has,
        # so saving the page without touching it changes nothing.
        return (value or '').strip() or None

    def validate_phone(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('The phone number cannot be empty.')
        return value

    def validate_brand_color(self, value):
        if not HEX_COLOR.match(value or ''):
            raise serializers.ValidationError('Pick a colour as #RRGGBB.')
        if contrast_ratio(value) < MIN_CONTRAST:
            raise serializers.ValidationError(
                'This colour is too light to read on white paper. Pick a darker one.')
        return value.upper()

    def validate_logo(self, value):
        return shrink_logo(value)

    @transaction.atomic
    def update(self, business, validated_data):
        details = ('name', 'phone', 'address')
        changed = [f for f in details if f in validated_data
                   and getattr(business, f) != validated_data[f]]
        for field in changed:
            setattr(business, field, validated_data[field])
        if validated_data.get('logo'):
            business.logo = validated_data['logo']
            changed.append('logo')
        elif validated_data.get('remove_logo') and business.logo:
            # The old file stays in storage; only the link to it goes.
            business.logo = None
            changed.append('logo')
        if changed:
            business.save(update_fields=changed)

        settings_row = InvoiceSettings.for_business(business)
        invoice_fields = [f for f in ('brand_color', 'show_logo')
                          if f in validated_data
                          and getattr(settings_row, f) != validated_data[f]]
        for field in invoice_fields:
            setattr(settings_row, field, validated_data[field])
        if invoice_fields:
            settings_row.save(update_fields=invoice_fields + ['updated_at'])
        return business


class InvoiceTermsSerializer(serializers.ModelSerializer):
    """One version of the terms. `end` is the day before the next version
    starts (null = until a later version is added)."""

    end = serializers.SerializerMethodField()
    created_by = serializers.StringRelatedField()
    updated_by = serializers.StringRelatedField()

    class Meta:
        model = InvoiceTerms
        fields = ['id', 'applies_from', 'end', 'text', 'text_ur', 'created_at', 'created_by',
                  'updated_at', 'updated_by']
        read_only_fields = ['created_at', 'updated_at']
        # the business-and-date rule is checked in validate() with a plain message
        validators = []

    def get_end(self, version):
        end = terms_range(version)[1]
        return end.isoformat() if end else None

    def validate_text(self, value):
        value = (value or '').strip()
        if len(value) > MAX_TERMS_LENGTH:
            raise serializers.ValidationError(
                f'Terms can be at most {MAX_TERMS_LENGTH:,} characters.')
        return value

    def validate_text_ur(self, value):
        value = (value or '').strip()
        if len(value) > MAX_TERMS_LENGTH:
            raise serializers.ValidationError(
                f'Urdu terms can be at most {MAX_TERMS_LENGTH:,} characters.')
        return value

    def validate(self, attrs):
        business_id = self.context['business_id']
        applies_from = attrs.get('applies_from',
                                 self.instance.applies_from if self.instance else None)
        if applies_from is None:
            raise serializers.ValidationError(
                {'applies_from': 'Pick the date these terms apply from.'})
        clash = InvoiceTerms.objects.filter(business_id=business_id,
                                            applies_from=applies_from)
        if self.instance:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError({'applies_from':
                'Terms already start on this date — edit that version instead.'})
        return attrs

    def create(self, validated_data):
        user = self.context['request'].user
        return InvoiceTerms.objects.create(
            business_id=self.context['business_id'], created_by=user,
            updated_by=user, **validated_data)

    def update(self, instance, validated_data):
        validated_data['updated_by'] = self.context['request'].user
        return super().update(instance, validated_data)
