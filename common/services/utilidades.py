"""
Utilidades sin dominio que usan varias apps.

- `enmascarar_correo`, `enmascarar_telefono`: los usan la invitación pública y el login / Mi cuenta / usuarios del
  panel.
- `enmascarar_documento`: los avisos al invitado.
- `normalizar_telefono_e164`: la usan serializers, importación y WhatsApp.
"""

import re


def enmascarar_correo(correo: str):
    correo = (correo or "").strip()
    if "@" not in correo:
        return None
    usuario, dominio = correo.rsplit("@", 1)
    return f"{usuario[:2]}{'*' * max(3, len(usuario) - 2)}@{dominio}"


def enmascarar_telefono(telefono: str):
    digitos = "".join(c for c in (telefono or "") if c.isdigit())
    if len(digitos) < 3:
        return None
    return f"*** *** {digitos[-3:]}"


def enmascarar_documento(documento: str):
    """'45678912' → '4567****' (visible solo la primera mitad)."""
    documento = (documento or "").strip()
    if not documento:
        return None
    visibles = len(documento) // 2
    return documento[:visibles] + "*" * (len(documento) - visibles)


def normalizar_telefono_e164(telefono: str, codigo_pais_defecto: str = "51") -> str:
    """
    Normaliza un número al formato internacional E.164 (ej. +51987654321).
    """
    if not telefono:
        return ""
    limpio = re.sub(r"[^\d+]", "", telefono.strip())
    
    if limpio.startswith("+"):
        return limpio
    
    # Celular Perú (9 dígitos)
    if len(limpio) == 9 and limpio.startswith("9"):
        return f"+{codigo_pais_defecto}{limpio}"
    
    # Con 51 delante pero sin +
    if len(limpio) == 11 and limpio.startswith("51"):
        return f"+{limpio}"
        
    return f"+{limpio}"
