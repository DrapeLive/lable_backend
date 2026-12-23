from rest_framework import serializers
from django.contrib.auth import authenticate
from .models import User
from .staff_access import permissions_for


class LoginRequestSerializer(serializers.Serializer):
    username = serializers.CharField(required=False)
    email = serializers.EmailField(required=False)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=1024)

    def validate(self, data):
        username = data.get('username')
        email = data.get('email')
        password = data.get('password')

        if not (username or email):
            raise serializers.ValidationError(
                {"error": "Username or email is required"}
            )

        user = authenticate(username=username, email=email, password=password, trim_legacy=True)

        if user is None:
            raise serializers.ValidationError(
                {"error": "Invalid email or password"}
            )

        data['user'] = user
        return data


class LoginResponseSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()
    role = serializers.ChoiceField(choices=User.ROLE_CHOICES)
    user_id = serializers.IntegerField()
    username = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    business = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    brand_id = serializers.IntegerField(required=False, allow_null=True)
    display_name = serializers.CharField(required=False, allow_blank=True)
    permissions = serializers.DictField()
    is_superuser = serializers.BooleanField()


class VerifyPinRequestSerializer(serializers.Serializer):
    pin = serializers.CharField(write_only=True, required=True, allow_blank=True)


class UserSerializer(serializers.ModelSerializer):
    permissions = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ('id', 'username', 'email', 'role', 'business', 'brand_id',
                  'is_superuser', 'display_name', 'permissions')

    def get_permissions(self, user):
        return permissions_for(user)


class UserCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ('username', 'email', 'password', 'role', 'display_name')
        extra_kwargs = {
            'password': {'write_only': True}
        }

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Email already exists")
        return value
