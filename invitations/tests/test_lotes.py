"""Tests de los envíos por tandas (`lotes_service`): invitación, pedir datos, avisar datos y aviso al eliminar varios."""
import threading
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import MagicMock, patch

import requests
from django.core.cache import cache
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from urllib3.exceptions import NewConnectionError

from api.models import (
    SEGUNDOS_EN_CURSO, Envio, EstadoEnvio, Evento, InvitacionManual, Invitado, LoteEnvio, MensajeLote,
)
from invitations.services import lotes_service
from invitations.tests.test_eventos import _evento, _invitado
from security.pruebas import _cliente_http, _usuario_con_rol

POST = "messaging.services.correo_transporte.requests.post"
MASIVO, PEDIR, AVISAR, ELIMINAR = (f"/api/invitados/{r}/" for r in (
    "enviar-masivo-correo", "pedir-datos", "avisar-datos", "eliminar"))
MAILTRAP = dict(MAILTRAP_API_TOKEN="t", MAILTRAP_SENDER_EMAIL="x@example.com", MAILTRAP_USE_SANDBOX=False)


def respuesta(status=200, headers=None, **datos):
    datos = datos or ({"success": True, "message_ids": ["m"]} if status == 200 else {"errors": ["no"]})
    return MagicMock(status_code=status, headers=headers or {}, json=lambda: datos, text="")


class Base:
    def setUp(self):
        cache.clear()
        self.evento = _evento("ana")
        self.invitados = [_invitado(self.evento, f"Inv{n}", correo=f"i{n}@correo.com", documento=f"1000000{n}")
                          for n in range(5)]
        self.ids = [i.pk for i in self.invitados]
        _usuario_con_rol("admin", "administrador")
        self.c, _ = _cliente_http("admin")
        self.reloj, self.tarda = 1000.0, 0
        self.respuestas = {}  # correo -> respuesta o excepción; el resto, 200
        self.salieron = []
        for p in (patch(POST, side_effect=self.enviar),
                  patch("invitations.services.lotes_service.monotonic", side_effect=lambda: self.reloj)):
            p.start()
            self.addCleanup(p.stop)

    def enviar(self, url, json, **kwargs):
        correo = json["to"][0]["email"]
        self.salieron.append(correo)
        self.espera = kwargs["timeout"]
        self.reloj += self.tarda
        r = self.respuestas.get(correo) or respuesta()
        if isinstance(r, Exception):
            raise r
        return r

    def post(self, ruta, cuerpo=None, status=200):
        res = self.c.post(ruta, cuerpo or {}, format="json")
        self.assertEqual(res.status_code, status, res.data)
        return res.data

    def continuar(self, lote, **k):
        return self.post(f"/api/envios/lotes/{lote}/continuar/", **k)

    def correos(self, *n):
        return [f"i{i}@correo.com" for i in n]


@override_settings(API_REQUIERE_TOKEN=True, **MAILTRAP)
class TandasTests(Base, TestCase):
    def test_avanza_por_tandas_hasta_terminar(self):
        self.tarda = 6  # empiezan en 0, 6 y 12 s; en 18 ya no
        uno = self.post(MASIVO)
        self.assertEqual((uno["enviados_exitosos"], uno["pendientes"], uno["terminado"], uno["retomado"], uno["detenido"]),
                         (3, 2, False, False, None))
        self.assertEqual(self.espera, lotes_service.ESPERA)
        self.assertLess(lotes_service.SEGUNDOS_POR_TANDA + sum(lotes_service.ESPERA), 30)
        dos = self.continuar(uno["lote"])
        self.assertEqual((dos["enviados_exitosos"], dos["pendientes"], dos["terminado"], dos["retomado"]), (2, 0, True, True))
        self.assertEqual(dos["acumulado"], {"enviados": 5, "fallidos": 0, "dudosos": 0})
        self.assertEqual(dos["omitidos_ya_enviados"], 0)  # los de este lote no cuentan como omitidos
        # Sobre uno terminado no envía nada, ni a quien llegó después
        _invitado(self.evento, "Nueva", correo="n@correo.com", documento="20000000")
        tres = self.continuar(uno["lote"])
        self.assertEqual((tres["total_procesados"], tres["terminado"], tres["pendientes"]), (0, True, 0))
        self.assertEqual(self.salieron, self.correos(0, 1, 2, 3, 4))
        self.assertEqual(Envio.objects.filter(lote=uno["lote"], estado="enviado").count(), 5)

    def test_volver_a_lanzar_retoma_los_que_faltan(self):
        """Los cuatro tipos: cerraron la pestaña y repiten la misma petición, sin clave."""
        for ruta, cuerpo in ((MASIVO, {"invitado_ids": self.ids}), (AVISAR, {"invitado_ids": self.ids}), (PEDIR, {}),
                             (ELIMINAR, {"ids": self.ids, "avisar": True})):
            with self.subTest(ruta):
                if ruta == PEDIR:
                    Invitado.objects.update(estado="confirmado", documento="")
                self.salieron, self.tarda = [], 6
                aviso = lambda d: d["aviso"] if ruta == ELIMINAR else d
                uno, dos, tres = (aviso(self.post(ruta, cuerpo)) for _ in range(3))
                self.assertEqual((uno["pendientes"], dos["lote"], dos["retomado"], dos["terminado"]),
                                 (2, uno["lote"], True, True))
                self.assertEqual((tres["total_procesados"], sorted(self.salieron)), (0, self.correos(0, 1, 2, 3, 4)))
        self.assertFalse(Invitado.objects.exists())

    def test_repetir_a_proposito(self):
        Invitado.objects.update(estado="confirmado", documento="")
        for ruta in (PEDIR, AVISAR):
            self.salieron = []
            cuerpo = {"invitado_ids": self.ids[:2]}
            self.post(ruta, cuerpo)
            self.assertEqual(self.post(ruta, cuerpo)["omitidos_ya_enviados"], 2)
            self.assertEqual(self.post(ruta, {**cuerpo, "omitir_enviados": False})["enviados_exitosos"], 2)
            self.assertEqual(self.salieron, self.correos(0, 1, 0, 1))

    def test_si_el_mensaje_cambia_no_es_repetir(self):
        uno = {"invitado_ids": self.ids[:1]}
        for nombre in ("Inv0", "Otra", "Inv0"):  # al volver al primero, el último aviso decía otra cosa
            Invitado.objects.filter(pk=self.ids[0]).update(nombres=nombre)
            self.assertEqual([self.post(AVISAR, uno)["enviados_exitosos"] for _ in range(2)], [1, 0])
        Invitado.objects.update(estado="confirmado", documento="")
        self.assertEqual(self.post(PEDIR, uno)["enviados_exitosos"], 1)
        Invitado.objects.update(correo="nuevo@correo.com")
        self.assertEqual(self.post(PEDIR, uno)["enviados_exitosos"], 1)

    def test_clave_repetida_devuelve_el_mismo_lote_aunque_termino(self):
        cuerpo = {"omitir_enviados": False, "clave": "a1"}
        uno, otra_vez = self.post(MASIVO, cuerpo), self.post(MASIVO, cuerpo)
        self.assertEqual((otra_vez["lote"], otra_vez["total_procesados"], otra_vez["acumulado"]["enviados"]),
                         (uno["lote"], 0, 5))
        self.assertNotEqual(self.post(MASIVO, {**cuerpo, "clave": "a2"})["lote"], uno["lote"])
        self.assertEqual(len(self.salieron), 10)
        self.assertEqual(self.post(MASIVO, {"clave": "a1"}, 409)["motivo"], "clave_usada")
        self.assertEqual(self.post(PEDIR, {"clave": "a1"}, 409)["motivo"], "clave_usada")
        for mala in ("x" * 65, 5):
            self.assertEqual(set(self.post(MASIVO, {"clave": mala}, 400)["errores"]), {"clave"})
            self.post(ELIMINAR, {"ids": self.ids, "avisar": True, "clave": mala}, 400)
        self.assertEqual(Invitado.objects.count(), 5)

    def test_al_retomar_con_otra_clave_vale_la_nueva(self):
        self.tarda = 6
        cuerpo = {"omitir_enviados": False}
        self.post(MASIVO, {**cuerpo, "clave": "a1"})
        fin = self.post(MASIVO, {**cuerpo, "clave": "a2"})
        self.assertTrue(fin["terminado"] and fin["retomado"])
        self.assertEqual(self.post(MASIVO, {**cuerpo, "clave": "a2"})["total_procesados"], 0)
        self.assertEqual(len(self.salieron), 5)

    def test_un_lote_viejo_no_se_retoma(self):
        self.tarda = 6
        uno = self.post(MASIVO)["lote"]
        LoteEnvio.objects.update(creado_en=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.c.get("/api/envios/lotes/").data, [])
        dos = self.post(MASIVO)
        self.assertNotEqual(dos["lote"], uno)
        self.assertEqual((dos["omitidos_ya_enviados"], self.salieron), (3, self.correos(0, 1, 2, 3, 4)))


@override_settings(API_REQUIERE_TOKEN=True, **MAILTRAP)
class DetenerTests(Base, TestCase):
    def test_429_pausa_y_no_gasta_a_nadie(self):
        for ruta in (MASIVO, AVISAR):
            for cabecera, segundos in (({"Retry-After": "17"}, 17), ({}, 60), ({"Retry-After": "Wed, 01 Jan"}, 60)):
                self.salieron, self.respuestas = [], {"i2@correo.com": respuesta(429, cabecera)}
                cuerpo = {"invitado_ids": self.ids, "omitir_enviados": False}
                res = self.post(ruta, cuerpo)
                self.assertEqual((res["detenido"]["motivo"], res["detenido"]["reintentar_en"]), ("limite_proveedor", segundos))
                self.assertEqual((res["enviados_exitosos"], res["fallidos"], res["pendientes"], res["terminado"]),
                                 (2, 0, 3, False))
                self.respuestas = {}
                fin = self.continuar(res["lote"])
                self.assertEqual((fin["terminado"], fin["detenido"], fin["acumulado"]["enviados"]), (True, None, 5))
                self.assertEqual(self.salieron, self.correos(0, 1, 2, 2, 3, 4))

    def test_sin_respuesta_queda_dudoso_y_no_se_repite_solo(self):
        for error in (requests.exceptions.ReadTimeout("x"), requests.exceptions.ConnectionError("reset"),
                      respuesta(502), respuesta(500)):
            Envio.objects.all().delete()
            LoteEnvio.objects.all().delete()
            self.salieron, self.respuestas = [], {"i1@correo.com": error}
            res = self.post(MASIVO)
            self.assertEqual((res["detenido"]["motivo"], res["dudosos"], res["fallidos"], res["pendientes"]),
                             ("proveedor_no_responde", 1, 0, 3))
            self.assertTrue(res["detalles"][1]["resultado"]["dudoso"])
            self.assertEqual(Envio.objects.get(invitado=self.ids[1]).estado, EstadoEnvio.EN_COLA)
            self.respuestas = {}
            fin = self.continuar(res["lote"])
            self.assertEqual((fin["terminado"], fin["acumulado"]), (True, {"enviados": 4, "fallidos": 0, "dudosos": 1}))
            otra = self.post(MASIVO)
            self.assertEqual((otra["total_procesados"], otra["omitidos_ya_enviados"], otra["omitidos_dudosos"]), (0, 4, 1))
            self.assertEqual(self.salieron, self.correos(0, 1, 2, 3, 4))

    def test_sin_conexion_o_503_no_salio_y_sigue_pendiente(self):
        sin_conexion = requests.exceptions.ConnectionError(MagicMock(reason=NewConnectionError(None, "x")))
        for error in (sin_conexion, requests.exceptions.ConnectTimeout("x"), respuesta(503)):
            self.respuestas = {"i0@correo.com": error}
            res = self.post(MASIVO)
            self.assertEqual((res["detenido"]["motivo"], res["total_procesados"], res["pendientes"]),
                             ("proveedor_no_responde", 0, 5))
        self.respuestas = {}
        self.assertEqual(self.post(MASIVO)["enviados_exitosos"], 5)

    def test_configuracion(self):
        self.respuestas = {"i0@correo.com": respuesta(401)}
        res = self.post(MASIVO)
        self.assertEqual((res["detenido"]["motivo"], res["detenido"]["reintentar_en"], res["pendientes"]),
                         ("credenciales_rechazadas", None, 5))
        with self.settings(MAILTRAP_API_TOKEN=""):
            self.assertEqual(self.post(AVISAR, {"invitado_ids": self.ids})["detenido"]["motivo"], "correo_sin_configurar")

    def test_uno_malo_no_detiene_y_se_reintenta_al_relanzar(self):
        self.respuestas = {"i1@correo.com": respuesta(422)}
        res = self.post(MASIVO)
        self.assertEqual((res["enviados_exitosos"], res["fallidos"], res["terminado"], res["detenido"]), (4, 1, True, None))
        self.respuestas = {}
        otra = self.post(MASIVO)
        self.assertEqual(([d["invitado_id"] for d in otra["detalles"]], otra["retomado"]), ([self.ids[1]], False))

    def test_se_detuvo_en_el_ultimo(self):
        self.respuestas = {"i4@correo.com": respuesta(500)}
        res = self.post(MASIVO)
        self.assertEqual((res["terminado"], res["detenido"], res["dudosos"]), (True, None, 1))

    def test_proceso_muerto_a_mitad(self):
        """Quedó reservado (`enviando`) y no se sabe si salió: nadie lo reintenta, ni en su lote ni en otro."""
        lote, _ = lotes_service.abrir(self.evento, "invitacion", lotes_service.TIPOS["invitacion"].pedido({}))
        MensajeLote.objects.create(lote=lote, invitado=self.invitados[0])
        Envio.objects.create(invitado=self.invitados[1], canal="correo", estado=EstadoEnvio.EN_COLA)  # de antes
        # Mientras puede seguir vivo, los dos están en curso y el lote no termina
        res = self.post(MASIVO)
        self.assertEqual((res["terminado"], res["pendientes"], res["en_curso"], res["detenido"], res["omitidos_dudosos"],
                          res["acumulado"]), (False, 2, 2, None, 0, {"enviados": 3, "fallidos": 0, "dudosos": 0}))
        fila, = self.c.get("/api/envios/lotes/").data
        self.assertEqual((fila["pendientes"], fila["en_curso"]), (2, 2))
        hace = timezone.now() - timedelta(seconds=SEGUNDOS_EN_CURSO + 1)
        MensajeLote.objects.filter(estado="enviando").update(creado_en=hace)
        Envio.objects.filter(estado="en_cola").update(creado_en=hace)
        self.assertEqual(self.c.get("/api/envios/lotes/").data, [])
        res = self.continuar(lote.pk)
        self.assertEqual((res["terminado"], res["en_curso"], res["omitidos_dudosos"]), (True, 0, 1))
        self.assertEqual((res["lote"], res["acumulado"]), (lote.pk, {"enviados": 3, "fallidos": 0, "dudosos": 1}))
        self.assertEqual(self.post(MASIVO, {"invitado_ids": self.ids})["omitidos_dudosos"], 2)
        self.assertEqual(self.salieron, self.correos(2, 3, 4))

    def test_dudoso_en_el_historial_y_en_el_invitado(self):
        inv = self.invitados[0]
        hace = timezone.now() - timedelta(minutes=2)
        for estado, codigo, creado, dudoso in (("en_cola", "", None, False), ("en_cola", "NETWORK_ERROR", None, True),
                                               ("en_cola", "", hace, True), ("enviado", "", hace, False),
                                               ("fallido", "422", hace, False)):
            Envio.objects.all().delete()
            envio = Envio.objects.create(invitado=inv, canal="correo", estado=estado, error_codigo=codigo)
            if creado:
                Envio.objects.update(creado_en=creado)
            fila, = self.c.get("/api/envios/").data
            ultimo = self.c.get(f"/api/invitados/{inv.pk}/").data["ultimo_envio_correo"]
            for datos in (fila, ultimo):
                self.assertEqual((datos["id"], datos["estado"], datos["dudoso"]), (envio.pk, estado, dudoso))

    def test_una_excepcion_no_deja_sin_respuesta(self):
        with patch("invitations.services.pedir_datos_service.contenido_correo", side_effect=RuntimeError("x")), \
                self.assertLogs("invitations.services.lotes_service", "ERROR"):
            Invitado.objects.filter(pk=self.ids[0]).update(estado="confirmado", documento="")
            res = self.post(PEDIR)
        self.assertEqual((res["fallidos"], res["terminado"]), (1, True))


@override_settings(API_REQUIERE_TOKEN=True, **MAILTRAP)
class SimultaneosTests(Base, TestCase):
    def test_otra_peticion_mientras_la_primera_trabaja(self):
        """Desde dentro de cada envío llega otra: `continuar`, la misma orden u otra selección que incluye a los mismos."""
        for otra in ("continuar", "misma", "distinta"):
            with self.subTest(otra):
                Envio.objects.all().delete()
                LoteEnvio.objects.all().delete()
                self.salieron, dentro, respuestas = [], [], []

                def enviar(url, json, **kwargs):
                    self.salieron.append(json["to"][0]["email"])
                    if len(dentro) < 3:
                        dentro.append(1)
                        lote = LoteEnvio.objects.order_by("pk").first().pk
                        respuestas.append(self.continuar(lote) if otra == "continuar" else
                                          self.post(MASIVO, {"destinatarios": "pendientes"} if otra == "distinta" else {}))
                    return respuesta()
                with patch(POST, side_effect=enviar):
                    primera = self.post(MASIVO)
                self.assertEqual(sorted(self.salieron), self.correos(0, 1, 2, 3, 4))
                self.assertTrue(respuestas and primera["terminado"])
                self.assertEqual(sum(r["enviados_exitosos"] for r in [primera, *respuestas]), 5)
                # Las de dentro acaban antes, con el envío de fuera en curso
                for r in respuestas:
                    self.assertEqual((r["terminado"], r["detenido"], r["acumulado"]["dudosos"], r["omitidos_dudosos"]),
                                     (False, None, 0, 0))
                    self.assertGreaterEqual(r["en_curso"], 1)
                self.assertEqual(primera["en_curso"], 0)
                self.assertFalse(LoteEnvio.objects.filter(pk=primera["lote"], estado="en_curso").exists())

    def test_la_que_acaba_antes_no_da_por_dudoso_el_ultimo(self):
        """El último lo está enviando la primera cuando la segunda ya no tiene a quién enviar."""
        otras, vistos = [], []

        def enviar(url, json, **kwargs):
            if json["to"][0]["email"] == "i4@correo.com":
                otras.append(self.continuar(LoteEnvio.objects.get().pk))
                vistos.append(self.c.get("/api/envios/").data[0])
                vistos.append(self.c.get(f"/api/invitados/{self.ids[4]}/").data["ultimo_envio_correo"])
            return respuesta()
        with patch(POST, side_effect=enviar):
            res = self.post(MASIVO)
        self.assertEqual((otras[0]["terminado"], otras[0]["pendientes"], otras[0]["en_curso"], otras[0]["detenido"],
                          otras[0]["acumulado"]), (False, 1, 1, None, {"enviados": 4, "fallidos": 0, "dudosos": 0}))
        self.assertEqual([(v["estado"], v["dudoso"]) for v in vistos], [("en_cola", False)] * 2)
        self.assertEqual((res["terminado"], res["en_curso"], res["acumulado"]),
                         (True, 0, {"enviados": 5, "fallidos": 0, "dudosos": 0}))

    def test_el_que_estaba_en_curso_acaba_en_429(self):
        otras = []

        def enviar(url, json, **kwargs):
            if json["to"][0]["email"] == "i4@correo.com" and not otras:
                otras.append(self.continuar(LoteEnvio.objects.get().pk))
                return respuesta(429)
            return respuesta()
        with patch(POST, side_effect=enviar):
            res = self.post(MASIVO)
            self.assertEqual((otras[0]["terminado"], res["terminado"], res["pendientes"]), (False, False, 1))
            self.assertEqual(self.continuar(res["lote"])["acumulado"], {"enviados": 5, "fallidos": 0, "dudosos": 0})

    def test_quien_cambia_durante_la_tanda(self):
        def enviar(url, json, **kwargs):
            self.salieron.append(json["to"][0]["email"])
            Invitado.objects.filter(pk=self.ids[1]).update(estado="cancelado", activa=False)
            Invitado.objects.filter(pk=self.ids[2]).update(correo="corregido@correo.com")
            return respuesta()
        with patch(POST, side_effect=enviar):
            self.assertTrue(self.post(MASIVO)["terminado"])
        self.assertEqual(self.salieron, ["i0@correo.com", "corregido@correo.com", "i3@correo.com", "i4@correo.com"])


@skipUnless(connection.vendor == "postgresql", "SQLite no bloquea filas: la simultaneidad real solo se prueba en PostgreSQL")
@override_settings(API_REQUIERE_TOKEN=True, **MAILTRAP)
class SimultaneosRealesTests(TransactionTestCase):
    def test_varios_hilos_a_la_vez(self):
        evento = _evento("ana")
        for n in range(12):
            _invitado(evento, f"Inv{n}", correo=f"i{n}@correo.com", documento=f"100000{n:02d}")
        salieron, barrera, errores, respuestas = [], threading.Barrier(6), [], []

        def enviar(url, json, **kwargs):
            salieron.append(json["to"][0]["email"])
            threading.Event().wait(0.02)
            return respuesta()

        def trabajar(datos):
            try:
                barrera.wait(10)
                respuestas.append(lotes_service.iniciar(evento, "invitacion", datos))
            except Exception as e:
                errores.append(e)
            finally:
                connections.close_all()
        # Dos selecciones distintas con los mismos invitados, cada una pedida tres veces a la vez
        hilos = [threading.Thread(target=trabajar, args=(d,)) for d in ({}, {"destinatarios": "pendientes"}) * 3]
        with patch(POST, side_effect=enviar):
            for h in hilos:
                h.start()
            for h in hilos:
                h.join(60)
        self.assertEqual(errores, [])
        self.assertEqual(sorted(salieron), sorted(f"i{n}@correo.com" for n in range(12)))
        self.assertEqual(LoteEnvio.objects.count(), 2)  # uno por selección, no uno por clic
        self.assertGreater(sum(bool(r["enviados_exitosos"]) for r in respuestas), 1)  # se repartieron el trabajo
        # Ninguna vio un dudoso, y la última en acabar dejó cerrado cada lote
        self.assertEqual({(r["acumulado"]["dudosos"], r["omitidos_dudosos"]) for r in respuestas}, {(0, 0)})
        self.assertFalse(LoteEnvio.objects.filter(estado="en_curso").exists())


@override_settings(API_REQUIERE_TOKEN=True, **MAILTRAP)
class AbiertosTests(Base, TestCase):
    URL = "/api/envios/lotes/"

    def test_lista_lo_que_quedo_a_medias(self):
        self.tarda = 6
        lote = self.post(MASIVO)["lote"]
        fila, = self.c.get(self.URL).data
        self.assertEqual((fila["id"], fila["tipo"], fila["pendientes"], fila["acumulado"]),
                         (lote, "invitacion", 2, {"enviados": 3, "fallidos": 0, "dudosos": 0}))
        self.continuar(lote)
        self.assertEqual(self.c.get(self.URL).data, [])

    def test_los_avisos_de_eliminados_tambien(self):
        for inv in self.invitados:
            Envio.objects.create(invitado=inv, canal="correo", estado=EstadoEnvio.ENVIADO)
        self.tarda = 6
        self.post(ELIMINAR, {"ids": self.ids, "avisar": True})
        fila, = self.c.get(self.URL).data
        self.assertEqual((fila["tipo"], fila["pendientes"], Invitado.objects.count()), ("cancelacion", 2, 0))

    def test_solo_de_su_evento_y_solo_quien_puede_enviar(self):
        planner, anfitrion = _usuario_con_rol("pia", "planner"), _usuario_con_rol("fam", "anfitrion")
        Evento.objects.filter(pk=self.evento.pk).update(planner=planner, anfitrion=anfitrion)
        ajeno = _evento("bea")
        _invitado(ajeno, "Bea", correo="b@correo.com", documento="30000000")
        self.tarda = 20
        suyo = self.post(f"{MASIVO}?evento={self.evento.pk}")["lote"]
        self.respuestas = {"b@correo.com": respuesta(429)}
        otro = self.post(f"{MASIVO}?evento={ajeno.pk}")["lote"]
        self.assertEqual(self.c.get(self.URL).data["motivo"], "evento_requerido")
        for evento, lote in ((self.evento, suyo), (ajeno, otro)):
            self.assertEqual([f["id"] for f in self.c.get(f"{self.URL}?evento={evento.pk}").data], [lote])
        c = _cliente_http("pia")[0]
        self.assertEqual([f["id"] for f in c.get(self.URL).data], [suyo])
        self.assertEqual(c.get(f"{self.URL}?evento={ajeno.pk}").status_code, 404)
        self.assertEqual(c.post(f"{self.URL}{otro}/continuar/").status_code, 404)
        self.assertEqual(c.post(f"{self.URL}{suyo}/continuar/").status_code, 200)
        c = _cliente_http("fam")[0]
        for res in (c.get(self.URL), c.post(f"{self.URL}{suyo}/continuar/")):
            self.assertEqual((res.status_code, res.data["motivo"]), (403, "sin_permiso"))


@override_settings(API_REQUIERE_TOKEN=True, **MAILTRAP)
class SeleccionTests(Base, TestCase):
    def test_invitado_a_mano_no_cuenta_como_enviado(self):
        InvitacionManual.objects.create(invitado=self.invitados[0])
        self.assertEqual(self.post(MASIVO)["enviados_exitosos"], 5)

    def test_con_ids_tampoco_se_repite(self):
        Envio.objects.create(invitado=self.invitados[0], canal="correo", estado=EstadoEnvio.ENVIADO)
        cuerpo = {"invitado_ids": self.ids}
        res = self.post(MASIVO, cuerpo)
        self.assertEqual((res["enviados_exitosos"], res["omitidos_ya_enviados"]), (4, 1))
        self.assertEqual(self.post(MASIVO, {**cuerpo, "omitir_enviados": False})["enviados_exitosos"], 5)

    def test_ids_no_validos_400(self):
        for ids in ("1", ["x"], [True], [1.5], [None]):
            self.assertIn("invitado_ids", self.post(MASIVO, {"invitado_ids": ids}, 400))
