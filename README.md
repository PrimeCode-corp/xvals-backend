# b-XVals - Backend Django REST Framework

Proyecto Backend para **XVals**, configurado con Django 5+, Django REST Framework, PostgreSQL y CORS habilitado para comunicarse con el frontend `f-XVals`.

## Estructura del Proyecto

```text
b-XVals/
├── api/                  # Aplicación de API REST (vistas, serializadores, rutas)
│   ├── admin.py
│   ├── apps.py
│   ├── models.py
│   ├── serializers.py
│   ├── urls.py
│   └── views.py
├── core/                 # Configuración principal de Django
│   ├── asgi.py
│   ├── settings.py       # Configuración con soporte PostgreSQL y CORS
│   ├── urls.py           # Enrutamiento principal (incluye /api/)
│   └── wsgi.py
├── venv/                 # Entorno virtual de Python
├── .env                  # Variables de entorno locales
├── .env.example          # Plantilla de variables de entorno
├── manage.py
└── requirements.txt      # Dependencias del proyecto
```

## Configuración y Ejecución

### 1. Activar Entorno Virtual

En PowerShell:
```powershell
cd "D:\PRIME CODE\XV\b-XVals"
.\venv\Scripts\Activate.ps1
```

### 2. Base de Datos (PostgreSQL)

Asegúrate de tener un servicio de PostgreSQL activo y una base de datos creada (por defecto `xvals_db`):
```sql
CREATE DATABASE xvals_db;
```

Si tus credenciales de PostgreSQL son diferentes, ajusta el archivo `.env`:
```env
DB_NAME=xvals_db
DB_USER=postgres
DB_PASSWORD=tu_contraseña
DB_HOST=localhost
DB_PORT=5432
```

> **Nota:** Si temporalmente no tienes PostgreSQL disponible y deseas probar la API en local, puedes cambiar en `.env`: `USE_SQLITE=True`.

### 3. Migraciones

```powershell
python manage.py makemigrations
python manage.py migrate
```

### 4. Iniciar Servidor de Desarrollo

```powershell
python manage.py runserver
```

El servidor estará disponible en: [http://127.0.0.1:8000/](http://127.0.0.1:8000/)  
Endpoint de prueba REST API: [http://127.0.0.1:8000/api/status/](http://127.0.0.1:8000/api/status/)
