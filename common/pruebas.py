"""Datos de prueba compartidos por los tests de varias apps (no es un módulo de tests: el descubrimiento no lo
registra). Direcciones IP de los tests de IP real, throttle y sesiones."""

IP_CF = "198.41.230.142"        # rango 198.41.128.0/17 de Cloudflare
IP_CF_2 = "162.158.10.20"       # rango 162.158.0.0/15 de Cloudflare
IP_VISITANTE = "38.250.151.184"
IP_DIRECTA = "203.0.113.5"      # no es Cloudflare: alguien que entra directo a *.up.railway.app
IP_RAILWAY = "46.151.194.130"   # salto propio de Railway visto al final de X-Forwarded-For en QA
