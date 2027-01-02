"""Tests de los quinceaños (`eventos_service`): alcance por usuario, `?evento=<id>`, `/api/eventos/` y migración."""
from datetime import date, time
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from api.models import (
    ConfiguracionPanel, Envio, EstadoEnvio, Evento, Invitado, LoteEnvio, Mesa, configuracion_panel,
)
from invitations.services import eventos_service, invitacion_service
from invitations.services.eventos_service import APLICACION, EventoError, eventos_visibles, resolver_evento
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

URL = "/api/eventos/"


def _evento(slug, **campos):
    return Evento.objects.create(slug=slug, **{"nombre_quinceanera": slug.title(), **campos})


def _invitado(evento, nombres, **campos):
    return Invitado.objects.create(evento=evento, nombres=nombres, ap_paterno="Ruiz",
                                   **{"correo": f"{nombres.lower()}@correo.com", **campos})


class AlcanceTests(TestCase):
    """`eventos_visibles` y `resolver_evento`: la única regla de quién ve qué."""

    def setUp(self):
        self.antiguo, self.otro = _evento("antiguo"), _evento("otro")

    def ids(self, actor):
        return set(eventos_visibles(actor).values_list("pk", flat=True))

    def test_equipo_y_aplicaciones_ven_todos(self):
        for actor in (APLICACION, _usuario_con_rol("sa", "superadmin"), _usuario_con_rol("ad", "administrador")):
            self.assertEqual(self.ids(actor), {self.antiguo.pk, self.otro.pk})

    def test_sin_actor_no_ve_nada(self):
        from django.contrib.auth.models import AnonymousUser
        self.assertEqual(self.ids(None), set())
        self.assertEqual(self.ids(AnonymousUser()), set())

    def test_dueno_ve_solo_lo_suyo(self):
        planner, anfitrion = _usuario_con_rol("p", "planner"), _usuario_con_rol("a", "anfitrion")
        self.assertEqual((self.ids(planner), self.ids(anfitrion)), (set(), set()))
        suyo = _evento("suyo", planner=planner, anfitrion=anfitrion)
        _evento("de-otro-planner", planner=_usuario_con_rol("p2", "planner"))
        self.assertEqual((self.ids(planner), self.ids(anfitrion)), ({suyo.pk}, {suyo.pk}))

    def test_cliente_conserva_solo_el_evento_antiguo_sin_dueno(self):
        cliente = _usuario_con_rol("c", "cliente")
        self.assertEqual(self.ids(cliente), {self.antiguo.pk})
        Evento.objects.filter(pk=self.antiguo.pk).update(planner=_usuario_con_rol("p", "planner"))
        self.assertEqual(self.ids(cliente), set())  # ni pasa al siguiente

    def test_resolver(self):
        def motivo(actor, valor=None):
            with self.assertRaises(EventoError) as e:
                resolver_evento(actor, valor)
            return e.exception.status, e.exception.data["motivo"]

        cliente = _usuario_con_rol("c", "cliente")
        self.assertEqual(resolver_evento(cliente), self.antiguo)  # uno solo visible: no hace falta elegir
        self.assertEqual(resolver_evento(APLICACION, str(self.otro.pk)), self.otro)
        self.assertEqual(motivo(APLICACION), (400, "evento_requerido"))
        self.assertEqual(motivo(APLICACION, ""), (400, "evento_requerido"))
        for malo in ("999999", "abc", "-1", "1.0", "²", "9" * 30, str(self.otro.pk) + " OR 1=1"):
            self.assertEqual(motivo(APLICACION, malo), (404, "evento_no_encontrado"), malo)
        self.assertEqual(motivo(cliente, self.otro.pk), (404, "evento_no_encontrado"))  # ajeno = inexistente
        self.assertEqual(motivo(None), (404, "sin_evento"))

    def test_un_evento_por_anfitrion(self):
        anfitrion = _usuario_con_rol("a", "anfitrion")
        _evento("suyo", anfitrion=anfitrion)
        with self.assertRaises(IntegrityError), transaction.atomic():
            _evento("segundo", anfitrion=anfitrion)


@override_settings(API_REQUIERE_TOKEN=True, EVENTOS_POR_PLANNER=2)
class CupoTests(TestCase):
    def setUp(self):
        self.planner = _usuario_con_rol("p", "planner")

    def crear(self, **datos):
        return eventos_service.crear(self.planner, {"nombre_quinceanera": "Ana", **datos})

    def actualizar(self, evento, **datos):
        return eventos_service.actualizar(self.planner, evento, datos)

    def assert_limite(self, accion):
        with self.assertRaises(EventoError) as e:
            accion()
        self.assertEqual((e.exception.status, e.exception.data["motivo"]), (409, "limite_eventos"))

    def test_limite_cuenta_activos_y_finalizados(self):
        uno, _ = self.crear(), self.crear(fecha=date(2020, 1, 1), estado="finalizado")
        self.assert_limite(self.crear)
        self.actualizar(uno, estado="finalizado")  # finalizar no libera lugar
        self.assert_limite(self.crear)
        self.assert_limite(lambda: self.crear(estado="finalizado"))
        self.assertEqual(self.actualizar(uno, estado="activo").estado, "activo")  # reabrir no pide cupo
        eventos_service.eliminar(self.planner, uno)
        self.crear()
        self.assert_limite(self.crear)

    def test_sin_planner_no_hay_limite(self):
        for _ in range(4):
            eventos_service.crear(APLICACION, {"nombre_quinceanera": "Ana"})
        self.assertEqual(Evento.objects.count(), 4)


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class EventosApiTests(TestCase):
    CLAVES = {"id", "nombre_quinceanera", "fecha", "hora", "zona_horaria", "lugar_nombre", "lugar_direccion",
              "lugar_maps_url", "codigo_vestimenta", "estado", "planner", "anfitrion", "total_invitados",
              "nombre_completo_quinceanera", "padres", "padrinos", "lugar_referencia", "lugar_referencia_maps_url",
              "regalo_modo", "regalo_texto", "yape_titular", "yape_numero",
              "invitacion_expira_en", "invitacion_expirada", "permisos", "solicitud_desvinculacion", "uuid_publico", "referencia",
              "formato_enlace", "invitacion_web", "enlace_disponible", "creado_en", "actualizado_en"}

    def setUp(self):
        cache.clear()
        _usuario_con_rol("admin", "administrador")
        self.c, _ = _cliente_http("admin")

    def aplicacion(self, acceso):
        _, auth, secret = auth_service.crear_cliente(f"app-{acceso}", acceso)
        res = APIClient().post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
        return c

    def test_crear_editar_y_listar(self):
        res = self.c.post(URL, {"nombre_quinceanera": " Lucía Ríos ", "fecha": "2027-03-20", "hora": "20:00"},
                          format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(set(res.data), self.CLAVES)
        self.assertEqual((res.data["nombre_quinceanera"], res.data["estado"], res.data["zona_horaria"],
                          res.data["planner"], res.data["anfitrion"], res.data["total_invitados"]),
                         ("Lucía Ríos", "activo", "America/Lima", None, None, 0))
        pk = res.data["id"]
        self.assertTrue(ConfiguracionPanel.objects.filter(evento=pk).exists())
        res = self.c.patch(f"{URL}{pk}/", {"estado": "finalizado", "fecha": None}, format="json")
        self.assertEqual((res.status_code, res.data["estado"], res.data["fecha"]), (200, "finalizado", None))
        # Mismo nombre: no choca
        self.assertEqual(self.c.post(URL, {"nombre_quinceanera": "Lucía Ríos"}, format="json").status_code, 201)
        res = self.c.get(URL)
        self.assertEqual([e["id"] for e in res.data][-1], pk)  # el más reciente primero
        self.assertEqual(self.c.get(f"{URL}{pk}/").data["id"], pk)

    def test_validacion(self):
        for datos, campo in (({}, "nombre_quinceanera"), ({"nombre_quinceanera": "  "}, "nombre_quinceanera"),
                             ({"nombre_quinceanera": "Ana", "zona_horaria": "Nada/Inventada"}, "zona_horaria"),
                             ({"nombre_quinceanera": "Ana", "zona_horaria": "../x"}, "zona_horaria"),
                             ({"nombre_quinceanera": "Ana", "estado": "otro"}, "estado"),
                             ({"nombre_quinceanera": "Ana", "fecha": "20/03/2027"}, "fecha")):
            res = self.c.post(URL, datos, format="json")
            self.assertEqual((res.status_code, set(res.data), set(res.data["errores"])),
                             (400, {"error", "errores"}, {campo}), datos)
        self.assertEqual(Evento.objects.count(), 0)

    CONTENIDO = {"nombre_completo_quinceanera": "Lucía María Ríos Paz", "padres": "Rosa Paz\nJuan Ríos",
                 "padrinos": "Eva Soto", "lugar_referencia": "Frente al parque", "regalo_modo": "obligatorio",
                 "lugar_referencia_maps_url": "https://maps.app.goo.gl/ref", "regalo_texto": "Lluvia de sobres",
                 "yape_titular": "Rosa Paz", "yape_numero": "987654321"}

    def test_contenido_de_la_tarjeta(self):
        res = self.c.post(URL, {"nombre_quinceanera": "Lucía"}, format="json")
        self.assertEqual({c: res.data[c] for c in self.CONTENIDO}, {**dict.fromkeys(self.CONTENIDO, ""), "regalo_modo": "opcional"})
        ruta = f"{URL}{res.data['id']}/"
        res = self.c.patch(ruta, {**self.CONTENIDO, "yape_numero": " +51 987-654 321"}, format="json")
        self.assertEqual((res.status_code, {c: res.data[c] for c in self.CONTENIDO}), (200, self.CONTENIDO))
        with self.assertLogs("invitations.services.eventos_service", "INFO") as log:
            res = self.c.patch(ruta, {"yape_titular": "", "yape_numero": "", "padres": ""}, format="json")
        self.assertEqual((res.data["yape_numero"], res.data["padres"], res.data["padrinos"]), ("", "", "Eva Soto"))
        self.assertNotIn("987654321", str(log.output))

    def test_contenido_no_valido(self):
        evento = _evento("e")
        for campo, valor, error in (
                ("lugar_referencia_maps_url", "frente al parque", None), ("lugar_referencia_maps_url", "javascript:alert(1)", None),
                ("lugar_referencia", "a" * 256, None), ("padres", "a" * 501, None), ("padrinos", "a" * 501, None),
                ("nombre_completo_quinceanera", "a" * 151, None), ("regalo_modo", "otro", None), ("regalo_texto", "a" * 1001, None),
                ("yape_numero", "12345678", None), ("yape_numero", "887654321", None), ("yape_numero", "+1 987654321", None),
                ("yape_numero", "٩٨٧٦٥٤٣٢١", None), ("yape_titular", "Rosa Paz", "yape_numero"), ("padres", None, None)):
            res = self.c.patch(f"{URL}{evento.pk}/", {campo: valor}, format="json")
            self.assertEqual((res.status_code, set(res.data.get("errores", ()))), (400, {error or campo}), (campo, valor))
        for campo in ("lugar_maps_url", "lugar_referencia_maps_url"):
            res = self.c.patch(f"{URL}{evento.pk}/", {campo: "frente al parque"}, format="json")
            self.assertEqual((res.status_code, res.json()), (400, {
                "error": "Revisa los datos del quinceaños.", "errores": {campo: ["Ingresa una URL válida."]}}))
        # Un titular guardado de antes, sin número, no impide editar lo demás
        Evento.objects.filter(pk=evento.pk).update(yape_titular="Rosa Paz")
        self.assertEqual(self.c.patch(f"{URL}{evento.pk}/", {"padres": "Rosa"}, format="json").status_code, 200)

    def test_quien_edita_el_contenido(self):
        planner, familia, sola = (_usuario_con_rol(n, r) for n, r in (("p", "planner"), ("f", "anfitrion"), ("s", "anfitrion")))
        _usuario_con_rol("ajeno", "planner"), _usuario_con_rol("sa", "superadmin"), _usuario_con_rol("cli", "cliente")
        con, sin = _evento("con", planner=planner, anfitrion=familia), _evento("sin", anfitrion=sola)
        for quien, c, evento, esperado in (
                ("superadmin", _cliente_http("sa")[0], con, 200), ("administrador", self.c, con, 200),
                ("planner", _cliente_http("p")[0], con, 200), ("planner ajeno", _cliente_http("ajeno")[0], con, 404),
                ("anfitrion con planner", _cliente_http("f")[0], con, 403), ("anfitrion sin planner", _cliente_http("s")[0], sin, 200),
                ("cliente", _cliente_http("cli")[0], con, 403), ("app panel", self.aplicacion("panel"), con, 200),
                ("app invitacion", self.aplicacion("invitacion"), con, 403), ("sin bearer", APIClient(), con, 401)):
            Evento.objects.update(padres="", yape_numero="")
            res = c.patch(f"{URL}{evento.pk}/", {"padres": "Rosa", "yape_numero": "987654321"}, format="json")
            evento.refresh_from_db()
            self.assertEqual((res.status_code, evento.padres, evento.yape_numero),
                             (esperado, *(("Rosa", "987654321") if esperado == 200 else ("", ""))), quien)

    def test_planner_y_anfitrion_son_de_solo_lectura(self):
        """Se cambian con `planner_id` y `anfitrion_id` (`test_roles`)."""
        planner = _usuario_con_rol("p", "planner")
        res = self.c.post(URL, {"nombre_quinceanera": "Ana", "planner": planner.pk, "anfitrion": planner.pk},
                          format="json")
        self.assertEqual((res.status_code, res.data["planner"], res.data["anfitrion"]), (201, None, None))
        res = self.c.patch(f"{URL}{res.data['id']}/", {"planner": planner.pk}, format="json")
        self.assertIsNone(res.data["planner"])

    def test_muestra_a_los_duenos(self):
        planner = _usuario_con_rol("p", "planner", first_name="Pía", last_name="Soto")
        evento = _evento("con-planner", planner=planner)
        self.assertEqual(self.c.get(f"{URL}{evento.pk}/").data["planner"], {"id": str(planner.pk), "name": "Pía Soto"})

    def test_eliminar_vacio_o_con_datos(self):
        for poner in (lambda e: _invitado(e, "Ana").eliminar(), lambda e: Mesa.objects.create(evento=e, numero=1),
                      lambda e: LoteEnvio.objects.create(evento=e)):
            evento = _evento(f"e{Evento.todos.count()}")
            poner(evento)
            self.assertEqual(self.c.delete(f"{URL}{evento.pk}/").status_code, 204)
            self.assertTrue(Evento.todos.filter(pk=evento.pk).exists())
        vacio = self.c.post(URL, {"nombre_quinceanera": "Vacío"}, format="json").data["id"]
        self.assertEqual(self.c.delete(f"{URL}{vacio}/").status_code, 204)
        self.assertEqual(self.c.get(f"{URL}{vacio}/").data["motivo"], "evento_no_encontrado")

    def test_por_quien_llama(self):
        antiguo, otro = _evento("antiguo"), _evento("otro")
        _usuario_con_rol("sa", "superadmin")
        _usuario_con_rol("cli", "cliente")
        cuerpo = {"nombre_quinceanera": "Ana"}

        def codigos(c):
            return (c.get(URL).status_code, c.get(f"{URL}{otro.pk}/").status_code,
                    c.post(URL, cuerpo, format="json").status_code,
                    c.patch(f"{URL}{otro.pk}/", cuerpo, format="json").status_code,
                    c.delete(f"{URL}{_evento(f'v{Evento.todos.count()}').pk}/").status_code)

        todo = (200, 200, 201, 200, 204)
        cliente = _cliente_http("cli")[0]
        self.assertEqual(codigos(_cliente_http("sa")[0]), todo)
        self.assertEqual(codigos(self.c), todo)
        self.assertEqual(codigos(self.aplicacion("panel")), todo)
        self.assertEqual(codigos(cliente), (200, 404, 403, 403, 403))
        self.assertEqual(codigos(self.aplicacion("invitacion")), (403,) * 5)
        self.assertEqual(codigos(APIClient()), (401,) * 5)
        self.assertEqual([e["id"] for e in cliente.get(URL).data], [antiguo.pk])

    def test_la_lista_no_consulta_por_fila(self):
        from django.test.utils import CaptureQueriesContext
        planner = _usuario_con_rol("p", "planner")
        _invitado(_evento("e1", planner=planner), "Ana")
        with CaptureQueriesContext(connection) as uno:
            self.c.get(URL)
        for n in range(2, 6):
            _invitado(_evento(f"e{n}", planner=planner), "Ana")
        with CaptureQueriesContext(connection) as varios:
            res = self.c.get(URL)
        self.assertEqual((len(res.data), len(varios)), (5, len(uno)))
        self.assertEqual({e["total_invitados"] for e in res.data}, {1})


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class SeparacionDeEventosTests(TestCase):
    """Con dos quinceaños, nada del panel mezcla sus datos ni llega a los de uno ajeno."""

    # Rutas que trabajan con "el evento": lo piden cuando hay varios
    DEL_EVENTO = (
        ("get", "/api/status/"), ("get", "/api/configuracion/"), ("patch", "/api/configuracion/"),
        ("post", "/api/configuracion/"), ("post", "/api/chat/"), ("get", "/api/envios/"), ("get", "/api/envios/lotes/"),
        ("get", "/api/asistencia/"),
        ("get", "/api/invitados/"), ("post", "/api/invitados/"), ("get", "/api/invitados/exportar/"),
        ("get", "/api/invitados/exportar/columnas/"), ("post", "/api/invitados/importar/"),
        ("post", "/api/invitados/eliminar/"), ("post", "/api/invitados/pedir-datos/"),
        ("get", "/api/invitados/eliminados/"), ("post", "/api/invitados/restaurar/"),
        ("post", "/api/invitados/avisar-datos/"), ("post", "/api/invitados/enviar-masivo-waba/"),
        ("post", "/api/invitados/enviar-masivo-correo/"), ("get", "/api/mesas/"), ("post", "/api/mesas/"),
        ("post", "/api/mesas/asignar/"),
    )
    # Rutas con el id del recurso (`{i}` invitado, `{t}` su token, `{m}` mesa)
    DEL_RECURSO = (
        ("get", "/api/invitados/{i}/"), ("patch", "/api/invitados/{i}/"), ("delete", "/api/invitados/{i}/"),
        ("put", "/api/invitados/{i}/acompanantes/"),
        ("get", "/api/invitados/{i}/respuestas/"), ("post", "/api/invitados/{i}/respuestas/1/restaurar/"),
        ("post", "/api/invitados/{i}/limpiar-respuesta/"), ("post", "/api/invitados/{i}/revertir-respuesta/"),
        ("post", "/api/invitados/{i}/cancelar/"), ("post", "/api/invitados/{i}/reactivar/"),
        ("get", "/api/invitados/{i}/inscripcion/"), ("post", "/api/invitados/{i}/inscribir/"),
        ("get", "/api/invitados/token/{t}/"), ("post", "/api/invitados/token/{t}/"),
        ("post", "/api/invitados/{i}/enviar-waba/"), ("post", "/api/invitados/{i}/enviar-correo/"),
        ("get", "/api/invitados/{i}/invitacion-manual/"), ("post", "/api/invitados/{i}/invitacion-manual/"),
        ("get", "/api/invitados/{i}/mensajes/"), ("post", "/api/invitados/{i}/mensajes/"),
        ("post", "/api/invitados/{i}/simular-respuesta/"), ("post", "/api/invitados/{i}/ingreso/"),
        ("post", "/api/envios/lotes/{l}/continuar/"), ("get", "/api/mesas/{m}/"), ("patch", "/api/mesas/{m}/"), ("delete", "/api/mesas/{m}/"),
    )
    # Cuerpo que cada ruta acepta: así, si dejara pasar un recurso ajeno, no la frenaría una validación
    CUERPO = {"texto": "hola", "message": "resumen", "ingreso": False, "nombres": "Cambiado", "nombre": "Cambiada",
              "acompanantes": [{"nombres": "Cambiado"}]}

    def setUp(self):
        cache.clear()
        self.a, self.b = _evento("ana"), _evento("bea")
        self.ia, self.ib = _invitado(self.a, "Iris"), _invitado(self.b, "Jose", pases_asignados=3)
        self.ma, self.mb = (Mesa.objects.create(evento=e, numero=1) for e in (self.a, self.b))
        for i in (self.ia, self.ib):
            Envio.objects.create(invitado=i, canal="correo", destino=i.correo, estado=EstadoEnvio.ENVIADO)
        self.lote = LoteEnvio.objects.create(evento=self.a, tipo="invitacion", estado="en_curso",
                                             parametros={"invitado_ids": [], "destinatarios": "todos"})
        _usuario_con_rol("admin", "administrador")
        self.c, _ = _cliente_http("admin")

    def pedir(self, metodo, ruta, cuerpo=None, evento=None):
        ruta += f"?evento={evento.pk}" if evento else ""
        return getattr(self.c, metodo)(ruta, *(() if metodo == "get" else (cuerpo or self.CUERPO,)), format="json")

    def cuerpo_con_ids(self):
        return {**self.CUERPO, "invitado_ids": [self.ia.pk], "ids": [self.ia.pk], "mesa": None}

    def test_todas_las_rutas_del_panel_estan_cubiertas(self):
        """Una ruta nueva de invitados o mesas tiene que entrar en las listas de arriba (y así probar su alcance)."""
        import re
        from api.urls import urlpatterns
        fuera = ("invitacion", "respuestas/", "auth", "^auth", "^cuenta", "^usuarios", "salud", "diagnostico", "waba/",
                 "correo/", "webhook", "eventos/", "tarjeta/", "soporte/")
        rutas = {re.sub(r"<[^>]+>", "*", str(p.pattern)) for p in urlpatterns
                 if not str(p.pattern).startswith(fuera)}
        cubiertas = {re.sub(r"\{\w\}|/1/", lambda m: "/*/" if m.group() == "/1/" else "*", r[len("/api/"):])
                     for _, r in self.DEL_EVENTO + self.DEL_RECURSO}
        self.assertEqual(rutas, cubiertas)

    def test_con_varios_hay_que_elegir(self):
        for metodo, ruta in self.DEL_EVENTO:
            res = self.pedir(metodo, ruta, self.cuerpo_con_ids())
            self.assertEqual((res.status_code, res.data["motivo"]), (400, "evento_requerido"), (metodo, ruta))
        self.assertTrue(Invitado.objects.filter(pk=self.ia.pk).exists())

    def test_recurso_ajeno_no_existe(self):
        """Quien solo ve el evento B recibe 404 con cualquier recurso de A, y nada de A cambia."""
        antes = Invitado.todos.filter(pk=self.ia.pk).values().get(), Mesa.objects.filter(pk=self.ma.pk).values().get()
        rutas = [(m, r.format(i=self.ia.pk, t=self.ia.token, m=self.ma.pk, l=self.lote.pk)) for m, r in self.DEL_RECURSO]
        with patch.object(eventos_service, "eventos_visibles",
                          side_effect=lambda actor: Evento.objects.filter(pk=self.b.pk)):
            for metodo, ruta in rutas:
                self.assertEqual(self.pedir(metodo, ruta).status_code, 404, (metodo, ruta))
                self.assertEqual(self.pedir(metodo, ruta, evento=self.a).status_code, 404, (metodo, ruta))
            for metodo, ruta in self.DEL_EVENTO:
                res = self.pedir(metodo, ruta, self.cuerpo_con_ids(), self.a)
                self.assertEqual((res.status_code, res.data["motivo"]), (404, "evento_no_encontrado"), ruta)
        # También para quien ve los dos, si dice que trabaja con el otro
        for metodo, ruta in rutas:
            self.assertEqual(self.pedir(metodo, ruta, evento=self.b).status_code, 404, (metodo, ruta))
        self.assertEqual(antes, (Invitado.todos.filter(pk=self.ia.pk).values().get(),
                                 Mesa.objects.filter(pk=self.ma.pk).values().get()))
        self.assertEqual((self.ia.envios.count(), self.ia.mensajes_chat.count()), (1, 0))

    def test_con_el_id_no_hace_falta_elegir(self):
        self.assertEqual(self.pedir("get", f"/api/invitados/{self.ia.pk}/").data["evento"], self.a.pk)
        self.assertEqual(self.pedir("get", f"/api/mesas/{self.mb.pk}/").status_code, 200)

    def test_las_listas_traen_solo_lo_suyo(self):
        def ids(ruta, clave=None):
            datos = self.pedir("get", ruta, evento=self.b).data
            return [x["id"] for x in (datos[clave] if clave else datos)]

        self.assertEqual(ids("/api/invitados/"), [self.ib.pk])
        self.assertEqual(ids("/api/asistencia/", "invitados"), [self.ib.pk])
        self.assertEqual(ids("/api/mesas/"), [self.mb.pk])
        self.assertEqual(ids("/api/envios/"), [self.ib.envios.get().pk])
        self.assertEqual(self.pedir("get", "/api/status/", evento=self.b).data["stats"],
                         {"total_invitados": 1, "envios_realizados": 1, "envios_fallidos": 0})
        respuesta = self.pedir("post", "/api/chat/", evento=self.b).data["reply"]
        self.assertIn("XV de Bea", respuesta)
        self.assertIn("registrados:** 1", respuesta)
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(self.pedir("get", "/api/invitados/exportar/", evento=self.b).content)).worksheets[0]
        texto = str(list(hoja.iter_rows(values_only=True)))
        self.assertIn("jose@correo.com", texto)
        self.assertNotIn("iris@correo.com", texto)

    def test_ids_de_otro_evento_se_ignoran(self):
        ids = [self.ia.pk, self.ib.pk]
        with patch("invitations.services.envio_masivo_service.enviar_invitacion_correo", return_value={"success": True}) as correo, \
                patch("invitations.services.avisos_service.enviar_correo_simple", return_value={"success": True}) as av:
            Invitado.objects.update(telefono="+51987654321")
            for cuerpo in ({"invitado_ids": ids, "omitir_enviados": False}, {"omitir_enviados": False}):
                res = self.pedir("post", "/api/invitados/enviar-masivo-correo/", cuerpo, self.b)
                self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.ib.pk])
            res = self.pedir("post", "/api/invitados/avisar-datos/", {"invitado_ids": ids, "canal": "correo"}, self.b)
            self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.ib.pk])
        self.assertEqual((correo.call_count, av.call_count), (2, 1))

        Invitado.objects.update(estado="confirmado")  # sin DNI: los dos con el aviso "Faltan datos"
        with patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True}):
            for cuerpo in ({"invitado_ids": ids}, {"canal": "auto"}):
                res = self.pedir("post", "/api/invitados/pedir-datos/", {**cuerpo, "omitir_enviados": False}, self.b)
                self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.ib.pk])

        res = self.pedir("post", "/api/mesas/asignar/", {"mesa": self.mb.pk, "invitado_ids": ids}, self.b)
        self.assertEqual((res.status_code, res.data["motivo"]), (400, "invitados_no_encontrados"))
        res = self.pedir("post", "/api/mesas/asignar/", {"mesa": self.ma.pk, "invitado_ids": [self.ib.pk]}, self.b)
        self.assertEqual((res.status_code, res.data["motivo"]), (404, "mesa_no_encontrada"))

        res = self.pedir("post", "/api/invitados/eliminar/", {"ids": ids}, self.b)
        self.assertEqual(res.data["eliminados"], 1)
        self.assertTrue(Invitado.objects.filter(pk=self.ia.pk).exists())

    def test_alta_y_evento_de_solo_lectura(self):
        res = self.pedir("post", "/api/invitados/", {"correo": "n@correo.com", "telefono": "987654321", "evento": self.a.pk}, self.b)
        self.assertEqual((res.status_code, res.data["evento"]), (201, self.b.pk))
        res = self.pedir("patch", f"/api/invitados/{self.ia.pk}/", {"evento": self.b.pk, "nombres": "Iris"})
        self.assertEqual((res.status_code, res.data["evento"]), (200, self.a.pk))
        self.assertEqual(self.pedir("post", "/api/mesas/", {"capacidad": 5}, self.b).data["numero"], 2)
        self.assertEqual(self.b.mesas.count(), 2)

    def test_importar_busca_repetidos_solo_en_el_evento(self):
        fila = {"nombres": "Iris", "ap_paterno": "Ruiz", "correo": "iris@correo.com", "telefono": "987654321",
                "dni": "12345678"}
        res = self.pedir("post", "/api/invitados/importar/", {"filas": [fila], "modo": "completar"}, self.b)
        self.assertEqual((res.data["completados"], len(res.data["omitidos"])), ([], 1))
        self.ia.refresh_from_db()
        self.assertEqual(self.ia.documento, "")
        res = self.pedir("post", "/api/invitados/importar/", {"filas": [fila]}, self.b)
        self.assertEqual(res.data["importados"], 1, res.data)
        self.assertEqual(self.b.invitados.count(), 2)
        res = self.pedir("post", "/api/invitados/importar/", {"filas": [fila]}, self.b)
        self.assertEqual((res.data["importados"], len(res.data["omitidos"])), (0, 1))

    def test_configuracion_por_evento(self):
        Evento.objects.filter(pk=self.b.pk).update(zona_horaria="America/Mexico_City")
        cambio = {"dni_activo": False, "alergias_activo": False, "fecha_limite_respuesta": "2020-01-01T10:00"}
        res = self.pedir("patch", "/api/configuracion/", cambio, self.b)
        self.assertEqual((res.status_code, res.data["dni_activo"], res.data["nombre_quinceanera"],
                          res.data["fecha_limite_respuesta"]), (200, False, "Bea", "2020-01-01T10:00:00-06:00"))
        res = self.pedir("get", "/api/configuracion/", evento=self.a)
        self.assertEqual((res.data["dni_activo"], res.data["fecha_limite_respuesta"], res.data["zona_horaria"]),
                         (True, None, "America/Lima"))
        # Los conteos y el detalle de cada invitado usan la de su evento
        Invitado.objects.update(estado="confirmado")
        faltantes = [self.pedir("get", "/api/configuracion/", evento=e).data["faltantes"]["total"]
                     for e in (self.a, self.b)]
        self.assertEqual(faltantes, [1, 0])
        self.assertEqual([self.pedir("get", f"/api/invitados/{i.pk}/").data["datos_faltantes"]
                          for i in (self.ia, self.ib)], [["dni"], []])
        # Y la invitación pública
        from invitations.services.invitacion_service import datos_publicos
        publicos = [datos_publicos(i) for i in (self.ia, self.ib)]
        self.assertEqual([(p["campos"]["alergias"], p["respuestas_cerradas"]) for p in publicos],
                         [(True, False), (False, True)])

    def test_sin_ningun_evento(self):
        with patch.object(eventos_service, "eventos_visibles", side_effect=lambda actor: Evento.objects.none()):
            for metodo, ruta in self.DEL_EVENTO[1:]:
                res = self.pedir(metodo, ruta, self.cuerpo_con_ids())
                self.assertEqual((res.status_code, res.data["motivo"]), (404, "sin_evento"), ruta)
            res = self.pedir("get", "/api/status/")
        self.assertEqual((res.status_code, res.data["stats"]),
                         (200, {"total_invitados": 0, "envios_realizados": 0, "envios_fallidos": 0}))


class EventoEnInvitacionPublicaTests(TestCase):
    """`evento` en `GET /api/invitacion/<token>/`: solo lo que se muestra al invitado."""

    def publica(self, invitado):
        res = APIClient().get(f"/api/invitacion/{invitado.token}/")
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_datos_del_evento_de_cada_invitado(self):
        planner, anfitrion = _usuario_con_rol("organiza", "planner"), _usuario_con_rol("familia", "anfitrion")
        completo = _evento("completo", nombre_quinceanera="Lucía Ríos", fecha=date(2027, 3, 20), hora=time(20, 0),
                           lugar_nombre="Casa Blanca", lugar_direccion="Jr. Lima 123", codigo_vestimenta="Formal",
                           lugar_maps_url="https://maps.app.goo.gl/x", yape_titular="Titular Reservado",
                           yape_numero="987654321", regalo_texto="Sobre Reservado", padres="Rosa Paz", padrinos="Inés Soto",
                           nombre_completo_quinceanera="Lucía María Ríos Paz", lugar_referencia="Frente al parque",
                           lugar_referencia_maps_url="https://maps.app.goo.gl/ref",
                           planner=planner, anfitrion=anfitrion)
        minimo = _evento("minimo", nombre_quinceanera="Bea", codigo_vestimenta="")
        with override_settings(API_REQUIERE_TOKEN=False):
            uno, otro = self.publica(_invitado(completo, "Ana")), self.publica(_invitado(minimo, "Eva"))
        self.assertEqual(uno["evento"], {
            "nombre_quinceanera": "Lucía Ríos", "fecha": "2027-03-20", "hora": "20:00:00",
            "zona_horaria": "America/Lima", "lugar_nombre": "Casa Blanca", "lugar_direccion": "Jr. Lima 123",
            "lugar_maps_url": "https://maps.app.goo.gl/x", "codigo_vestimenta": "Formal",
            "nombre_completo_quinceanera": "Lucía María Ríos Paz", "padres": "Rosa Paz", "padrinos": "Inés Soto",
            "lugar_referencia": "Frente al parque", "lugar_referencia_maps_url": "https://maps.app.goo.gl/ref"})
        self.assertEqual(otro["evento"], {
            "nombre_quinceanera": "Bea", "fecha": None, "hora": None, "zona_horaria": "America/Lima",
            "lugar_nombre": None, "lugar_direccion": None, "lugar_maps_url": None, "codigo_vestimenta": None,
            "nombre_completo_quinceanera": None, "padres": None, "padrinos": None, "lugar_referencia": None,
            "lugar_referencia_maps_url": None})
        for privado in ("organiza", "familia", "Titular Reservado", "987654321", "Sobre Reservado", "regalo", "planner", "anfitrion", "Bea", "Eva"):
            self.assertNotIn(privado, str(uno))


class RegaloTests(TestCase):
    """`regalo`: solo tras verificar el código, y null si nadie lo configuró."""

    def test_cuando_hay_regalo(self):
        yape = {"yape_titular": "Rosa Paz", "yape_numero": "987654321"}
        sin_yape = {"yape_titular": None, "yape_numero": None}
        for campos, esperado in (
                ({}, None), ({"regalo_modo": "obligatorio"}, None), ({"yape_titular": "Rosa Paz"}, None), ({"regalo_texto": "  "}, None),
                ({"regalo_modo": "ninguno", "regalo_texto": "Sobres", **yape}, None),
                ({"regalo_texto": "Sobres", "yape_titular": "Rosa Paz"}, {"modo": "opcional", "texto": "Sobres", **sin_yape}),
                (yape, {"modo": "opcional", "texto": None, **yape}),
                ({"regalo_modo": "obligatorio", "regalo_texto": "Sobres", "yape_numero": "987654321"},
                 {"modo": "obligatorio", "texto": "Sobres", "yape_titular": None, "yape_numero": "987654321"})):
            self.assertEqual(invitacion_service.regalo_publico(Evento(**campos)), esperado, campos)
        self.assertIsNone(invitacion_service.regalo_publico(None))

    @override_settings(API_REQUIERE_TOKEN=False)
    def test_solo_tras_verificar(self):
        cache.clear()
        inv = _invitado(_evento("e", regalo_texto="Sobres"), "Ana")
        c, ruta = APIClient(), f"/api/invitacion/{inv.token}/"
        self.assertNotIn("regalo", c.get(ruta).data)
        with patch.object(invitacion_service, "enviar_correo_simple", return_value={"success": True}), \
                patch.object(invitacion_service.secrets, "randbelow", return_value=123456):
            self.assertNotIn("regalo", c.post(f"{ruta}otp/", {}, format="json").data)
            self.assertNotIn("regalo", c.post(f"{ruta}otp/verificar/", {"canal": "correo", "otp": "000000"}, format="json").data)
            res = c.post(f"{ruta}otp/verificar/", {"canal": "correo", "otp": "123456"}, format="json")
        esperado = {"modo": "opcional", "texto": "Sobres", "yape_titular": None, "yape_numero": None}
        self.assertEqual((res.status_code, res.data["regalo"]), (200, esperado))
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['token']}")
        self.assertEqual(c.post(f"{ruta}datos/", {"nombres": "Ana", "dni": "45678912"}, format="json").data["regalo"], esperado)


class MigracionDatosPorEventoTests(TestCase):
    """0035: lo que no tenía evento queda en el que usaba el código anterior."""

    def migrar(self):
        import_module("api.migrations.0035_datos_por_evento").a_su_evento(
            apps, type("Editor", (), {"connection": connection}))

    def test_un_evento(self):
        evento = _evento("unico")
        inv, lote = _invitado(None, "Ana"), LoteEnvio.objects.create()
        config = ConfiguracionPanel.objects.create(pk=1, dni_activo=False)
        self.migrar()
        self.migrar()  # repetirla no cambia nada
        for objeto in (inv, lote):
            objeto.refresh_from_db()
            self.assertEqual(objeto.evento, evento)
        nueva = ConfiguracionPanel.objects.get()
        self.assertEqual((nueva.pk, nueva.evento, nueva.dni_activo, nueva.actualizado_en),
                         (1, evento, False, config.actualizado_en))
        # La fila siguiente no choca con pk=1
        self.assertNotEqual(ConfiguracionPanel.objects.create(evento=_evento("otro")).pk, 1)

    def test_varios_eventos_copian_la_configuracion(self):
        sin_fecha, tarde, pronto = (_evento("s"), _evento("t", fecha=date(2027, 5, 1)),
                                    _evento("p", fecha=date(2027, 1, 1)))
        inv = _invitado(None, "Ana")
        ConfiguracionPanel.objects.create(pk=1, mensaje_obligatorio=True)
        self.migrar()
        inv.refresh_from_db()
        self.assertEqual(inv.evento, pronto)  # el orden de PostgreSQL: por fecha, sin fecha al final
        self.assertEqual(ConfiguracionPanel.objects.get(pk=1).evento, pronto)
        for evento in (sin_fecha, tarde):
            self.assertTrue(configuracion_panel(evento.pk).mensaje_obligatorio)

    def test_sin_configuracion_guardada_se_crea_con_pk_1(self):
        evento = _evento("unico")
        self.migrar()
        self.assertEqual(ConfiguracionPanel.objects.get().evento, evento)
        self.assertEqual(ConfiguracionPanel.objects.get().pk, 1)

    def test_base_vacia_y_huerfanos_sin_evento(self):
        self.migrar()
        self.assertEqual((Evento.objects.count(), ConfiguracionPanel.objects.count()), (0, 0))
        inv = _invitado(None, "Ana")
        self.migrar()
        inv.refresh_from_db()
        self.assertEqual(inv.evento.nombre_quinceanera, "Amanda Claribel")
