from rest_framework import serializers
from apps.items.media import delete_storage_file
from .models import Brand


class BrandSerializer(serializers.ModelSerializer):
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = Brand
        fields = ['id', 'name', 'phone', 'email', 'address_line1', 'address_line2', 'logo', 'logo_url', 'gst', 'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']

    def update(self, instance, validated_data):
        old_logo = instance.logo.name if instance.logo else ""
        old_storage = instance.logo.storage if instance.logo else None
        updated = super().update(instance, validated_data)
        new_logo = updated.logo.name if updated.logo else ""
        if old_logo and old_logo != new_logo and old_storage is not None:
            delete_storage_file(old_storage, old_logo)
        return updated

    def get_logo_url(self, obj):
        request = self.context.get('request')
        if obj.logo and request:
            return request.build_absolute_uri(obj.logo.url)
        return None
