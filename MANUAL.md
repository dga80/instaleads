# Manual de Uso — InstaLeads Studio (v2.5 Pro)

Aplicación local de prospección B2B y generación automática de demos web personalizadas para comercios locales, con despliegue en **Cloudflare Pages** y analítica de visitas/clics en **Cloudflare D1**.

---

## 1. Arranque rápido (sin terminal)

1. Abre la carpeta `/Users/danidev/proyectos/instaleads` en el **Finder**.
2. Haz **doble clic** en **`InstaLeads.app`**:
   * Arranca el servidor en segundo plano (sin abrir ventanas de terminal) y abre automáticamente **`http://127.0.0.1:8085`** en tu navegador.
   * Si ya estaba abierto, simplemente vuelve a abrir la pestaña del navegador sin duplicar procesos.
3. Para apagar el servidor cuando termines, haz doble clic en **`Detener InstaLeads.app`**.

*(Si prefieres lanzarlo manualmente desde terminal: `cd /Users/danidev/proyectos/instaleads && source venv/bin/activate && python app.py`).*

> **Nota:** La aplicación escucha por defecto en `127.0.0.1:8085` (solo acceso local en tu Mac). Si hubiera algún problema al arrancar, te mostrará una alerta con el detalle de `data/server.log`.

---

## 2. Configuración (`.env`)

Las claves y parámetros viven en el archivo `.env` (nunca se sube a Git). Plantilla de referencia en [`.env.example`](.env.example):

| Variable | Uso | Obligatoria |
|---|---|---|
| `GEMINI_API_KEY` | Validación de leads, redacción de copies y pitches con Gemini | Sí |
| `APIFY_TOKEN` | Extracción de fotos/bio de Instagram y scraping de Google Maps | Recomendada |
| `PORT` / `HOST` | Puerto (`8085`) y host (`127.0.0.1`) locales | Opcional |
| `CLOUDFLARE_PAGES_PROJECT` | Proyecto de Cloudflare Pages (`instaleads-demos`) | Sí (demos) |
| `CLOUDFLARE_PAGES_BASE_URL` | URL pública base (`https://instaleads-demos.pages.dev`) | Sí (demos) |
| `TRACKING_WORKER_URL` | Endpoint `/_api` para visitas y clics en demos | Opcional |
| `TRACKING_READ_KEY` | Clave secreta para leer estadísticas desde `/_api/stats` | Opcional |
| `PROPOSAL_WHATSAPP_PHONE` | Tu número de WhatsApp (`+34...`) para el botón CTA flotante de las demos | Recomendada |
| `WAAS_SETUP_EUR` / `WAAS_MONTHLY_EUR` | Precios base WaaS mostrados en barra CTA y pitches (`390` / `49`) | Opcional |
| `SMTP_EMAIL` / `SMTP_APP_PASSWORD` | Envío de emails de seguimiento (Paso 2) vía Gmail SMTP | Opcional |
| `APIFY_CACHE_TTL_HOURS` | TTL de caché local de Instagram en horas (por defecto `3`) | Opcional |

Para publicar demos en Cloudflare Pages desde tu Mac, necesitas tener sesión iniciada con Wrangler (`npx wrangler login`) o definir `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID` en `.env`.

---

## 3. Flujo de trabajo recomendado (de 0 a cliente cerrado)

### Paso 1: Buscar comercios (Escáner)
En el panel de búsqueda superior/lateral:
1. **Ubicación:** introduce `Localidad` (ej. *Barcelona*), `Provincia` y/o `Código Postal`.
2. **Categoría:** escribe el nicho (ej. *peluquería*, *clínica dental*, *taller motos*, *estudio tatuajes*, *detailing*) o usa los presets rápidos (incluidos presets **High-Ticket**).
3. **Fuente de datos (`fuente`):**
   * **Auto:** usa OpenStreetMap (gratis) o Google Maps si aplica.
   * **Google Maps (High-Ticket):** usa Apify (`compass~crawler-google-places`, nivel base con caché local) para obtener negocios con **rating (`⭐`) y nº de reseñas**.
   * **OpenStreetMap:** 100% gratuito sin consumir créditos de Apify.
4. **Mínimo de reseñas (`min_reviews`):** útil con Google Maps para filtrar negocios consolidados con presupuesto (ej. `>= 20` reseñas).
5. **Cantidad (`max_comercios`):** nº máximo de resultados por escaneo.

Cada escaneo crea automáticamente una **Campaña** en la barra lateral izquierda y guarda los leads deduplicados en SQLite (`data/instaleads.db`).

### Paso 2: Priorizar leads en el CRM
Los leads se ordenan automáticamente por **Prioridad** (`prioridad_score`):
* **100 pts (Prioridad Máxima):** tiene Instagram activo y **no tiene web** (o usa enlace tipo Linktree/redes).
* **60 pts:** no tiene web ni Instagram detectado.
* **30 pts:** tiene web antigua/mejorable.
* **10 pts:** web moderna.

Desde la tabla puedes:
* Filtrar por campaña, búsqueda de texto o estado.
* Pulsar **↻ Visitas** (`POST /tracking/sync`) para traer en tiempo real cuántas veces ha abierto la demo el cliente (`demo_views`) y cuántos clics ha hecho en el botón de WhatsApp/Propuesta (`demo_cta_clicks`).
* Exportar la campaña actual o todos los leads a **CSV** (`Exportar CSV`).

### Paso 3: Generar la Web Demo personalizada
1. En la fila del lead, pulsa **Generar Web** (`POST /leads/{osm_id}/generate-web`).
2. El sistema automáticamente:
   * Extrae fotos reales y bio de Instagram (con caché de 3 h) o de su web actual si tiene.
   * Convierte y redimensiona las imágenes a **WebP** (`<= 1000px`) en `demos/<slug>/images/`.
   * Selecciona la plantilla Stitch adecuada al sector (`stitch_salon_etch`, `stitch_clinical_trust`, `stitch_tattoo_2`, `stitch_urban_edge`, `stitch_bakery_artisan`, `stitch_craft_build`, `stitch_luxury_glow`, `stitch_warm_artisan`).
   * Redacta textos y servicios con Gemini e incluye `<meta name="robots" content="noindex, nofollow">` + barra CTA flotante con tu WhatsApp + script de tracking.
   * Publica la carpeta `demos/` en **Cloudflare Pages** (`https://instaleads-demos.pages.dev/<slug>/`).

> **Nota sobre demos antiguas:** los 41 leads históricos generados antes de la migración siguen conservando su URL de `github.io` mientras no los regeneres. Si regeneras alguno, pasará automáticamente a `instaleads-demos.pages.dev`.

### Paso 4: Enviar la propuesta (3 ángulos de pitch + 1-click)
Puedes elegir entre **3 enfoques de pitch** (`sin_web`, `con_web`, `waas_mrr` con modelo Setup + cuota mensual) y regenerar el mensaje cuando quieras:
* **WhatsApp 1-Click:** abre `wa.me` con el mensaje ya precargado y la URL de su demo; si al lead le falta teléfono, aparece un modal rápido para guardarlo al momento. Marca el lead como `WhatsApp Enviado`.
* **Instagram DM:** copia el mensaje adaptado para DM y abre su perfil.
* **Email (Seguimiento Paso 2):** envía correo HTML vía Gmail SMTP (`POST /leads/{osm_id}/send-email`).

### Paso 5: Seguimiento y alertas (48 h)
* Cuando un lead lleva **≥ 48 horas** en estado `DM Enviado`, `WhatsApp Enviado` o `Email Enviado` sin respuesta, aparece una **alerta de seguimiento**.
* Si un lead ha abierto la demo (`demo_views > 0`) o pulsado el CTA (`demo_cta_clicks > 0`), prioriza llamarlo o escribirle de inmediato: está viendo su web en ese momento.

---

## 4. Dónde se guardan los datos

* **Base de datos CRM:** `data/instaleads.db` (SQLite en modo WAL, contiene leads y campañas).
* **Caché de búsquedas:** `data/apify_cache/` (Instagram, TTL 3 h) y `data/gmaps_cache/` (Google Maps).
* **Demos locales:** `demos/<slug>/` (sincronizadas con Cloudflare Pages).
* **Analítica remota:** Cloudflare D1 (`instaleads-tracking-db`), consultada mediante `/_api/stats`.

*(Todos estos directorios están ignorados en `.gitignore` para no exponer datos privados en GitHub).*

---

## 5. Solución rápida de problemas

* **Las demos no se publican en Cloudflare Pages:** ejecuta `npx wrangler whoami` en `/Users/danidev/proyectos/instaleads`. Si la sesión caducó, ejecuta `npx wrangler login`.
* **El botón `↻ Visitas` no actualiza:** comprueba que `TRACKING_WORKER_URL=https://instaleads-demos.pages.dev/_api` y `TRACKING_READ_KEY` estén en `.env` y verifica `https://instaleads-demos.pages.dev/_api/health`.
* **Error al enviar emails:** asegúrate de usar una *Contraseña de aplicación* de Google en `SMTP_APP_PASSWORD` (no tu contraseña normal de Gmail).
* **Cambiar precios o tu teléfono de la barra CTA:** edita `PROPOSAL_WHATSAPP_PHONE`, `WAAS_SETUP_EUR` y `WAAS_MONTHLY_EUR` en `.env` y regenera la demo afectada.
