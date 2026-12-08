"""
Plantilla de WhatsApp `invitacion_xv` (ver wsp/wsp-plantilla.md).

    python manage.py plantilla_waba crear --waba-id <WABA_ID>    # sube la imagen de ejemplo y la crea en Meta
    python manage.py plantilla_waba borrar                       # borra una plantilla rechazada para recrearla
    python manage.py plantilla_waba crear --nombre invitacion_xv_breve --formato breve   # sin fecha/lugar/vestimenta
    python manage.py plantilla_waba activar --nombre invitacion_xv_breve
    python manage.py plantilla_waba crear --nombre invitacion_xv_oficial --formato oficial   # la que se usa ahora
    python manage.py plantilla_waba crear --nombre confirmacion_xv --formato confirmacion --categoria UTILITY
    python manage.py plantilla_waba activar --nombre confirmacion_xv --formato confirmacion  # → plantilla_confirmacion

Diseño actual (el del cliente: 👑 ✨). La confirmación son dos plantillas hermanas: Meta no admite líneas condicionales.
    python manage.py plantilla_waba crear --nombre invitacion_xv_corona --formato corona
    python manage.py plantilla_waba crear --nombre confirmacion_si_pases_xv --formato confirmacion_asiste --categoria UTILITY
    python manage.py plantilla_waba crear --nombre confirmacion_no_pases_xv --formato confirmacion_no_asiste --categoria UTILITY
    python manage.py plantilla_waba activar --nombre invitacion_xv_corona --formato corona
    python manage.py plantilla_waba activar --nombre confirmacion_si_pases_xv --formato confirmacion_asiste  # exige las dos aprobadas

Confirmación con Nombre y Apellidos separados (sin Respuesta, Edad ni Mensaje):
    python manage.py plantilla_waba crear --nombre confirmacion_si_nombres_xv --formato confirmacion_asiste --categoria UTILITY
    python manage.py plantilla_waba crear --nombre confirmacion_no_nombres_xv --formato confirmacion_no_asiste --categoria UTILITY
    python manage.py plantilla_waba activar --nombre confirmacion_si_nombres_xv --formato confirmacion_asiste

Avisos al invitado (se usan por nombre en cuanto Meta los aprueba: no se activan):
    python manage.py plantilla_waba crear --nombre invitacion_cancelada_xv --formato invitacion_cancelada --categoria UTILITY
    python manage.py plantilla_waba crear --nombre datos_actualizados_xv --formato datos_actualizados --categoria UTILITY

Categoría: MARKETING por defecto (como la invitación ya aprobada en la cuenta). `--categoria` y `--nombre` la cambian.
Rechazos anteriores (INCORRECT_CATEGORY): `invitacion_xv` y `confirmar_asistencia_xv`, cuyo texto mencionaba
el código de verificación.
    python manage.py plantilla_waba estado [--waba-id <WABA_ID>] # estado de aprobación
    python manage.py plantilla_waba activar                      # si está APPROVED: la usa en los envíos

El botón "Confirmar asistencia" es una URL dinámica: {INVITACION_BASE_URL}/i/{{1}} (https://www.xvals.net/i/{{1}});
al enviar, el backend pone el token del invitado en {{1}}. La URL base queda fija al aprobarse.
"""
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from api.models import ConfiguracionWABA
from invitations.services.enlaces import SUFIJO_CONFIRMAR, base_invitacion
from invitations.services.waba_service import (
    CUERPO_CONFIRMACION,
    CUERPO_CONFIRMACION_ASISTE,
    CUERPO_CONFIRMACION_NO_ASISTE,
    CUERPO_DATOS_ACTUALIZADOS,
    CUERPO_INVITACION_CANCELADA,
    CUERPO_INVITACION_CORONA,
    DISENOS_CONFIRMACION,
    IDIOMA_AVISOS,
    PAREJAS_CONFIRMACION,
    PIE_WHATSAPP,
    PLANTILLA_DATOS_ACTUALIZADOS,
    PLANTILLA_INVITACION_CANCELADA,
)

G = "https://graph.facebook.com/v21.0"
NOMBRE = "invitacion_xv"
IDIOMA = "es"
IMAGEN = Path(__file__).resolve().parents[2] / "static" / "wsp" / "wsp-cabecera.jpg"
TOKEN_EJEMPLO = "q2V8hX0bW4m1yZr9cT6kLA"

CUERPO = (
    "Hola, {{1}} ✨\n\n"
    "*{{2}}* está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
    "📅 *Cuándo:* {{3}}\n"
    "📍 *Dónde:* {{4}}\n"
    "👗 *Vestimenta:* {{5}}\n\n"
    # Sin mencionar el código de verificación: Meta clasifica esos textos como AUTHENTICATION y rechaza
    # la plantilla con INCORRECT_CATEGORY (pasó con MARKETING y con UTILITY).
    "Toca *Confirmar asistencia* para que reservemos tu lugar en su gran noche.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{6}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)


# Breve: sin fecha, lugar ni vestimenta; solo lleva a abrir la invitación ({{1}} invitado, {{2}} quinceañera, {{3}} enlace)
CUERPO_BREVE = (
    "Hola, {{1}} ✨\n\n"
    "*{{2}}* está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
    "Toca *Confirmar asistencia* para que reservemos tu lugar en su gran noche.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{3}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)


# Oficial: empieza con "✨ Invitación Oficial — XV de …", sin fecha, lugar ni vestimenta y sin mencionar
# pases ({{1}} quinceañera, {{2}} invitado, {{3}} enlace). Va con https://www.xvals.net (sin redirección).
CUERPO_OFICIAL = (
    "✨ Invitación Oficial — XV de {{1}} ✨\n\n"
    "Hola, {{2}} 👑\n\n"
    "Está por cumplir quince años y quiere que seas parte de su cuento. 🌸\n\n"
    "Toca *Confirmar asistencia* para que reservemos tu lugar en su gran noche.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{3}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)


def _cuerpo(formato: str, base: str) -> dict:
    enlace = f"{base}/i/{TOKEN_EJEMPLO}"
    if formato == "corona":
        return {"type": "BODY", "text": CUERPO_INVITACION_CORONA,
                "example": {"body_text": [["Amanda Claribel", "Jhosep Gómez", "Amanda Claribel", enlace]]}}
    if formato == "oficial":
        return {"type": "BODY", "text": CUERPO_OFICIAL,
                "example": {"body_text": [["Amanda Claribel", "Jhosep Gómez", enlace]]}}
    if formato == "breve":
        return {"type": "BODY", "text": CUERPO_BREVE,
                "example": {"body_text": [["Jhosep Gómez", "Amanda Claribel", enlace]]}}
    return {"type": "BODY", "text": CUERPO, "example": {"body_text": [[
        "Jhosep Gómez", "Amanda Claribel", "domingo 20 de diciembre de 2026, 5:00 p. m.",
        "Villa Paliperro, Tarapoto", "Elegante", enlace,
    ]]}}


def definicion_confirmacion(nombre: str = "confirmacion_xv", categoria: str = "UTILITY") -> dict:
    """Confirmación de respuesta con los datos registrados (ver waba_service.CUERPO_CONFIRMACION). Sin imagen."""
    base = base_invitacion()
    return {
        "name": nombre,
        "language": IDIOMA,
        "category": categoria,
        "parameter_format": "POSITIONAL",
        "components": [
            {"type": "BODY", "text": CUERPO_CONFIRMACION, "example": {"body_text": [[
                "Amanda Claribel", "Jhosep Gómez",
                "Registramos tu asistencia a los XV de Amanda Claribel. ¡Te esperamos!",
                "Jhosep Marcelo Gómez Ríos", "Asistiré", "25 años", "Ninguna", "¡Felices quince, Amanda!",
                "Tu invitación es personal y válida solo para ti: no incluye pases adicionales ni acompañantes.",
            ]]}},
            {"type": "FOOTER", "text": "XVals · Tus quince, a tu ritmo"},
            {"type": "BUTTONS", "buttons": [{
                "type": "URL",
                "text": "Ver mi invitación",
                "url": f"{base}/i/{{{{1}}}}",
                "example": [f"{base}/i/{TOKEN_EJEMPLO}"],
            }]},
        ],
    }


EJEMPLOS_CONFIRMACION = {
    "confirmacion_asiste": (CUERPO_CONFIRMACION_ASISTE, [
        "Amanda Claribel", "Raul Quispe", "Amanda Claribel", "Raul Quispe", "0", "23 años", "Mariscos",
        "¡Felices quince, Amanda!",
    ]),
    "confirmacion_no_asiste": (CUERPO_CONFIRMACION_NO_ASISTE, [
        "Amanda Claribel", "Jhosep Gómez", "Amanda Claribel", "Jhosep Gómez", "¡Que la pases lindo!",
    ]),
}


# Valores de ejemplo por campo del resumen, para los diseños de DISENOS_CONFIRMACION
EJEMPLO_RESUMEN = {
    "quinceanera": "Amanda Claribel", "saludo": "Raul Quispe", "nombre": "Raul Quispe", "nombres": "Raul",
    "apellidos": "Quispe Mamani", "nombre_completo": "Raul Quispe Mamani", "pases_extra": "2", "edad": "23 años",
    "alergias": "Mariscos", "mensaje": "¡Felices quince, Amanda!",
    "cierre": "Tu invitación incluye tu pase y 2 pases extra.",
    "enlace": f"https://www.xvals.net/i/{TOKEN_EJEMPLO}/confirmar",
}


def definicion_confirmacion_diseno(nombre: str, categoria: str, formato: str) -> dict:
    """
    Confirmación de "asistiré" o "no podré asistir" (formato confirmacion_asiste / confirmacion_no_asiste). Sin imagen.
    Si el nombre está en DISENOS_CONFIRMACION usa ese cuerpo y sus campos; si no, el diseño actual.
    """
    base = base_invitacion()
    if nombre in DISENOS_CONFIRMACION:
        cuerpo, campos = DISENOS_CONFIRMACION[nombre]
        ejemplo = [EJEMPLO_RESUMEN[c] for c in campos]
    else:
        cuerpo, ejemplo = EJEMPLOS_CONFIRMACION[formato]
    return {
        "name": nombre,
        "language": IDIOMA,
        "category": categoria,
        "parameter_format": "POSITIONAL",
        "components": [
            {"type": "BODY", "text": cuerpo, "example": {"body_text": [ejemplo]}},
            {"type": "FOOTER", "text": PIE_WHATSAPP},
            {"type": "BUTTONS", "buttons": [{
                "type": "URL",
                "text": "Ver mi invitación",
                # Meta exige la variable al final: el backend manda {{1}} = "<token>/confirmar"
                "url": f"{base}/i/{{{{1}}}}",
                "example": [f"{base}/i/{TOKEN_EJEMPLO}/confirmar"],
            }]},
        ],
    }


FORMATOS_AVISO = ("invitacion_cancelada", "datos_actualizados")
PLANTILLAS_AVISO = {PLANTILLA_INVITACION_CANCELADA, PLANTILLA_DATOS_ACTUALIZADOS}


def definicion_aviso(nombre: str, categoria: str, formato: str) -> dict:
    """Avisos al invitado, sin imagen. La cancelación no lleva botón ni enlace."""
    base = base_invitacion()
    if formato == "invitacion_cancelada":
        cuerpo, ejemplo, botones = CUERPO_INVITACION_CANCELADA, ["Amanda Claribel", "Raul Quispe", "Amanda Claribel"], []
    else:
        enlace = f"{base}/i/{TOKEN_EJEMPLO}{SUFIJO_CONFIRMAR}"
        cuerpo = CUERPO_DATOS_ACTUALIZADOS
        ejemplo = ["Amanda Claribel", "Raul Quispe", "Amanda Claribel", "Raul Quispe Sánchez", "4567****",
                   "+51 987 654 321", "raul.quispe@correo.com", "2", enlace]
        botones = [{"type": "BUTTONS", "buttons": [{
            "type": "URL", "text": "Ver mi invitación", "url": f"{base}/i/{{{{1}}}}", "example": [enlace]}]}]
    return {
        "name": nombre,
        "language": IDIOMA_AVISOS,
        "category": categoria,
        "parameter_format": "POSITIONAL",
        "components": [
            {"type": "BODY", "text": cuerpo, "example": {"body_text": [ejemplo]}},
            {"type": "FOOTER", "text": PIE_WHATSAPP},
            *botones,
        ],
    }


def definicion_plantilla(handle: str, nombre: str = NOMBRE, categoria: str = "MARKETING",
                         formato: str = "completa") -> dict:
    if formato in FORMATOS_AVISO:
        return definicion_aviso(nombre, categoria, formato)
    if formato == "confirmacion":
        return definicion_confirmacion(nombre, categoria)
    if formato in EJEMPLOS_CONFIRMACION:
        return definicion_confirmacion_diseno(nombre, categoria, formato)
    base = base_invitacion()
    return {
        "name": nombre,
        "language": IDIOMA,
        "category": categoria,
        "parameter_format": "POSITIONAL",
        "components": [
            {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": [handle]}},
            _cuerpo(formato, base),
            {"type": "FOOTER", "text": "XVals · Tus quince, a tu ritmo"},
            {"type": "BUTTONS", "buttons": [{
                "type": "URL",
                "text": "Confirmar asistencia",
                "url": f"{base}/i/{{{{1}}}}",
                "example": [f"{base}/i/{TOKEN_EJEMPLO}"],
            }]},
        ],
    }


class Command(BaseCommand):
    help = "Crea, consulta o activa la plantilla de WhatsApp invitacion_xv (botón con enlace dinámico)."

    def add_arguments(self, parser):
        parser.add_argument("accion", choices=["crear", "estado", "activar", "borrar"])
        parser.add_argument("--waba-id", help="ID de la cuenta de WhatsApp Business (WhatsApp Manager)")
        parser.add_argument("--nombre", default=NOMBRE, help=f"Nombre de la plantilla (por defecto {NOMBRE})")
        parser.add_argument("--categoria", default="MARKETING", choices=["UTILITY", "MARKETING"])
        parser.add_argument("--formato", default="completa", choices=["completa", "breve", "oficial", "corona", "confirmacion",
                                                                     "confirmacion_asiste", "confirmacion_no_asiste",
                                                                     *FORMATOS_AVISO],
                            help="completa = con fecha, lugar y vestimenta; breve = solo saludo, quinceañera y "
                                 "enlace; oficial = empieza con 'Invitación Oficial — XV de …'; "
                                 "corona = diseño actual de la invitación; confirmacion = confirmación con los datos "
                                 "registrados (una plantilla); confirmacion_asiste / confirmacion_no_asiste = diseño actual, "
                                 "una plantilla por respuesta; invitacion_cancelada / datos_actualizados = avisos al "
                                 "invitado")

    def handle(self, *args, accion, waba_id=None, nombre=NOMBRE, categoria="MARKETING", formato="completa", **options):
        self.nombre, self.categoria, self.formato = nombre, categoria, formato
        config = ConfiguracionWABA.objects.first()
        if not config or not config.access_token:
            raise CommandError("Falta el access token de WABA en la configuración del panel.")
        self.token = config.access_token
        waba_id = waba_id or config.waba_id

        if accion == "crear":
            self._crear(config, waba_id)
        elif accion == "borrar":
            self._borrar(waba_id)
        elif accion == "estado":
            self._mostrar_estado(waba_id)
        else:
            self._activar(config, waba_id)

    def _es_aviso(self) -> bool:
        return self.formato in FORMATOS_AVISO or self.nombre in PLANTILLAS_AVISO

    # ------------------------------------------------------------------ Meta
    def _get(self, ruta, **params):
        r = requests.get(f"{G}/{ruta}", headers={"Authorization": f"Bearer {self.token}"}, params=params, timeout=30)
        return r, r.json()

    def _plantillas(self, waba_id):
        r, data = self._get(f"{waba_id}/message_templates", name=self.nombre, fields="name,language,status,category,"
                            "rejected_reason,components")
        if r.status_code != 200:
            raise CommandError(f"Meta no reconoce {waba_id} como WABA ID: {data.get('error', {}).get('message')}")
        return [t for t in data.get("data", []) if t.get("name") == self.nombre]

    def _subir_imagen(self) -> str:
        """Resumable Upload API: devuelve el handle que Meta pide como ejemplo de la cabecera."""
        _, info = self._get("debug_token", input_token=self.token, access_token=self.token)
        app_id = (info.get("data") or {}).get("app_id")
        if not app_id:
            raise CommandError("No se pudo obtener el App ID del token.")
        contenido = IMAGEN.read_bytes()
        r = requests.post(f"{G}/{app_id}/uploads", params={
            "file_name": IMAGEN.name, "file_length": len(contenido), "file_type": "image/jpeg",
            "access_token": self.token,
        }, timeout=30)
        sesion = r.json().get("id")
        if not sesion:
            raise CommandError(f"No se pudo iniciar la subida de la imagen: {r.text[:300]}")
        r = requests.post(f"{G}/{sesion}", headers={"Authorization": f"OAuth {self.token}", "file_offset": "0"},
                          data=contenido, timeout=60)
        handle = r.json().get("h")
        if not handle:
            raise CommandError(f"No se pudo subir la imagen: {r.text[:300]}")
        return handle

    # ------------------------------------------------------------------ acciones
    def _crear(self, config, waba_id):
        if not waba_id:
            raise CommandError("Indica --waba-id.")
        existentes = self._plantillas(waba_id)  # también valida que el WABA ID sea correcto
        if existentes:
            self.stdout.write(self.style.WARNING(f"{self.nombre} ya existe:"))
            self._imprimir(existentes)
            return
        if config.waba_id != waba_id:
            config.waba_id = waba_id
            config.save(update_fields=["waba_id", "actualizado_en"])
            self.stdout.write(f"WABA ID guardado en la configuración: {waba_id}")

        handle = ""
        if not self.formato.startswith("confirmacion") and not self._es_aviso():  # no llevan imagen
            handle = self._subir_imagen()
            self.stdout.write("Imagen de ejemplo subida a Meta.")
        r = requests.post(f"{G}/{waba_id}/message_templates", headers={"Authorization": f"Bearer {self.token}"},
                          json=definicion_plantilla(handle, self.nombre, self.categoria, self.formato), timeout=30)
        data = r.json()
        if r.status_code != 200:
            err = data.get("error", {})
            raise CommandError(f"Meta rechazó la plantilla: {err.get('error_user_msg') or err.get('message')}")
        self.stdout.write(self.style.SUCCESS(
            f"Plantilla {self.nombre} creada: id {data.get('id')}, estado {data.get('status')}, "
            f"categoría {data.get('category')}. Botón: {base_invitacion()}/i/{{{{1}}}}"))
        if self._es_aviso():
            self.stdout.write("No hace falta activarla: se usa en cuanto Meta la apruebe.")
        elif data.get("status") == "APPROVED":
            self._activar(config, waba_id)
        else:
            self.stdout.write(f"Cuando Meta la apruebe: python manage.py plantilla_waba activar --nombre {self.nombre}"
                              f" --formato {self.formato}")

    def _mostrar_estado(self, waba_id):
        if not waba_id:
            raise CommandError("Indica --waba-id.")
        plantillas = self._plantillas(waba_id)
        if not plantillas:
            self.stdout.write(f"{self.nombre} no existe todavía en esa WABA.")
        self._imprimir(plantillas)

    def _activar(self, config, waba_id):
        if self._es_aviso():  # si no, quedaría como plantilla de la invitación
            raise CommandError(f"{self.nombre} es un aviso: no se activa, se usa en cuanto Meta la aprueba.")
        aprobadas = [t for t in self._plantillas(waba_id) if t.get("status") == "APPROVED"]
        if not aprobadas:
            raise CommandError(f"{self.nombre} todavía no está aprobada (ver: plantilla_waba estado).")
        if self.formato == "confirmacion_no_asiste":
            raise CommandError("Se activa la de asistencia (--formato confirmacion_asiste); esta se usa con ella.")
        if self.formato == "confirmacion_asiste":
            pareja = PAREJAS_CONFIRMACION.get(self.nombre)
            if not pareja:
                raise CommandError(f"{self.nombre} no tiene plantilla hermana de rechazo en PAREJAS_CONFIRMACION.")
            nombre, self.nombre = self.nombre, pareja
            aprobada = any(t.get("status") == "APPROVED" for t in self._plantillas(waba_id))
            self.nombre = nombre
            if not aprobada:
                raise CommandError(f"{pareja} (la de 'no podré asistir') todavía no está aprobada.")
        if self.formato.startswith("confirmacion"):
            config.plantilla_confirmacion = self.nombre
            config.save(update_fields=["plantilla_confirmacion", "actualizado_en"])
            self.stdout.write(self.style.SUCCESS(f"Activada: las confirmaciones por WhatsApp usan {self.nombre}."))
            return
        config.template_name = self.nombre
        config.language_code = aprobadas[0].get("language") or IDIOMA
        config.save(update_fields=["template_name", "language_code", "actualizado_en"])
        self.stdout.write(self.style.SUCCESS(
            f"Activada: los envíos usan {self.nombre} ({config.language_code})."))

    def _borrar(self, waba_id):
        """Borra la plantilla (solo si NO está aprobada, para no dejar sin plantilla a los envíos)."""
        plantillas = self._plantillas(waba_id)
        if not plantillas:
            self.stdout.write(f"{self.nombre} no existe.")
            return
        if any(t.get("status") == "APPROVED" for t in plantillas):
            raise CommandError(f"{self.nombre} está aprobada: no se borra desde aquí.")
        r = requests.delete(f"{G}/{waba_id}/message_templates", headers={"Authorization": f"Bearer {self.token}"},
                            params={"name": self.nombre}, timeout=30)
        data = r.json()
        if r.status_code != 200 or not data.get("success"):
            raise CommandError(f"Meta no la borró: {data.get('error', {}).get('message')}")
        self.stdout.write(self.style.SUCCESS(f"{self.nombre} borrada."))

    def _imprimir(self, plantillas):
        for t in plantillas:
            boton = next((b for c in t.get("components", []) if c.get("type") == "BUTTONS"
                          for b in c.get("buttons", [])), {})
            motivo = f" | motivo: {t.get('rejected_reason')}" if t.get("rejected_reason") not in (None, "NONE") else ""
            self.stdout.write(f"  {t['name']} ({t.get('language')}) · {t.get('status')} · {t.get('category')}"
                              f" · botón: {boton.get('url', '—')}{motivo}")
