"""Tests de `common`: IP real del visitante, caché compartida del throttle, protección de la base de producción,
salud del servicio (`/api/salud/`) y registro a consola.

ThrottlePorIpTests, IpSesionLoginTests y DiagnosticoRedTests siguen en `api/tests.py`: ejercitan endpoints y helpers
de otras apps (login, roles); se moverán con ellas.
"""

import logging
import os
import re
import shutil
import tempfile
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings as django_settings
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.cache import caches
from django.core.cache.backends.filebased import FileBasedCache
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase, override_settings
from django.utils.translation import gettext
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from common.pruebas import (
    CASOS_PG, IP_CF, IP_DIRECTA, IP_RAILWAY, IP_VISITANTE, VALORES_INVENTADOS_PG, provocar_errores_postgresql,
)
from common.services import salud_service
from common.services.ip_cliente import ip_del_cliente, par_inmediato
from core.registro import FormatoConsola, enmascarar, enmascarar_tokens
from common.throttling import ip_de_meta
from core import settings as modulo_settings
from core.locale import compilar


class ProteccionBdProduccionTests(TestCase):
    """`manage.py` frena los comandos que escriben en la base de producción desde fuera de Railway."""
    PROD = {"HOST": "viaduct.proxy.rlwy.net", "PORT": "19968"}
    QA = {"HOST": "roundhouse.proxy.rlwy.net", "PORT": "16940"}

    def setUp(self):
        from core import proteccion_bd
        self.p = proteccion_bd
        for var in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_PROJECT_ID", "BD_HOSTS_PRODUCCION"):
            patcher = patch.dict("os.environ", {var: ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_qa_y_comandos_seguros_pasan_sin_preguntar(self):
        self.assertEqual(self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.QA), ["manage.py", "migrate"])
        for comando in ("showmigrations", "check", "makemigrations"):
            self.p.confirmar_si_produccion(["manage.py", comando], db=self.PROD, interactivo=False)
        self.p.confirmar_si_produccion(["manage.py", "migrate", "--help"], db=self.PROD, interactivo=False)

    def test_produccion_sin_terminal_se_cancela(self):
        with self.assertRaises(SystemExit):
            self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.PROD, interactivo=False)

    def test_produccion_con_bandera_continua_y_la_quita(self):
        argv = self.p.confirmar_si_produccion(["manage.py", "migrate", "--prod"], db=self.PROD, interactivo=False)
        self.assertEqual(argv, ["manage.py", "migrate"])

    def test_produccion_confirmando_en_terminal(self):
        argv = self.p.confirmar_si_produccion(["manage.py", "shell"], db=self.PROD, interactivo=True,
                                              entrada=lambda _: "sí")
        self.assertEqual(argv, ["manage.py", "shell"])
        with self.assertRaises(SystemExit):
            self.p.confirmar_si_produccion(["manage.py", "shell"], db=self.PROD, interactivo=True,
                                           entrada=lambda _: "no")

    def test_en_railway_no_pregunta(self):
        with patch.dict("os.environ", {"RAILWAY_ENVIRONMENT": "production"}):
            self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.PROD, interactivo=False)

    def test_hosts_configurables(self):
        with patch.dict("os.environ", {"BD_HOSTS_PRODUCCION": "otro.host:5432"}):
            self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.PROD, interactivo=False)
            with self.assertRaises(SystemExit):
                self.p.confirmar_si_produccion(["manage.py", "migrate"], db={"HOST": "otro.host", "PORT": 5432},
                                               interactivo=False)


class CacheCompartidaThrottleTests(TestCase):
    """Producción usa FileBasedCache (compartida entre workers); aquí en una carpeta temporal en el disco del repo."""

    def setUp(self):
        # Carpeta en el mismo disco que el proyecto (no en C:, que suele estar lleno); se borra al terminar
        self.carpeta = tempfile.mkdtemp(prefix=".cache-test-", dir=django_settings.BASE_DIR)
        self.addCleanup(shutil.rmtree, self.carpeta, ignore_errors=True)

    def _caches(self):
        return {"default": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": self.carpeta,
            "OPTIONS": {"MAX_ENTRIES": 5000},
        }}

    def test_throttle_login_429_con_cache_en_disco(self):
        with override_settings(CACHES=self._caches()):
            self.assertIsInstance(caches["default"], FileBasedCache)
            cliente = APIClient()
            with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
                for _ in range(2):
                    res = cliente.post("/api/auth/login", {"username": "nadie", "password": "x"}, format="json")
                    self.assertNotEqual(res.status_code, 429)
                res = cliente.post("/api/auth/login", {"username": "nadie", "password": "x"}, format="json")
            self.assertEqual(res.status_code, 429)
            self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")
            # El contador vive en disco: otro "proceso" (otra instancia del backend) lo ve
            otra = FileBasedCache(self.carpeta, {"OPTIONS": {"MAX_ENTRIES": 5000}})
            self.assertEqual(len(otra.get("throttle_login_127.0.0.1")), 2)

    def test_seleccion_carpeta_escribible(self):
        with patch.dict(os.environ, {"CACHE_DIR": self.carpeta}):
            config = modulo_settings._cache_en_disco()
        self.assertEqual(config["BACKEND"], "django.core.cache.backends.filebased.FileBasedCache")
        self.assertEqual(config["LOCATION"], self.carpeta)
        self.assertEqual(config["OPTIONS"], {"MAX_ENTRIES": 5000})
        self.assertEqual(os.listdir(self.carpeta), [])  # la prueba de escritura no deja archivos

    def test_seleccion_carpeta_no_escribible_vuelve_a_locmem(self):
        archivo = os.path.join(self.carpeta, "no-es-carpeta")
        open(archivo, "w").close()
        with patch.dict(os.environ, {"CACHE_DIR": os.path.join(archivo, "sub")}), \
                warnings.catch_warnings(record=True) as avisos:
            warnings.simplefilter("always")
            self.assertIsNone(modulo_settings._cache_en_disco())
        self.assertTrue(any("LocMemCache" in str(a.message) for a in avisos))


class IpClienteTests(TestCase):
    def test_par_cloudflare_usa_cf_connecting_ip(self):
        self.assertEqual(ip_del_cliente("10.0.0.1", "", IP_VISITANTE, x_real_ip=IP_CF), IP_VISITANTE)
        self.assertEqual(ip_del_cliente("10.0.0.1", IP_CF, IP_VISITANTE), IP_VISITANTE)

    def test_caso_qa_x_real_ip_cloudflare_y_salto_de_railway(self):
        # Lo observado en QA: XFF "<CF>, <Railway>"; la última entrada NO es el par
        self.assertEqual(ip_del_cliente("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_VISITANTE, x_real_ip=IP_CF),
                         IP_VISITANTE)
        self.assertEqual(ip_del_cliente("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_VISITANTE), IP_VISITANTE)

    def test_par_no_cloudflare_ignora_cf_connecting_ip(self):
        self.assertEqual(ip_del_cliente("10.0.0.1", IP_DIRECTA, "1.2.3.4"), IP_DIRECTA)
        self.assertEqual(ip_del_cliente("10.0.0.1", IP_CF, "1.2.3.4", x_real_ip=IP_DIRECTA), IP_DIRECTA)

    def test_cf_connecting_ip_basura_usa_el_par(self):
        for basura in ("", "no-es-ip", "1.2.3.4, 5.6.7.8", "999.1.1.1"):
            self.assertEqual(ip_del_cliente("10.0.0.1", "", basura, x_real_ip=IP_CF), IP_CF)

    def test_orden_del_par_x_real_ip_luego_primera_de_xff_luego_remote_addr(self):
        self.assertEqual(str(par_inmediato("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_DIRECTA)), IP_DIRECTA)
        self.assertEqual(str(par_inmediato("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", "")), IP_CF)
        self.assertEqual(str(par_inmediato("10.0.0.1", "", "")), "10.0.0.1")

    def test_x_real_ip_basura_usa_primera_de_xff(self):
        self.assertEqual(ip_del_cliente("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_VISITANTE, x_real_ip="basura"),
                         IP_VISITANTE)
        self.assertEqual(str(par_inmediato("10.0.0.1", f"{IP_DIRECTA}, {IP_CF}", "no-ip")), IP_DIRECTA)

    def test_primera_de_xff_invalida_usa_remote_addr(self):
        self.assertEqual(ip_del_cliente(IP_DIRECTA, f"basura, {IP_CF}", IP_VISITANTE), IP_DIRECTA)

    def test_sin_cabeceras_usa_remote_addr(self):
        self.assertEqual(ip_del_cliente(IP_DIRECTA), IP_DIRECTA)
        self.assertEqual(ip_del_cliente(IP_CF, "", IP_VISITANTE), IP_VISITANTE)  # par Cloudflare por REMOTE_ADDR
        self.assertIsNone(ip_del_cliente("", "", ""))

    def test_ipv6(self):
        self.assertEqual(ip_del_cliente("", "", "2001:db8::5", x_real_ip="2606:4700::6810:1"), "2001:db8::5")
        self.assertEqual(ip_del_cliente("", "", "2001:db8::5", x_real_ip="2001:db8::1"), "2001:db8::1")
        self.assertEqual(ip_del_cliente("", IP_CF, "2803:a3e0:11eb:3870::1"), "2803:a3e0:11eb:3870::1")
        # IPv4 mapeada en IPv6 se trata como IPv4 (también para el rango de Cloudflare)
        self.assertEqual(ip_del_cliente(f"::ffff:{IP_CF}", "", IP_VISITANTE), IP_VISITANTE)

    def test_proxies_confiables(self):
        self.assertEqual(ip_del_cliente("", "10.1.2.3", IP_VISITANTE), "10.1.2.3")
        self.assertEqual(ip_del_cliente("", "10.1.2.3", IP_VISITANTE, ("10.0.0.0/8",)), IP_VISITANTE)
        # Un rango inválido se ignora sin romper el resto
        self.assertEqual(ip_del_cliente("", "10.1.2.3", IP_VISITANTE, ("no-es-cidr", "10.0.0.0/8")), IP_VISITANTE)

    @override_settings(PROXIES_CONFIABLES=("10.0.0.0/8",))
    def test_proxies_confiables_desde_settings(self):
        meta = {"REMOTE_ADDR": "1.1.1.1", "HTTP_X_REAL_IP": "10.1.2.3", "HTTP_X_FORWARDED_FOR": IP_DIRECTA,
                "HTTP_CF_CONNECTING_IP": IP_VISITANTE}
        self.assertEqual(ip_de_meta(meta), IP_VISITANTE)


PLAN = "common.services.salud_service.MigrationExecutor.migration_plan"


def plan_con(*nombres):
    """Plan de `MigrationExecutor` con esas migraciones de `api` sin aplicar."""
    return [(SimpleNamespace(app_label="api", name=nombre), False) for nombre in nombres]


@override_settings(API_REQUIERE_TOKEN=True)
class SaludTests(TestCase):
    """`GET /api/salud/`: 503 si la base no responde o si este código tiene migraciones sin aplicar."""

    def setUp(self):
        salud_service.reiniciar()
        self.addCleanup(salud_service.reiniciar)
        self.client = APIClient()

    def salud(self):
        return self.client.get("/api/salud/")

    def test_todo_aplicado_200_con_el_cuerpo_de_siempre_y_sin_bearer(self):
        res = self.salud()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True})

    def test_migraciones_pendientes_503_con_el_numero_y_sin_nombres(self):
        with patch(PLAN, return_value=plan_con("0031_inscripcion_panel", "0032_otra")), \
                self.assertLogs("common.services.salud_service", level="WARNING") as registro:
            res = self.salud()
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json(), {"ok": False, "motivo": "migraciones_pendientes",
                                      "error": "Hay migraciones de la base de datos sin aplicar.", "pendientes": 2})
        self.assertNotIn("0031", res.content.decode())
        # Los nombres quedan en el registro del servidor, que es donde se busca por qué falló el deploy
        self.assertIn("api.0031_inscripcion_panel, api.0032_otra", registro.output[0])

    def test_base_caida_503_sin_datos_de_conexion(self):
        error = OperationalError('connection to server at "bd.example.com", port 5432 failed: FATAL: user "admin"')
        with patch.object(connection, "ensure_connection", side_effect=error), \
                self.assertLogs("common.services.salud_service", level="WARNING") as registro:
            res = self.salud()
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json(), {"ok": False, "motivo": "base_no_disponible",
                                      "error": "La base de datos no responde."})
        self.assertNotIn("bd.example.com", res.content.decode() + registro.output[0])

    def test_base_que_cae_al_leer_las_migraciones_503_y_no_se_recuerda(self):
        with patch("common.services.salud_service.MigrationExecutor", side_effect=OperationalError("caída")), \
                self.assertLogs("common.services.salud_service", level="WARNING"):
            res = self.salud()
        self.assertEqual((res.status_code, res.json()["motivo"]), (503, "base_no_disponible"))
        self.assertEqual(self.salud().status_code, 200)

    def test_tras_un_200_no_se_vuelve_a_consultar(self):
        self.assertEqual(self.salud().status_code, 200)
        with patch(PLAN, return_value=plan_con("0099_nueva")) as plan, self.assertNumQueries(0):
            self.assertEqual(self.salud().status_code, 200)
        plan.assert_not_called()

    def test_de_503_pasa_a_200_cuando_deja_de_haber_pendientes(self):
        with patch.object(salud_service, "SEGUNDOS_ENTRE_COMPROBACIONES", 0):
            with patch(PLAN, return_value=plan_con("0099_nueva")), \
                    self.assertLogs("common.services.salud_service", level="WARNING"):
                self.assertEqual(self.salud().status_code, 503)
            self.assertEqual(self.salud().json(), {"ok": True})  # alguien migró a mano: se recupera solo

    def test_con_pendientes_vuelve_a_comprobar_solo_pasada_la_espera(self):
        with patch(PLAN, return_value=plan_con("0099_nueva")) as plan, \
                patch("common.services.salud_service.monotonic", side_effect=[100.0, 102.0, 105.5]), \
                self.assertLogs("common.services.salud_service", level="WARNING"):
            respuestas = [self.salud() for _ in range(3)]
        self.assertEqual([r.status_code for r in respuestas], [503, 503, 503])
        self.assertEqual(respuestas[1].json()["pendientes"], 1)  # la respuesta recordada lleva el mismo cuerpo
        self.assertEqual(plan.call_count, 2)  # a los 2 s no; a los 5,5 s sí

    def test_base_con_migraciones_que_este_codigo_no_conoce_sigue_en_200(self):
        # Un rollback: código anterior sobre una base migrada por uno más nuevo
        MigrationRecorder(connection).record_applied("api", "9999_de_un_codigo_mas_nuevo")
        self.assertEqual(self.salud().json(), {"ok": True})


# Errores de restricción tal como los entrega PostgreSQL al proyecto (`str()` de la excepción de Django sobre la
# de psycopg). Capturados de un servidor real, no escritos a mano: PostgreSQL 18.7 (base de QA),
# lc_messages = en_US.utf8, el 2026-12-08, en tablas temporales y con valores inventados. Para regenerarlos, con
# `DATABASE_URL` apuntando a una base PostgreSQL que no sea producción (nada queda escrito: tablas `ON COMMIT DROP`
# dentro de una transacción que se deshace):
#   python manage.py shell -c "from common.pruebas import capturar_errores_postgresql as c; print(c())"
# Con otro idioma de mensajes (`lc_messages`) las marcas "Key (" y "Failing row contains" no aparecerían y el
# formateador no taparía nada: lo detecta `test_guarda_postgresql_los_errores_del_servidor_salen_sin_valores`.
ERRORES_PG_REALES = {
    "unica_simple": (
        'duplicate key value violates unique constraint "xv_tmp_invitado_documento_key"\n'
        'DETAIL:  Key (documento)=(45678912) already exists.'
    ),
    "unica_compuesta": (
        'duplicate key value violates unique constraint "xv_tmp_evento_nombres"\n'
        'DETAIL:  Key (evento_id, nombres)=(7310, Ana (hija), Quispe) already exists.'
    ),
    "valor_con_parentesis_y_comas": (
        'duplicate key value violates unique constraint "xv_tmp_invitado_documento_key"\n'
        'DETAIL:  Key (documento)=(CE (antiguo), 001234567) already exists.'
    ),
    "indice_sobre_expresion": (
        'duplicate key value violates unique constraint "xv_tmp_correo"\n'
        'DETAIL:  Key (lower(correo))=(ana.quispe@correo.com) already exists.'
    ),
    "foranea_inexistente": (
        'insert or update on table "xv_tmp_invitado" '
        'violates foreign key constraint "xv_tmp_invitado_evento_id_fkey"\n'
        'DETAIL:  Key (evento_id)=(7399) is not present in table "xv_tmp_evento".'
    ),
    "not_null": (
        'null value in column "nombres" of relation "xv_tmp_invitado" violates not-null constraint\n'
        'DETAIL:  Failing row contains (15, 7310, 45678912, null, ana.quispe@correo.com, +51987654321, 20).'
    ),
    "check": (
        'new row for relation "xv_tmp_invitado" violates check constraint "xv_tmp_edad_positiva"\n'
        'DETAIL:  Failing row contains (16, 7310, 45678912, Otro, ana.quispe@correo.com, +51987654321, -5).'
    ),
    "borrado_referenciado": (
        'update or delete on table "xv_tmp_evento" '
        'violates foreign key constraint "xv_tmp_invitado_evento_id_fkey" on table "xv_tmp_invitado"\n'
        'DETAIL:  Key (id)=(7310) is still referenced from table "xv_tmp_invitado".'
    ),
}
# Lo que debe salir por consola: la clave o la fila, sin ningún valor
ERRORES_PG_LIMPIOS = {
    "unica_simple": "Key (documento)=(***) already exists.",
    "unica_compuesta": "Key (evento_id, nombres)=(***) already exists.",
    "valor_con_parentesis_y_comas": "Key (documento)=(***) already exists.",
    "indice_sobre_expresion": "Key (lower(correo))=(***) already exists.",
    "foranea_inexistente": 'Key (evento_id)=(***) is not present in table "xv_tmp_evento".',
    "not_null": "Failing row contains (***)",
    "check": "Failing row contains (***)",
    "borrado_referenciado": 'Key (id)=(***) is still referenced from table "xv_tmp_invitado".',
}


class RegistroConsolaTests(TestCase):
    """`LOGGING`: todo a consola con fecha, nivel y logger; los 500 con su traza; nunca el token del invitado, los
    valores que cita PostgreSQL en sus errores ni un correo completo."""
    TOKEN = "AbCdEfGhIjKlMnOpQrStUv"

    def formato(self):
        # El formateador real del handler de consola (el que arma `LOGGING`)
        return logging.getLogger().handlers[0].formatter

    def test_configuracion(self):
        config = django_settings.LOGGING
        self.assertFalse(config["disable_existing_loggers"])
        self.assertEqual(list(config["handlers"]), ["consola"])  # sin mail_admins
        self.assertEqual(config["handlers"]["consola"]["class"], "logging.StreamHandler")  # stderr
        self.assertEqual(config["root"]["handlers"], ["consola"])
        django = logging.getLogger("django")
        self.assertEqual([h.get_name() for h in django.handlers], ["consola"])
        self.assertFalse(django.propagate)  # una sola línea por evento
        self.assertIsInstance(django.handlers[0].formatter, FormatoConsola)
        # El DEBUG de Django (SQL con valores) y el de urllib3 (URL completas) no se abren con LOG_LEVEL
        self.assertGreaterEqual(django.level, logging.INFO)
        self.assertGreaterEqual(logging.getLogger("urllib3").level, logging.WARNING)

    def test_enmascara_el_token_del_invitado_y_los_enlaces(self):
        t = self.TOKEN
        self.assertEqual(enmascarar_tokens(f"Not Found: /api/invitacion/{t}/otp/verificar/"),
                         "Not Found: /api/invitacion/AbCd***/otp/verificar/")
        self.assertEqual(enmascarar_tokens(f"/api/invitados/token/{t}/"), "/api/invitados/token/AbCd***/")
        self.assertEqual(enmascarar_tokens(f"https://www.xvals.net/i/{t}/confirmar"),
                         "https://www.xvals.net/i/AbCd***/confirmar")
        self.assertEqual(enmascarar_tokens(f"https://panel.xvals.net/restablecer/{t}"),
                         "https://panel.xvals.net/restablecer/AbCd***")
        for intacto in ("Bad Request: /api/invitados/15/inscribir/", "Unauthorized: /api/invitados/",
                        "Bad Request: /api/invitados/importar/", "Not Found: /api/invitacion/"):
            self.assertEqual(enmascarar_tokens(intacto), intacto)

    def test_errores_reales_de_postgresql_sin_sus_valores(self):
        self.assertEqual(set(ERRORES_PG_REALES), set(CASOS_PG))  # un caso nuevo del guarda necesita su captura
        for caso, texto in ERRORES_PG_REALES.items():
            with self.subTest(caso=caso):
                self.assertTrue(any(valor in texto for valor in VALORES_INVENTADOS_PG))  # el servidor sí lo cita
                primera, detalle = texto.split("\nDETAIL:  ")
                limpio = enmascarar(texto)
                # La primera línea (restricción, tabla, columna) queda intacta: es lo que sirve para depurar
                self.assertEqual(limpio, f"{primera}\nDETAIL:  {ERRORES_PG_LIMPIOS[caso]}")
                for valor in VALORES_INVENTADOS_PG:
                    self.assertNotIn(valor, limpio)

    def test_fila_fallida_solo_recorta_su_linea_dentro_de_una_traza(self):
        traza = (f"django.db.utils.IntegrityError: {ERRORES_PG_REALES['not_null']}\n\n"
                 "The above exception was the direct cause of the following exception:\n")
        self.assertEqual(enmascarar(traza),
                         'django.db.utils.IntegrityError: null value in column "nombres" of relation '
                         '"xv_tmp_invitado" violates not-null constraint\nDETAIL:  Failing row contains (***)\n\n'
                         "The above exception was the direct cause of the following exception:\n")

    @unittest.skipUnless(connection.vendor == "postgresql", "Solo con una base PostgreSQL (en SQLite se salta)")
    def test_guarda_postgresql_los_errores_del_servidor_salen_sin_valores(self):
        """Provoca los errores en el servidor de la base de tests (tablas temporales, dentro de la transacción del
        test, que se deshace) y comprueba que el formateador sigue tapando lo que cita: un cambio de formato en
        una versión futura de PostgreSQL, o un `lc_messages` que no sea inglés, se ve aquí en rojo."""
        errores = provocar_errores_postgresql()
        self.assertEqual(set(errores), set(CASOS_PG))
        for caso, texto in errores.items():
            with self.subTest(caso=caso):
                self.assertTrue(any(valor in texto for valor in VALORES_INVENTADOS_PG), texto)
                limpio = enmascarar(texto)
                self.assertIn("(***)", limpio)
                for valor in VALORES_INVENTADOS_PG:
                    self.assertNotIn(valor, limpio)

    def test_correo_dentro_del_error_de_un_proveedor(self):
        self.assertEqual(
            enmascarar("No se pudo enviar el código 2FA (usuario 7): 'to' address is invalid: maria.lopez@correo.com; "
                       "reply_to: x@y.pe."),
            "No se pudo enviar el código 2FA (usuario 7): 'to' address is invalid: ma*********@correo.com; "
            "reply_to: x***@y.pe.")

    def test_lineas_normales_no_cambian(self):
        for intacta in (
            "2026-12-08 20:49:41,949 INFO invitations.services.inscripcion_service: Inscripción manual del invitado "
            "57 (respuesta 1203) por el usuario 4 desde 190.235.10.7",
            "Meta rechazó el OTP (codigo_verificacion, es_PE, 132001)",
            "Error de comunicación con Meta: POST https://graph.facebook.com/v21.0/123456789012345/messages",
            "Bloqueo temporal (login): clave sin cuenta (huella 1a2b3c4d), ip 190.235.10.7.",
            '  File "/app/invitations/services/invitacion_service.py", line 74, in obtener_invitacion',
            "    @override_settings(API_REQUIERE_TOKEN=False)",
        ):
            self.assertEqual(enmascarar(intacta), intacta)

    def test_el_formateador_aplica_todo_a_la_traza(self):
        try:
            raise ValueError("Key (correo)=(ana@correo.com) already exists.")
        except ValueError:
            import sys
            registro = logging.LogRecord("django.request", logging.ERROR, __file__, 1,
                                         "Internal Server Error: %s", (f"/api/invitacion/{self.TOKEN}/",),
                                         sys.exc_info())
        linea = self.formato().format(registro)
        self.assertIn("Internal Server Error: /api/invitacion/AbCd***/", linea)
        self.assertIn("ValueError: Key (correo)=(***) already exists.", linea)
        self.assertNotIn("ana@correo.com", linea)

    @override_settings(API_REQUIERE_TOKEN=False)
    def test_un_404_de_la_invitacion_sale_sin_el_token(self):
        with self.assertLogs("django.request", level="WARNING") as registro:
            self.assertEqual(APIClient().get(f"/api/invitacion/{self.TOKEN}/").status_code, 404)
        linea = self.formato().format(registro.records[0])
        self.assertRegex(linea, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} WARNING django\.request: Not Found: ")
        self.assertIn("/api/invitacion/AbCd***/", linea)
        self.assertNotIn(self.TOKEN, linea)

    def test_un_500_sale_con_su_traza(self):
        cliente = APIClient(raise_request_exception=False)
        with patch("common.views.salud_service.comprobar", side_effect=RuntimeError("fallo inesperado")), \
                self.assertLogs("django.request", level="ERROR") as registro:
            self.assertEqual(cliente.get("/api/salud/").status_code, 500)
        linea = self.formato().format(registro.records[0])
        self.assertIn(" ERROR django.request: Internal Server Error: /api/salud/", linea)
        self.assertIn("Traceback (most recent call last)", linea)
        self.assertIn("RuntimeError: fallo inesperado", linea)


class TextosEnTuteoTests(TestCase):
    """`core/locale/es`: los textos por defecto de Django y DRF que llegan a las personas tutean."""

    def test_catalogo_compilado_y_vigente(self):
        textos = compilar.leer()
        self.assertEqual(compilar.MO.read_bytes(), compilar.compilar(textos), "Falta: python core/locale/compilar.py")
        textos.pop("")
        for original, texto in textos.items():
            self.assertEqual(gettext(original), texto)
            self.assertEqual(set(re.findall(r"{\w+}", original)), set(re.findall(r"{\w+}", texto)), original)

    def test_mensajes_de_drf_y_de_usuario(self):
        """Contra las clases reales: falla si una versión nueva de Django o DRF cambia el texto original."""
        for campo, valor, texto in (
                (serializers.URLField(), "x", "Ingresa una URL válida."),
                (serializers.EmailField(), "x", "Ingresa un correo electrónico válido."),
                (serializers.IntegerField(), "x", "Ingresa un número entero válido."),
                (serializers.IntegerField(max_value=5), 6, "Ingresa un valor menor o igual a 5."),
                (serializers.IntegerField(min_value=1), 0, "Ingresa un valor mayor o igual a 1."),
                (serializers.CharField(max_length=3), "abcd", "Este campo admite hasta 3 caracteres."),
                (serializers.DateField(), "x", "Fecha no válida. Usa uno de estos formatos: YYYY-MM-DD."),
                (serializers.TimeField(), "x", "Hora no válida. Usa uno de estos formatos: hh:mm[:ss[.uuuuuu]]."),
                (serializers.DateTimeField(), "x", "Fecha y hora no válidas. Usa uno de estos formatos: ")):
            with self.assertRaises(serializers.ValidationError) as e:
                campo.run_validation(valor)
            self.assertTrue(str(e.exception.detail[0]).startswith(texto), e.exception.detail)
        self.assertEqual(str(PermissionDenied().detail), "No tienes permiso para realizar esta acción.")
        with self.assertRaises(ValidationError) as e:
            UnicodeUsernameValidator()("a b")
        self.assertEqual(e.exception.messages, ["Ingresa un usuario válido: solo letras, números y los caracteres @/./+/-/_"])
