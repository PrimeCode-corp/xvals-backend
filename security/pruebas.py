"""Ayudantes de tests compartidos (usuarios con rol, sesiones HTTP, agentes de usuario, código 2FA enviado).
No es un módulo de tests: el descubrimiento no lo registra. Lo importan security/tests.py y api/tests.py."""
from rest_framework.test import APIClient


def _codigo_enviado(mock_correo):
    """Código de 6 dígitos del último correo 2FA enviado (va en el asunto)."""
    import re
    return re.search(r"(\d{6})", mock_correo.call_args.args[1]).group(1)


UA_CHROME_WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/131.0.0.0 Safari/537.36")
UA_SAFARI_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/17.5 Mobile/15E148 Safari/604.1")


def _usuario_con_rol(username, rol, creado_por=None, **extra):
    from django.contrib.auth.models import User
    from api.models import perfil_seguridad_de
    if rol == "superadmin":
        return User.objects.create_superuser(username, email=extra.pop("email", f"{username}@correo.com"),
                                             password="clave-segura-123", **extra)
    user = User.objects.create_user(username, email=extra.pop("email", f"{username}@correo.com"),
                                    password="clave-segura-123", **extra)
    perfil = perfil_seguridad_de(user)
    perfil.rol, perfil.creado_por = rol, creado_por
    perfil.save()
    return user


def _cliente_http(username):
    c = APIClient()
    res = c.post("/api/auth/login", {"username": username, "password": "clave-segura-123"}, format="json")
    assert res.status_code == 200, res.data
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
    return c, res.data


def _cliente_http_con(username, password):
    c = APIClient()
    res = c.post("/api/auth/login", {"username": username, "password": password}, format="json")
    assert res.status_code == 200, res.data
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
    return c, res.data
