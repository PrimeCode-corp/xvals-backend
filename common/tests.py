"""Tests de `common`: IP real del visitante, caché compartida del throttle y protección de la base de producción.

ThrottlePorIpTests, IpSesionLoginTests y DiagnosticoRedTests siguen en `api/tests.py`: ejercitan endpoints y helpers
de otras apps (login, roles); se moverán con ellas.
"""

import os
import shutil
import tempfile
import warnings
from unittest.mock import patch

from django.conf import settings as django_settings
from django.core.cache import caches
from django.core.cache.backends.filebased import FileBasedCache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from common.services.ip_cliente import ip_del_cliente, par_inmediato
from common.throttling import ip_de_meta
from core import settings as modulo_settings

IP_CF = "198.41.230.142"        # rango 198.41.128.0/17 de Cloudflare
IP_VISITANTE = "38.250.151.184"
IP_DIRECTA = "203.0.113.5"      # no es Cloudflare: alguien que entra directo a *.up.railway.app
IP_RAILWAY = "46.151.194.130"   # salto propio de Railway visto al final de X-Forwarded-For en QA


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
