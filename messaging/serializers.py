"""Serializers de las credenciales de mensajería (WABA y Mailtrap); los secretos vuelven enmascarados."""
from rest_framework import serializers

from api.models import ConfiguracionCorreo, ConfiguracionWABA


class ConfiguracionWABASerializer(serializers.ModelSerializer):
    """
    Credenciales y configuración de WhatsApp Business Cloud API. El token es de solo escritura:
    nunca se devuelve completo. Enviar `access_token` vacío u omitirlo conserva el token ya guardado.
    """
    access_token = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=True)
    access_token_masked = serializers.SerializerMethodField(read_only=True)
    has_token = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ConfiguracionWABA
        fields = [
            'id',
            'waba_id',
            'phone_number_id',
            'access_token',
            'access_token_masked',
            'has_token',
            'template_name',
            'language_code',
            'plantilla_otp',
            'plantilla_confirmacion',
            'verificado',
            'ultimo_mensaje_prueba',
            'actualizado_en',
        ]

    def get_access_token_masked(self, obj):
        token = obj.access_token or ""
        if len(token) > 12:
            return f"{token[:6]}...{token[-4:]}"
        elif token:
            return "******"
        return ""

    def get_has_token(self, obj):
        return bool(obj.access_token)

    def update(self, instance, validated_data):
        # Vacío = sin cambios: el panel ya no recibe el token y no puede reenviarlo
        if not validated_data.get('access_token'):
            validated_data.pop('access_token', None)
        return super().update(instance, validated_data)


class ConfiguracionCorreoSerializer(serializers.ModelSerializer):
    """
    Credenciales de Mailtrap. El token es de solo escritura: nunca se devuelve completo.
    Enviar `api_token` vacío u omitirlo conserva el token ya guardado.
    """
    api_token = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=True)
    api_token_masked = serializers.SerializerMethodField(read_only=True)
    has_token = serializers.SerializerMethodField(read_only=True)
    foto_perfil_bimi = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ConfiguracionCorreo
        fields = [
            'api_token',
            'api_token_masked',
            'has_token',
            'sender_email',
            'sender_name',
            'foto_perfil_url',
            'foto_perfil_bimi',
            'use_sandbox',
            'inbox_id',
            'verificado',
            'ultimo_mensaje_prueba',
            'actualizado_en',
        ]
        read_only_fields = ['verificado', 'ultimo_mensaje_prueba', 'actualizado_en']

    def get_api_token_masked(self, obj):
        token = obj.api_token or ""
        if len(token) > 10:
            return f"{token[:4]}…{token[-4:]}"
        return "••••••" if token else ""

    def get_has_token(self, obj):
        return bool(obj.api_token)

    def validate_foto_perfil_url(self, value):
        value = (value or "").strip()
        if value and not value.lower().startswith("https://"):
            raise serializers.ValidationError("La foto de perfil debe estar publicada con https.")
        return value

    def get_foto_perfil_bimi(self, obj):
        """
        Registro DNS que hace que Gmail, Yahoo y Apple Mail muestren la foto del remitente (BIMI).
        Hay que crearlo en el DNS del dominio del remitente; además el dominio necesita DMARC con
        p=quarantine o p=reject, y Gmail exige un certificado VMC/CMC (se agrega con `a=`).
        """
        url = (obj.foto_perfil_url or "").strip()
        dominio = (obj.sender_email or "").rpartition("@")[2].strip().lower()
        if not url or not dominio:
            return None
        avisos = []
        if not url.lower().split("?")[0].endswith(".svg"):
            avisos.append("BIMI solo acepta el logo en SVG (perfil Tiny PS), no PNG ni JPG.")
        return {
            "registro": {"tipo": "TXT", "nombre": f"default._bimi.{dominio}", "valor": f"v=BIMI1; l={url};"},
            "dmarc": {"tipo": "TXT", "nombre": f"_dmarc.{dominio}",
                      "valor": f"v=DMARC1; p=quarantine; rua=mailto:dmarc@{dominio}"},
            "avisos": avisos,
        }

    def validate_inbox_id(self, value):
        value = (value or "").strip()
        if value and not value.isdigit():
            raise serializers.ValidationError("El Inbox ID es numérico (lo ves en la URL del inbox en Mailtrap).")
        return value

    def validate(self, attrs):
        instance = self.instance
        token = attrs.get('api_token') or (instance.api_token if instance else '')
        sandbox = attrs.get('use_sandbox', instance.use_sandbox if instance else True)
        inbox = attrs.get('inbox_id', instance.inbox_id if instance else '')
        sender = attrs.get('sender_email', instance.sender_email if instance else '')
        errores = {}
        if not token:
            errores['api_token'] = "Ingresa el token de API de Mailtrap."
        if not sender:
            errores['sender_email'] = "Ingresa el correo remitente."
        if sandbox and not inbox:
            errores['inbox_id'] = "En modo Sandbox se necesita el Inbox ID."
        if errores:
            raise serializers.ValidationError(errores)
        return attrs

    def update(self, instance, validated_data):
        if not validated_data.get('api_token'):
            validated_data.pop('api_token', None)
        # Cualquier cambio de credenciales invalida la verificación anterior
        instance.verificado = False
        instance.ultimo_mensaje_prueba = ''
        return super().update(instance, validated_data)
