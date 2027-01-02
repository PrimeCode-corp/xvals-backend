"""Tests de los roles planner y anfitrión: qué puede cada uno en su quinceaños, quién nombra a quién, la expiración de la
invitación por la fecha del evento y la conversión del rol cliente. La matriz está en `security/permissions.py`."""
from datetime import date, datetime, timedelta, timezone as tz
from importlib import import_module
from io import StringIO
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from api.models import (
    LoteEnvio, ConfiguracionPanel, Evento, Invitado, MensajeChat, Mesa, PerfilSeguridad, Rol, SesionPanel, rol_usuario,
)
from invitations.services import invitacion_service, plazo_service
from invitations.tests.test_eventos import SeparacionDeEventosTests as Rutas
from invitations.tests.test_eventos import _evento, _invitado
from security import permissions
from security.permissions import Area, Nivel
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

URL = "/api/eventos/"
USUARIOS = "/api/usuarios/"
RUTAS = Rutas.DEL_EVENTO + Rutas.DEL_RECURSO
CUERPO = Rutas.CUERPO
del Rutas  # sin esto, sus tests correrían también aquí


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class BaseRoles(TestCase):
    def setUp(self):
        cache.clear()
        self.planner = _usuario_con_rol("pia", "planner", first_name="Pía")
        self.anfitrion = _usuario_con_rol("fam", "anfitrion")
        self.admin = _usuario_con_rol("admin", "administrador")
        self.ajeno = _evento("ajeno", planner=_usuario_con_rol("otro-planner", "planner"),
                             anfitrion=_usuario_con_rol("otra-familia", "anfitrion"))
        self.c_planner, self.c_anfitrion, self.c_admin = (_cliente_http(u)[0] for u in ("pia", "fam", "admin"))
        for destino in ("security.services.usuarios_service.enviar_correo_simple",
                        "invitations.services.avisos_service.enviar_correo_simple"):
            p = patch(destino, return_value={"success": True, "message_id": "m"})
            p.start()
            self.addCleanup(p.stop)

    def pedir(self, c, metodo, ruta, cuerpo=None):
        return getattr(c, metodo)(ruta, *(() if metodo == "get" else (cuerpo or {},)), format="json")

    def assert_error(self, res, status, motivo=None, campo=None):
        self.assertEqual((res.status_code, res.data.get("motivo")), (status, motivo), res.data)
        self.assertIn("error", res.data)
        if campo:
            self.assertEqual(set(res.data["errores"]), {campo})

    def aplicacion(self):
        _, auth, secret = auth_service.crear_cliente("app", "panel")
        c = APIClient()
        res = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
        return c


class MatrizTests(BaseRoles):
    SOLO_EQUIPO = {("get", "/api/invitados/eliminados/"), ("post", "/api/invitados/restaurar/")}
    # Lo que un anfitrión no puede en ningún caso; en lo demás de `RUTAS` entra
    NEGADO_ANFITRION = SOLO_EQUIPO | {
        ("post", "/api/chat/"), ("post", "/api/invitados/pedir-datos/"), ("post", "/api/invitados/avisar-datos/"),
        ("post", "/api/invitados/enviar-masivo-waba/"), ("post", "/api/invitados/enviar-masivo-correo/"),
        ("post", "/api/invitados/{i}/enviar-waba/"), ("post", "/api/invitados/{i}/enviar-correo/"),
        ("get", "/api/invitados/{i}/mensajes/"), ("post", "/api/invitados/{i}/mensajes/"),
        ("post", "/api/invitados/{i}/simular-respuesta/"),
        ("get", "/api/envios/lotes/"), ("post", "/api/envios/lotes/{l}/continuar/"),
    }
    SEGUN_PLANNER = {("patch", "/api/configuracion/"), ("post", "/api/configuracion/")}

    def test_toda_vista_del_panel_declara_su_area(self):
        """Sin `area` la vista queda cerrada para planner y anfitrión: que sea una decisión, no un olvido."""
        solo_equipo = {"EventosEliminadosView", "RestaurarEventoView", "InvitadosEliminadosView",
                       "RestaurarInvitadosView", "InvitacionWebView", "CredencialEventoView", "RotarCredencialView",
                       "RevocarCredencialView", "BuscarReferenciaView"}
        from api.urls import urlpatterns
        for patron in urlpatterns:
            vista = getattr(patron.callback, "cls", None) or patron.callback.view_class
            if permissions.PermisoPanel in vista.permission_classes and not getattr(vista, "solo_superadmin", False):
                if vista.__name__ in solo_equipo:
                    self.assertEqual((vista.area, vista.solo_usuarios), (None, True))
                    continue
                self.assertIsInstance(getattr(vista, "area", None), Area, vista.__name__)

    def recorrer(self, c, evento):
        """{(método, ruta): respuesta} de todas las rutas del panel, con datos nuevos para cada una."""
        salida = {}
        proveedores = {"invitations.views.envios.enviar_invitacion_correo": {"success": True},
                       "invitations.services.envio_masivo_service.enviar_invitacion_correo": {"success": True},
                       "invitations.views.envios.enviar_mensaje_texto_directo": {"success": True}}
        parches = [patch(destino, return_value=valor) for destino, valor in proveedores.items()]
        mocks = [p.start() for p in parches]
        lote = LoteEnvio.objects.create(evento=evento, tipo="invitacion", estado="en_curso",
                                        parametros={"invitado_ids": [], "destinatarios": "todos"})
        try:
            for n, (metodo, ruta) in enumerate(RUTAS):
                inv, mesa = _invitado(evento, f"Ana{n}"), Mesa.objects.create(evento=evento, numero=900 - n)
                cuerpo = {**CUERPO, "invitado_ids": [inv.pk], "ids": [inv.pk], "mesa": None, "correo": "n@correo.com"}
                salida[metodo, ruta] = self.pedir(c, metodo, ruta.format(i=inv.pk, t=inv.token, m=mesa.pk, l=lote.pk), cuerpo)
        finally:
            for p in parches:
                p.stop()
        return salida, sum(m.call_count for m in mocks)

    def test_planner_todo_en_lo_suyo(self):
        evento = _evento("suyo", planner=self.planner)
        respuestas, envios = self.recorrer(self.c_planner, evento)
        self.assertEqual({ruta for ruta, res in respuestas.items() if res.status_code == 403}, self.SOLO_EQUIPO)
        self.assertGreater(envios, 0)

    def test_anfitrion_sin_planner(self):
        evento = _evento("suyo", anfitrion=self.anfitrion)
        respuestas, envios = self.recorrer(self.c_anfitrion, evento)
        negadas = {ruta for ruta, res in respuestas.items() if res.status_code == 403}
        self.assertEqual(negadas, self.NEGADO_ANFITRION)
        self.assertEqual({respuestas[r].data["motivo"] for r in negadas}, {"sin_permiso"})
        self.assertEqual((envios, MensajeChat.objects.count()), (0, 0))

    def test_anfitrion_con_planner(self):
        """La única diferencia: no toca el evento ni su configuración."""
        evento = _evento("suyo", anfitrion=self.anfitrion, planner=self.planner)
        respuestas, _ = self.recorrer(self.c_anfitrion, evento)
        negadas = {ruta for ruta, res in respuestas.items() if res.status_code == 403}
        self.assertEqual(negadas, self.NEGADO_ANFITRION | self.SEGUN_PLANNER)
        for ruta in self.SEGUN_PLANNER:
            self.assert_error(respuestas[ruta], 403, "evento_con_planner")
        propio = f"{URL}{evento.pk}/"
        for metodo in ("patch", "delete"):
            self.assert_error(self.pedir(self.c_anfitrion, metodo, propio, {"estado": "finalizado"}), 403,
                              "evento_con_planner")
        self.assertEqual(self.c_anfitrion.get(propio).status_code, 200)
        evento.refresh_from_db()
        self.assertEqual(evento.estado, "activo")
        self.assertFalse(ConfiguracionPanel.objects.filter(evento=evento).exists())

    def test_ajeno_no_existe(self):
        inv, mesa = _invitado(self.ajeno, "Iris"), Mesa.objects.create(evento=self.ajeno, numero=1)
        _evento("p", planner=self.planner)
        _evento("a", anfitrion=self.anfitrion)
        for c, negado in ((self.c_planner, self.SOLO_EQUIPO), (self.c_anfitrion, self.NEGADO_ANFITRION)):
            for metodo, ruta in RUTAS:
                url = ruta.format(i=inv.pk, t=inv.token, m=mesa.pk, l=1) + f"?evento={self.ajeno.pk}"
                res = self.pedir(c, metodo, url, {**CUERPO, "invitado_ids": [inv.pk], "ids": [inv.pk], "mesa": None})
                self.assertEqual(res.status_code, 403 if (metodo, ruta) in negado else 404, (metodo, ruta))
            for metodo in ("get", "patch", "delete"):
                self.assert_error(self.pedir(c, metodo, f"{URL}{self.ajeno.pk}/"), 404, "evento_no_encontrado")
        self.assertTrue(Invitado.objects.filter(pk=inv.pk, nombres="Iris").exists())

    def test_superadmin_y_publicas_cerradas(self):
        inv = _invitado(_evento("s", planner=self.planner, anfitrion=self.anfitrion), "Ana")
        for c in (self.c_planner, self.c_anfitrion):
            for url in ("/api/waba/config/", "/api/correo/config/", "/api/diagnostico/red/",
                        f"/api/invitacion/{inv.token}/"):
                self.assert_error(c.get(url), 403, "sin_permiso")
            self.assertIsNone(c.get("/api/status/").data["database"]["name"])

    def test_anfitrion_no_avisa_al_invitado(self):
        """`avisar` es un envío: se niega antes de hacer nada, y sin él la acción funciona."""
        evento = _evento("suyo", anfitrion=self.anfitrion)
        inv = _invitado(evento, "Ana")
        si = {"edad": 30, "consentimiento": "on", "dni": "12345678"}
        for ruta, cuerpo in ((f"/api/invitados/{inv.pk}/inscribir/", si), (f"/api/invitados/{inv.pk}/cancelar/", {}),
                             ("/api/invitados/eliminar/", {"ids": [inv.pk]})):
            antes = Invitado.todos.filter(pk=inv.pk).values().get()
            self.assert_error(self.pedir(self.c_anfitrion, "post", ruta, {**cuerpo, "avisar": True}), 403, "sin_permiso")
            self.assertEqual(Invitado.todos.filter(pk=inv.pk).values().get(), antes, ruta)
            res = self.pedir(self.c_anfitrion, "post", ruta, {**cuerpo, "avisar": False})
            self.assertEqual(res.status_code, 200, (ruta, res.data))

    def test_la_matriz_se_puede_ajustar_en_un_solo_lugar(self):
        """También con un área que se busca por el id del recurso: si escribir depende del planner, se respeta."""
        evento = _evento("suyo", anfitrion=self.anfitrion, planner=self.planner)
        mesa = Mesa.objects.create(evento=evento, numero=1)
        cambio = {**permissions.MATRIZ[Rol.ANFITRION], Area.MESAS: Nivel.ESCRIBIR_SIN_PLANNER}
        with patch.dict(permissions.MATRIZ, {Rol.ANFITRION: cambio}):
            self.assertEqual(self.c_anfitrion.get(f"/api/mesas/{mesa.pk}/").status_code, 200)
            self.assertEqual(self.c_anfitrion.delete(f"/api/mesas/{mesa.pk}/").status_code, 404)
            self.assert_error(self.pedir(self.c_anfitrion, "post", "/api/mesas/"), 403, "evento_con_planner")
            Evento.objects.filter(pk=evento.pk).update(planner=None)
            self.assertEqual(self.c_anfitrion.delete(f"/api/mesas/{mesa.pk}/").status_code, 200)


class EventosPorRolTests(BaseRoles):
    def crear(self, c, **datos):
        return self.pedir(c, "post", URL, {"nombre_quinceanera": "Lucía", **datos})

    def patch_(self, c, evento, **datos):
        return self.pedir(c, "patch", f"{URL}{evento.pk}/", datos)

    def test_anfitrion_crea_uno(self):
        res = self.crear(self.c_anfitrion)
        self.assertEqual((res.status_code, res.data["planner"], res.data["anfitrion"]["id"]),
                         (201, None, str(self.anfitrion.pk)))
        self.assert_error(self.crear(self.c_anfitrion), 409, "anfitrion_con_evento")
        self.assert_error(self.crear(self.c_anfitrion, estado="finalizado"), 409, "anfitrion_con_evento")
        evento = Evento.objects.get(pk=res.data["id"])
        self.assertEqual(self.patch_(self.c_anfitrion, evento, estado="finalizado").status_code, 200)
        self.assert_error(self.crear(self.c_anfitrion), 409, "anfitrion_con_evento")  # finalizado también es el suyo
        self.assertEqual(self.c_anfitrion.delete(f"{URL}{evento.pk}/").status_code, 204)
        self.assertEqual(self.crear(self.c_anfitrion).status_code, 201)

    def test_anfitrion_desvinculado_crea_el_suyo(self):
        """Sin importar quién dio de alta su cuenta: un planner o un administrador."""
        evento = _evento("e", planner=self.planner)
        for creador in (self.planner, self.admin):
            suyo = _usuario_con_rol(f"de-{creador.username}", "anfitrion", creado_por=creador)
            Evento.objects.filter(pk=evento.pk).update(anfitrion=suyo)
            c = _cliente_http(suyo.username)[0]
            self.assertEqual(c.get("/api/cuenta/").data["eventos"]["motivo"], "anfitrion_con_evento")
            self.assert_error(self.crear(c), 409, "anfitrion_con_evento")
            self.assertEqual(self.patch_(self.c_planner, evento, anfitrion_id=None).status_code, 200)
            datos = c.get("/api/cuenta/").data["eventos"]
            self.assertEqual((datos["puede_crear"], datos["motivo"]), (True, None))
            res = self.crear(c)
            self.assertEqual((res.status_code, res.data["planner"], res.data["anfitrion"]["id"]),
                             (201, None, str(suyo.pk)))
            self.assertTrue(res.data["permisos"]["editar"] and res.data["permisos"]["eliminar"])

    def test_se_asigna_a_quien_aun_no_acepta_su_invitacion(self):
        evento = _evento("e")
        for campo, user in (("planner_id", self.planner), ("anfitrion_id", self.anfitrion)):
            user.set_unusable_password()
            user.save()
            for valor in (str(user.pk), None, user.pk):  # como texto o como número
                res = self.patch_(self.c_admin, evento, **{campo: valor})
                self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data[campo[:-3]]["id"], str(user.pk))

    @override_settings(EVENTOS_POR_PLANNER=2)
    def test_planner_crea_hasta_su_cupo(self):
        uno, dos = self.crear(self.c_planner), self.crear(self.c_planner)
        self.assertEqual((uno.data["planner"], uno.data["anfitrion"]), ({"id": str(self.planner.pk), "name": "Pía"}, None))
        self.assert_error(self.crear(self.c_planner), 409, "limite_eventos")
        self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"],
                         {"puede_crear": False, "motivo": "limite_eventos", "total": 2, "limite": 2})
        evento = Evento.objects.get(pk=uno.data["id"])
        self.assertEqual(self.patch_(self.c_planner, evento, estado="finalizado").status_code, 200)
        self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"]["total"], 2)  # finalizar no libera
        self.assert_error(self.crear(self.c_planner), 409, "limite_eventos")
        self.assertEqual(self.patch_(self.c_planner, evento, estado="activo").status_code, 200)
        self.assertEqual(self.c_planner.delete(f"{URL}{dos.data['id']}/").status_code, 204)
        self.assertEqual(self.crear(self.c_planner).status_code, 201)

    def test_solo_el_equipo_asigna(self):
        otro = _usuario_con_rol("libre", "anfitrion")
        for c in (self.c_planner, self.c_anfitrion, self.aplicacion()):
            for campo, quien in (("planner_id", self.planner), ("anfitrion_id", otro)):
                self.assert_error(self.crear(c, **{campo: quien.pk}), 403, "asignacion_no_permitida")
        self.assertEqual(Evento.objects.count(), 1)
        res = self.crear(self.c_admin, planner_id=self.planner.pk, anfitrion_id=str(self.anfitrion.pk))
        self.assertEqual((res.status_code, res.data["planner"]["id"], res.data["anfitrion"]["id"]),
                         (201, str(self.planner.pk), str(self.anfitrion.pk)))
        self.assertNotIn("planner_id", res.data)
        evento = Evento.objects.get(pk=res.data["id"])
        for datos in ({"planner_id": None}, {"anfitrion_id": otro.pk}):
            self.assert_error(self.patch_(self.c_planner, evento, **datos), 403, "asignacion_no_permitida")
        # Reenviar el que ya tiene no es un cambio
        res = self.patch_(self.c_planner, evento, planner_id=self.planner.pk, nombre_quinceanera="Eva")
        self.assertEqual((res.status_code, res.data["nombre_quinceanera"]), (200, "Eva"))
        # El planner dueño sí puede quitar a su anfitrión, que se queda sin nada
        self.assertIsNone(self.patch_(self.c_planner, evento, anfitrion_id=None).data["anfitrion"])
        self.assertEqual(self.c_anfitrion.get(URL).data, [])
        # Un anfitrión sin planner no se quita a sí mismo
        suyo = Evento.objects.get(pk=self.crear(self.c_anfitrion).data["id"])
        self.assert_error(self.patch_(self.c_anfitrion, suyo, anfitrion_id=None), 403, "asignacion_no_permitida")

    @override_settings(EVENTOS_POR_PLANNER=1)
    def test_asignacion_no_valida(self):
        evento = _evento("e")
        apagado = _usuario_con_rol("apagado", "planner", is_active=False)
        for campo, malos in (("planner_id", (self.anfitrion.pk, self.admin.pk, apagado.pk, 999999, "abc", 2 ** 70)),
                             ("anfitrion_id", (self.planner.pk, 999999))):
            for malo in malos:
                self.assert_error(self.patch_(self.c_admin, evento, **{campo: malo}), 400, campo=campo)
        self.assert_error(self.patch_(self.c_admin, evento, anfitrion_id=self.ajeno.anfitrion_id), 409,
                          "anfitrion_con_evento")
        self.assert_error(self.patch_(self.c_admin, evento, planner_id=self.ajeno.planner_id), 409, "limite_eventos")
        evento.refresh_from_db()
        self.assertEqual((evento.planner, evento.anfitrion), (None, None))
        # Finalizado también ocupa lugar
        self.assert_error(self.patch_(self.c_admin, evento, planner_id=self.ajeno.planner_id, estado="finalizado"), 409,
                          "limite_eventos")
        # Quitarle el evento al planner sí lo libera
        self.assertEqual(self.patch_(self.c_admin, self.ajeno, planner_id=None).status_code, 200)
        res = self.patch_(self.c_admin, evento, planner_id=self.ajeno.planner_id)
        self.assertEqual((res.status_code, res.data["planner"]["id"]), (200, str(self.ajeno.planner_id)))

    def desvincular(self, c, evento, conserva):
        return self.pedir(c, "post", f"{URL}{evento.pk}/desvincular/", {"conserva": conserva})

    def test_desvincular_lo_conserva_el_planner(self):
        for n, (c, estado) in enumerate(((self.c_planner, "activo"), (self.c_admin, "finalizado"))):
            evento = _evento(f"e{n}", planner=self.planner, anfitrion=self.anfitrion, estado=estado)
            res = self.desvincular(c, evento, "planner")
            self.assertEqual((res.status_code, res.data["conserva"], res.data["evento"]["anfitrion"],
                              res.data["evento"]["planner"]["id"], res.data["evento"]["estado"]),
                             (200, "planner", None, str(self.planner.pk), estado))
            self.assertFalse(res.data["evento"]["permisos"]["desvincular"])
        self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"]["total"], 2)  # su cupo no cambia
        # El anfitrión queda libre, con su cuenta activa
        self.assertTrue(self.c_anfitrion.get("/api/cuenta/").data["eventos"]["puede_crear"])
        self.assertEqual(self.crear(self.c_anfitrion).status_code, 201)
        # El planner no puede volver a vincularlo, pero sí dar de alta a otro
        self.assertTrue(self.c_planner.get(f"{URL}{evento.pk}/").data["permisos"]["crear_anfitrion"])
        self.assert_error(self.patch_(self.c_planner, evento, anfitrion_id=self.anfitrion.pk), 403,
                          "asignacion_no_permitida")

    @override_settings(EVENTOS_POR_PLANNER=1)
    def test_desvincular_lo_conserva_el_anfitrion(self):
        for estado in ("activo", "finalizado"):
            evento = _evento(f"e-{estado}", planner=self.planner, anfitrion=self.anfitrion, estado=estado)
            inv = _invitado(evento, "Ana")
            self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"]["motivo"], "limite_eventos")
            res = self.desvincular(self.c_planner, evento, "anfitrion")
            self.assertEqual((res.status_code, res.data), (200, {"conserva": "anfitrion", "evento": None}))
            # El planner lo pierde y le queda un lugar
            self.assertEqual(self.c_planner.get(f"{URL}{evento.pk}/").status_code, 404)
            self.assertEqual(self.c_planner.get(f"/api/invitados/{inv.pk}/").status_code, 404)
            self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"]["total"], 0)
            # El anfitrión lo recupera entero; sigue siendo su único quinceaños
            datos = self.c_anfitrion.get(f"{URL}{evento.pk}/").data
            self.assertEqual((datos["planner"], datos["estado"]), (None, estado))
            self.assertTrue(all(datos["permisos"][p] for p in ("editar", "eliminar", "configurar")))
            self.assertFalse(datos["permisos"]["enviar"])
            self.assert_error(self.crear(self.c_anfitrion), 409, "anfitrion_con_evento")
            self.assert_error(self.desvincular(self.c_planner, evento, "planner"), 404, "evento_no_encontrado")
            self.assertEqual(self.c_anfitrion.delete(f"{URL}{evento.pk}/").status_code, 204)
        evento = _evento("equipo", planner=self.planner, anfitrion=self.anfitrion)
        res = self.desvincular(self.c_admin, evento, "anfitrion")  # el equipo lo sigue viendo
        self.assertEqual((res.data["evento"]["planner"], res.data["evento"]["anfitrion"]["id"]),
                         (None, str(self.anfitrion.pk)))

    def test_desvincular_errores(self):
        evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion)
        for conserva in (None, "", "admin", self.anfitrion.pk, ["planner"], {"id": 1}):
            self.assert_error(self.desvincular(self.c_planner, evento, conserva), 400, campo="conserva")
        aplicacion = self.aplicacion()
        for conserva in ("planner", "anfitrion"):
            for c in (self.c_anfitrion, aplicacion):
                self.assert_error(self.desvincular(c, evento, conserva), 403, "asignacion_no_permitida")
            self.assert_error(self.desvincular(self.c_planner, self.ajeno, conserva), 404, "evento_no_encontrado")
        # Nadie podría abrirlo
        type(self.anfitrion).objects.filter(pk=self.anfitrion.pk).update(is_active=False)
        self.assert_error(self.desvincular(self.c_planner, evento, "anfitrion"), 409, "anfitrion_no_disponible")
        evento.refresh_from_db()
        self.assertEqual((evento.planner, evento.anfitrion), (self.planner, self.anfitrion))
        for solo in ({"planner": None}, {"planner": self.planner, "anfitrion": None}):
            Evento.objects.filter(pk=evento.pk).update(**solo)
            self.assert_error(self.desvincular(self.c_admin, evento, "planner"), 409, "sin_vinculo")
        self.assertEqual(self.c_planner.delete(f"{URL}{evento.pk}/").status_code, 204)
        self.assert_error(self.desvincular(self.c_planner, evento, "planner"), 404, "evento_no_encontrado")

    def test_desvincular_a_un_anfitrion_que_aun_no_acepta(self):
        """Su cuenta está activa aunque no haya creado su contraseña: puede quedárselo."""
        self.anfitrion.set_unusable_password()
        self.anfitrion.save()
        evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion)
        self.assertEqual(self.desvincular(self.c_planner, evento, "anfitrion").status_code, 200)

    def test_permisos_del_evento(self):
        con_planner = _evento("cp", planner=self.planner, anfitrion=self.anfitrion)

        def si(c, evento=con_planner):
            return {k for k, v in c.get(f"{URL}{evento.pk}/").data["permisos"].items() if v}

        todos = set(self.c_admin.get(f"{URL}{con_planner.pk}/").data["permisos"])
        self.assertEqual(len(todos), 24)
        del_equipo = {"restaurar_invitados", "gestionar_invitacion_web", "gestionar_credencial"}
        self.assertLessEqual(del_equipo, si(self.c_admin))
        todos -= del_equipo
        todos -= {"solicitar_desvinculacion", "reportar_desvinculacion", "rechazar_desvinculacion"}  # `test_desvinculacion`
        self.assertEqual(si(self.c_admin), (todos | del_equipo) - {"crear_anfitrion"})
        self.assertEqual(si(self.c_planner), todos - {"crear_anfitrion", "asignar_planner", "asignar_anfitrion"})
        limitado = {"gestionar_invitados", "gestionar_mesas", "registrar_asistencia", "exportar", "ver_envios",
                    "invitar_manual"}
        self.assertEqual(si(self.c_anfitrion), limitado | {"solicitar_desvinculacion"})
        Evento.objects.filter(pk=con_planner.pk).update(planner=None)
        self.assertEqual(si(self.c_anfitrion), limitado | {"editar", "eliminar", "configurar"})
        self.assertEqual(si(self.aplicacion()), todos - {"crear_anfitrion", "asignar_planner", "asignar_anfitrion",
                                                         "desvincular_anfitrion", "desvincular", "conservar_planner"})
        sin_anfitrion = _evento("sa", planner=self.planner)
        self.assertEqual(si(self.c_planner, sin_anfitrion),
                         todos - {"asignar_planner", "asignar_anfitrion", "desvincular_anfitrion", "desvincular",
                                  "conservar_planner"})
        Evento.objects.all().delete()
        antiguo = _evento("antiguo")
        _usuario_con_rol("cli", "cliente")
        self.assertEqual(si(_cliente_http("cli")[0], antiguo), {"ver_envios"})

    def test_cuenta(self):
        _usuario_con_rol("cli", "cliente")
        _usuario_con_rol("sa", "superadmin")
        libre = {"puede_crear": True, "motivo": None, "total": None, "limite": None}
        for username, roles, eventos in (
            ("sa", ["superadmin", "administrador", "planner", "anfitrion"], libre),
            ("admin", ["planner", "anfitrion"], libre),
            ("pia", ["anfitrion"], {**libre, "total": 0, "limite": 5}),
            ("fam", [], libre),
            ("otra-familia", [], {**libre, "puede_crear": False, "motivo": "anfitrion_con_evento"}),
            ("cli", [], {**libre, "puede_crear": False, "motivo": "sin_permiso"}),
        ):
            datos = _cliente_http(username)[0].get("/api/cuenta/").data
            self.assertEqual((datos["roles_asignables"], datos["eventos"]), (roles, eventos), username)
            self.assertEqual(datos["puede_crear_anfitrion_sin_evento"], username in ("sa", "admin"))

    def test_la_lista_no_consulta_por_fila(self):
        _evento("e1", planner=self.planner)
        with CaptureQueriesContext(connection) as uno:
            self.c_planner.get(URL)
        for n in range(2, 6):
            _evento(f"e{n}", planner=self.planner, anfitrion=_usuario_con_rol(f"a{n}", "anfitrion"))
        with CaptureQueriesContext(connection) as varios:
            self.assertEqual(len(self.c_planner.get(URL).data), 5)
        self.assertEqual(len(varios), len(uno))


class UsuariosPorRolTests(BaseRoles):
    def crear(self, c, **datos):
        return self.pedir(c, "post", USUARIOS, {"username": "maria", "nombres": "María", "apellidos": "Paz",
                                                "email": "maria@correo.com", "rol": "anfitrion", **datos})

    def test_planner_crea_al_anfitrion_de_su_evento(self):
        evento = _evento("suyo", planner=self.planner)
        self.assert_error(self.crear(self.c_planner), 400, campo="evento")
        self.assert_error(self.crear(self.c_planner, evento=self.ajeno.pk), 404, "evento_no_encontrado")
        for rol in ("planner", "administrador", "superadmin"):
            self.assert_error(self.crear(self.c_planner, rol=rol, evento=evento.pk), 403, "rol_no_permitido")
        self.assertFalse(User.objects.filter(username="maria").exists())
        res = self.crear(self.c_planner, evento=evento.pk)
        self.assertEqual((res.status_code, res.data["evento"], res.data["puede_editar"]),
                         (201, {"id": evento.pk, "nombre_quinceanera": "Suyo"}, True))
        self.assertEqual((res.data["puede_desactivar"], res.data["puede_cerrar_sesiones"]), (False, False))
        evento.refresh_from_db()
        self.assertEqual(str(evento.anfitrion_id), res.data["id"])
        self.assertEqual([u["id"] for u in self.c_planner.get(USUARIOS).data], [res.data["id"]])  # y no los ajenos
        # Ya tiene: no se crea a nadie más
        res = self.crear(self.c_planner, evento=evento.pk, username="eva", email="eva@correo.com")
        self.assert_error(res, 409, "evento_con_anfitrion")
        self.assertFalse(User.objects.filter(username="eva").exists())

    def test_planner_corrige_solo_a_quien_aun_no_entra(self):
        """Con el correo de una cuenta activa podría recuperar su contraseña y tomarla."""
        evento = _evento("suyo", planner=self.planner)
        uno = f"{USUARIOS}{self.crear(self.c_planner, evento=evento.pk).data['id']}/"
        res = self.pedir(self.c_planner, "patch", uno, {"email": "maria.paz@correo.com"})
        self.assertEqual((res.status_code, res.data["email"]), (200, "maria.paz@correo.com"))
        self.assert_error(self.pedir(self.c_planner, "patch", uno, {"activo": False}), 403, "sin_permiso")
        self.assert_error(self.pedir(self.c_planner, "patch", uno, {"rol": "planner"}), 403, "rol_no_permitido")
        self.assert_error(self.pedir(self.c_planner, "post", uno + "cerrar-sesiones/"), 403, "sin_permiso")
        self.assertEqual(self.pedir(self.c_planner, "post", uno + "reenviar-invitacion/").status_code, 429)  # espera
        user = User.objects.get(username="maria")
        user.set_password("clave-segura-123")
        user.save()
        self.assertFalse(self.c_planner.get(USUARIOS).data[0]["puede_editar"])
        self.assert_error(self.pedir(self.c_planner, "patch", uno, {"email": "mio@correo.com"}), 403, "sin_permiso")
        user.refresh_from_db()
        self.assertEqual(user.email, "maria.paz@correo.com")
        # El de otro planner ni existe
        self.assertEqual(self.pedir(self.c_planner, "patch", f"{USUARIOS}{self.ajeno.anfitrion_id}/").status_code, 404)

    def test_administrador_con_o_sin_evento(self):
        evento = _evento("libre")
        res = self.crear(self.c_admin)
        self.assertEqual((res.status_code, res.data["evento"]), (201, None))
        self.assertEqual((res.data["puede_desactivar"], res.data["puede_cerrar_sesiones"]), (True, True))
        res = self.crear(self.c_admin, username="eva", email="eva@correo.com", evento=evento.pk)
        self.assertEqual((res.status_code, res.data["evento"]["id"]), (201, evento.pk))
        res = self.crear(self.c_admin, username="luz", email="luz@correo.com", evento=evento.pk, rol="planner")
        self.assert_error(res, 400, campo="evento")
        self.assertEqual(self.crear(self.c_admin, username="luz", email="luz@correo.com", rol="planner").status_code, 201)

    def test_anfitrion_no_gestiona_usuarios(self):
        for metodo in ("get", "post"):
            self.assert_error(self.pedir(self.c_anfitrion, metodo, USUARIOS), 403, "sin_permiso")

    def test_cambiar_el_rol_de_quien_tiene_eventos(self):
        _usuario_con_rol("sa", "superadmin")
        c = _cliente_http("sa")[0]
        for pk in (self.ajeno.planner_id, self.ajeno.anfitrion_id):
            res = self.pedir(c, "patch", f"{USUARIOS}{pk}/", {"rol": "administrador"})
            self.assert_error(res, 409, "usuario_con_eventos")
            self.assertEqual(self.pedir(c, "patch", f"{USUARIOS}{pk}/", {"nombres": "Eva"}).status_code, 200)
        self.assertEqual(self.pedir(c, "patch", f"{USUARIOS}{self.planner.pk}/", {"rol": "anfitrion"}).status_code, 200)


class ExpiracionTests(BaseRoles):
    def test_hasta_el_fin_del_dia(self):
        evento = _evento("e", fecha=date(2027, 3, 20))
        instante = datetime(2027, 3, 21, 4, 59, 59, 999999, tzinfo=tz.utc)  # 23:59:59 del 20 en Lima
        self.assertEqual(plazo_service.expiracion(evento), instante)
        inv = _invitado(evento, "Ana")
        for ahora, abierta in ((instante - timedelta(seconds=1), True), (instante, False)):
            for estado in ("activo", "finalizado"):  # finalizarlo no la cierra ni la abre
                Evento.objects.filter(pk=evento.pk).update(estado=estado)
                with patch("django.utils.timezone.now", return_value=ahora):
                    if abierta:
                        self.assertEqual(invitacion_service.obtener_invitacion(inv.token), inv)
                        continue
                    with self.assertRaises(invitacion_service.InvitacionError) as e:
                        invitacion_service.obtener_invitacion(inv.token)
                self.assertEqual((e.exception.status, e.exception.data["motivo"]), (410, "invitacion_expirada"))
        Evento.objects.filter(pk=evento.pk).update(zona_horaria="Asia/Tokyo")
        evento.refresh_from_db()
        self.assertEqual(plazo_service.expiracion(evento), datetime(2027, 3, 20, 14, 59, 59, 999999, tzinfo=tz.utc))

    def test_en_el_evento(self):
        def datos(**campos):
            evento = _evento(f"e{Evento.objects.count()}", **campos)
            d = self.c_admin.get(f"{URL}{evento.pk}/").data
            return d["invitacion_expira_en"], d["invitacion_expirada"], d["estado"]

        self.assertEqual(datos(), (None, False, "activo"))
        self.assertEqual(datos(fecha=date(2020, 1, 1)), ("2020-01-01T23:59:59-05:00", True, "activo"))
        self.assertEqual(datos(fecha=date(2099, 1, 1), estado="finalizado"),
                         ("2099-01-01T23:59:59-05:00", False, "finalizado"))
        self.assertEqual(datos(fecha=date.max), ("9999-12-31T23:59:59-05:00", False, "activo"))  # no desborda

    def test_el_panel_sigue_abierto(self):
        inv = _invitado(_evento("e", fecha=date(2020, 1, 1), anfitrion=self.anfitrion), "Ana")
        self.assertEqual(self.pedir(self.c_anfitrion, "patch", f"/api/invitados/{inv.pk}/",
                                    {"nombres": "Eva"}).status_code, 200)


class RolPorDefectoTests(TestCase):
    """0036: el rol por defecto es el que menos puede, y nadie que ya existía pierde el suyo."""

    def test_migracion(self):
        sin_perfil, prime = User.objects.create_user("viejo", password="x"), User.objects.create_superuser("p", "", "x")
        cliente = _usuario_con_rol("cli", "cliente")
        editor = type("Editor", (), {"connection": connection})
        for _ in range(2):  # repetirla no cambia nada
            import_module("api.migrations.0036_roles_planner_anfitrion").perfiles_que_faltan(apps, editor)
        self.assertEqual([rol_usuario(User.objects.get(pk=u.pk)) for u in (sin_perfil, cliente, prime)],
                         ["administrador", "cliente", "superadmin"])
        self.assertFalse(PerfilSeguridad.objects.filter(usuario=prime).exists())

    def test_usuario_nuevo_sin_rol(self):
        self.assertEqual(rol_usuario(User.objects.create_user("nuevo", password="x")), "anfitrion")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class ConvertirClientesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.cliente, self.evento = _usuario_con_rol("cli", "cliente"), _evento("unico")

    def correr(self, *args):
        salida = StringIO()
        call_command("convertir_clientes", *args, stdout=salida)
        self.evento.refresh_from_db()
        return salida.getvalue()

    def rol(self):
        return rol_usuario(User.objects.get(pk=self.cliente.pk))

    def test_uno_y_uno(self):
        _cliente_http("cli")
        self.assertIn("--aplicar", self.correr())
        self.assertEqual((self.rol(), self.evento.anfitrion), ("cliente", None))  # sin --aplicar no cambia nada
        self.correr("--aplicar")
        self.assertEqual((self.rol(), self.evento.anfitrion), ("anfitrion", self.cliente))
        self.assertFalse(SesionPanel.objects.filter(usuario=self.cliente, revocado=None).exists())
        c = _cliente_http("cli")[0]
        self.assertEqual(c.post("/api/invitados/", {"correo": "n@correo.com", "telefono": "987654321"},
                                format="json").status_code, 201)
        self.assertIn("no hay usuarios cliente", self.correr("--aplicar"))
        self.assertEqual(self.evento.anfitrion, self.cliente)

    def test_ambiguo_no_adivina_y_lo_lista(self):
        def sin_cambios(*esperado):
            salida = self.correr("--aplicar")
            for texto in ("No se cambió nada", "Resuélvelo en el panel", *esperado):
                self.assertIn(texto, salida)
            self.assertEqual((self.rol(), Evento.objects.filter(anfitrion=self.cliente).count()), ("cliente", 0))

        otro = _usuario_con_rol("cli2", "cliente")
        sin_cambios(f"cliente {self.cliente.pk}: cli", f"cliente {otro.pk}: cli2", "más de un usuario cliente")
        otro.delete()
        segundo = _evento("segundo")
        sin_cambios(f"quinceaños {segundo.pk}: Segundo", "más de un quinceaños")
        segundo.delete()
        Evento.objects.update(anfitrion=_usuario_con_rol("fam", "anfitrion"))
        sin_cambios("ya tiene un anfitrión")

    def test_a_mano_desde_el_panel(self):
        """Lo que indica el comando cuando es ambiguo."""
        _evento("segundo")
        _usuario_con_rol("sa", "superadmin")
        c = _cliente_http("sa")[0]
        self.assertEqual(c.patch(f"{USUARIOS}{self.cliente.pk}/", {"rol": "anfitrion"}, format="json").status_code, 200)
        res = c.patch(f"{URL}{self.evento.pk}/", {"anfitrion_id": self.cliente.pk}, format="json")
        self.assertEqual((res.status_code, res.data["anfitrion"]["id"]), (200, str(self.cliente.pk)))
