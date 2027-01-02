"""Tests de `manage.py anonimizar_invitados` (`anonimizacion_service`)."""
from datetime import date, datetime, timedelta, timezone as tz
from io import StringIO
from unittest.mock import patch

from django.core import serializers as volcado, signing
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from api.models import (
    CodigoVerificacion, Envio, Evento, InvitacionManual, Invitado, MensajeChat, Mesa, Pase, RespuestaInvitado, Tutor,
)
from invitations.services import anonimizacion_service as servicio, invitacion_service
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import BaseRoles

# Todo lo que no puede quedar en ninguna tabla. Los correos y nombres de los usuarios del panel no están aquí
PERSONALES = ("Zoraida", "Quispe", "Mamani", "zoraida@correo.com", "987111222", "70112233", "1990-05-04", "Maníes",
              "Felicidades prima", "Vecina del 302", "Tutora Zeta", "40112233", "Hijo Zeta", "60112233", "2015-03-02",
              "200.1.2.3", "Navegador Zeta", "buzón lleno", "Hola soy Zoraida", "chat caído")


def _todo():
    """Cada fila de las tablas de invitados, quinceaños y usuarios, tal como está."""
    from django.contrib.auth.models import User
    from api.models import PerfilSeguridad
    return {m.__name__: volcado.serialize("json", m._base_manager.order_by("pk")) for m in (
        User, PerfilSeguridad, Evento, Mesa, Invitado, Tutor, Pase, RespuestaInvitado, Envio, MensajeChat,
        InvitacionManual, CodigoVerificacion)}


class BaseAnonimizacion(BaseRoles):
    def setUp(self):
        super().setUp()
        hoy = timezone.localdate()
        self.pasado = _evento("pasado", planner=self.planner, anfitrion=self.anfitrion, fecha=hoy - timedelta(days=40))
        self.zoe = self.completo(self.pasado)

    def completo(self, evento, **campos):
        """Un confirmado con un dato personal en cada sitio donde puede haberlo."""
        mesa = Mesa.objects.create(evento=evento, numero=1)
        i = Invitado.objects.create(evento=evento, **{
            "nombres": "Zoraida", "ap_paterno": "Quispe", "ap_materno": "Mamani", "correo": "zoraida@correo.com",
            "telefono": "+51987111222", "documento": "70112233", "fecha_nacimiento": date(1990, 5, 4), "edad": 12,
            "restricciones_alimentarias": "Maníes", "mensaje_para_quinceanera": "Felicidades prima",
            "notas_internas": "Vecina del 302", "estado": "confirmado", "pases_asignados": 2, "pases_confirmados": 1,
            "mesa": mesa, **campos})
        respuestas = [RespuestaInvitado.objects.create(
            invitado=i, asistencia="si", edad=12, alergias="Maníes", mensaje="Felicidades prima", consentimiento="tutor",
            tutor_parentesco="Madre", tutor_nombre="Tutora Zeta", tutor_dni="40112233", verificado_por=por,
            registrado_por=usuario, ip=ip, user_agent=ua) for por, usuario, ip, ua in (
                ("panel", self.admin, "10.0.0.9", "Navegador del equipo"), ("correo", None, "200.1.2.3", "Navegador Zeta"))]
        Invitado.todos.filter(pk=i.pk).update(respuesta_vigente=respuestas[1])
        Tutor.objects.create(invitado=i, consentimiento=True, consentimiento_en=timezone.now(), dni="40112233",
                             nombre="Tutora Zeta", parentesco="Madre")
        ahora = timezone.now()
        Pase.objects.create(invitado=i, numero=1, es_titular=True, nombre_completo="Zoraida Quispe", ingreso_en=ahora)
        Pase.objects.create(invitado=i, numero=2, nombre_completo="Hijo Zeta", apellidos="Zeta", dni="60112233",
                            fecha_nacimiento=date(2015, 3, 2), edad=11, ingreso_en=ahora)
        Pase.objects.create(invitado=i, numero=3, ingreso_en=ahora)  # creado en la puerta, sin datos
        Envio.objects.create(invitado=i, canal="correo", destino="zoraida@correo.com", estado="enviado")
        Envio.objects.create(invitado=i, canal="correo", destino="zoraida@correo.com", estado="fallido",
                             error_codigo="550", error_detalle="zoraida@correo.com: buzón lleno")
        MensajeChat.objects.create(invitado=i, remitente="invitado", texto="Hola soy Zoraida", error_detalle="chat caído")
        InvitacionManual.objects.create(invitado=i, registrada_por=self.planner)
        CodigoVerificacion.objects.create(invitado=i, canal="correo", hash="h", expira=ahora + timedelta(minutes=5))
        i.refresh_from_db()
        return i

    def correr(self, *args):
        salida = StringIO()
        call_command("anonimizar_invitados", *args, stdout=salida)
        for dato in PERSONALES + ("Pasado",):  # tampoco el nombre de la quinceañera
            self.assertNotIn(dato, salida.getvalue())
        return salida.getvalue()


class AnonimizacionTests(BaseAnonimizacion):
    def test_la_simulacion_no_escribe(self):
        _invitado(self.pasado, "Beto").eliminar()
        antes = _todo()
        salida = self.correr()
        self.assertEqual(_todo(), antes)
        self.assertIn(f"quinceaños {self.pasado.pk} del {self.pasado.fecha:%d/%m/%Y}: 2 invitados, 1 de ellos eliminados", salida)
        self.assertIn("SIMULACIÓN, no se guardó nada: 2 invitados", salida)
        self.assertIn(f"No se toca: quinceaños {self.ajeno.pk} sin fecha", salida)

    def test_quita_todo_lo_personal_y_conserva_lo_demas(self):
        antes = Invitado.todos.get(pk=self.zoe.pk)
        with self.assertLogs("invitations.services.anonimizacion_service", "INFO") as log:
            self.correr("--aplicar")
        self.assertEqual(len(log.output), 1)
        self.assertRegex(log.output[0], rf"Evento {self.pasado.pk}: 1 invitados anonimizados por .+ \(comando\)")
        quedo = "".join(_todo().values())
        for dato in PERSONALES:
            self.assertNotIn(dato, quedo)
        i = Invitado.todos.get(pk=self.zoe.pk)
        self.assertEqual({c: getattr(i, c) for c in servicio.DATOS_INVITADO}, servicio.DATOS_INVITADO)
        self.assertIsNotNone(i.anonimizado_en)
        for campo in ("estado", "pases_asignados", "pases_confirmados", "edad", "mesa_id", "respuesta_vigente_id", "activa",
                      "tipo_doc", "origen", "registro_activo", "creado_en"):
            self.assertEqual(getattr(i, campo), getattr(antes, campo), campo)
        self.assertEqual((i.tutor.consentimiento, i.tutor.consentimiento_en is None), (True, False))
        self.assertEqual([(p.numero, p.nombre_completo, p.edad, bool(p.ingreso_en)) for p in i.pases.order_by("numero")],
                         [(1, "Invitado anonimizado", None, True), (2, "Acompañante anonimizado", 11, True), (3, "", None, True)])
        self.assertEqual([(r.asistencia, r.edad, r.consentimiento) for r in i.respuestas.all()], [("si", 12, "tutor")] * 2)
        # La inscripción manual conserva la IP: es la del usuario del panel
        self.assertEqual(i.respuestas.get(verificado_por="panel").ip, "10.0.0.9")
        self.assertEqual(sorted(i.envios.values_list("estado", "error_codigo", "destino")), [("enviado", "", ""), ("fallido", "550", "")])

    def test_no_toca_usuarios_ni_quinceanos_ni_a_los_demas_invitados(self):
        otro = _evento("reciente", fecha=timezone.localdate() - timedelta(days=5))
        self.completo(otro)
        ajenas = lambda: {  # noqa: E731
            m.__name__: volcado.serialize("json", m._base_manager.filter(**{ruta: otro.pk}).order_by("pk"))
            for m, ruta in ((Invitado, "evento"), (Tutor, "invitado__evento"), (Pase, "invitado__evento"),
                            (RespuestaInvitado, "invitado__evento"), (Envio, "invitado__evento"),
                            (MensajeChat, "invitado__evento"), (CodigoVerificacion, "invitado__evento"))}
        antes, antes_ajenas = _todo(), ajenas()
        self.correr("--aplicar")
        despues = _todo()
        for tabla in ("User", "PerfilSeguridad", "Evento", "Mesa", "InvitacionManual"):
            self.assertEqual(despues[tabla], antes[tabla], tabla)
        self.assertEqual(ajenas(), antes_ajenas)

    def test_los_conteos_y_los_tipos_del_panel_no_cambian(self):
        q = f"?evento={self.pasado.pk}"
        _invitado(self.pasado, "Beto", estado="rechazado", telefono="+51987654321")

        def numeros():
            # El detalle por invitado de estas rutas lleva su nombre: aquí solo importan los conteos
            asistencia = self.c_admin.get(f"/api/asistencia/{q}").data["resumen"]
            mesas = [{k: v for k, v in m.items() if isinstance(v, int)} for m in self.c_admin.get(f"/api/mesas/{q}").json()]
            return (self.c_admin.get(f"/api/status/{q}").data["stats"], asistencia, mesas,
                    self.c_admin.get(f"/api/configuracion/{q}").data["faltantes"])

        def tipos(dato):
            if isinstance(dato, dict):
                return {k: tipos(v) for k, v in dato.items()}
            return [tipos(v) for v in dato] if isinstance(dato, list) else type(dato).__name__
        ruta = f"/api/invitados/{self.zoe.pk}/{q}"
        antes, detalle = numeros(), self.c_admin.get(ruta).json()
        self.assertEqual(antes[0]["envios_realizados"], 1)
        self.correr("--aplicar")
        self.assertEqual(numeros(), antes)
        despues = self.c_admin.get(ruta).json()
        fecha = {"fecha_nacimiento": "NoneType"}  # ya podía ser null
        esperado = {**tipos(detalle), **fecha}
        esperado["pases"][1].update(fecha)
        self.assertEqual(tipos(despues), esperado)
        self.assertEqual((despues["nombre_completo"], despues["correo"], despues["telefono"], despues["documento"]),
                         ("Invitado anonimizado", "", "", ""))
        # Un confirmado sin documento no sale con el aviso "Faltan datos"
        self.assertEqual((despues["datos_faltantes"], despues["invitacion_bloqueada"], despues["contacto_faltante"]), ([], False, []))
        self.assertEqual(self.c_admin.get(f"/api/invitados/{q}&incompletos=1").json(), [])
        self.assertEqual(self.c_admin.get(f"/api/invitados/{self.zoe.pk}/respuestas/{q}").status_code, 200)
        self.assertEqual(self.c_admin.get(f"/api/invitados/exportar/{q}").status_code, 200)

    def test_su_enlace_no_abre_y_no_quedan_codigos_ni_permisos(self):
        # `vence` posterior: su enlace seguiría abriendo aunque la fiesta pasó
        Invitado.objects.filter(pk=self.zoe.pk).update(vence=timezone.now() + timedelta(days=90))
        self.zoe.refresh_from_db()

        def permiso(token):
            ahora = timezone.now().timestamp()
            return signing.TimestampSigner(salt=invitacion_service.SALT_PERMISO).sign_object(
                {"i": self.zoe.pk, "c": "correo", "t": token, "e": ahora + 1800, "n": "n1", "o": ahora})
        previo = permiso(self.zoe.token)
        self.assertEqual(invitacion_service.validar_permiso(previo, self.zoe.token)[0], self.zoe)
        self.correr("--aplicar")
        nuevo = Invitado.objects.get(pk=self.zoe.pk).token
        self.assertNotEqual(nuevo, self.zoe.token)
        for token in (self.zoe.token, nuevo):
            with self.assertRaises(invitacion_service.InvitacionError) as e:
                invitacion_service.obtener_invitacion(token)
            self.assertEqual(e.exception.status, 404)
            for p in (previo, permiso(token)):
                with self.assertRaises(invitacion_service.InvitacionError):
                    invitacion_service.validar_permiso(p, token)
        self.assertFalse(CodigoVerificacion.objects.filter(usado=False).exists())

    def test_limite_de_30_dias_en_la_zona_del_evento(self):
        lima = Evento(fecha=date(2026, 12, 20), zona_horaria="America/Lima")
        madrid = Evento(fecha=date(2026, 12, 20), zona_horaria="Europe/Madrid")
        for evento, momento, esperado in (
                (lima, datetime(2027, 1, 20, 4, 59, 59, tzinfo=tz.utc), False),
                (lima, datetime(2027, 1, 20, 5, 0, tzinfo=tz.utc), True),
                (madrid, datetime(2027, 1, 19, 22, 59, 59, tzinfo=tz.utc), False),
                (madrid, datetime(2027, 1, 19, 23, 0, tzinfo=tz.utc), True),
                (Evento(fecha=None), datetime(2099, 1, 1, tzinfo=tz.utc), False),
                (Evento(fecha=date.max), datetime(2099, 1, 1, tzinfo=tz.utc), False)):
            self.assertIs(servicio.vencido(evento, momento), esperado, (evento.zona_horaria, momento))
        # Al aplicar se vuelve a mirar: la fecha pudo cambiar después de la simulación
        Evento.objects.filter(pk=self.pasado.pk).update(fecha=timezone.localdate() + timedelta(days=5))
        self.assertEqual(servicio.anonimizar(self.pasado.pk, "x"), 0)
        self.assertTrue(Invitado.objects.filter(pk=self.zoe.pk, anonimizado_en=None, nombres="Zoraida").exists())

    def test_la_segunda_corrida_no_hace_nada(self):
        self.correr("--aplicar")
        antes = _todo()
        with self.assertNoLogs("invitations.services.anonimizacion_service", "INFO"):
            salida = self.correr("--aplicar")
        self.assertEqual(_todo(), antes)
        self.assertIn("Listo: 0 invitados anonimizados", salida)
        self.assertIn("no hay nada que anonimizar", self.correr())

    def test_vuelve_a_limpiar_lo_que_se_escriba_despues(self):
        self.correr("--aplicar")
        Invitado.objects.filter(pk=self.zoe.pk).update(nombres="Zoraida")  # la API no lo permite
        Pase.objects.filter(invitado=self.zoe, numero=2).update(dni="60112233")
        self.assertIn("Listo: 1 invitados", self.correr("--aplicar"))
        self.assertNotIn("Zoraida", _todo()["Invitado"])
        self.assertNotIn("60112233", _todo()["Pase"])

    def test_entran_los_eliminados(self):
        self.zoe.eliminar()
        borrado = _evento("borrado", fecha=self.pasado.fecha, eliminado_en=timezone.now())
        self.completo(borrado)
        salida = self.correr("--aplicar")
        self.assertIn(f"quinceaños {borrado.pk} del {borrado.fecha:%d/%m/%Y} (ELIMINADO): 1 invitados", salida)
        self.assertIn("1 de ellos eliminados del panel", salida)
        self.assertFalse(Invitado.todos.filter(nombres="Zoraida").exists())
        self.assertFalse(Invitado.todos.get(pk=self.zoe.pk).registro_activo)
        self.assertEqual(self.c_admin.get(f"/api/invitados/eliminados/?evento={self.pasado.pk}").status_code, 200)

    def test_un_solo_evento(self):
        otro = _evento("otro-pasado", fecha=self.pasado.fecha)
        beto = _invitado(otro, "Beto")
        suelto = Invitado.objects.create(nombres="Suelto", correo="s@correo.com")  # de ningún quinceaños
        self.assertIn("No se tocan: 1 invitados que no son de ningún quinceaños", self.correr())
        self.assertNotIn(f"quinceaños {self.pasado.pk} ", self.correr("--evento", str(otro.pk), "--aplicar"))
        self.assertEqual([Invitado.objects.get(pk=i.pk).nombres for i in (beto, self.zoe, suelto)],
                         ["Invitado anonimizado", "Zoraida", "Suelto"])
        with self.assertRaises(CommandError):
            self.correr("--evento", "999999")

    def test_un_quinceanos_se_anonimiza_entero_o_nada(self):
        _invitado(self.pasado, "Beto")
        antes = _todo()
        with patch.object(servicio, "generar_token", side_effect=["t1", RuntimeError("corte")]):
            with self.assertRaises(RuntimeError):
                self.correr("--aplicar")
        self.assertEqual(_todo(), antes)


class PanelConAnonimizadosTests(BaseAnonimizacion):
    """Lo que el panel puede hacer con un invitado anonimizado, y lo que responde 409 sin guardar nada."""
    MENSAJE = "Los datos de este invitado ya se retiraron y no se pueden volver a cargar."

    def setUp(self):
        super().setUp()
        servicio.anonimizar(self.pasado.pk, "test")

    def en(self, metodo, ruta, cuerpo=None, c=None):
        return self.pedir(c or self.c_admin, metodo, f"/api/{ruta}?evento={self.pasado.pk}", cuerpo)

    def zoe_en(self, metodo, accion="", cuerpo=None):
        return self.en(metodo, f"invitados/{self.zoe.pk}/{accion}", cuerpo)

    def rechaza(self, metodo, accion, cuerpo=None):
        antes = _todo()
        res = self.zoe_en(metodo, accion, cuerpo)
        self.assertEqual((res.status_code, res.data), (409, {"motivo": "invitado_anonimizado", "error": self.MENSAJE}))
        self.assertEqual(_todo(), antes, (metodo, accion, cuerpo))

    def test_la_clave_en_lista_detalle_y_eliminados(self):
        beto = _invitado(self.pasado, "Beto")
        lista = self.en("get", "invitados/").json()
        self.assertEqual({i["id"]: i["anonimizado"] for i in lista}, {self.zoe.pk: True, beto.pk: False})
        self.assertIs(self.zoe_en("get").json()["anonimizado"], True)
        self.assertIs(self.en("get", f"invitados/{beto.pk}/").json()["anonimizado"], False)
        for i in (self.zoe, beto):
            self.assertEqual(self.en("delete", f"invitados/{i.pk}/").status_code, 204)
        eliminados = self.en("get", "invitados/eliminados/").json()["invitados"]
        self.assertEqual({i["id"]: i["anonimizado"] for i in eliminados}, {self.zoe.pk: True, beto.pk: False})
        for fila in (*lista, *eliminados):
            self.assertNotIn("anonimizado_en", fila)

    def test_editar_un_dato_personal(self):
        for cuerpo in ({"nombres": "Ana"}, {"nombre_completo": "Ana Ruiz"}, {"ap_paterno": "Ruiz"}, {"ap_materno": "Ruiz"},
                       {"telefono": "987654321"}, {"correo": "a@correo.com"}, {"dni": "70112233"}, {"documento": "70112233"},
                       {"tipo_doc": "PASAPORTE"}, {"fecha_nacimiento": "1990-05-04"}, {"restricciones_alimentarias": "Maní"},
                       {"mensaje_para_quinceanera": "Hola"}, {"notas_internas": "Prima"}, {"tutor": {"nombre": "Eva"}},
                       {"correo": "no es un correo"},  # antes que la validación
                       {"nombres": servicio.NOMBRE},  # aunque no cambie
                       {"pases_asignados": 5, "nombres": "Ana"}):  # mixta: tampoco los pases
            with self.subTest(cuerpo=cuerpo):
                self.rechaza("patch", "", cuerpo)

    def test_editar_lo_que_no_es_personal(self):
        res = self.zoe_en("patch", "", {"pases_asignados": 5, "estado": "rechazado"})
        self.assertEqual((res.status_code, res.data["pases_asignados"], res.data["estado"]), (200, 5, "rechazado"), res.data)

    def test_inscribir(self):
        Pase.objects.filter(invitado=self.zoe).update(ingreso_en=None)
        self.assertEqual(self.zoe_en("post", "limpiar-respuesta/").status_code, 200)
        self.assertIs(self.zoe_en("get").data["puede_inscribir"], False)
        self.assertIs(self.zoe_en("get", "inscripcion/").data["puede_inscribir"], False)
        self.rechaza("post", "inscribir/", {"nombres": "Ana", "ap_paterno": "Ruiz", "dni": "70112233", "edad": "30",
                                            "consentimiento": "on"})

    def test_acompanantes(self):
        segundo, tercero = self.zoe.pases.filter(es_titular=False).order_by("numero")
        for fila in ({"nombres": "Hijo"}, {"id": segundo.pk, "apellidos": "Ruiz"}, {"id": segundo.pk, "dni": "60112233"},
                     {"id": segundo.pk, "fecha_nacimiento": "2015-03-02"}):
            with self.subTest(fila=fila):
                self.rechaza("put", "acompanantes/", {"acompanantes": [{"id": tercero.pk}, fila]})
        # Quitar a uno no guarda ningún dato
        Pase.objects.filter(pk=tercero.pk).update(ingreso_en=None)
        res = self.zoe_en("put", "acompanantes/", {"acompanantes": [{"id": segundo.pk}]})
        self.assertEqual((res.status_code, [p["numero"] for p in res.data["pases"]]), (200, [1, 2]), res.data)

    def test_no_se_le_escribe(self):
        for metodo, accion in (("post", "enviar-correo/"), ("get", "invitacion-manual/"), ("post", "invitacion-manual/")):
            self.rechaza(metodo, accion)
        with override_settings(CHAT_ACTIVO=True):
            self.rechaza("post", "mensajes/", {"texto": "Hola"})
            self.rechaza("post", "simular-respuesta/", {"texto": "Soy Zoraida"})
        for ruta in ("enviar-masivo-correo/", "pedir-datos/", "avisar-datos/"):
            res = self.en("post", f"invitados/{ruta}", {"invitado_ids": [self.zoe.pk], "omitir_enviados": False})
            self.assertEqual((res.status_code, res.data["total_procesados"]), (200, 0), res.data)

    def test_la_clave_en_asistencia(self):
        beto = _invitado(self.pasado, "Beto", estado="confirmado")
        filas = self.en("get", "asistencia/").json()["invitados"]
        self.assertEqual({f["id"]: f["anonimizado"] for f in filas}, {self.zoe.pk: True, beto.pk: False})
        for i, esperado in ((self.zoe, True), (beto, False)):
            for ingreso in (True, False):  # registrar y deshacer devuelven la misma fila
                res = self.en("post", f"invitados/{i.pk}/ingreso/", {"ingreso": ingreso})
                self.assertEqual((res.status_code, res.data["anonimizado"]), (200, esperado), res.data)

    def test_lo_permitido_no_guarda_datos_personales(self):
        mesa = Mesa.objects.create(evento=self.pasado, numero=2)
        limpio = lambda: self.assertIn("no hay nada que anonimizar", self.correr())  # noqa: E731
        for metodo, ruta, cuerpo in (
                ("post", "mesas/asignar/", {"mesa": mesa.pk, "invitado_ids": [self.zoe.pk]}),
                ("post", f"invitados/{self.zoe.pk}/ingreso/", {"ingreso": False}),
                ("post", f"invitados/{self.zoe.pk}/limpiar-respuesta/", None),
                ("post", f"invitados/{self.zoe.pk}/revertir-respuesta/", None),
                ("post", f"invitados/{self.zoe.pk}/ingreso/", {"ingreso": True, "extras": 1}),
                ("post", f"invitados/{self.zoe.pk}/ingreso/", {"ingreso": False}),
                ("post", f"invitados/{self.zoe.pk}/cancelar/", {"avisar": True}),
                ("post", f"invitados/{self.zoe.pk}/reactivar/", None),
                ("post", "invitados/eliminar/", {"ids": [self.zoe.pk], "avisar": True}),
                ("post", "invitados/restaurar/", {"ids": [self.zoe.pk]})):
            res = self.en(metodo, ruta, cuerpo)
            self.assertEqual(res.status_code, 200, (ruta, res.data))
            with self.subTest(ruta=ruta, cuerpo=cuerpo):
                limpio()
        self.assertTrue(Invitado.objects.filter(pk=self.zoe.pk).exists())

    def test_no_se_compara_con_nadie(self):
        otro = Invitado.objects.create(evento=self.pasado, anonimizado_en=timezone.now(), **servicio.DATOS_INVITADO)
        # Uno sin anonimizar con esos mismos datos, y uno anonimizado al que le quedara un contacto
        Invitado.objects.create(evento=self.pasado, **servicio.DATOS_INVITADO)
        datos = {"nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@correo.com", "telefono": "+51987000111",
                 "documento": "70998877"}
        Invitado.objects.create(evento=self.pasado, anonimizado_en=timezone.now(), **datos)
        ana = Invitado.objects.create(evento=self.pasado, **datos)
        for i in (self.zoe, otro, ana):
            i.eliminar()
        res = self.en("post", "invitados/restaurar/", {"ids": [self.zoe.pk, otro.pk, ana.pk]}).data
        self.assertEqual(([i["id"] for i in res["restaurados"]], res["no_restaurados"]), ([self.zoe.pk, otro.pk, ana.pk], []))
        ana.eliminar()
        fila = {"nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@correo.com", "telefono": "987000111", "dni": "70998877"}
        res = self.en("post", "invitados/importar/", {"filas": [{**fila, "ap_materno": "Paz"}], "modo": "completar"}).data
        self.assertEqual((res["completados"], len(res["omitidos"])), ([], 1), res)
        self.assertEqual(self.en("post", "invitados/", fila).status_code, 201)
