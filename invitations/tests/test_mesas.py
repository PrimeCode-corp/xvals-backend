"""Tests de las mesas del evento (`mesas_service`, `/api/mesas/`): cada invitado ocupa un asiento en una sola mesa."""
from io import BytesIO
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from openpyxl import load_workbook
from rest_framework.test import APIClient

from api.models import EstadoInvitado, Evento, Invitado, Mesa
from invitations.services import mesas_service
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

URL = "/api/mesas/"
URL_ASIGNAR = "/api/mesas/asignar/"
CLAVES_MESA = {"id", "numero", "nombre", "capacidad", "ocupados", "disponibles", "confirmados", "creado_en"}


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class BaseMesas(TestCase):
    def setUp(self):
        cache.clear()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        _usuario_con_rol("empresa", "administrador")
        self.c = _cliente_http("empresa")[0]
        self._telefono = 900000000

    def mesa(self, numero=1, capacidad=10, **campos) -> Mesa:
        return Mesa.objects.create(evento=self.evento, numero=numero, capacidad=capacidad, **campos)

    def invitado(self, nombres="Ana", **campos) -> Invitado:
        self._telefono += 1
        return Invitado.objects.create(**{"evento": self.evento, "nombres": nombres, "ap_paterno": "Ruiz",
                                         "telefono": f"+51{self._telefono}", **campos})

    def invitados(self, cantidad, **campos) -> list:
        return [self.invitado(f"Invitado {n}", **campos) for n in range(cantidad)]

    def asignar(self, mesa, invitados, c=None):
        return (c or self.c).post(URL_ASIGNAR, {
            "mesa": mesa.pk if isinstance(mesa, Mesa) else mesa,
            "invitado_ids": [i.pk if isinstance(i, Invitado) else i for i in invitados]}, format="json")

    def mesa_de(self, invitado):
        return Invitado.todos.get(pk=invitado.pk).mesa_id


class MesasCrudTests(BaseMesas):
    def test_lista_vacia(self):
        res = self.c.get(URL)
        self.assertEqual((res.status_code, res.data), (200, []))

    def test_crear_con_valores_por_defecto(self):
        res = self.c.post(URL, {}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(set(res.data), CLAVES_MESA)
        self.assertEqual({k: res.data[k] for k in ("numero", "nombre", "capacidad", "ocupados", "disponibles",
                                                   "confirmados")},
                         {"numero": 1, "nombre": "", "capacidad": 10, "ocupados": 0, "disponibles": 10,
                          "confirmados": 0})
        self.assertEqual(Mesa.objects.get().evento, self.evento)

    def test_crear_sin_numero_toma_el_siguiente_al_mayor(self):
        self.mesa(3)
        self.mesa(7)
        self.assertEqual(self.c.post(URL, {"nombre": "Familia"}, format="json").data["numero"], 8)

    def test_crear_con_datos(self):
        res = self.c.post(URL, {"numero": 12, "nombre": "  Amigos   del colegio ", "capacidad": 8}, format="json")
        self.assertEqual((res.status_code, res.data["numero"], res.data["nombre"], res.data["capacidad"]),
                         (201, 12, "Amigos del colegio", 8))

    def test_numero_repetido(self):
        self.mesa(4)
        res = self.c.post(URL, {"numero": 4}, format="json")
        self.assertEqual((res.status_code, res.data["errores"]["numero"]), (400, ["Ya existe la mesa 4."]))
        self.assertIn("error", res.data)
        self.assertEqual(Mesa.objects.count(), 1)

    def test_datos_invalidos(self):
        for datos, campo in (({"numero": 0}, "numero"), ({"numero": "doce"}, "numero"), ({"numero": 10000}, "numero"),
                             ({"numero": None}, "numero"), ({"numero": True}, "numero"),
                             ({"capacidad": 0}, "capacidad"), ({"capacidad": 501}, "capacidad"),
                             ({"capacidad": "muchos"}, "capacidad"), ({"capacidad": 2.5}, "capacidad"),
                             ({"nombre": "x" * 61}, "nombre")):
            res = self.c.post(URL, datos, format="json")
            self.assertEqual(res.status_code, 400, datos)
            self.assertEqual(set(res.data), {"error", "errores"}, datos)
            self.assertEqual(list(res.data["errores"]), [campo], datos)
        self.assertEqual(Mesa.objects.count(), 0)

    def test_limite_de_mesas(self):
        Mesa.objects.bulk_create(Mesa(evento=self.evento, numero=n) for n in range(1, 4))
        with patch.object(mesas_service, "MAX_MESAS", 3):
            res = self.c.post(URL, {}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "limite_mesas"))
        self.assertEqual(Mesa.objects.count(), 3)

    def test_lista_ordenada_por_numero_con_ocupacion(self):
        dos, uno = self.mesa(2, capacidad=4), self.mesa(1, nombre="Familia")
        self.asignar(dos, [self.invitado(estado=EstadoInvitado.CONFIRMADO), self.invitado(),
                           self.invitado(estado=EstadoInvitado.RECHAZADO)])
        res = self.c.get(URL)
        self.assertEqual([(m["id"], m["numero"], m["ocupados"], m["disponibles"], m["confirmados"]) for m in res.data],
                         [(uno.pk, 1, 0, 10, 0), (dos.pk, 2, 3, 1, 1)])

    def test_lista_en_una_consulta(self):
        for numero in range(1, 6):
            self.asignar(self.mesa(numero), self.invitados(3))
        self.c.get(URL)  # la primera petición carga la sesión y el perfil
        with CaptureQueriesContext(connection) as consultas:
            self.c.get(URL)
        a_mesa = [c["sql"] for c in consultas if 'FROM "mesa"' in c["sql"]]
        self.assertEqual(len(a_mesa), 1, a_mesa)
        self.assertEqual([c["sql"] for c in consultas if 'FROM "invitado"' in c["sql"]], [])

    def test_detalle_y_404(self):
        mesa = self.mesa(5)
        self.assertEqual(self.c.get(f"{URL}{mesa.pk}/").data["numero"], 5)
        for metodo in ("get", "patch", "delete"):
            res = getattr(self.c, metodo)(f"{URL}{mesa.pk + 1}/", {}, format="json")
            self.assertEqual((res.status_code, res.data["motivo"]), (404, "mesa_no_encontrada"), metodo)

    def test_editar(self):
        mesa = self.mesa(5)
        res = self.c.patch(f"{URL}{mesa.pk}/", {"numero": 6, "nombre": "Padrinos", "capacidad": 12}, format="json")
        self.assertEqual((res.status_code, res.data["numero"], res.data["nombre"], res.data["capacidad"]),
                         (200, 6, "Padrinos", 12))
        res = self.c.patch(f"{URL}{mesa.pk}/", {"nombre": ""}, format="json")  # lo que no llega se conserva
        self.assertEqual((res.data["numero"], res.data["nombre"], res.data["capacidad"]), (6, "", 12))

    def test_editar_con_el_numero_de_otra_mesa(self):
        self.mesa(1)
        mesa = self.mesa(2)
        res = self.c.patch(f"{URL}{mesa.pk}/", {"numero": 1}, format="json")
        self.assertEqual((res.status_code, res.data["errores"]["numero"]), (400, ["Ya existe la mesa 1."]))
        self.assertEqual(self.c.patch(f"{URL}{mesa.pk}/", {"numero": 2}, format="json").status_code, 200)  # el suyo

    def test_la_capacidad_no_baja_de_los_sentados(self):
        mesa = self.mesa(1, capacidad=5)
        self.asignar(mesa, self.invitados(3))
        res = self.c.patch(f"{URL}{mesa.pk}/", {"capacidad": 2}, format="json")
        self.assertEqual((res.status_code, list(res.data["errores"])), (400, ["capacidad"]))
        res = self.c.patch(f"{URL}{mesa.pk}/", {"capacidad": 3}, format="json")
        self.assertEqual((res.status_code, res.data["disponibles"]), (200, 0))

    def test_eliminar_deja_a_sus_invitados_sin_mesa(self):
        mesa, otra = self.mesa(1), self.mesa(2)
        sentados, vecino = self.invitados(2), self.invitado()
        self.asignar(mesa, sentados)
        self.asignar(otra, [vecino])
        res = self.c.delete(f"{URL}{mesa.pk}/")
        self.assertEqual((res.status_code, res.data), (200, {"liberados": 2}))
        self.assertFalse(Mesa.objects.filter(pk=mesa.pk).exists())
        self.assertEqual([self.mesa_de(i) for i in sentados], [None, None])
        self.assertEqual(Invitado.objects.count(), 3)  # no se borra a nadie
        self.assertEqual(self.mesa_de(vecino), otra.pk)


class AsignarMesaTests(BaseMesas):
    def test_asignar(self):
        mesa, invitados = self.mesa(1), self.invitados(3)
        res = self.asignar(mesa, invitados)
        self.assertEqual((res.status_code, res.data),
                         (200, {"mesa": mesa.pk, "asignados": 3, "movidos": 0, "sin_cambio": 0}))
        self.assertEqual({self.mesa_de(i) for i in invitados}, {mesa.pk})

    def test_un_invitado_solo_esta_en_una_mesa(self):
        uno, dos, ana = self.mesa(1), self.mesa(2), self.invitado()
        self.asignar(uno, [ana])
        res = self.asignar(dos, [ana])
        self.assertEqual(res.data, {"mesa": dos.pk, "asignados": 1, "movidos": 1, "sin_cambio": 0})
        self.assertEqual(self.mesa_de(ana), dos.pk)
        ocupados = {m["numero"]: m["ocupados"] for m in self.c.get(URL).data}
        self.assertEqual(ocupados, {1: 0, 2: 1})

    def test_los_pases_extra_no_ocupan_asiento(self):
        mesa = self.mesa(1, capacidad=2)
        res = self.asignar(mesa, [self.invitado(pases_asignados=5), self.invitado(pases_asignados=19)])
        self.assertEqual(res.status_code, 200, res.data)
        datos = self.c.get(f"{URL}{mesa.pk}/").data
        self.assertEqual((datos["ocupados"], datos["disponibles"]), (2, 0))

    def test_mesa_llena_no_sienta_a_ninguno(self):
        mesa = self.mesa(4, capacidad=3)
        self.asignar(mesa, self.invitados(2))
        nuevos = self.invitados(2)
        res = self.asignar(mesa, nuevos)
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual({k: res.data[k] for k in ("motivo", "capacidad", "ocupados", "disponibles")},
                         {"motivo": "mesa_llena", "capacidad": 3, "ocupados": 2, "disponibles": 1})
        self.assertIn("mesa 4", res.data["error"])
        self.assertEqual([self.mesa_de(i) for i in nuevos], [None, None])
        self.assertEqual(self.asignar(mesa, nuevos[:1]).status_code, 200)  # uno sí cabe
        res = self.asignar(mesa, nuevos[1:])
        self.assertEqual((res.status_code, res.data["disponibles"]), (409, 0))

    def test_los_que_ya_estan_en_la_mesa_no_cuentan_dos_veces(self):
        mesa, sentados = self.mesa(1, capacidad=2), self.invitados(2)
        self.asignar(mesa, sentados)
        res = self.asignar(mesa, sentados)
        self.assertEqual(res.data, {"mesa": mesa.pk, "asignados": 0, "movidos": 0, "sin_cambio": 2})

    def test_ids_repetidos_ocupan_un_asiento(self):
        mesa, ana = self.mesa(1, capacidad=1), self.invitado()
        res = self.asignar(mesa, [ana, ana, ana])
        self.assertEqual((res.status_code, res.data["asignados"]), (200, 1))

    def test_quitar_la_mesa(self):
        mesa, sentados, libre = self.mesa(1), self.invitados(2), self.invitado()
        self.asignar(mesa, sentados)
        res = self.asignar(None, [*sentados, libre])
        self.assertEqual(res.data, {"mesa": None, "asignados": 2, "movidos": 0, "sin_cambio": 1})
        self.assertEqual([self.mesa_de(i) for i in sentados], [None, None])
        self.assertEqual(self.c.get(f"{URL}{mesa.pk}/").data["ocupados"], 0)

    def test_se_sienta_a_quien_aun_no_confirma_y_confirmados_los_distingue(self):
        mesa = self.mesa(1)
        res = self.asignar(mesa, [self.invitado(estado=EstadoInvitado.PENDIENTE),
                                  self.invitado(estado=EstadoInvitado.CONFIRMADO),
                                  self.invitado(estado=EstadoInvitado.CANCELADO, activa=False)])
        self.assertEqual(res.status_code, 200, res.data)
        datos = self.c.get(f"{URL}{mesa.pk}/").data
        self.assertEqual((datos["ocupados"], datos["confirmados"]), (3, 1))

    def test_pedido_invalido(self):
        mesa, ana = self.mesa(1), self.invitado()
        for datos, campo in (({"mesa": mesa.pk}, "invitado_ids"), ({"mesa": mesa.pk, "invitado_ids": []}, "invitado_ids"),
                             ({"mesa": mesa.pk, "invitado_ids": "1,2"}, "invitado_ids"),
                             ({"mesa": mesa.pk, "invitado_ids": [str(ana.pk)]}, "invitado_ids"),
                             ({"mesa": mesa.pk, "invitado_ids": [True]}, "invitado_ids"),
                             ({"invitado_ids": [ana.pk]}, "mesa"), ({"mesa": "1", "invitado_ids": [ana.pk]}, "mesa"),
                             ({"mesa": True, "invitado_ids": [ana.pk]}, "mesa")):
            res = self.c.post(URL_ASIGNAR, datos, format="json")
            self.assertEqual((res.status_code, list(res.data["errores"])), (400, [campo]), datos)
            self.assertIn("error", res.data)
        self.assertIsNone(self.mesa_de(ana))

    def test_mesa_que_no_existe(self):
        res = self.asignar(999, [self.invitado()])
        self.assertEqual((res.status_code, res.data["motivo"]), (404, "mesa_no_encontrada"))

    def test_invitado_que_no_existe_o_eliminado_no_sienta_a_nadie(self):
        mesa, ana, eliminado = self.mesa(1), self.invitado(), self.invitado()
        eliminado.eliminar()
        for ids in ([ana, 99999], [ana, eliminado]):
            res = self.asignar(mesa, ids)
            self.assertEqual((res.status_code, res.data["motivo"], list(res.data["errores"])),
                             (400, "invitados_no_encontrados", ["invitado_ids"]))
        self.assertIsNone(self.mesa_de(ana))

    def test_eliminar_al_invitado_libera_su_asiento(self):
        mesa = self.mesa(1, capacidad=2)
        ana, luis = self.invitado(), self.invitado()
        self.asignar(mesa, [ana, luis])
        self.assertEqual(self.c.delete(f"/api/invitados/{ana.pk}/").status_code, 204)
        self.assertEqual(self.c.post("/api/invitados/eliminar/", {"ids": [luis.pk]}, format="json").status_code, 200)
        self.assertEqual([self.mesa_de(ana), self.mesa_de(luis)], [None, None])
        datos = self.c.get(f"{URL}{mesa.pk}/").data
        self.assertEqual((datos["ocupados"], datos["disponibles"]), (0, 2))

    def test_cancelar_conserva_el_asiento(self):
        mesa, ana = self.mesa(1), self.invitado(estado=EstadoInvitado.CONFIRMADO)
        self.asignar(mesa, [ana])
        self.assertEqual(self.c.post(f"/api/invitados/{ana.pk}/cancelar/", {}, format="json").status_code, 200)
        self.assertEqual(self.mesa_de(ana), mesa.pk)
        datos = self.c.get(f"{URL}{mesa.pk}/").data
        self.assertEqual((datos["ocupados"], datos["confirmados"]), (1, 0))


class MesaEnInvitadosTests(BaseMesas):
    """La mesa de cada invitado en `/api/invitados/` y en la exportación."""

    def test_lista_y_detalle_de_invitados_traen_la_mesa(self):
        mesa, ana, luis = self.mesa(7, nombre="Familia"), self.invitado("Ana"), self.invitado("Luis")
        self.asignar(mesa, [ana])
        por_id = {i["id"]: i["mesa"] for i in self.c.get("/api/invitados/").data}
        self.assertEqual(por_id, {ana.pk: {"id": mesa.pk, "numero": 7, "nombre": "Familia"}, luis.pk: None})
        self.assertEqual(self.c.get(f"/api/invitados/{ana.pk}/").data["mesa"]["numero"], 7)
        self.assertIsNone(self.c.get(f"/api/invitados/{luis.pk}/").data["mesa"])

    def test_la_lista_de_invitados_no_consulta_la_mesa_por_fila(self):
        mesa = self.mesa(1)
        self.asignar(mesa, self.invitados(4))
        self.c.get("/api/invitados/")
        with CaptureQueriesContext(connection) as consultas:
            self.c.get("/api/invitados/")
        self.assertEqual([c["sql"] for c in consultas if c["sql"].startswith('SELECT "mesa"')], [])

    def test_editar_al_invitado_no_cambia_su_mesa(self):
        mesa, otra, ana = self.mesa(1), self.mesa(2), self.invitado()
        self.asignar(mesa, [ana])
        for valor in (otra.pk, None, {"id": otra.pk}):
            res = self.c.patch(f"/api/invitados/{ana.pk}/", {"mesa": valor, "notas_internas": "x"}, format="json")
            self.assertEqual((res.status_code, res.data["mesa"]["id"]), (200, mesa.pk), valor)
        self.assertEqual(self.mesa_de(ana), mesa.pk)

    def test_exportacion_con_la_columna_mesa(self):
        _usuario_con_rol("prime", "superadmin")
        prime = _cliente_http("prime")[0]
        mesa = self.mesa(9)
        self.asignar(mesa, [self.invitado("Ana")])
        self.invitado("Luis")
        columnas = {c["clave"]: c for c in prime.get("/api/invitados/exportar/columnas/").data["columnas"]}
        self.assertEqual(columnas["mesa"], {"clave": "mesa", "etiqueta": "Mesa", "titulo": "MESA",
                                            "grupo": "Datos del participante", "preseleccionada": True})
        res = prime.get("/api/invitados/exportar/?columnas=nombres,mesa")
        self.assertEqual(res.status_code, 200)
        filas = list(load_workbook(BytesIO(res.content)).active.iter_rows(values_only=True))
        self.assertEqual(filas[0], ("NOMBRE", "MESA"))
        self.assertEqual(sorted(filas[1:], key=lambda f: f[0]), [("Ana", 9), ("Luis", None)])
        # Es informativa: el administrador no la exporta
        self.assertNotIn("mesa", [c["clave"] for c in self.c.get("/api/invitados/exportar/columnas/").data["columnas"]])
        self.assertEqual(self.c.get("/api/invitados/exportar/?columnas=nombres,mesa").status_code, 400)


class MesasPorRolTests(BaseMesas):
    def test_por_rol(self):
        _usuario_con_rol("prime", "superadmin")
        _usuario_con_rol("lucia", "cliente")

        def cliente_api(acceso):
            _, auth, secret = auth_service.crear_cliente(f"front-{acceso}", acceso)
            c = APIClient()
            bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
            return c

        numero = 100
        for nombre, c, lee, escribe in (
            ("superadmin", _cliente_http("prime")[0], 200, True), ("administrador", self.c, 200, True),
            ("cliente", _cliente_http("lucia")[0], 200, False), ("api panel", cliente_api("panel"), 200, True),
            ("api invitacion", cliente_api("invitacion"), 403, False), ("sin bearer", APIClient(), 401, False),
        ):
            numero += 1
            mesa, ana = self.mesa(numero), self.invitado()
            negado = 401 if lee == 401 else 403
            self.assertEqual(c.get(URL).status_code, lee, nombre)
            self.assertEqual(c.get(f"{URL}{mesa.pk}/").status_code, lee, nombre)
            self.assertEqual(c.post(URL, {"numero": numero + 500}, format="json").status_code,
                             201 if escribe else negado, nombre)
            self.assertEqual(c.patch(f"{URL}{mesa.pk}/", {"capacidad": 4}, format="json").status_code,
                             200 if escribe else negado, nombre)
            self.assertEqual(self.asignar(mesa, [ana], c).status_code, 200 if escribe else negado, nombre)
            self.assertEqual(self.mesa_de(ana), mesa.pk if escribe else None, nombre)
            self.assertEqual(c.delete(f"{URL}{mesa.pk}/").status_code, 200 if escribe else negado, nombre)
            self.assertEqual(Mesa.objects.filter(pk=mesa.pk).exists(), not escribe, nombre)
