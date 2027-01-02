from django.urls import path, re_path
from common.views import DiagnosticoRedView, SaludView
from security.views import (
    CuentaCerrarOtrasSesionesView,
    CuentaDosPasosConfirmarView,
    CuentaDosPasosDesactivarView,
    CuentaDosPasosSolicitarView,
    CuentaPasswordView,
    CuentaSesionDetalleView,
    CuentaSesionesView,
    CuentaView,
    LoginView,
    LogoutView,
    OlvidePasswordView,
    Reenviar2FAView,
    RefreshView,
    RestablecerPasswordView,
    TokenClienteView,
    UsuarioCerrarSesionesView,
    UsuarioDetalleView,
    UsuarioReenviarInvitacionView,
    UsuariosView,
    ValidarRecuperacionView,
    Verificar2FAView,
)
from messaging.views import (
    ConfiguracionCorreoView, ConfiguracionWABAView, CorreoTestView, MetaWebhookView, WABATestConnectionView,
)
from invitations.views.panel import (
    AcompanantesView,
    api_status,
    CancelarInvitadoView,
    ChatAssistantView,
    ConfiguracionPanelView,
    EliminarInvitadosView,
    ColumnasExportacionView,
    ExportarInvitadosExcelView,
    ImportarInvitadosExcelView,
    InvitadoByTokenView,
    InvitadoDetailView,
    InvitadoListCreateView,
    InvitadosEliminadosView,
    LimpiarRespuestaView,
    ReactivarInvitadoView,
    InscripcionInvitadoView,
    InscribirInvitadoView,
    RespuestasInvitadoView,
    RestaurarInvitadosView,
    RestaurarRespuestaView,
    RevertirRespuestaView,
)
from invitations.views.envios import (
    AvisarDatosView,
    ContinuarLoteView,
    EnviarInvitacionCorreoView,
    EnvioWhatsappRetiradoView,
    InvitacionManualView,
    EnviarMasivoCorreoView,
    EnvioListView,
    InvitadoMensajesView,
    LoteListView,
    PedirDatosFaltantesView,
    SimularRespuestaInvitadoView,
)
from invitations.views.asistencia import AsistenciaView, IngresoInvitadoView
from invitations.views.eventos import (
    CredencialEventoView, DesvincularEventoView, EventoDetailView, EventoListCreateView, EventosEliminadosView,
    InvitacionWebView, RechazarDesvinculacionView, ReportarDesvinculacionView, RestaurarEventoView, RevocarCredencialView,
    RotarCredencialView, SolicitarDesvinculacionView,
)
from invitations.views.mesas import AsignarMesaView, MesaDetailView, MesaListCreateView
from invitations.views.soporte import BuscarReferenciaView
from invitations.views.publica import (
    InvitacionDatosView,
    InvitacionOtpVerificarView,
    InvitacionOtpView,
    InvitacionPermisoView,
    InvitacionPublicaView,
    RespuestaInvitacionView,
    TarjetaView,
)

urlpatterns = [
    # Invitación pública (Bearer de cliente de la API; datos sensibles tras el OTP)
    path('invitacion/<str:token>/', InvitacionPublicaView.as_view(), name='invitacion-publica'),
    path('invitacion/<str:token>/otp/', InvitacionOtpView.as_view(), name='invitacion-otp'),
    path('invitacion/<str:token>/otp/verificar/', InvitacionOtpVerificarView.as_view(), name='invitacion-otp-verificar'),
    path('invitacion/<str:token>/permiso/', InvitacionPermisoView.as_view(), name='invitacion-permiso'),
    # El invitado completa los datos obligatorios que le faltan (Bearer = permiso del OTP; no lo consume)
    path('invitacion/<str:token>/datos/', InvitacionDatosView.as_view(), name='invitacion-datos'),
    # Lo que la tarjeta de un quinceaños muestra solo con su credencial
    path('tarjeta/', TarjetaView.as_view(), name='tarjeta'),
    path('respuestas/', RespuestaInvitacionView.as_view(), name='respuestas'),

    # Sesión del panel
    re_path(r'^auth/login/?$', LoginView.as_view(), name='auth-login'),
    re_path(r'^auth/logout/?$', LogoutView.as_view(), name='auth-logout'),
    re_path(r'^auth/refresh/?$', RefreshView.as_view(), name='auth-refresh'),
    # Segundo factor por correo (AUTH_2FA_ACTIVO) y recuperación de contraseña: abiertos, con límite por IP
    re_path(r'^auth/2fa/verificar/?$', Verificar2FAView.as_view(), name='auth-2fa-verificar'),
    re_path(r'^auth/2fa/reenviar/?$', Reenviar2FAView.as_view(), name='auth-2fa-reenviar'),
    re_path(r'^auth/password/olvide/?$', OlvidePasswordView.as_view(), name='auth-password-olvide'),
    re_path(r'^auth/password/validar/?$', ValidarRecuperacionView.as_view(), name='auth-password-validar'),
    re_path(r'^auth/password/restablecer/?$', RestablecerPasswordView.as_view(), name='auth-password-restablecer'),
    # Clientes sin usuario: AUTH TOKEN + SECRET TOKEN → Bearer
    re_path(r'^auth/token/?$', TokenClienteView.as_view(), name='auth-token'),

    # Mi cuenta / Seguridad (solo Bearer de usuario; fuera de /auth/ para que el panel renueve la sesión ante 401)
    re_path(r'^cuenta/?$', CuentaView.as_view(), name='cuenta'),
    re_path(r'^cuenta/password/?$', CuentaPasswordView.as_view(), name='cuenta-password'),
    re_path(r'^cuenta/2fa/solicitar/?$', CuentaDosPasosSolicitarView.as_view(), name='cuenta-2fa-solicitar'),
    re_path(r'^cuenta/2fa/confirmar/?$', CuentaDosPasosConfirmarView.as_view(), name='cuenta-2fa-confirmar'),
    re_path(r'^cuenta/2fa/desactivar/?$', CuentaDosPasosDesactivarView.as_view(), name='cuenta-2fa-desactivar'),
    re_path(r'^cuenta/sesiones/?$', CuentaSesionesView.as_view(), name='cuenta-sesiones'),
    re_path(r'^cuenta/sesiones/cerrar-otras/?$', CuentaCerrarOtrasSesionesView.as_view(),
            name='cuenta-sesiones-cerrar-otras'),
    re_path(r'^cuenta/sesiones/(?P<pk>[0-9]+)/?$', CuentaSesionDetalleView.as_view(), name='cuenta-sesion'),

    # Usuarios del panel (superadmin y administrador): alta por invitación de correo, edición, sesiones
    re_path(r'^usuarios/?$', UsuariosView.as_view(), name='usuarios'),
    re_path(r'^usuarios/(?P<pk>[0-9]+)/?$', UsuarioDetalleView.as_view(), name='usuario'),
    re_path(r'^usuarios/(?P<pk>[0-9]+)/reenviar-invitacion/?$', UsuarioReenviarInvitacionView.as_view(),
            name='usuario-reenviar-invitacion'),
    re_path(r'^usuarios/(?P<pk>[0-9]+)/cerrar-sesiones/?$', UsuarioCerrarSesionesView.as_view(),
            name='usuario-cerrar-sesiones'),

    # Estado general
    path('status/', api_status, name='api-status'),
    path('salud/', SaludView.as_view(), name='api-salud'),
    path('diagnostico/red/', DiagnosticoRedView.as_view(), name='api-diagnostico-red'),

    # Configuración Meta WhatsApp Business Cloud API
    path('waba/config/', ConfiguracionWABAView.as_view(), name='waba-config'),
    path('waba/test/', WABATestConnectionView.as_view(), name='waba-test'),

    # Quinceaños que ve quien llama; el resto del panel elige con cuál trabaja con `?evento=<id>`
    path('eventos/', EventoListCreateView.as_view(), name='eventos-list-create'),
    path('eventos/<int:pk>/', EventoDetailView.as_view(), name='evento-detail'),
    path('eventos/eliminados/', EventosEliminadosView.as_view(), name='eventos-eliminados'),
    path('eventos/<int:pk>/desvincular/', DesvincularEventoView.as_view(), name='evento-desvincular'),
    path('eventos/<int:pk>/solicitar-desvinculacion/', SolicitarDesvinculacionView.as_view(),
         name='evento-solicitar-desvinculacion'),
    path('eventos/<int:pk>/rechazar-desvinculacion/', RechazarDesvinculacionView.as_view(),
         name='evento-rechazar-desvinculacion'),
    path('eventos/<int:pk>/reportar-desvinculacion/', ReportarDesvinculacionView.as_view(),
         name='evento-reportar-desvinculacion'),
    path('eventos/<int:pk>/restaurar/', RestaurarEventoView.as_view(), name='evento-restaurar'),
    # Su tarjeta en el sitio de invitaciones: publicada o retirada, y la credencial que usa. Solo el equipo
    path('eventos/<int:pk>/invitacion-web/', InvitacionWebView.as_view(), name='evento-invitacion-web'),
    path('eventos/<int:pk>/credencial/', CredencialEventoView.as_view(), name='evento-credencial'),
    path('eventos/<int:pk>/credencial/rotar/', RotarCredencialView.as_view(), name='evento-credencial-rotar'),
    path('eventos/<int:pk>/credencial/revocar/', RevocarCredencialView.as_view(), name='evento-credencial-revocar'),

    # Opciones del registro de participantes (p. ej. pedir o no el DNI)
    path('configuracion/', ConfiguracionPanelView.as_view(), name='configuracion-panel'),

    # Gestión de Participantes / Invitados
    path('invitados/',InvitadoListCreateView.as_view(), name='invitados-list-create'),
    path('invitados/exportar/', ExportarInvitadosExcelView.as_view(), name='invitados-exportar'),
    path('invitados/exportar/columnas/', ColumnasExportacionView.as_view(), name='invitados-exportar-columnas'),
    path('invitados/importar/', ImportarInvitadosExcelView.as_view(), name='invitados-importar'),
    path('invitados/eliminar/', EliminarInvitadosView.as_view(), name='invitados-eliminar'),
    path('invitados/eliminados/', InvitadosEliminadosView.as_view(), name='invitados-eliminados'),
    path('invitados/restaurar/', RestaurarInvitadosView.as_view(), name='invitados-restaurar'),
    path('invitados/pedir-datos/', PedirDatosFaltantesView.as_view(), name='invitados-pedir-datos'),
    path('invitados/avisar-datos/', AvisarDatosView.as_view(), name='invitados-avisar-datos'),
    path('invitados/<int:pk>/', InvitadoDetailView.as_view(), name='invitado-detail'),
    # Historial de respuestas (fuente de verdad): ver, limpiar, revertir a la anterior y restaurar cualquiera
    path('invitados/<int:pk>/cancelar/', CancelarInvitadoView.as_view(), name='invitado-cancelar'),
    path('invitados/<int:pk>/reactivar/', ReactivarInvitadoView.as_view(), name='invitado-reactivar'),
    # Inscripción manual: el anfitrión llena el formulario del "sí" por el invitado (sin código)
    path('invitados/<int:pk>/inscripcion/', InscripcionInvitadoView.as_view(), name='invitado-inscripcion'),
    path('invitados/<int:pk>/inscribir/', InscribirInvitadoView.as_view(), name='invitado-inscribir'),
    path('invitados/<int:pk>/acompanantes/', AcompanantesView.as_view(), name='invitado-acompanantes'),
    path('invitados/<int:pk>/respuestas/', RespuestasInvitadoView.as_view(), name='invitado-respuestas'),
    path('invitados/<int:pk>/respuestas/<int:rid>/restaurar/', RestaurarRespuestaView.as_view(),
         name='invitado-respuesta-restaurar'),
    path('invitados/<int:pk>/limpiar-respuesta/', LimpiarRespuestaView.as_view(), name='invitado-limpiar-respuesta'),
    path('invitados/<int:pk>/revertir-respuesta/', RevertirRespuestaView.as_view(), name='invitado-revertir-respuesta'),
    # Retirada: 410
    path('invitados/token/<str:token>/', InvitadoByTokenView.as_view(), name='invitado-by-token'),
    path('invitados/<int:pk>/invitacion-manual/', InvitacionManualView.as_view(), name='invitado-invitacion-manual'),
    # Retiradas: 410 `canal_retirado`
    path('invitados/<int:pk>/enviar-waba/', EnvioWhatsappRetiradoView.as_view(), name='invitado-enviar-waba'),
    path('invitados/enviar-masivo-waba/', EnvioWhatsappRetiradoView.as_view(), name='invitados-enviar-masivo-waba'),

    # Mesas del evento: cada invitado ocupa un asiento en una sola mesa (los pases extra no cuentan)
    path('mesas/', MesaListCreateView.as_view(), name='mesas-list-create'),
    path('mesas/asignar/', AsignarMesaView.as_view(), name='mesas-asignar'),
    path('mesas/<int:pk>/', MesaDetailView.as_view(), name='mesa-detail'),

    # Asistencia en la puerta: quién ingresó y con cuántos de sus pases extra
    path('asistencia/', AsistenciaView.as_view(), name='asistencia'),
    path('invitados/<int:pk>/ingreso/', IngresoInvitadoView.as_view(), name='invitado-ingreso'),

    # De la referencia que dicta el invitado a su quinceaños y a él. Solo el equipo
    path('soporte/buscar-referencia/', BuscarReferenciaView.as_view(), name='soporte-buscar-referencia'),

    # Configuración de correo (Mailtrap)
    path('correo/config/', ConfiguracionCorreoView.as_view(), name='correo-config'),
    path('correo/test/', CorreoTestView.as_view(), name='correo-test'),

    # Envío por correo electrónico (Mailtrap)
    path('invitados/<int:pk>/enviar-correo/', EnviarInvitacionCorreoView.as_view(), name='invitado-enviar-correo'),
    path('invitados/enviar-masivo-correo/', EnviarMasivoCorreoView.as_view(), name='invitados-enviar-masivo-correo'),

    # Chat y Mensajería con Participantes (WhatsApp)
    path('invitados/<int:pk>/mensajes/', InvitadoMensajesView.as_view(), name='invitado-mensajes'),
    path('invitados/<int:pk>/simular-respuesta/', SimularRespuestaInvitadoView.as_view(), name='invitado-simular-respuesta'),

    # Historial de Envíos
    path('envios/', EnvioListView.as_view(), name='envios-list'),
    path('envios/lotes/', LoteListView.as_view(), name='lotes-list'),
    path('envios/lotes/<int:pk>/continuar/', ContinuarLoteView.as_view(), name='lote-continuar'),

    # Webhook Oficial de Meta
    path('webhook/whatsapp/', MetaWebhookView.as_view(), name='meta-webhook-whatsapp'),

    # Asistente de Consulta
    path('chat/', ChatAssistantView.as_view(), name='api-chat'),
]
