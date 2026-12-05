"""
Freno para no tocar la base de PRODUCCIÓN por accidente desde una PC.

`manage.py` llama a `confirmar_si_produccion(argv)` antes de ejecutar el comando. Si la base resuelta
(DATABASE_URL o DB_*) es la de producción y el comando puede escribir en ella, exige `--prod` o que se
escriba "si" en la terminal. No aplica dentro de Railway (el pre-deploy corre `migrate` sin nadie delante)
ni a los comandos de solo lectura o que no usan la base.
"""
import os
import sys

# host:puerto (o solo host) del Postgres de producción, accesible desde fuera de Railway.
# Si Railway cambia el proxy, actualizar aquí o definir BD_HOSTS_PRODUCCION (separados por coma).
HOSTS_PRODUCCION_DEFECTO = "viaduct.proxy.rlwy.net:19968"

# No escriben en la base (o no la usan): no piden confirmación
COMANDOS_SEGUROS = {
    "help", "version", "check", "showmigrations", "sqlmigrate", "makemigrations",
    "diffsettings", "collectstatic", "findstatic",
}

BANDERA = "--prod"


def en_railway() -> bool:
    return any(os.getenv(v) for v in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_PROJECT_ID"))


def hosts_produccion() -> set:
    # Vacía cuenta como no definida: nunca se apaga la protección por dejar la variable en blanco
    valor = os.getenv("BD_HOSTS_PRODUCCION") or HOSTS_PRODUCCION_DEFECTO
    return {h.strip().lower() for h in valor.split(",") if h.strip()}


def es_produccion(db: dict) -> bool:
    host = (db.get("HOST") or "").strip().lower()
    puerto = str(db.get("PORT") or "").strip()
    if not host:
        return False
    protegidos = hosts_produccion()
    return host in protegidos or f"{host}:{puerto}" in protegidos


def _comando(argv) -> str:
    # Django siempre recibe el subcomando en argv[1]; con --help solo muestra la ayuda
    if len(argv) < 2 or argv[1].startswith("-") or "-h" in argv or "--help" in argv:
        return "help"
    return argv[1]


def confirmar_si_produccion(argv, db=None, entrada=None, interactivo=None) -> list:
    """
    Devuelve `argv` sin `--prod`. Si hay que frenar, termina el proceso (SystemExit con código 1).
    `db`, `entrada` e `interactivo` solo se pasan en los tests.
    """
    forzado = BANDERA in argv
    argv = [a for a in argv if a != BANDERA]
    comando = _comando(argv)
    if en_railway() or comando in COMANDOS_SEGUROS:
        return argv

    if db is None:
        from django.conf import settings
        db = settings.DATABASES["default"]
    if not es_produccion(db):
        return argv

    destino = f"{db.get('HOST')}:{db.get('PORT')}"
    aviso = f"ATENCIÓN: '{comando}' va a usar la base de PRODUCCIÓN ({destino}), con datos reales."
    if forzado:
        print(f"{aviso} Continuando por {BANDERA}.", file=sys.stderr)
        return argv

    interactivo = sys.stdin.isatty() if interactivo is None else interactivo
    if not interactivo:
        sys.stderr.write(f"{aviso}\nCancelado: sin terminal para confirmar. Agrega {BANDERA} si es intencional.\n")
        raise SystemExit(1)

    entrada = entrada or input
    try:
        respuesta = entrada(f"{aviso}\nEscribe 'si' para continuar: ").strip().lower()
    except (EOFError, KeyboardInterrupt):  # entrada cerrada o Ctrl+C
        respuesta = ""
        sys.stderr.write("\n")
    if respuesta not in ("si", "sí"):
        sys.stderr.write("Cancelado.\n")
        raise SystemExit(1)
    return argv
