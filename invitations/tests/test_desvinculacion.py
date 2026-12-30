"""Tests de la solicitud de desvinculación del anfitrión (`desvinculacion_service`) y de sus correos."""
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from api.models import EstadoSolicitud, Evento, SolicitudDesvinculacion
from invitations.pruebas import en_otro_hilo, esperar_bloqueo
from invitations.services import eventos_service
from invitations.tests.test_eventos import _evento
from invitations.tests.test_roles import URL, BaseRoles
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

AVISOS = "invitations.services.desvinculacion_avisos"
ACCIONES = ("solicitar", "reportar", "rechazar")


class DesvinculacionTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion)
        for destino, falso in (("_en_segundo_plano", {"new": lambda funcion, *args: funcion(*args)}),
                               ("enviar_correo_simple", {"return_value": {"success": True, "message_id": "m"}})):
            p = patch(f"{AVISOS}.{destino}", **falso)
            self.correo = p.start()
            self.addCleanup(p.stop)

    def accion(self, c, accion, evento=None, **cuerpo):
        """La respuesta; en `self.enviados`, los correos que salieron tras el commit: `{destino: envío}`."""
        self.correo.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.pedir(c, "post", f"{URL}{(evento or self.evento).pk}/{accion}/", cuerpo)
        self.enviados = {ll.kwargs["destino"]: ll.kwargs for ll in self.correo.call_args_list}
        self.assertEqual(len(self.enviados), self.correo.call_count)
        return res

    def solicitar(self, c=None, **cuerpo):
        return self.accion(c or self.c_anfitrion, "solicitar-desvinculacion", **cuerpo)

    def rechazar(self, c=None, respuesta="Falta pagar"):
        return self.accion(c or self.c_planner, "rechazar-desvinculacion", respuesta=respuesta)

    def reportar(self, c=None, **cuerpo):
        return self.accion(c or self.c_anfitrion, "reportar-desvinculacion", **cuerpo)

    def ve(self, c):
        """`(estado, acciones permitidas)` según el detalle del evento, igual que en la lista."""
        datos = c.get(f"{URL}{self.evento.pk}/").data
        en_lista = next(e for e in c.get(URL).data if e["id"] == self.evento.pk)
        self.assertEqual((en_lista["permisos"], en_lista["solicitud_desvinculacion"]),
                         (datos["permisos"], datos["solicitud_desvinculacion"]))
        solicitud = datos["solicitud_desvinculacion"]
        return solicitud and solicitud["estado"], [a for a in ACCIONES if datos["permisos"][f"{a}_desvinculacion"]]

    def test_solicitar(self):
        self.assertEqual(self.ve(self.c_anfitrion), (None, ["solicitar"]))
        res = self.solicitar(motivo="  <b>Otro</b> planner ")
        self.assertEqual((res.status_code, res.data["solicitud_desvinculacion"]["motivo"]), (200, "<b>Otro</b> planner"))
        self.assertEqual(set(self.enviados), {"pia@correo.com"})
        envio = self.enviados["pia@correo.com"]
        self.assertIn("<b>Otro</b> planner", envio["texto"])
        self.assertIn("&lt;b&gt;Otro&lt;/b&gt;", envio["html"])
        self.assertEqual(self.ve(self.c_anfitrion), ("pendiente", ["reportar"]))
        self.assertEqual(self.ve(self.c_planner), ("pendiente", ["rechazar"]))
        self.assertEqual(self.ve(self.c_admin), ("pendiente", []))
        self.assert_error(self.solicitar(), 409, "solicitud_abierta")
        self.assertEqual(self.enviados, {})
        # Pedirlo no separa a nadie
        self.evento.refresh_from_db()
        self.assertEqual((self.evento.planner, self.evento.anfitrion), (self.planner, self.anfitrion))

    def test_el_planner_la_atiende(self):
        self.assertEqual(self.solicitar().status_code, 200)
        self.assertEqual(self.accion(self.c_planner, "desvincular", conserva="anfitrion").status_code, 200)
        self.assertEqual(set(self.enviados), {"fam@correo.com"})
        self.assertIn("Ahora lo administras tú.", self.enviados["fam@correo.com"]["texto"])
        ultima = SolicitudDesvinculacion.objects.get()
        self.assertEqual((ultima.estado, ultima.respondida_por), (EstadoSolicitud.ATENDIDA, self.planner))
        self.assertEqual(self.ve(self.c_admin), (None, []))
        # Vueltos a vincular, la atendida no revive
        Evento.objects.filter(pk=self.evento.pk).update(planner=self.planner, anfitrion=self.anfitrion)
        self.assertEqual(self.ve(self.c_anfitrion), (None, ["solicitar"]))

    def test_quien_se_lo_queda_segun_el_estado(self):
        """Pedido por el anfitrión, es para él (`solicitud_viva`), lo atienda quien lo atienda; si no, se elige."""
        _usuario_con_rol("sa", "superadmin")
        c_super = _cliente_http("sa")[0]
        pedir, reportar = self.solicitar, self.reportar
        no, no_equipo = self.rechazar, lambda: self.rechazar(self.c_admin)
        for pasos, elige in (((), True), ((pedir,), False), ((pedir, no), False), ((pedir, reportar), False),
                             ((pedir, no, reportar), False), ((pedir, reportar, no_equipo), True),
                             ((pedir, no, reportar, no_equipo), True), ((pedir, reportar, no_equipo, pedir), False)):
            for c in (self.c_planner, self.c_admin, c_super):
                SolicitudDesvinculacion.objects.all().delete()
                Evento.objects.filter(pk=self.evento.pk).update(planner=self.planner, anfitrion=self.anfitrion)
                for paso in pasos:
                    self.assertEqual(paso().status_code, 200)
                antes = list(SolicitudDesvinculacion.objects.values())
                permisos = c.get(f"{URL}{self.evento.pk}/").data["permisos"]
                self.assertEqual((permisos["conservar_planner"], permisos["desvincular"]), (elige, True))
                self.assertEqual(permisos["desvincular_anfitrion"], elige or c is not self.c_planner)
                self.assertFalse(self.c_anfitrion.get(f"{URL}{self.evento.pk}/").data["permisos"]["conservar_planner"])
                res = self.accion(c, "desvincular", conserva="planner")
                self.assertEqual(self.enviados, {})  # ni al negarse ni al separarlos tras el rechazo del equipo
                self.assertEqual(list(SolicitudDesvinculacion.objects.values()), antes)
                self.evento.refresh_from_db()
                if elige:
                    self.assertEqual((res.status_code, self.evento.anfitrion), (200, None))
                    continue
                self.assert_error(res, 409, "solicitud_del_anfitrion")
                self.assertEqual((self.evento.planner, self.evento.anfitrion), (self.planner, self.anfitrion))
                self.assertEqual(self.accion(c, "desvincular", conserva="anfitrion").status_code, 200)
                self.assertEqual(set(self.enviados), {"fam@correo.com"})
                self.evento.refresh_from_db()
                self.assertEqual((self.evento.planner, self.evento.anfitrion), (None, self.anfitrion))

    def test_quien_lo_elimina_segun_el_estado(self):
        """Con la solicitud viva, el planner no: el anfitrión se quedaría sin él. El equipo siempre, y puede restaurarlo."""
        _usuario_con_rol("sa", "superadmin")
        c_super = _cliente_http("sa")[0]
        ruta = f"{URL}{self.evento.pk}/"
        pedir, reportar = self.solicitar, self.reportar
        no, no_equipo = self.rechazar, lambda: self.rechazar(self.c_admin)
        for pasos, planner_puede in (((), True), ((pedir,), False), ((pedir, no), False), ((pedir, reportar), False),
                                     ((pedir, no, reportar), False), ((pedir, reportar, no_equipo), True),
                                     ((pedir, reportar, no_equipo, pedir), False)):
            for c in (self.c_planner, self.c_admin, c_super):
                SolicitudDesvinculacion.objects.all().delete()
                for paso in pasos:
                    self.assertEqual(paso().status_code, 200)
                antes = list(SolicitudDesvinculacion.objects.order_by("pk").values())
                puede = planner_puede or c is not self.c_planner
                self.assertEqual(c.get(ruta).data["permisos"]["eliminar"], puede)
                self.assertFalse(self.c_anfitrion.get(ruta).data["permisos"]["eliminar"])
                self.assert_error(self.c_anfitrion.delete(ruta), 403, "evento_con_planner")
                self.correo.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    res = c.delete(ruta)
                self.correo.assert_not_called()
                self.assertEqual(list(SolicitudDesvinculacion.objects.order_by("pk").values()), antes)
                if puede:
                    self.assertEqual(res.status_code, 204)
                    self.assertFalse(Evento.objects.filter(pk=self.evento.pk).exists())
                    self.assertEqual(self.accion(self.c_admin, "restaurar").status_code, 200)
                else:
                    self.assert_error(res, 409, "solicitud_del_anfitrion")
                    self.assertIn("Acepta su solicitud", res.data["error"])
                self.evento.refresh_from_db()
                self.assertEqual((self.evento.planner, self.evento.anfitrion), (self.planner, self.anfitrion))
                self.assertEqual(self.ve(self.c_anfitrion)[0], antes[-1]["estado"] if antes else None)

    def test_el_permiso_se_repite_con_el_evento_bloqueado(self):
        """Pasó el permiso, pero mientras esperaba el bloqueo cambió de dueño. Con hilos reales: `CarrerasRealesTests`."""
        def intentar(accion, status, motivo):
            with self.assertRaises(eventos_service.EventoError) as error:
                accion()
            self.assertEqual((error.exception.status, error.exception.data["motivo"]), (status, motivo))

        eventos_service.desvincular(self.admin, self.evento.pk, "anfitrion")
        for accion in (lambda: eventos_service.eliminar(self.planner, self.evento),
                       lambda: eventos_service.actualizar(self.planner, self.evento, {"anfitrion_id": None}),
                       lambda: eventos_service.dar_anfitrion(self.evento, self.anfitrion, self.planner)):
            intentar(accion, 404, "evento_no_encontrado")
        eventos_service.actualizar(self.admin, self.evento, {"planner_id": self.planner.pk})
        for accion in (lambda: eventos_service.eliminar(self.anfitrion, self.evento),
                       lambda: eventos_service.actualizar(self.anfitrion, self.evento, {"nombre_quinceanera": "Otra"})):
            intentar(accion, 403, "evento_con_planner")
        self.evento.refresh_from_db()
        self.assertEqual((self.evento.planner, self.evento.anfitrion, self.evento.eliminado_en),
                         (self.planner, self.anfitrion, None))

    def test_el_planner_no_lo_quita_editando_el_evento(self):
        """`PATCH {anfitrion_id: null}` sería el mismo resultado por otro camino. El equipo sí reasigna."""
        def quitar(c):
            with self.captureOnCommitCallbacks(execute=True):
                return self.pedir(c, "patch", f"{URL}{self.evento.pk}/", {"anfitrion_id": None})

        self.solicitar()
        self.assert_error(quitar(self.c_planner), 409, "solicitud_del_anfitrion")
        self.assertEqual(self.pedir(self.c_planner, "patch", f"{URL}{self.evento.pk}/",
                                    {"nombre_quinceanera": "Otra", "anfitrion_id": self.anfitrion.pk}).status_code, 200)
        self.assertEqual(quitar(self.c_admin).status_code, 200)
        self.assertIn("Los administradores cambiaron el anfitrión", self.correo.call_args.kwargs["texto"])
        self.assertEqual(SolicitudDesvinculacion.objects.get().estado, EstadoSolicitud.ATENDIDA)
        SolicitudDesvinculacion.objects.all().delete()
        Evento.objects.filter(pk=self.evento.pk).update(anfitrion=self.anfitrion)
        self.assertEqual(quitar(self.c_planner).status_code, 200)  # sin solicitud, como siempre

    def test_desvincular_sin_solicitud_no_avisa(self):
        self.assertEqual(self.accion(self.c_planner, "desvincular", conserva="planner").status_code, 200)
        self.assertEqual(self.enviados, {})

    def test_separarlos_editando_el_evento_tambien_la_atiende(self):
        self.solicitar()
        otro = _usuario_con_rol("nuevo", "planner")
        for cuerpo, estado in (({"nombre_quinceanera": "Otra"}, "pendiente"), ({"planner_id": otro.pk}, "atendida")):
            self.correo.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.pedir(self.c_admin, "patch", f"{URL}{self.evento.pk}/", cuerpo).status_code, 200)
            self.assertEqual(SolicitudDesvinculacion.objects.get().estado, estado)
        self.assertEqual(SolicitudDesvinculacion.objects.get().respondida_por, self.admin)
        self.assertIn("Ahora lo organiza otro planner.", self.correo.call_args.kwargs["texto"])
        self.assertEqual(self.ve(self.c_anfitrion), (None, ["solicitar"]))  # con el nuevo, empieza de cero

    def test_rechazar_y_volver_a_pedir(self):
        self.solicitar()
        for malo in ("", "   ", None, "x" * 501):
            self.assert_error(self.rechazar(respuesta=malo), 400, campo="respuesta")
        self.assert_error(self.rechazar(self.c_admin), 409, "solicitud_sin_reportar")
        self.assertEqual(self.rechazar().data["solicitud_desvinculacion"]["respuesta"], "Falta pagar")
        self.assertEqual(set(self.enviados), {"fam@correo.com"})
        self.assertIn("Falta pagar", self.enviados["fam@correo.com"]["texto"])
        self.assertEqual(self.ve(self.c_planner), ("rechazada", []))
        self.assertEqual(self.ve(self.c_anfitrion), ("rechazada", ["solicitar", "reportar"]))
        self.assert_error(self.rechazar(), 409, "sin_solicitud")
        self.assertEqual(self.solicitar().status_code, 200)
        self.assertEqual((self.ve(self.c_planner)[0], SolicitudDesvinculacion.objects.count()), ("pendiente", 2))

    def test_reportar_pendiente(self):
        _usuario_con_rol("sa", "superadmin")
        _usuario_con_rol("baja", "administrador", is_active=False)
        _usuario_con_rol("sin-correo", "administrador", email="")
        self.solicitar()
        res = self.reportar(reporte="No contesta")  # enseguida: sin plazo (decisión del dueño)
        self.assertEqual(res.data["solicitud_desvinculacion"]["reporte"], "No contesta")
        self.assertEqual(set(self.enviados), {"admin@correo.com", "sa@correo.com"})
        self.assertIn("no ha atendido", self.enviados["admin@correo.com"]["texto"])
        self.assertIn("No contesta", self.enviados["admin@correo.com"]["texto"])
        self.assertEqual(self.ve(self.c_anfitrion), ("reportada", []))
        self.assertEqual(self.ve(self.c_admin), ("reportada", ["rechazar"]))
        self.assertEqual(self.ve(self.c_planner), ("reportada", []))
        # El planner sabe que se reportó, no lo que dijeron de él
        self.assertIsNone(self.c_planner.get(f"{URL}{self.evento.pk}/").data["solicitud_desvinculacion"]["reporte"])
        self.assert_error(self.reportar(), 409, "ya_reportada")
        self.assert_error(self.solicitar(), 409, "solicitud_abierta")
        self.assert_error(self.rechazar(), 409, "solicitud_reportada")
        self.assertEqual(self.accion(self.c_planner, "desvincular", conserva="anfitrion").status_code, 200)
        self.assertEqual(SolicitudDesvinculacion.objects.get().estado, EstadoSolicitud.ATENDIDA)

    def test_reportar_un_rechazo_y_que_decida_el_equipo(self):
        self.solicitar()
        self.rechazar()
        self.assertEqual(self.reportar().status_code, 200)
        self.assertIn("rechazó", self.enviados["admin@correo.com"]["texto"])
        solicitud = self.rechazar(self.c_admin, "Hay contrato").data["solicitud_desvinculacion"]
        self.assertEqual((solicitud["estado"], solicitud["respuesta"], solicitud["respuesta_equipo"]),
                         ("rechazada", "Falta pagar", "Hay contrato"))
        self.assertIn("Los administradores rechazaron", self.enviados["fam@correo.com"]["texto"])
        self.assertEqual(self.ve(self.c_anfitrion), ("rechazada", ["solicitar"]))
        self.assert_error(self.reportar(), 409, "ya_reportada")

    def test_quien_puede(self):
        self.assert_error(self.reportar(), 409, "sin_solicitud")
        self.assert_error(self.rechazar(), 409, "sin_solicitud")
        self.solicitar()
        _usuario_con_rol("sa", "superadmin")
        for c in (self.c_planner, self.c_admin, _cliente_http("sa")[0], self.aplicacion()):
            self.assert_error(self.solicitar(c), 403, "sin_permiso")
            self.assert_error(self.reportar(c), 403, "sin_permiso")
        aplicacion, publica = self.aplicacion_("app2"), self.aplicacion_("publica", "invitacion")
        for c in (self.c_anfitrion, aplicacion):
            self.assert_error(self.rechazar(c), 403, "sin_permiso")
        self.assertIsNone(aplicacion.get(f"{URL}{self.evento.pk}/").data["solicitud_desvinculacion"])
        ajena, otro = _cliente_http("otra-familia")[0], _cliente_http("otro-planner")[0]
        for c, accion in ((ajena, self.solicitar), (ajena, self.reportar), (otro, self.rechazar)):
            self.assert_error(accion(c), 404, "evento_no_encontrado")
        for ruta in ("solicitar", "reportar", "rechazar"):
            ruta = f"{URL}{self.evento.pk}/{ruta}-desvinculacion/"
            self.assertEqual(APIClient().post(ruta, {"respuesta": "x"}, format="json").status_code, 401)
            self.assertEqual(publica.post(ruta, {"respuesta": "x"}, format="json").status_code, 403)
        self.assertEqual(SolicitudDesvinculacion.objects.get().estado, EstadoSolicitud.PENDIENTE)

    def test_matriz_de_las_tres_rutas(self):
        """Cada quien contra cada ruta, con una solicitud pendiente: `(status, motivo)`."""
        _usuario_con_rol("sa", "superadmin")
        sin_permiso, ajeno = (403, "sin_permiso"), (404, "evento_no_encontrado")
        equipo = (sin_permiso, sin_permiso, (409, "solicitud_sin_reportar"))
        filas = (
            ("superadmin", _cliente_http("sa")[0], equipo),
            ("administrador", self.c_admin, equipo),
            ("planner ajeno", _cliente_http("otro-planner")[0], (ajeno,) * 3),
            ("anfitrión ajeno", _cliente_http("otra-familia")[0], (ajeno,) * 3),
            ("aplicación panel", self.aplicacion_("panel"), (sin_permiso,) * 3),
            ("aplicación invitación", self.aplicacion_("publica", "invitacion"), ((403, None),) * 3),
            ("sin Bearer", APIClient(), ((401, None),) * 3),
            ("planner", self.c_planner, (sin_permiso, sin_permiso, (200, None))),
            ("anfitrión", self.c_anfitrion, ((409, "solicitud_abierta"), (200, None), sin_permiso)),
        )
        for quien, c, esperado in filas:
            for accion, (status, motivo) in zip(ACCIONES, esperado):
                SolicitudDesvinculacion.objects.all().delete()
                self.solicitar()
                res = self.accion(c, f"{accion}-desvinculacion", respuesta="No")
                self.assertEqual((res.status_code, res.data.get("motivo") if motivo else None), (status, motivo),
                                 (quien, accion))

    def test_permisos_por_estado(self):
        """La tabla de `docs/BACKEND.md`: lo que puede cada uno en cada estado, con `desvincular`."""
        def tabla():
            return [(*self.ve(c), c.get(f"{URL}{self.evento.pk}/").data["permisos"]["desvincular"])
                    for c in (self.c_anfitrion, self.c_planner, self.c_admin)]

        def fila(estado, anfitrion, planner, admin):
            return [(estado, anfitrion, False), (estado, planner, True), (estado, admin, True)]

        self.assertEqual(tabla(), fila(None, ["solicitar"], [], []))
        self.solicitar()
        self.assertEqual(tabla(), fila("pendiente", ["reportar"], ["rechazar"], []))
        self.rechazar()
        self.assertEqual(tabla(), fila("rechazada", ["solicitar", "reportar"], [], []))
        self.reportar()
        self.assertEqual(tabla(), fila("reportada", [], [], ["rechazar"]))
        self.rechazar(self.c_admin)
        self.assertEqual(tabla(), fila("rechazada", ["solicitar"], [], []))

    @override_settings(PANEL_BASE_URL="https://panel.test")
    def test_enlace_de_los_correos(self):
        """Al quinceaños, salvo a quien ya no lo ve: a ese le daría "no encontrado"."""
        def comprobar(destino, enlace):
            envio = self.enviados[f"{destino}@correo.com"]
            self.assertIn(f"Abrir el panel: {enlace}\n", envio["texto"])
            self.assertIn(f'href="{enlace}"', envio["html"])

        evento = f"https://panel.test/quinceanos/{self.evento.pk}"
        self.solicitar()
        comprobar("pia", evento)
        self.rechazar()
        comprobar("fam", evento)
        self.reportar()
        comprobar("admin", evento)
        self.rechazar(self.c_admin)
        comprobar("fam", evento)
        self.solicitar()
        self.accion(self.c_planner, "desvincular", conserva="anfitrion")
        comprobar("fam", evento)
        Evento.objects.filter(pk=self.evento.pk).update(planner=self.planner)
        self.solicitar()
        self.correo.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.pedir(self.c_admin, "patch", f"{URL}{self.evento.pk}/", {"anfitrion_id": None})
        self.enviados = {"fam@correo.com": self.correo.call_args.kwargs}
        comprobar("fam", "https://panel.test")

    def test_evento_eliminado(self):
        """Nada sale de él: eliminarlo no avisa, y las rutas ya no lo encuentran. Restaurado, sigue como estaba."""
        self.solicitar()
        self.correo.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.c_admin.delete(f"{URL}{self.evento.pk}/").status_code, 204)
        self.correo.assert_not_called()
        for res in (self.solicitar(), self.reportar(), self.rechazar(), self.rechazar(self.c_admin)):
            self.assert_error(res, 404, "evento_no_encontrado")
            self.assertEqual(self.enviados, {})
        self.assertEqual(self.accion(self.c_admin, "restaurar").status_code, 200)
        self.assertEqual(self.ve(self.c_anfitrion), ("pendiente", ["reportar"]))

    def aplicacion_(self, nombre, acceso="panel"):
        _, auth, secret = auth_service.crear_cliente(nombre, acceso)
        c = APIClient()
        res = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
        return c

    def test_sin_planner(self):
        Evento.objects.filter(pk=self.evento.pk).update(planner=None)
        self.assertEqual(self.ve(self.c_anfitrion), (None, []))
        self.assert_error(self.solicitar(), 409, "sin_vinculo")
        self.assert_error(self.reportar(), 409, "sin_solicitud")

    def test_un_correo_que_falla_no_deshace_nada(self):
        self.correo.return_value = {"success": False, "error": "caído"}
        with self.assertLogs(AVISOS, "WARNING"):
            self.assertEqual(self.solicitar().status_code, 200)
        type(self.planner).objects.filter(pk=self.planner.pk).update(is_active=False)
        SolicitudDesvinculacion.objects.all().delete()
        with self.assertLogs(AVISOS, "WARNING"):  # planner desactivado: nadie a quien escribir, y se puede reportar
            self.assertEqual(self.solicitar().status_code, 200)
        self.assertEqual(self.enviados, {})
        self.assertEqual(self.ve(self.c_anfitrion), ("pendiente", ["reportar"]))

    def test_la_lista_no_consulta_por_evento(self):
        for n in range(3):
            e = _evento(f"n{n}", planner=self.planner, anfitrion=_usuario_con_rol(f"a{n}", "anfitrion"))
            SolicitudDesvinculacion.objects.create(evento=e, planner=e.planner, anfitrion=e.anfitrion)
        with self.assertNumQueries(3):  # el rol, los eventos y sus solicitudes
            vigentes = [eventos_service.solicitud_vigente(e) for e in eventos_service.listar(self.planner)]
        self.assertEqual(sum(v is not None for v in vigentes), 3)


@skipUnless(connection.vendor == "postgresql", "SQLite no bloquea filas: la simultaneidad real solo se prueba en PostgreSQL")
@override_settings(API_REQUIERE_TOKEN=True)
class CarrerasRealesTests(TransactionTestCase):
    """
    El equipo cambia a los dueños y, antes de confirmar, el otro ya pidió lo suyo por HTTP: pasa el permiso con los dueños
    anteriores y queda esperando el bloqueo. Así el cruce ocurre en cada ronda, no una de cada cuarenta.
    """
    RONDAS = 10

    def setUp(self):
        cache.clear()
        self.admin, self.planner = _usuario_con_rol("admin", "administrador"), _usuario_con_rol("pia", "planner")
        self.otro, self.anfitrion = _usuario_con_rol("otro", "planner"), _usuario_con_rol("fam", "anfitrion")
        self.c_planner, self.c_anfitrion = _cliente_http("pia")[0], _cliente_http("fam")[0]
        self.evento = _evento("e")
        self.ruta = f"{URL}{self.evento.pk}/"
        for destino in (f"{AVISOS}._en_segundo_plano", "security.services.usuarios_service.enviar_correo_simple"):
            p = patch(destino, return_value={"success": True, "message_id": "m"})
            p.start()
            self.addCleanup(p.stop)

    def cruzar(self, antes, equipo, peticion, esperado, quedan, solicitud=False):
        """`antes` y `quedan`: `(planner, anfitrion)`. `esperado`: `(status, motivo)` de `peticion`."""
        for _ in range(self.RONDAS):
            SolicitudDesvinculacion.objects.all().delete()
            Evento.todos.filter(pk=self.evento.pk).update(planner=antes[0], anfitrion=antes[1], eliminado_en=None)
            if solicitud:
                SolicitudDesvinculacion.objects.create(evento=self.evento, planner=antes[0], anfitrion=antes[1])
            hilo, respuestas = en_otro_hilo(peticion)
            with transaction.atomic():
                equipo()
                hilo.start()
                esperar_bloqueo(hilo)
            hilo.join(30)
            res, = respuestas
            evento = Evento.todos.get(pk=self.evento.pk)
            self.assertEqual((evento.planner, evento.anfitrion, evento.eliminado_en), (*quedan, None), res)
            self.assertEqual((res.status_code, (res.data or {}).get("motivo")), esperado)

    def entregar(self):
        eventos_service.desvincular(self.admin, self.evento.pk, "anfitrion")

    def asignar(self, planner):
        eventos_service.actualizar(self.admin, self.evento, {"planner_id": planner.pk})

    def test_el_planner_lo_quita_o_elimina_mientras_el_equipo_lo_entrega(self):
        for peticion in (lambda: self.c_planner.patch(self.ruta, {"anfitrion_id": None}, format="json"),
                         lambda: self.c_planner.delete(self.ruta)):
            for solicitud in (True, False):
                self.cruzar((self.planner, self.anfitrion), self.entregar, peticion, (404, "evento_no_encontrado"),
                            (None, self.anfitrion), solicitud)

    def test_el_anfitrion_lo_edita_o_elimina_mientras_el_equipo_le_da_planner(self):
        for peticion in (lambda: self.c_anfitrion.patch(self.ruta, {"nombre_quinceanera": "Otra"}, format="json"),
                         lambda: self.c_anfitrion.delete(self.ruta)):
            self.cruzar((None, self.anfitrion), lambda: self.asignar(self.planner), peticion,
                        (403, "evento_con_planner"), (self.planner, self.anfitrion))
        self.evento.refresh_from_db()
        self.assertEqual(self.evento.nombre_quinceanera, "E")

    def test_el_planner_crea_a_su_anfitrion_mientras_pasa_a_otro_planner(self):
        cuerpo = {"username": "nueva", "nombres": "N", "apellidos": "F", "email": "nueva@correo.com", "rol": "anfitrion",
                  "evento": str(self.evento.pk)}
        self.cruzar((self.planner, None), lambda: self.asignar(self.otro),
                    lambda: self.c_planner.post("/api/usuarios/", cuerpo, format="json"),
                    (404, "evento_no_encontrado"), (self.otro, None))
        self.assertFalse(User.objects.filter(username="nueva").exists())


del BaseRoles  # sin esto, el descubrimiento la cargaría también aquí
