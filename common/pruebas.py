"""Datos de prueba compartidos por los tests de varias apps (no es un módulo de tests: el descubrimiento no lo
registra). Direcciones IP de los tests de IP real, throttle y sesiones, y los errores de restricción que cita
PostgreSQL (para el formateador del registro, `core.registro`)."""

from django.db import DatabaseError, connection, transaction

IP_CF = "198.41.230.142"        # rango 198.41.128.0/17 de Cloudflare
IP_CF_2 = "162.158.10.20"       # rango 162.158.0.0/15 de Cloudflare
IP_VISITANTE = "38.250.151.184"
IP_DIRECTA = "203.0.113.5"      # no es Cloudflare: alguien que entra directo a *.up.railway.app
IP_RAILWAY = "46.151.194.130"   # salto propio de Railway visto al final de X-Forwarded-For en QA


# --------------------------------------------------------------------------- Errores de restricción de PostgreSQL

# Valores inventados que PostgreSQL cita en sus errores: ninguno puede quedar tras `core.registro.enmascarar`
VALORES_INVENTADOS_PG = ("45678912", "CE (antiguo), 001234567", "Ana (hija), Quispe", "ana.quispe@correo.com",
                         "+51987654321", "7310", "7399")

_TABLAS_PG = (
    "CREATE TEMP TABLE xv_tmp_evento (id integer PRIMARY KEY) ON COMMIT DROP",
    """CREATE TEMP TABLE xv_tmp_invitado (
        id integer PRIMARY KEY,
        evento_id integer NOT NULL REFERENCES xv_tmp_evento (id),
        documento text UNIQUE,
        nombres text NOT NULL,
        correo text,
        celular text,
        edad integer CONSTRAINT xv_tmp_edad_positiva CHECK (edad > 0),
        CONSTRAINT xv_tmp_evento_nombres UNIQUE (evento_id, nombres)
    ) ON COMMIT DROP""",
    "CREATE UNIQUE INDEX xv_tmp_correo ON xv_tmp_invitado (lower(correo))",
    "INSERT INTO xv_tmp_evento (id) VALUES (7310)",
    """INSERT INTO xv_tmp_invitado (id, evento_id, documento, nombres, correo, celular, edad)
       VALUES (1, 7310, '45678912', 'Ana (hija), Quispe', 'ana.quispe@correo.com', '+51987654321', 15),
              (2, 7310, 'CE (antiguo), 001234567', 'Luis', NULL, NULL, 40)""",
)
_INSERTAR_PG = ("INSERT INTO xv_tmp_invitado (id, evento_id, documento, nombres, correo, celular, edad) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)")
# caso → (SQL, parámetros) que viola una restricción
CASOS_PG = {
    "unica_simple": (_INSERTAR_PG, (10, 7310, "45678912", "Otro", None, None, 20)),
    "unica_compuesta": (_INSERTAR_PG, (11, 7310, None, "Ana (hija), Quispe", None, None, 20)),
    "valor_con_parentesis_y_comas": (_INSERTAR_PG, (12, 7310, "CE (antiguo), 001234567", "Otro", None, None, 20)),
    "indice_sobre_expresion": (_INSERTAR_PG, (13, 7310, None, "Otro", "Ana.Quispe@correo.com", None, 20)),
    "foranea_inexistente": (_INSERTAR_PG, (14, 7399, None, "Otro", None, None, 20)),
    "not_null": (_INSERTAR_PG, (15, 7310, "45678912", None, "ana.quispe@correo.com", "+51987654321", 20)),
    "check": (_INSERTAR_PG, (16, 7310, "45678912", "Otro", "ana.quispe@correo.com", "+51987654321", -5)),
    "borrado_referenciado": ("DELETE FROM xv_tmp_evento WHERE id = %s", (7310,)),
}


def provocar_errores_postgresql() -> dict:
    """{caso: str(excepción)} con los errores de restricción tal como los ve el proyecto (la excepción de Django
    sobre la de psycopg). Solo PostgreSQL, y siempre dentro de un `transaction.atomic()` que termina en rollback:
    todo ocurre en tablas temporales (`ON COMMIT DROP`) con valores inventados, sin tocar ninguna tabla real."""
    if connection.vendor != "postgresql" or not connection.in_atomic_block:
        raise RuntimeError("provocar_errores_postgresql: solo en PostgreSQL y dentro de transaction.atomic().")
    errores = {}
    with connection.cursor() as cursor:
        for sql in _TABLAS_PG:
            cursor.execute(sql)
        for caso, (sql, parametros) in CASOS_PG.items():
            try:
                with transaction.atomic():  # savepoint: el error no aborta la transacción de fuera
                    cursor.execute(sql, parametros)
            except DatabaseError as exc:
                errores[caso] = str(exc)
            else:
                raise AssertionError(f"provocar_errores_postgresql: el caso {caso!r} no falló.")
    return errores


def capturar_errores_postgresql() -> dict:
    """Los mismos errores fuera de un test (para regenerar `ERRORES_PG_REALES` de `common/tests.py`): abre su
    propia transacción y la deshace, así que no deja nada en la base."""
    with transaction.atomic():
        errores = provocar_errores_postgresql()
        transaction.set_rollback(True)
    return errores
