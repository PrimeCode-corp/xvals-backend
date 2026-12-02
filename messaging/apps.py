from django.apps import AppConfig


class MessagingConfig(AppConfig):
    """Proveedores de mensajería (Mailtrap, Meta, Prime Code): credenciales, transporte y webhook. Sin conocimiento de invitados."""

    name = "messaging"
    label = "messaging"
