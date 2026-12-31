"""
"Pedir datos faltantes" (`POST /api/invitados/pedir-datos/`): a los participantes con el aviso "Faltan datos"
(`filtro_incompletos`) se les envía el enlace a `/i/<token>/datos`, donde lo completan tras verificar su
código. Por cada participante sale un correo "Completa tus datos" (`emails/datos_faltantes.*`), sin `Envio`; quien no
tiene correo se omite (`omitidos_sin_contacto`). Sin `invitado_ids` van todos los incompletos con invitación vigente. Quien respondió
que no asistirá nunca recibe nada (tampoco por `invitado_ids`): se cuenta en `omitidos_no_asistiran`. El
pendiente tampoco (`Q_SIN_AVISO`: todo lo vacío se le pide al confirmar): `omitidos_sin_responder`. Solo se
envía a confirmados con algún obligatorio vacío. Sale por tandas (`lotes_service`) y no se repite a quien ya se le pidieron
esos mismos datos en ese mismo correo, salvo con `omitir_enviados: false`.
"""
from django.template.loader import render_to_string
from django.utils.crypto import salted_hmac

from api.models import EstadoInvitado, TipoLote, configuracion_panel
from invitations.serializers import ETIQUETAS_CAMPO
from invitations.services.salida import bloqueo_de_salida, validar_canal
from invitations.services.enlaces import enlace_completar_datos
from messaging.services.correo_transporte import enviar_correo_simple
from invitations.services.envio_masivo_service import Q_CANCELADOS
from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO, tamano_nombre
from invitations.services.utilidades_lote import TipoDeLote


def contenido_correo(invitado, faltantes: list) -> dict:
    evento = invitado.evento
    quinceanera = (evento.nombre_quinceanera if evento else None) or NOMBRE_QUINCEANERA_DEFECTO
    contexto = {
        "invitado": invitado,
        "nombre_quinceanera": quinceanera,
        "faltantes": [ETIQUETAS_CAMPO[c] for c in faltantes],
        "enlace": enlace_completar_datos(invitado),
    }
    contexto["nombre_px"], contexto["nombre_px_movil"] = tamano_nombre(quinceanera)
    return {
        "asunto": f"Completa tus datos — XV de {quinceanera}",
        "html": render_to_string("emails/datos_faltantes.html", contexto),
        "texto": render_to_string("emails/datos_faltantes.txt", contexto),
    }


class PedirDatos(TipoDeLote):
    tipo = TipoLote.PEDIR_DATOS

    def pedido(self, datos) -> dict:
        """400 (`salida.CanalNoDisponible`) si piden otro canal."""
        validar_canal(datos.get("canal"))
        return super().pedido(datos)

    def seleccionar(self, base, evento_id, parametros) -> tuple:
        config, ids = configuracion_panel(evento_id), parametros["invitado_ids"]
        pedidos = base.filter(pk__in=ids) if ids else base
        seleccion = pedidos.exclude(Q_CANCELADOS)
        incompletos = seleccion.filter(config.filtro_incompletos())

        def contar():
            # Quien tiene obligatorios vacíos pero no el aviso del panel no recibe nada (aunque venga en `invitado_ids`) y
            # se cuenta aparte: quien no asistirá y el pendiente (todo lo vacío se le pide al confirmar)
            con_vacios = seleccion.filter(config.filtro_vacios()).exclude(config.filtro_incompletos())
            return {"omitidos_sin_contacto": incompletos.filter(correo="").count(),
                    "omitidos_no_asistiran": con_vacios.filter(config.Q_NO_ASISTIRA).count(),
                    "omitidos_sin_responder": con_vacios.filter(estado=EstadoInvitado.PENDIENTE).count(),
                    "omitidos_cancelados": pedidos.filter(Q_CANCELADOS).count() if ids else 0}
        return incompletos.exclude(correo=""), contar

    @staticmethod
    def _faltantes(invitado) -> list:
        return configuracion_panel(invitado.evento_id).datos_faltantes(invitado)

    def clave_mensaje(self, invitado) -> str:
        return salted_hmac("lote.pedir_datos", f"{invitado.correo}|{sorted(self._faltantes(invitado))}",
                           algorithm="sha256").hexdigest()

    def enviar(self, invitado, lote, espera) -> dict:
        bloqueo = bloqueo_de_salida(invitado, con_enlace=True)
        if bloqueo:
            return bloqueo
        contenido = contenido_correo(invitado, self._faltantes(invitado))
        return enviar_correo_simple(invitado.correo, contenido["asunto"], contenido["texto"], html=contenido["html"],
                                    nombre=invitado.nombre_completo, categoria="datos_faltantes", espera=espera)

    def detalle(self, invitado, resultado) -> dict:
        return {**super().detalle(invitado, resultado), "faltantes": self._faltantes(invitado)}


TIPO = PedirDatos()
