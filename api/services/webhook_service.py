"""
Verificación del webhook de WhatsApp de Meta (`/api/webhook/whatsapp/`).

Funciones puras: reciben valores (cuerpo crudo, cabecera, secreto) y nunca el `request`.
- GET de suscripción: `hub.verify_token` contra `META_WEBHOOK_VERIFY_TOKEN`.
- POST de eventos: `X-Hub-Signature-256` = "sha256=" + HMAC-SHA256(cuerpo crudo, META_APP_SECRET).
Ambas fallan cerrado: secreto vacío = rechazo (salvo `permitir_sin_secreto`, solo desarrollo).
"""

import hashlib
import hmac

PREFIJO_FIRMA = "sha256="


def token_suscripcion_valido(modo, token, token_esperado):
    """`hub.mode == "subscribe"` y token igual al configurado. Sin token configurado, nunca es válido."""
    if not token_esperado or modo != "subscribe" or not token:
        return False
    return hmac.compare_digest(str(token).encode("utf-8"), str(token_esperado).encode("utf-8"))


def firma_valida(cuerpo, cabecera, secreto, permitir_sin_secreto=False):
    """
    Comprueba `X-Hub-Signature-256` sobre el cuerpo crudo (bytes, tal como llegó).
    Sin secreto configurado solo se acepta si `permitir_sin_secreto` (DEBUG=True).
    """
    if not secreto:
        return bool(permitir_sin_secreto)
    if not cabecera or not cabecera.startswith(PREFIJO_FIRMA):
        return False
    esperada = hmac.new(secreto.encode("utf-8"), cuerpo or b"", hashlib.sha256).hexdigest()
    recibida = cabecera[len(PREFIJO_FIRMA):].strip().lower()
    return hmac.compare_digest(recibida.encode("utf-8"), esperada.encode("utf-8"))
