# Inventario operativo — Todo de Cero
Actualizado: 2026-10-10. Estado registrado durante migración; verificar tras cada cambio.

## Prioridad registrada (2026-12-15)
- **P1:** sacar este proyecto de la PC a un espacio de trabajo en la nube, para que Freebuff pueda trabajar sobre GitHub aunque la PC esté apagada o Desktop esté cerrado. El router en Oracle ya funciona sin la PC; esto aplica al espacio de trabajo de código.
- **P2:** mantener cooldown persistente ante HTTP 429 y su test de regresión. El cooldown ya existe en `router/router.py`, `router/state.py` y `router/selector.py`; el test nuevo cubre el caso real OpenRouter 429 → Cloudflare.

## Decisiones vigentes
- Organización lógica: `Aplicaciones/`, `Herramientas/`, `Reutilizables/`. No se crea un servicio CoreX ni un coordinador adicional.
- GitHub: fuente de código, versiones, documentación y CI. Render: despliegues existentes que se conservan como alternativa. Oracle: objetivo de ejecución principal, para evitar arranque en frío y límites de uso de Render.
- Migración sin borrar la VM anterior ni los despliegues de Render. No confundir una prueba de salud con una conversación exitosa.
- **No guardar secretos, tokens, claves privadas ni contenidos de bases de datos en Git.**

## Oracle — VM nueva
- Instancia: `instance-20261121-1245` (reemplaza a `instance-20261010-0843`); Ubuntu 24.04; Oracle Always Free E2.1.Micro, 1 GB RAM.
- IP pública observada: `164.152.45.71` hasta 2026-12-01; desde 2026-12-12 la instancia responde en `144.22.213.171`. La IP puede cambiar: verificarla con `curl -s -4 https://ifconfig.me` en la VM antes de usarla.
- El clon del Router estaba en la rama `feat/operator-free-models` (commit `8a986b2`) y sin rama de seguimiento, por lo que `git pull` no actualizaba nada. Desde 2026-12-12 está en `main`, siguiendo a `origin/main`.
- Usuario: `ubuntu`.
- Carpeta raíz: `/home/ubuntu/Proyecto`.
- `Aplicaciones/IAchat`: clon de `lgomezpallo/I.achat.Full` (privado); entorno `.venv`; servicio `iachat.service`, `127.0.0.1:8000`.
- `Herramientas/Router`: clon de `lgomezpallo/R.outer.full`; entorno `.venv`; servicio `router.service`, `127.0.0.1:8010`.
- `Reutilizables/`: categoría prevista; no implica que Intérprete, WhatsApp, Auditor ni Buscador sean productos independientes ya instalados.
- Datos fuera del código: `/home/ubuntu/Proyecto/Datos/IAchat/iachat.db`, `/home/ubuntu/Proyecto/Datos/Router/router.db`, `/home/ubuntu/Proyecto/Datos/Router/catalog.json`.
- Token **interno** IAchat↔Router: archivo `/etc/iachat-router.env` (permisos 600, solo root), cargado mediante `/etc/systemd/system/{iachat,router}.service.d/credentials.conf`. Variables: `ROUTER_TOKEN` y `ROUTER_IACHAT_TOKEN`. **Nunca registrar su valor.**
- IAchat: `ROUTER_URL=http://127.0.0.1:8010` y `IACHAT_DB` definidos en systemd. Router: `ROUTER_DB_FILE` y `ROUTER_CATALOG_FILE` definidos en systemd.
- Acceso desde Oracle a GitHub privado IAchat: clave SSH de despliegue de solo lectura, privada en `~/.ssh/github_iachat`; pública registrada en GitHub Deploy keys. No publicar la clave privada.
- Confirmado: `systemctl is-active` devuelve `active` para ambos; `GET /health` devuelve 200; `GET IAchat /api/router/status` devolvió `configured:true, reachable:true, routing_verified:false, reason:health_only_not_end_to_end`.
- **Pendiente**: proveedor(es) de IA en Oracle (Router devuelve `providers:[]`), prueba real de `/route` desde IAchat, HTTPS, autenticación de usuario, pruebas de persistencia tras redespliegue/reinicio y copias de seguridad. La red pública no está habilitada para IAchat: ambos servicios escuchan en loopback.

## Render — no modificar durante la migración
- IAchat: `https://iachat-uyx3.onrender.com`, repositorio `I.achat.Full`.
- Router nuevo: `https://router-full-independiente.onrender.com`, repositorio `R.outer.full`.
- Existen servicios antiguos CoreX, Prisma y Router; no forman parte del nuevo despliegue en Oracle.
- No suponer que las credenciales configuradas en Render están automáticamente disponibles en GitHub u Oracle.

## GitHub / credenciales
- `lgomezpallo/R.outer.full`: CI en `.github/workflows/ci.yml`, pruebas y Docker build; **no contiene flujo de despliegue Oracle** a 2026-10-10.
- Se comprobó en pantalla que **Repository secrets** de `R.outer.full` estaba vacío al 2026-10-10. No afirmar que las claves de proveedores están allí.
- Valores de claves de proveedores: ubicación actual **por confirmar**. Pueden estar configurados en Render o conservarse en otro almacén anterior; no copiar valores a la documentación.
- La presencia de GitHub Secrets, cuando se configuren, no implica que se inyecten automáticamente en procesos de Oracle; requiere despliegue explícito y seguro.

## Comprobaciones sin exponer secretos
```bash
systemctl is-active router iachat
curl -sS http://127.0.0.1:8010/health
curl -sS http://127.0.0.1:8000/health
curl -sS http://127.0.0.1:8000/api/router/status
```

## Procedimiento de mantenimiento
Al modificar cualquier componente: registrar motivo, ubicación, servicio, dependencias, secreto por **nombre y ubicación solamente**, prueba efectuada y pendientes. No declarar finalizada una integración hasta probar un caso real de extremo a extremo.

## Corte de respuestas y presupuesto de salida (2026-12-08)
- Motivo: IAchat recibía respuestas cortadas a media frase. El Router omitía `max_tokens`, así que cada proveedor aplicaba su tope por defecto, y además informaba siempre `finish_reason: "stop"`, ocultando el corte.
- Código en `origin/main` (commit `8f46e6e`): presupuesto de salida explícito y acotado en `router/client.py`, normalización de `finish_reason` en los tres protocolos (OpenAI, Anthropic, Gemini), reintento sin `max_tokens` si un endpoint gratuito responde 400, y señal de corte expuesta en `router/api.py` (`finish_reason`, `truncated`; `/v1/chat/completions` devuelve `length` en lugar de `stop`).
- Variable: `ROUTER_MAX_OUTPUT_TOKENS` (por defecto 2048; rango útil 256–8192; `0` = no enviar tope y dejar que decida el proveedor). Se define en systemd, nunca en Git.
- Prueba efectuada: `tests/test_finish_reason_signal.py` (8 casos, offline, en verde).
- **Desplegado en Oracle el 2026-12-12** (commit `89317d0`) por `git pull` y reinicio de `router.service`. Verificado con `curl -N`: `/route` devuelve los deltas por separado, cierra con `finish_reason` y `[DONE]`, y el mismo pedido sin `stream` sigue devolviendo JSON con el campo `text`.
- **Despliegue por CI restablecido el 2026-12-12**: se generó una clave nueva, se autorizó en `~/.ssh/authorized_keys` de la VM y se cargó en `ORACLE_SSH_PRIVATE_KEY`. `ORACLE_SSH_HOST` y `ORACLE_SSH_KNOWN_HOSTS` se actualizaron con `144.22.213.171`. `preflight` y `deploy` terminaron en verde, y la VM quedó en `main`.
- **Pendiente en IAchat**: consumir `truncated`/`finish_reason` y usar el stream de `/route`.
- **Pendiente en IAchat**: consumir `truncated`/`finish_reason` y pedir la continuación cuando la respuesta se corte.

## Cambio de conversación estructurada (2026-10-10)
- Router acepta ahora el campo opcional `conversation` con turnos `role/content` en `/route`, manteniendo `context` para instrucciones y compatibilidad con clientes anteriores.
- IAchat envía historial de usuario/asistente en `conversation`, en lugar de aplanarlo dentro de `context`.
- Código confirmado en GitHub, **pendiente de `git pull`, reinicio y prueba real en Oracle**. La respuesta mecánica o modelo inadecuado puede necesitar diagnóstico separado.
