"""Tests de los acompañantes desde el panel (`acompanantes_service`, `PUT /api/invitados/<id>/acompanantes/`)."""
from datetime import date, timedelta

from django.utils import timezone
from rest_framework.test import APIClient

from api.models import EstadoInvitado, Evento, Invitado, Pase, Rol, configuracion_panel
from invitations.services.exportacion_service import _acompanantes
from invitations.tests.test_asistencia import BaseAsistencia
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

DATOS = ("nombre_completo", "nombres", "apellidos", "dni", "fecha_nacimiento", "edad")


class BaseAcompanantes(BaseAsistencia):
    def setUp(self):
        super().setUp()
        self.ana = self.invitado(extras=3)

    def pase(self, numero, nombre="", invitado=None, **campos) -> Pase:
        """Como los dejaba el panel anterior: solo `nombre_completo`."""
        return Pase.objects.create(invitado=invitado or self.ana, numero=numero, nombre_completo=nombre, **campos)

    def put(self, lista, invitado=None, c=None):
        return (c or self.c).put(f"/api/invitados/{(invitado or self.ana).pk}/acompanantes/", {"acompanantes": lista},
                                 format="json")

    def guardar(self, lista, **k) -> list:
        """Los acompañantes que devuelve el invitado."""
        res = self.put(lista, **k)
        self.assertEqual(res.status_code, 200, res.data)
        return [p for p in res.data["pases"] if not p["es_titular"]]

    def rechazo(self, lista, status, motivo=None, **k):
        """La petición se rechaza y no cambia nada."""
        antes = list(Pase.objects.order_by("pk").values())
        res = self.put(lista, **k)
        self.assertEqual((res.status_code, res.data.get("motivo")), (status, motivo), res.data)
        self.assertEqual(list(Pase.objects.order_by("pk").values()), antes)
        return res.data


class GuardarAcompanantesTests(BaseAcompanantes):
    def test_crea_con_todos_los_datos_y_sin_ninguno(self):
        nacimiento = date.today().replace(day=1, month=1, year=date.today().year - 30)
        rosa, solo_apellido, vacio = self.guardar([
            {"nombres": " Rosa  Elena ", "apellidos": "De la Cruz", "dni": "12345678",
             "fecha_nacimiento": nacimiento.isoformat()},
            {"apellidos": "Paz"}, {}])
        self.assertEqual([rosa[c] for c in DATOS],
                         ["Rosa Elena De la Cruz", "Rosa Elena", "De la Cruz", "12345678", nacimiento.isoformat(), 30])
        self.assertEqual([solo_apellido[c] for c in DATOS], ["Paz", "", "Paz", "", None, None])
        self.assertEqual([vacio[c] for c in DATOS], ["", "", "", "", None, None])
        self.assertEqual([p["numero"] for p in (rosa, solo_apellido, vacio)], [2, 3, 4])
        self.assertEqual(_acompanantes(self.ana), "Rosa Elena De la Cruz, Paz")

    def test_no_toca_al_invitado_ni_su_titular(self):
        antes = Invitado.objects.filter(pk=self.ana.pk).values().get()
        titular = Pase.objects.filter(invitado=self.ana, numero=1).values().get()
        self.guardar([{"nombres": "Rosa"}])
        self.assertEqual(Invitado.objects.filter(pk=self.ana.pk).values().get(), antes)
        self.assertEqual(Pase.objects.filter(invitado=self.ana, numero=1).values().get(), titular)
        pases = self.c.get(f"/api/invitados/{self.ana.pk}/").data["pases"]
        self.assertEqual((pases[0]["nombres"], pases[0]["apellidos"]), (None, None))

    def test_quita_al_primero_sin_mover_a_los_demas(self):
        a, b, c = self.guardar([{"nombres": n} for n in ("A", "B", "C")])
        Pase.objects.filter(pk=b["id"]).update(ingreso_en=timezone.now())
        quedan = self.guardar([{"id": c["id"], "nombres": "Ce"}, {"id": b["id"]}])
        self.assertEqual([(p["id"], p["numero"], p["nombres"], p["ingreso_en"] is not None) for p in quedan],
                         [(b["id"], 3, "B", True), (c["id"], 4, "Ce", False)])
        nuevo = next(p for p in self.guardar([{"id": b["id"]}, {"id": c["id"]}, {"nombres": "D"}]) if p["nombres"] == "D")
        self.assertEqual(nuevo["numero"], 2)
        self.assertNotIn(nuevo["id"], (a["id"], b["id"], c["id"]))

    def test_lo_ausente_no_cambia_y_lo_vacio_se_borra(self):
        rosa = self.guardar([{"nombres": "Rosa", "apellidos": "Paz", "dni": "12345678",
                              "fecha_nacimiento": "1990-05-01"}])[0]
        self.assertEqual(self.guardar([{"id": rosa["id"]}]), [rosa])
        self.assertEqual(self.guardar([rosa]), [rosa])  # tal como salió, con las claves de solo lectura
        editada = self.guardar([{"id": rosa["id"], "nombres": "Rosita"}])[0]
        self.assertEqual((editada["nombre_completo"], editada["dni"]), ("Rosita Paz", "12345678"))
        for vacio in ("", None):
            Pase.objects.filter(pk=rosa["id"]).update(dni="12345678", fecha_nacimiento="1990-05-01", edad=36)
            limpia = self.guardar([{"id": rosa["id"], "nombres": "", "apellidos": "", "dni": vacio,
                                    "fecha_nacimiento": vacio}])[0]
            self.assertEqual([limpia[c] for c in DATOS], ["", "", "", "", None, None])
        self.assertEqual(self.guardar([]), [])

    def test_antiguo_sin_separar(self):
        viejo = self.pase(2, "Rosa  Elena Paz", edad=40)  # con doble espacio y edad sin fecha: se conservan
        salida = self.c.get(f"/api/invitados/{self.ana.pk}/").data["pases"][1]
        self.assertEqual([salida[c] for c in DATOS], ["Rosa  Elena Paz", None, None, "", None, 40])
        self.assertEqual(self.guardar([salida]), [salida])
        for campo, otro in (("nombres", "apellidos"), ("apellidos", "nombres")):
            errores = self.rechazo([{"id": viejo.pk, campo: "Rosa"}], 400)["errores"]["acompanantes"]
            self.assertEqual(list(errores[0]), [otro])
        separado = self.guardar([{"id": viejo.pk, "nombres": "Rosa Elena", "apellidos": "Paz"}])[0]
        self.assertEqual([separado[c] for c in DATOS], ["Rosa  Elena Paz", "Rosa Elena", "Paz", "", None, 40])

    def test_nombre_cambiado_por_el_codigo_anterior_vuelve_a_salir_sin_separar(self):
        rosa = self.guardar([{"nombres": "Rosa", "apellidos": "Paz"}])[0]
        Pase.objects.filter(pk=rosa["id"]).update(nombre_completo="Eva Vega")
        salida = self.c.get(f"/api/invitados/{self.ana.pk}/").data["pases"][1]
        self.assertEqual((salida["nombre_completo"], salida["nombres"], salida["apellidos"]), ("Eva Vega", None, None))

    def test_apellido_que_coincide_con_el_final_del_nombre(self):
        for nombres, apellidos in (("Ana Paz", "Paz"), ("Lapaz", "Paz"), ("Lapaz", ""), ("", "Paz Paz")):
            p = self.guardar([{"nombres": nombres, "apellidos": apellidos}])[0]
            self.assertEqual((p["nombres"], p["apellidos"]), (nombres, apellidos))


class RechazosTests(BaseAcompanantes):
    def test_errores_por_fila_y_campo(self):
        manana = (timezone.localdate() + timedelta(days=2)).isoformat()
        errores = self.rechazo([
            {"nombres": "Bien"}, {"dni": "1234567"}, {"dni": "1234567a", "fecha_nacimiento": manana},
            {"fecha_nacimiento": "31/12/1990"}, "texto", {"nombres": "a" * 100, "apellidos": "b" * 60}], 400,
            invitado=self.invitado(extras=9))["errores"]["acompanantes"]
        self.assertEqual([sorted(e) for e in errores[:4]], [[], ["dni"], ["dni", "fecha_nacimiento"], ["fecha_nacimiento"]])
        self.assertEqual(errores[1]["dni"], ["El DNI debe tener 8 dígitos."])
        self.assertTrue(errores[4])
        errores = self.rechazo([{}, {"nombres": "a" * 100, "apellidos": "b" * 60}], 400)["errores"]["acompanantes"]
        self.assertEqual([sorted(e) for e in errores], [[], ["nombres"]])

    def test_no_es_una_lista(self):
        for cuerpo in ({}, {"acompanantes": None}, {"acompanantes": {}}, []):
            res = self.c.put(f"/api/invitados/{self.ana.pk}/acompanantes/", cuerpo, format="json")
            self.assertEqual((res.status_code, set(res.data)), (400, {"error"}), cuerpo)

    def test_dni_repetido_se_acepta(self):
        self.assertEqual([p["dni"] for p in self.guardar([{"dni": "12345678"}, {"dni": "12345678"}])], ["12345678"] * 2)

    def test_id_repetido_ajeno_o_del_titular(self):
        rosa, ajeno = self.pase(2, "Rosa"), self.pase(2, "Otro", invitado=self.invitado(extras=1))
        self.assertEqual(self.rechazo([{"id": rosa.pk}, {"id": rosa.pk}], 400)["errores"]["acompanantes"][0], {})
        for pk in (ajeno.pk, self.ana.pases.get(numero=1).pk, 999999):
            self.rechazo([{"id": rosa.pk}, {"id": pk, "nombres": "X"}], 409, "acompanante_no_encontrado")

    def test_cancelado(self):
        Invitado.objects.filter(pk=self.ana.pk).update(estado=EstadoInvitado.CANCELADO)
        self.rechazo([{"nombres": "Rosa"}], 409, "cancelado")

    def test_a_quien_ingreso_se_le_corrige_pero_no_se_le_quita(self):
        self.pase(2, "Rosa Paz")
        dentro = self.pase(3, "Luis Vega", ingreso_en=timezone.now())
        self.rechazo([], 409, "ingreso_registrado")
        p, = self.guardar([{"id": dentro.pk, "nombres": "Luisa", "apellidos": "Vega"}])
        self.assertEqual((p["nombre_completo"], p["ingreso_en"] is not None), ("Luisa Vega", True))

    def test_tope_por_pases_extra_en_cualquier_estado(self):
        for estado in (EstadoInvitado.PENDIENTE, EstadoInvitado.RECHAZADO, EstadoInvitado.CONFIRMADO):
            inv = self.invitado(extras=1, estado=estado)
            self.assertEqual(self.rechazo([{}, {}], 409, "excede_pases", invitado=inv)["pases_asignados"], 1)
            self.assertEqual(self.guardar([{"nombres": "Rosa"}], invitado=inv)[0]["numero"], 2)
            inv.refresh_from_db()
            self.assertEqual((inv.estado, inv.pases_asignados, inv.pases_confirmados), (estado, 1, 0))
        self.rechazo([{}], 409, "excede_pases", invitado=self.invitado(extras=0))

    def test_bajar_los_pases_no_borra_y_los_sobrantes_se_editan(self):
        filas = self.guardar([{"nombres": n} for n in ("A", "B", "C")])
        res = self.c.patch(f"/api/invitados/{self.ana.pk}/", {"pases_asignados": 1}, format="json")
        self.assertEqual((res.status_code, len(res.data["pases"])), (200, 4))
        ids = [{"id": p["id"]} for p in filas]
        self.assertEqual(len(self.guardar(ids)), 3)
        self.rechazo(ids[:1] + [{"nombres": "D"}], 409, "excede_pases")
        self.assertEqual(len(self.guardar(ids[:2])), 2)

    def test_dni_inactivo_se_ignora_y_se_conserva(self):
        rosa = self.pase(2, "Rosa", dni="12345678")
        config = configuracion_panel(self.evento.pk)
        config.dni_activo = False
        config.save()
        p, _ = self.guardar([{"id": rosa.pk, "dni": "mal"}, {"nombres": "Luis", "dni": "87654321"}])
        self.assertIsNone(p["dni"])
        self.assertEqual(list(Pase.objects.filter(numero__gt=1).order_by("numero").values_list("dni", flat=True)),
                         ["12345678", ""])


class PuertaTests(BaseAcompanantes):
    def test_nombrar_el_pase_que_creo_la_puerta(self):
        self.ingreso(self.ana, extras=2)
        filas = [p for p in self.c.get(f"/api/invitados/{self.ana.pk}/").data["pases"] if not p["es_titular"]]
        self.assertEqual([(p["nombres"], p["apellidos"]) for p in filas], [("", "")] * 2)
        self.guardar([{"id": filas[0]["id"], "nombres": "Rosa"}, {"id": filas[1]["id"]}])
        self.ingreso(self.ana, ingreso=False)
        # El que ya tiene nombre se conserva sin ingreso; el que sigue en blanco lo quita la puerta, como siempre
        self.assertEqual(self.pases(self.ana), [(1, False), (2, False)])


class AcompanantesPorRolTests(BaseAcompanantes):
    def test_por_rol(self):
        def cliente(nombre, rol):
            return _usuario_con_rol(nombre, rol), _cliente_http(nombre)[0]

        def cliente_api(acceso):
            _, auth, secret = auth_service.crear_cliente(f"front-{acceso}", acceso)
            c = APIClient()
            bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
            return c

        planner, c_planner = cliente("pla", Rol.PLANNER)
        anfitrion, c_anfitrion = cliente("anf", Rol.ANFITRION)
        otro = cliente("otro", Rol.PLANNER)[1]
        Evento.objects.filter(pk=self.evento.pk).update(planner=planner, anfitrion=anfitrion)
        for nombre, c, status in (
            ("superadmin", cliente("prime", Rol.SUPERADMIN)[1], 200), ("administrador", self.c, 200),
            ("planner", c_planner, 200), ("anfitrion con planner", c_anfitrion, 200), ("planner ajeno", otro, 404),
            ("cliente", cliente("lucia", Rol.CLIENTE)[1], 403), ("api panel", cliente_api("panel"), 200),
            ("api invitacion", cliente_api("invitacion"), 403), ("sin bearer", APIClient(), 401),
        ):
            with self.subTest(nombre):
                self.assertEqual(self.put([{"nombres": "Rosa"}], c=c).status_code, status)
        permisos = c_anfitrion.get(f"/api/eventos/{self.evento.pk}/").data["permisos"]
        self.assertTrue(permisos["gestionar_invitados"])
        Evento.objects.filter(pk=self.evento.pk).update(planner=None)
        self.assertEqual(self.put([], c=c_anfitrion).status_code, 200)
