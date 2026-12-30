"""Lo que comparten los tipos de envío por tandas (`lotes_service`, que los usa sin que ellos lo importen)."""
from api.models import EstadoMensajeLote, MensajeLote


class LoteError(Exception):
    """La view responde `status` con `data`."""

    def __init__(self, status: int, data: dict):
        super().__init__(str(data))
        self.status = status
        self.data = data


def a_bool(valor, defecto: bool) -> bool:
    if valor is None or valor == "":
        return defecto
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() in ("true", "1", "t", "si", "sí", "on")


def ids_de(valor) -> list:
    """`invitado_ids` sin repetir y en orden; [] si no vienen. 400 si no es una lista de números."""
    if not valor:
        return []
    try:
        if not isinstance(valor, (list, tuple)) or any(isinstance(i, (bool, float)) for i in valor):
            raise ValueError
        return sorted({int(i) for i in valor})
    except (TypeError, ValueError):
        mensaje = "Envía `invitado_ids` con la lista de participantes."
        raise LoteError(400, {"error": mensaje, "invitado_ids": mensaje})


class TipoDeLote:
    """Qué se envía en un lote y a quién. Cada servicio define el suyo."""
    tipo = None
    con_eliminados = False

    def pedido(self, datos) -> dict:
        """La selección validada a partir del cuerpo de la petición; se guarda en `LoteEnvio.parametros`."""
        return {"invitado_ids": ids_de(datos.get("invitado_ids")),
                "omitir_enviados": a_bool(datos.get("omitir_enviados"), True)}

    def seleccionar(self, base, evento_id, parametros) -> tuple:
        """`(a quiénes, función que cuenta los omitidos)`, partiendo de `base`."""
        raise NotImplementedError

    def clave_mensaje(self, invitado) -> str:
        """Identifica el contenido: el mismo mensaje con otra clave no es una repetición."""
        return ""

    def previos(self, invitados) -> dict:
        """
        `{pk: ENVIADO | DUDOSO | ENVIANDO}` de quienes ya recibieron este mismo mensaje: el último de su tipo, en otro
        lote. ENVIANDO: otra petición se lo está enviando ahora mismo.
        """
        ultimos = {}
        for m in (MensajeLote.objects.filter(lote__tipo=self.tipo, invitado__in=invitados)
                  .exclude(estado=EstadoMensajeLote.FALLIDO).order_by("pk")):
            ultimos[m.invitado_id] = m

        def estado(mensaje):
            if mensaje.estado == EstadoMensajeLote.ENVIADO or mensaje.en_curso:
                return mensaje.estado
            return EstadoMensajeLote.DUDOSO
        return {i.pk: estado(ultimos[i.pk]) for i in invitados if i.pk in ultimos and ultimos[i.pk].clave == self.clave_mensaje(i)}

    def enviar(self, invitado, lote, espera) -> dict:
        raise NotImplementedError

    def detalle(self, invitado, resultado) -> dict:
        return {"invitado_id": invitado.id, "nombre": invitado.nombre_completo, "canal": "correo",
                "resultado": resultado}

    def extra(self, parametros, omitidos) -> dict:
        """Claves propias de la respuesta."""
        return {"canal": "correo"}
