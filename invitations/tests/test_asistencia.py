"""Tests de la asistencia en la puerta (`asistencia_service`, `/api/asistencia/`, `/api/invitados/<id>/ingreso/`)."""
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import EstadoInvitado, Evento, Invitado, Mesa, Pase
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service
from invitations.pruebas import config_de_prueba

URL = "/api/asistencia/"
CLAVES_FILA = {"id", "referencia", "nombre_completo", "telefono", "estado", "anonimizado", "puede_ingresar", "pases_extra", "mesa", "ingreso_en",
               "extras_ingresados"}


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class BaseAsistencia(TestCase):
    def setUp(self):
        cache.clear()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        _usuario_con_rol("empresa", "administrador")
        self.c = _cliente_http("empresa")[0]
        self._telefono = 900000000

    def invitado(self, nombres="Ana", estado=EstadoInvitado.CONFIRMADO, extras=0, **campos) -> Invitado:
        """Confirmado por defecto, con su pase de titular (como lo deja un "sí")."""
        self._telefono += 1
        invitado = Invitado.objects.create(**{
            "evento": self.evento, "nombres": nombres, "ap_paterno": "Ruiz", "telefono": f"+51{self._telefono}",
            "estado": estado, "pases_asignados": extras, **campos})
        if estado == EstadoInvitado.CONFIRMADO:
            Pase.objects.create(invitado=invitado, numero=1, es_titular=True, nombre_completo=invitado.nombre_completo)
        return invitado

    def ingreso(self, invitado, ingreso=True, extras=None, c=None):
        cuerpo = {"ingreso": ingreso, **({} if extras is None else {"extras": extras})}
        pk = invitado.pk if isinstance(invitado, Invitado) else invitado
        return (c or self.c).post(f"/api/invitados/{pk}/ingreso/", cuerpo, format="json")

    def pases(self, invitado) -> list:
        """`[(numero, ¿ingresó?)]` de los pases del invitado."""
        return [(p.numero, p.ingreso_en is not None) for p in Pase.objects.filter(invitado=invitado).order_by("numero")]

    def fila(self, invitado) -> dict:
        return next(f for f in self.c.get(URL).data["invitados"] if f["id"] == invitado.pk)


class ListaAsistenciaTests(BaseAsistencia):
    def test_lista_vacia(self):
        res = self.c.get(URL)
        self.assertEqual((res.status_code, res.data), (200, {
            "resumen": {"invitados": 0, "invitados_ingresados": 0, "personas": 0, "personas_ingresadas": 0},
            "invitados": []}))

    def test_fila_de_quien_no_ha_ingresado(self):
        mesa = Mesa.objects.create(evento=self.evento, numero=7, nombre="Familia")
        ana = self.invitado(extras=2, mesa=mesa)
        fila = self.fila(ana)
        self.assertEqual(set(fila), CLAVES_FILA)
        self.assertEqual(fila, {
            "id": ana.pk, "referencia": ana.referencia, "nombre_completo": "Ana Ruiz", "telefono": ana.telefono, "estado": "confirmado",
            "anonimizado": False, "puede_ingresar": True, "pases_extra": 2, "mesa": {"id": mesa.pk, "numero": 7, "nombre": "Familia"},
            "ingreso_en": None, "extras_ingresados": 0})

    def test_lista_por_nombre_con_todos_los_estados_y_sin_eliminados(self):
        self.invitado("Zoe")
        self.invitado("Beto", estado=EstadoInvitado.PENDIENTE)
        self.invitado("Caro", estado=EstadoInvitado.RECHAZADO)
        self.invitado("Dana", estado=EstadoInvitado.CANCELADO, activa=False)
        self.invitado("Eliminada").eliminar()
        filas = self.c.get(URL).data["invitados"]
        self.assertEqual([(f["nombre_completo"], f["estado"], f["puede_ingresar"]) for f in filas], [
            ("Beto Ruiz", "pendiente", False), ("Caro Ruiz", "rechazado", False),
            ("Dana Ruiz", "cancelado", False), ("Zoe Ruiz", "confirmado", True)])

    def test_resumen_cuenta_invitados_y_personas(self):
        ana, luis = self.invitado("Ana", extras=3), self.invitado("Luis", extras=1)
        self.invitado("Eva")  # confirmada, aún no llega
        self.invitado("Beto", estado=EstadoInvitado.PENDIENTE, extras=5)  # no se le espera
        self.ingreso(ana, extras=2)
        self.ingreso(luis)
        self.assertEqual(self.c.get(URL).data["resumen"], {
            "invitados": 3, "invitados_ingresados": 2,
            "personas": 7,  # (1 + 3) + (1 + 1) + 1
            "personas_ingresadas": 4})  # Ana y 2 extras, y Luis

    def test_el_nombre_omite_el_apellido_materno_inactivo(self):
        ana = self.invitado(ap_materno="Soto")
        self.assertEqual(self.fila(ana)["nombre_completo"], "Ana Ruiz Soto")
        config = config_de_prueba()
        config.ap_materno_activo = False
        config.save()
        cache.clear()
        self.assertEqual(self.fila(ana)["nombre_completo"], "Ana Ruiz")

    def test_lista_en_una_consulta_de_invitados(self):
        for n in range(6):
            self.ingreso(self.invitado(f"Invitado {n}", extras=2), extras=n % 3)
        self.c.get(URL)  # la primera petición carga la sesión y el perfil
        with CaptureQueriesContext(connection) as consultas:
            self.c.get(URL)
        sql = [c["sql"] for c in consultas]
        self.assertEqual(len([s for s in sql if 'FROM "invitado"' in s]), 1, sql)
        self.assertEqual([s for s in sql if s.startswith('SELECT "pase"') or s.startswith('SELECT "mesa"')], [])


class RegistrarIngresoTests(BaseAsistencia):
    def test_registra_el_ingreso_del_invitado(self):
        ana = self.invitado()
        res = self.ingreso(ana)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(set(res.data), CLAVES_FILA)
        self.assertIsNotNone(res.data["ingreso_en"])
        self.assertEqual((res.data["extras_ingresados"], self.pases(ana)), (0, [(1, True)]))
        self.assertEqual(res.data, self.fila(ana))

    def test_repetir_no_cambia_la_hora_de_ingreso(self):
        ana = self.invitado(extras=1)
        primera = self.ingreso(ana).data["ingreso_en"]
        self.assertEqual(self.ingreso(ana, extras=1).data["ingreso_en"], primera)
        self.assertEqual(self.ingreso(ana).data["ingreso_en"], primera)

    def test_ingresa_con_algunos_de_sus_pases_extra(self):
        ana = self.invitado(extras=3)
        res = self.ingreso(ana, extras=2)
        self.assertEqual((res.status_code, res.data["extras_ingresados"]), (200, 2))
        self.assertEqual(self.pases(ana), [(1, True), (2, True), (3, True)])
        self.assertFalse(Pase.objects.filter(invitado=ana, numero__gt=1, es_titular=True).exists())

    def test_sin_extras_conserva_los_que_ya_ingresaron(self):
        ana = self.invitado(extras=3)
        self.ingreso(ana, extras=2)
        self.assertEqual(self.ingreso(ana).data["extras_ingresados"], 2)

    def test_corrige_la_cantidad_hacia_arriba_y_hacia_abajo(self):
        ana = self.invitado(extras=3)
        self.ingreso(ana, extras=1)
        self.assertEqual(self.ingreso(ana, extras=3).data["extras_ingresados"], 3)
        self.assertEqual(self.pases(ana), [(1, True), (2, True), (3, True), (4, True)])
        res = self.ingreso(ana, extras=1)
        self.assertEqual((res.data["extras_ingresados"], res.data["ingreso_en"] is not None), (1, True))
        # Los pases que creó la puerta se borran al corregir: no queda rastro
        self.assertEqual(self.pases(ana), [(1, True), (2, True)])

    def test_no_ingresan_mas_pases_extra_de_los_que_tiene(self):
        ana, sola = self.invitado(extras=2), self.invitado("Eva")
        res = self.ingreso(ana, extras=3)
        self.assertEqual((res.status_code, res.data["errores"]["extras"]),
                         (400, ["Este invitado solo tiene 2 pase(s) extra."]))
        self.assertEqual(self.pases(ana), [(1, False)])  # todo o nada: tampoco entró el titular
        res = self.ingreso(sola, extras=1)
        self.assertEqual((res.status_code, res.data["errores"]["extras"]), (400, ["Este invitado no tiene pases extra."]))

    def test_usa_los_acompanantes_que_registro_el_panel_y_no_los_borra(self):
        ana = self.invitado(extras=2, pases_confirmados=2)
        Pase.objects.create(invitado=ana, numero=2, nombre_completo="Luis Soto")
        self.ingreso(ana, extras=2)
        self.assertEqual(self.pases(ana), [(1, True), (2, True), (3, True)])
        self.ingreso(ana, extras=0)
        # El acompañante con datos se queda (sin ingreso); el que creó la puerta, no
        self.assertEqual(self.pases(ana), [(1, True), (2, False)])
        self.assertEqual(Pase.objects.get(invitado=ana, numero=2).nombre_completo, "Luis Soto")

    def test_deshacer_quita_al_invitado_y_a_sus_extras(self):
        ana = self.invitado(extras=2)
        self.ingreso(ana, extras=2)
        res = self.ingreso(ana, ingreso=False)
        self.assertEqual((res.status_code, res.data["ingreso_en"], res.data["extras_ingresados"]), (200, None, 0))
        self.assertEqual(self.pases(ana), [(1, False)])
        self.assertEqual(self.ingreso(ana, ingreso=False).status_code, 200)  # repetirlo no falla

    def test_crea_el_pase_del_titular_si_no_lo_tenia(self):
        ana = self.invitado()
        Pase.objects.filter(invitado=ana).delete()  # confirmado a mano desde el panel, sin pase
        self.assertIsNotNone(self.ingreso(ana).data["ingreso_en"])
        pase = Pase.objects.get(invitado=ana)
        self.assertEqual((pase.numero, pase.es_titular, pase.nombre_completo), (1, True, "Ana Ruiz"))

    def test_solo_ingresa_quien_esta_confirmado(self):
        for estado, motivo in ((EstadoInvitado.PENDIENTE, "no_confirmado"), (EstadoInvitado.RECHAZADO, "no_confirmado"),
                               (EstadoInvitado.CANCELADO, "cancelado")):
            invitado = self.invitado(estado=estado, extras=1)
            res = self.ingreso(invitado, extras=1)
            self.assertEqual((res.status_code, res.data["motivo"]), (409, motivo), estado)
            self.assertTrue(res.data["error"])
            self.assertEqual(self.pases(invitado), [], estado)

    def test_a_un_anonimizado_no_se_le_aconseja_inscribirlo(self):
        inscribir = " Inscríbelo desde Participantes para registrar su ingreso."
        for estado, motivo, que_pasa, consejo in (
                (EstadoInvitado.PENDIENTE, "no_confirmado", "Este invitado aún no confirmó su asistencia.", inscribir),
                (EstadoInvitado.RECHAZADO, "no_confirmado", "Este invitado respondió que no asistirá.", inscribir),
                (EstadoInvitado.CANCELADO, "cancelado", "La invitación de este invitado está cancelada.",
                 " Reactívala para registrar su ingreso.")):
            for campos, texto in (({}, que_pasa + consejo), ({"anonimizado_en": timezone.now()}, que_pasa)):
                res = self.ingreso(self.invitado(estado=estado, **campos))
                self.assertEqual((res.status_code, res.data), (409, {"motivo": motivo, "error": texto}))

    def test_invitado_inexistente_o_eliminado(self):
        eliminada = self.invitado()
        eliminada.eliminar()
        for pk in (999999, eliminada.pk):
            res = self.ingreso(pk)
            self.assertEqual((res.status_code, res.data["motivo"]), (404, "invitado_no_encontrado"))

    def test_cuerpo_invalido(self):
        ana = self.invitado(extras=2)
        url = f"/api/invitados/{ana.pk}/ingreso/"
        for cuerpo, campo in (({}, "ingreso"), ({"ingreso": "si"}, "ingreso"), ({"ingreso": 1}, "ingreso"),
                              ({"ingreso": True, "extras": -1}, "extras"), ({"ingreso": True, "extras": "2"}, "extras"),
                              ({"ingreso": True, "extras": True}, "extras"), ({"ingreso": True, "extras": 1.5}, "extras"),
                              ({"ingreso": False, "extras": 1}, "extras")):
            res = self.c.post(url, cuerpo, format="json")
            self.assertEqual((res.status_code, list(res.data["errores"])), (400, [campo]), cuerpo)
        self.assertEqual(self.c.post(url, [1], format="json").status_code, 400)
        self.assertEqual(self.pases(ana), [(1, False)])

    def test_quien_ingreso_no_se_puede_cancelar_hasta_deshacerlo(self):
        ana = self.invitado(extras=1)
        self.ingreso(ana, extras=1)
        res = self.c.post(f"/api/invitados/{ana.pk}/cancelar/", {}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "ingreso_registrado"))
        self.ingreso(ana, ingreso=False)
        self.assertEqual(self.c.post(f"/api/invitados/{ana.pk}/cancelar/", {}, format="json").status_code, 200)

    def test_el_ingreso_sale_en_la_lista_de_invitados(self):
        ana = self.invitado(extras=1)
        self.ingreso(ana, extras=1)
        pases = self.c.get(f"/api/invitados/{ana.pk}/").data["pases"]
        self.assertEqual([(p["numero"], p["es_titular"], p["ingreso_en"] is not None) for p in pases],
                         [(1, True, True), (2, False, True)])


class AsistenciaPorRolTests(BaseAsistencia):
    def test_por_rol(self):
        _usuario_con_rol("prime", "superadmin")
        _usuario_con_rol("lucia", "cliente")

        def cliente_api(acceso):
            _, auth, secret = auth_service.crear_cliente(f"front-{acceso}", acceso)
            c = APIClient()
            bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
            return c

        for nombre, c, lee, escribe in (
            ("superadmin", _cliente_http("prime")[0], 200, True), ("administrador", self.c, 200, True),
            ("cliente", _cliente_http("lucia")[0], 200, False), ("api panel", cliente_api("panel"), 200, True),
            ("api invitacion", cliente_api("invitacion"), 403, False), ("sin bearer", APIClient(), 401, False),
        ):
            ana = self.invitado()
            negado = 401 if lee == 401 else 403
            self.assertEqual(c.get(URL).status_code, lee, nombre)
            self.assertEqual(self.ingreso(ana, c=c).status_code, 200 if escribe else negado, nombre)
            self.assertEqual(self.pases(ana), [(1, escribe)], nombre)
            self.assertEqual(self.ingreso(ana, ingreso=False, c=c).status_code, 200 if escribe else negado, nombre)
