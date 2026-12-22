import hashlib
import html
import os
import shutil
import asyncio
import json
import re
import csv
import io
import subprocess
import urllib.parse
import time
from typing import List, Optional, Dict, Any
from pathlib import Path
from datetime import datetime, timezone, timedelta
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from web_generator import generar_web_comercio, slugify
from instagram_extractor import extraer_sitio_web_perfil
from agent_api import create_agent_router
from storage_sqlite import (
    init_db,
    leer_leads_db,
    guardar_leads_db,
    leer_campanas_db,
    guardar_campanas_db,
)

# Cargar variables de entorno desde .env
load_dotenv()

# Inicialización segura de google-genai
try:
    from google import genai
    from google.genai import types
    HAS_GENAI_LIB = True
except ImportError:
    genai = None
    types = None
    HAS_GENAI_LIB = False

# Motor de búsqueda web DuckDuckGo (ddgs moderno / fallback legacy)
try:
    from ddgs import DDGS
    HAS_DDGS = True
except ImportError:
    try:
        from duckduckgo_search import DDGS
        HAS_DDGS = True
    except ImportError:
        HAS_DDGS = False

# Configuración del servidor y carpetas
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
LEADS_FILE = DATA_DIR / "leads.json"
CAMPAIGNS_FILE = DATA_DIR / "campaigns.json"
AGENT_MEMORY_FILE = DATA_DIR / "agent_memory.json"

import threading
leads_lock = threading.RLock()
campaigns_lock = threading.RLock()
agent_memory_lock = threading.RLock()

init_db()

if not AGENT_MEMORY_FILE.exists():
    with open(AGENT_MEMORY_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "learned_osm_mappings": {},
            "location_stats": {},
            "outlier_history": []
        }, f, ensure_ascii=False, indent=2)

app = FastAPI(
    title="InstaLeads AI",
    description="Prospección de comercios locales sin web con Agente Gemini y OpenStreetMap",
    version="1.0.0"
)

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

ghpages_lock = threading.RLock()

def obtener_base_demos_publica() -> str:
    """Devuelve la URL base pública en Cloudflare Pages para las demos."""
    return os.getenv("CLOUDFLARE_PAGES_BASE_URL", "https://instaleads-demos.pages.dev").rstrip("/")


def obtener_base_github_pages() -> str:
    """Alias de compatibilidad: apunta a la URL pública de Cloudflare Pages."""
    return obtener_base_demos_publica()


def sincronizar_cloudflare_pages(
    slug: Optional[str] = None,
    html_content: Optional[str] = None,
    accion: str = "guardar"
) -> Dict[str, Any]:
    """
    Sincroniza la carpeta local 'demos/' (ignorada en Git) y la despliega en Cloudflare Pages
    usando Wrangler, sin inflar el repositorio Git ni mezclar con proyectos de clientes.
    """
    cf_base = obtener_base_demos_publica()
    cf_project = os.getenv("CLOUDFLARE_PAGES_PROJECT", "instaleads-demos").strip() or "instaleads-demos"
    demos_dir = BASE_DIR / "demos"
    demos_dir.mkdir(parents=True, exist_ok=True)

    with ghpages_lock:
        if accion == "guardar" and slug and html_content:
            demo_folder = demos_dir / slug
            demo_folder.mkdir(parents=True, exist_ok=True)
            (demo_folder / "index.html").write_text(html_content, encoding="utf-8")
        elif accion == "borrar" and slug:
            demo_folder = demos_dir / slug
            if demo_folder.exists():
                shutil.rmtree(demo_folder)
        elif accion == "cleanup_all":
            for item in list(demos_dir.iterdir()):
                if item.is_dir() and not item.name.startswith("."):
                    shutil.rmtree(item)

        # Cabeceras de seguridad/privacidad para Cloudflare Pages (evita indexación en buscadores)
        (demos_dir / "_headers").write_text(
            "/*\n  X-Robots-Tag: noindex, nofollow\n",
            encoding="utf-8"
        )

        # Desplegar Worker same-origin (/_api/*) + _routes.json para telemetría en D1
        worker_src = BASE_DIR / "tracking-worker" / "src" / "index.js"
        if worker_src.exists():
            (demos_dir / "_worker.js").write_text(
                worker_src.read_text(encoding="utf-8"),
                encoding="utf-8"
            )
            (demos_dir / "_routes.json").write_text(
                json.dumps({"version": 1, "include": ["/_api/*"], "exclude": []}, indent=2),
                encoding="utf-8"
            )

        # Raíz privada con noindex (no expone el listado completo de leads a terceros/competencia)
        (demos_dir / "index.html").write_text("""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="robots" content="noindex, nofollow">
  <title>Demos Interactivas</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0b0f19; color: #f8fafc; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 24px; text-align: center; }
    .box { max-width: 440px; background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 32px; }
    h1 { font-size: 20px; margin: 0 0 8px; }
    p { font-size: 14px; color: #94a3b8; margin: 0; line-height: 1.5; }
  </style>
</head>
<body>
  <div class="box">
    <h1>Entorno de Previsualización Privado</h1>
    <p>Accede mediante el enlace directo proporcionado para tu negocio.</p>
  </div>
</body>
</html>""", encoding="utf-8")

        (demos_dir / "404.html").write_text("""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="robots" content="noindex, nofollow">
  <title>Demo no disponible</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0b0f19; color: #f8fafc; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 24px; text-align: center; }
    .box { max-width: 440px; background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 32px; }
    h1 { font-size: 20px; margin: 0 0 8px; }
    p { font-size: 14px; color: #94a3b8; margin: 0; line-height: 1.5; }
  </style>
</head>
<body>
  <div class="box">
    <h1>Previsualización no encontrada</h1>
    <p>Esta demo ya no está activa o la URL es incorrecta.</p>
  </div>
</body>
</html>""", encoding="utf-8")

        # Desplegar a Cloudflare Pages con Wrangler
        env_cf = os.environ.copy()
        cf_token = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
        cf_account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
        if cf_token and "tu_" not in cf_token:
            env_cf["CLOUDFLARE_API_TOKEN"] = cf_token
        if cf_account and "tu_" not in cf_account:
            env_cf["CLOUDFLARE_ACCOUNT_ID"] = cf_account

        proc = subprocess.run(
            [
                "npx", "--yes", "wrangler@3", "pages", "deploy", str(demos_dir),
                "--project-name", cf_project,
                "--branch", "main",
                "--commit-dirty=true",
            ],
            cwd=str(BASE_DIR),
            env=env_cf,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "Error desconocido en Wrangler").strip()
            raise RuntimeError(f"Error desplegando en Cloudflare Pages: {err_msg}")

        demos_presentes = [
            d.name for d in sorted(demos_dir.iterdir())
            if d.is_dir() and (d / "index.html").exists() and not d.name.startswith(".")
        ]

        return {
            "status": "ok",
            "gh_pages_base": cf_base,
            "cf_pages_base": cf_base,
            "demo_url": f"{cf_base}/{slug}/" if slug else cf_base,
            "total_demos": len(demos_presentes),
        }


def sincronizar_gh_pages(
    slug: Optional[str] = None,
    html_content: Optional[str] = None,
    accion: str = "guardar"
) -> Dict[str, Any]:
    """Alias de compatibilidad: redirige la sincronización a Cloudflare Pages."""
    return sincronizar_cloudflare_pages(slug=slug, html_content=html_content, accion=accion)


@app.get("/demos/{slug:path}")
def redirect_demos_route(slug: str):
    """
    Redirige directamente a la URL pública oficial en GitHub Pages (sin archivos en local).
    """
    clean = urllib.parse.quote(slug.strip("/"), safe="/-_")
    base = obtener_base_github_pages()
    target_url = f"{base}/{clean}/" if clean else f"{base}/"
    return RedirectResponse(url=target_url, status_code=307)


# Servicio centralizado de Gemini con auto-desescalado en cascada
from gemini_service import (
    generar_con_gemini_cascade,
    obtener_cliente_gemini,
    obtener_estado_gemini,
    GEMINI_MODELS_CASCADE
)

GEMINI_MODEL = GEMINI_MODELS_CASCADE[0]  # "gemini-3.8-flash"


# -------------------------------------------------------------
# CONFIGURACIÓN SMTP (GMAIL)
# -------------------------------------------------------------
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "").strip().replace(" ", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
try:
    SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
except ValueError:
    SMTP_PORT = 587


def enviar_email_propuesta(destinatario: str, asunto: str, cuerpo_texto: str) -> dict:
    """
    Envía un email comercial o de seguimiento a través de Gmail SMTP.
    Requiere que SMTP_EMAIL y SMTP_APP_PASSWORD estén configurados en .env.
    """
    email_user = os.getenv("SMTP_EMAIL", "").strip()
    app_pwd = os.getenv("SMTP_APP_PASSWORD", "").strip().replace(" ", "")

    if not email_user or not app_pwd or "tu_correo" in email_user:
        raise ValueError(
            "Configura tu cuenta de Gmail en el archivo .env añadiendo:\n"
            "SMTP_EMAIL=tu_correo@gmail.com\n"
            "SMTP_APP_PASSWORD=tu_contraseña_de_aplicacion\n\n"
            "Puedes generar una contraseña de aplicación en https://myaccount.google.com/apppasswords"
        )

    msg = MIMEMultipart("alternative")
    msg["From"] = f"Equipo de Diseño Web <{email_user}>"
    msg["To"] = destinatario
    msg["Subject"] = asunto

    # Texto plano
    part_text = MIMEText(cuerpo_texto, "plain", "utf-8")
    msg.attach(part_text)

    # Versión HTML cuidada y legible
    cuerpo_html = f"""<!DOCTYPE html>
<html>
<body style="margin: 0; padding: 24px; background-color: #f8fafc; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #1e293b;">
  <div style="max-width: 580px; margin: 0 auto; background: #ffffff; border-radius: 12px; padding: 28px; border: 1px solid #e2e8f0; box-shadow: 0 2px 4px rgba(0,0,0,0.04);">
    <div style="font-size: 15px; line-height: 1.6; white-space: pre-line; color: #334155;">{html.escape(cuerpo_texto)}</div>
    <hr style="border: none; border-top: 1px solid #e2e8f0; margin: 24px 0;" />
    <p style="font-size: 12px; color: #64748b; margin: 0;">
      📍 Enviado por un equipo local de diseño web en Barcelona / Cataluña.<br>
      Este correo es una propuesta visual segura sin coste ni compromiso.
    </p>
  </div>
</body>
</html>"""
    part_html = MIMEText(cuerpo_html, "html", "utf-8")
    msg.attach(part_html)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(email_user, app_pwd)
        server.send_message(msg)

    return {"status": "ok", "enviado_a": destinatario}


# -------------------------------------------------------------
# DICCIONARIO DE RESPALDO (Fallback para categorías comunes)
# -------------------------------------------------------------
FALLBACK_OSM_CATEGORIES = {
    # Motor & Especialidades
    "taller de motos": {"key": "shop", "value": "motorcycle"},
    "motos": {"key": "shop", "value": "motorcycle"},
    "custom motos": {"key": "shop", "value": "motorcycle"},
    "car detailing": {"key": "shop", "value": "car_repair"},
    "detailing": {"key": "shop", "value": "car_repair"},
    "pulido de coches": {"key": "shop", "value": "car_repair"},
    "taller mecanico": {"key": "shop", "value": "car_repair"},
    "taller de coches": {"key": "shop", "value": "car_repair"},
    "bicicletas": {"key": "shop", "value": "bicycle"},
    "taller de bicis": {"key": "shop", "value": "bicycle"},
    
    # Nichos Outliers & Artesanía / Oficios de Autor
    "microcemento": {"key": "craft", "value": "plasterer"},
    "resina epoxi": {"key": "craft", "value": "floorer"},
    "reformas integrales": {"key": "craft", "value": "builder"},
    "luthier": {"key": "craft", "value": "luthier"},
    "guitarra": {"key": "craft", "value": "luthier"},
    "instrumentos musicales": {"key": "shop", "value": "musical_instrument"},
    "instrumentos": {"key": "shop", "value": "musical_instrument"},
    "surf": {"key": "craft", "value": "surfboard"},
    "tablas de surf": {"key": "craft", "value": "surfboard"},
    "shaper": {"key": "craft", "value": "surfboard"},
    "escape room": {"key": "leisure", "value": "escape_game"},
    "escape": {"key": "leisure", "value": "escape_game"},
    "ceramica": {"key": "craft", "value": "pottery"},
    "alfareria": {"key": "craft", "value": "pottery"},
    "adiestramiento canino": {"key": "leisure", "value": "dog_training"},
    "adiestrador": {"key": "leisure", "value": "dog_training"},
    "educacion canina": {"key": "leisure", "value": "dog_training"},
    "tatuajes": {"key": "shop", "value": "tattoo"},
    "tattoo": {"key": "shop", "value": "tattoo"},
    "piercing": {"key": "shop", "value": "tattoo"},
    "podcast": {"key": "office", "value": "recording_studio"},
    "estudio de grabacion": {"key": "office", "value": "recording_studio"},
    "carpinteria": {"key": "craft", "value": "carpenter"},
    "ebanisteria": {"key": "craft", "value": "carpenter"},
    "tapiceria": {"key": "craft", "value": "upholsterer"},
    "restauracion de muebles": {"key": "craft", "value": "restoration"},
    "acuarios": {"key": "shop", "value": "pet"},
    "terrarios": {"key": "shop", "value": "pet"},
    
    # Bienestar, Estética & Salud
    "centro de uñas": {"key": "shop", "value": "beauty"},
    "uñas": {"key": "shop", "value": "beauty"},
    "microblading": {"key": "shop", "value": "beauty"},
    "micropigmentacion": {"key": "shop", "value": "beauty"},
    "estetica": {"key": "shop", "value": "beauty"},
    "peluqueria": {"key": "shop", "value": "hairdresser"},
    "barberia": {"key": "shop", "value": "hairdresser"},
    "peluqueria canina": {"key": "shop", "value": "pet"},
    "clinica dental": {"key": "amenity", "value": "dentist"},
    "dentista": {"key": "amenity", "value": "dentist"},
    "veterinario": {"key": "amenity", "value": "veterinary"},
    "clinica veterinaria": {"key": "amenity", "value": "veterinary"},
    "farmacia": {"key": "amenity", "value": "pharmacy"},
    "fisioterapia": {"key": "amenity", "value": "physiotherapist"},
    "podologia": {"key": "amenity", "value": "clinic"},
    "yoga": {"key": "leisure", "value": "fitness_centre"},
    "pilates": {"key": "leisure", "value": "fitness_centre"},
    "boxeo": {"key": "leisure", "value": "sports_centre"},
    "escalada": {"key": "leisure", "value": "sports_centre"},
    "gimnasio": {"key": "leisure", "value": "fitness_centre"},

    # Hostelería & Comercio
    "cafeteria": {"key": "amenity", "value": "cafe"},
    "bar": {"key": "amenity", "value": "bar"},
    "restaurante": {"key": "amenity", "value": "restaurant"},
    "tartas personalizadas": {"key": "shop", "value": "pastry"},
    "reposteria creativa": {"key": "shop", "value": "pastry"},
    "pasteleria": {"key": "shop", "value": "pastry"},
    "panaderia": {"key": "shop", "value": "bakery"},
    "floristeria": {"key": "shop", "value": "florist"},
    "tienda de ropa": {"key": "shop", "value": "clothes"},
    "zapateria": {"key": "shop", "value": "shoes"},
    "optica": {"key": "shop", "value": "optician"},
    "libreria": {"key": "shop", "value": "books"},
}


# -------------------------------------------------------------
# DETECTOR DE GRANDES CADENAS, FRANQUICIAS Y MULTINACIONALES
# -------------------------------------------------------------
CADENAS_Y_FRANQUICIAS = {
    # Salud y Clínicas Dentales / Estéticas
    "vitaldent", "sanitas", "adeslas", "vivanta", "dorsia", "bocadent", "cleardent",
    "dentix", "instituto dental", "institutos odontologicos", "asisa", "quironsalud",
    "quiron", "dexeus", "vithas", "clinica baviera", "baviera", "dental star", "dentisalut",
    "centros dentalplus", "i-dental", "idental", "eva fertility", "hedonai", "centros unico",
    "laserum", "no+vello", "no mas vello", "clinicas dorsia", "instituto odontologico",
    "propdental", "clínica propdental", "clinica propdental", "clíniques propdental", "cliniques propdental",
    # Restauración y Franquicias de Comida
    "mcdonald", "mcdonald's", "burger king", "telepizza", "domino's", "dominos", "kfc",
    "subway", "starbucks", "100 montaditos", "tagliatella", "la tagliatella", "vips",
    "foster's hollywood", "fosters hollywood", "tgb", "the good burger", "goiko",
    "pans & company", "pans and company", "rodilla", "dunkin", "popeyes", "taco bell",
    "five guys", "udecor", "gloria jean", "poke house", "udon", "saona", "grupo vips",
    "restalia", "pomodoro", "lizarran", "gambrinus", "cañas y tapas", "la sureña",
    # Supermercados y Grandes Superficies
    "mercadona", "carrefour", "dia", "supermercados dia", "lidl", "aldi", "eroski",
    "alcampo", "consum", "bonpreu", "el corte ingles", "hipercor", "clarel", "primor",
    "druni", "sephora", "decathlon", "leroy merlin", "ikea", "media markt", "mediamarkt",
    "brico depot", "bricomart", "bauhaus", "kiwoko", "tiendanimal", "sprinter", "fnac",
    # Fitness y Gimnasios
    "basic-fit", "basic fit", "vivagym", "altafit", "mcfit", "anytime fitness", "fitup",
    "dir", "metropolitan", "crossfit", "brooklyn fitboxing", "synergym", "forus", "duet fit",
    # Peluquerías y Salones en Cadena
    "ebanni", "jean louis david", "marco aldany", "franck provost", "spejo's", "carlos conde",
    "nails factory", "d-uñas", "d uñas", "oh my cut", "llongueras", "provost",
    # Talleres y Automoción
    "midas", "norauto", "feu vert", "euromaster", "first stop", "rodi motor", "carglass",
    "speedy", "confortauto", "bosch car service", "claxon", "driver center",
    # Moda y Textil
    "zara", "pull&bear", "pull and bear", "massimo dutti", "bershka", "stradivarius",
    "oysho", "mango", "h&m", "primark", "springfield", "cortefiel", "calzedonia",
    "intimissimi", "tezenis", "women'secret", "bimba y lola", "desigual", "parfois",
    # Bancos, Seguros e Inmobiliarias
    "caixabank", "la caixa", "santander", "banco santander", "bbva", "banco sabadell",
    "sabadell", "bankinter", "unicaja", "kutxabank", "mapfre", "mutua madrileña",
    "axa", "tecnocasa", "redpiso", "re/max", "century 21", "engel & völkers",
    # Gasolineras y Telefonía
    "repsol", "cepsa", "bp", "shell", "galp", "movistar", "vodafone", "orange", "yoigo"
}


def es_cadena_o_franquicia(nombre: str, tags: dict = None) -> bool:
    """Identifica si un comercio es una franquicia o cadena corporativa grande."""
    tags = tags or {}
    nombre_lower = (nombre or "").lower().strip()
    
    # 1. Etiquetas estándar de OSM que indican marca/franquicia con presencia en Wikidata/Wikipedia
    if tags.get("brand:wikidata") or tags.get("brand:wikipedia"):
        return True
    if tags.get("chain") in ("yes", "true", "1") or tags.get("franchise") in ("yes", "true", "1"):
        return True
        
    brand = tags.get("brand", "").lower().strip()
    operator = tags.get("operator", "").lower().strip()
    
    # 2. Comprobación contra la lista negra de grandes marcas y cadenas
    for c in CADENAS_Y_FRANQUICIAS:
        if c in nombre_lower:
            return True
        if brand and c in brand:
            return True
        if operator and c in operator:
            return True

    return False


# -------------------------------------------------------------
# 1. ROL GEMINI: MAPEAR CATEGORÍA OSM Y MEMORIA DEL AGENTE
# -------------------------------------------------------------
def leer_memoria_agente() -> Dict[str, Any]:
    with agent_memory_lock:
        if not AGENT_MEMORY_FILE.exists():
            return {"learned_osm_mappings": {}, "location_stats": {}, "outlier_history": []}
        try:
            with open(AGENT_MEMORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"learned_osm_mappings": {}, "location_stats": {}, "outlier_history": []}


def actualizar_memoria_agente(categoria: str, osm_tag: dict, localidad: str, total_encontrados: int, total_leads_guardados: int):
    try:
        with agent_memory_lock:
            memoria = leer_memoria_agente()
            cat_key = categoria.strip().lower()
            
            # 1. Mapeos aprendidos
            mappings = memoria.setdefault("learned_osm_mappings", {})
            info = mappings.setdefault(cat_key, {
                "key": osm_tag.get("key"),
                "value": osm_tag.get("value"),
                "searches": 0,
                "total_found": 0,
                "leads_sin_web": 0
            })
            info["key"] = osm_tag.get("key")
            info["value"] = osm_tag.get("value")
            info["searches"] = info.get("searches", 0) + 1
            info["total_found"] = info.get("total_found", 0) + total_encontrados
            info["leads_sin_web"] = info.get("leads_sin_web", 0) + total_leads_guardados
            info["last_used"] = datetime.now(timezone.utc).isoformat()
            
            # 2. Estadísticas de ubicación
            if localidad:
                loc_key = localidad.strip().title()
                loc_stats = memoria.setdefault("location_stats", {})
                loc_info = loc_stats.setdefault(loc_key, {"searches": 0, "niches": []})
                loc_info["searches"] = loc_info.get("searches", 0) + 1
                if cat_key not in loc_info.get("niches", []):
                    loc_info.setdefault("niches", []).append(cat_key)
            
            with open(AGENT_MEMORY_FILE, "w", encoding="utf-8") as f:
                json.dump(memoria, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Error actualizando memoria agente] {e}")


def sugerir_nichos_outlier(localidad: str = "", provincia: str = "") -> List[Dict[str, Any]]:
    """
    El Agente Gemini sugiere verticales locales de ALTO TICKET y alta recurrencia (LTV elevado)
    capaces de pagar Setup + cuota mensual (WaaS) y con fuerte necesidad de captación local.
    """
    cliente = obtener_cliente_gemini()
    loc_texto = f"{localidad}, {provincia}".strip(", ") if (localidad or provincia) else "España"
    
    if cliente:
        prompt = f"""
Actúa como estratega B2B de venta de servicios web llave en mano (Setup + cuota mensual recurrente WaaS) en {loc_texto}.
Propón exactamente 6 nichos locales de TICKET ALTO y alto valor por cliente (LTV > 300 € por cliente) que facturen bien, tengan clientela recurrente y a menudo tengan webs anticuadas o dependan solo de Instagram / Google Maps / boca a boca.

Prioriza verticales con margen y capacidad de pago real:
- Clínicas de fisioterapia, osteopatía y rehabilitación deportiva
- Clínicas de medicina estética, láser y dermatología cosmética
- Clínicas dentales, ortodoncia e implantología independiente
- Empresas de reformas integrales, arquitectura interior y cocinas a medida
- Clínicas veterinarias y hospitales de pequeños animales
- Talleres especializados (motos custom, detailing cerámico, mecánica premium)
- Despachos de abogados locales, asesorías fiscales o centros de psicoterapia/logopedia

Devuelve EXCLUSIVAMENTE un array JSON con 6 objetos con esta estructura exacta:
[
  {{
    "label": "Nombre corto y atractivo (ej. Fisioterapia & Osteopatía)",
    "query": "término de búsqueda en español para Google Maps / OSM (ej. clinica de fisioterapia)",
    "icono": "emoji representativo (ej. 🩺)",
    "explicacion": "Por qué tiene ticket alto y gran retorno con web + reservas en {loc_texto}"
  }}
]
"""
        try:
            texto, _ = generar_con_gemini_cascade(prompt, cliente=cliente, temperatura=0.5, formato_json=True)
            if texto:
                texto_limpio = re.sub(r"^```(json)?", "", texto, flags=re.MULTILINE).strip("` \n")
                suggs = json.loads(texto_limpio)
                if isinstance(suggs, list) and len(suggs) > 0:
                    return suggs
        except Exception as e:
            print(f"[Error Sugerencias Outlier Gemini] {e}")

    # Fallback predeterminado enfocado 100% a nichos de ticket alto (alto LTV)
    return [
        {"label": "Clínicas Dentales", "query": "clinica dental", "icono": "🦷", "explicacion": "1 solo tratamiento de implantes u ortodoncia amortiza años de plan web mensual"},
        {"label": "Fisioterapia & Rehab", "query": "clinica de fisioterapia", "icono": "🩺", "explicacion": "Alta recurrencia de sesiones y gran dependencia de reservas desde el móvil"},
        {"label": "Medicina Estética", "query": "clinica estetica", "icono": "✨", "explicacion": "Ticket medio alto que exige imagen digital premium para convertir visitas de Instagram"},
        {"label": "Reformas & Interiorismo", "query": "empresa de reformas", "icono": "🔨", "explicacion": "Presupuestos de miles de euros donde la confianza visual cierra visitas"},
        {"label": "Clínicas Veterinarias", "query": "clinica veterinaria", "icono": "🐾", "explicacion": "Clientela fiel y urgencias locales con búsquedas constantes en móvil"},
        {"label": "Detailing & Taller Premium", "query": "car detailing", "icono": "🏎️", "explicacion": "Servicios de 200-800 € muy visuales en redes pero a menudo sin web de reservas"}
    ]


def mapear_categoria_osm(termino_usuario: str) -> dict:
    """
    Usa la memoria aprendida del agente o consulta a Gemini en cascada para convertir
    cualquier término libre / nicho outlier en las etiquetas OpenStreetMap oficiales más precisas:
    'shop', 'craft', 'amenity', 'leisure', 'tourism', 'office', etc.
    """
    termino_limpio = termino_usuario.strip().lower()

    # 1. Comprobar si el agente ya aprendió este mapeo previamente con éxito
    memoria = leer_memoria_agente()
    learned = memoria.get("learned_osm_mappings", {}).get(termino_limpio)
    if learned and learned.get("key") and learned.get("value") and learned.get("searches", 0) > 0:
        print(f"[Memoria Agente] Usando mapeo aprendido para '{termino_limpio}': {learned['key']}={learned['value']}")
        return {"key": learned["key"], "value": learned["value"], "modelo": "memoria_agente", "aprendido": True}
    
    # 2. Comprobar catálogo base de categorías comunes para resolución instantánea
    for clave, valor in FALLBACK_OSM_CATEGORIES.items():
        if clave == termino_limpio or (len(clave) > 4 and clave in termino_limpio):
            print(f"[Catálogo Base] Mapeo directo para '{termino_limpio}': {valor['key']}={valor['value']}")
            return {"key": valor["key"], "value": valor["value"], "modelo": "catalogo_base", "aprendido": False}

    # 3. Consultar al agente Gemini con soporte total para nichos outliers y categorías libres
    cliente = obtener_cliente_gemini()
    if cliente:
        prompt = f"""
Actúa como un experto en taxonomías de OpenStreetMap (OSM) y prospección de negocios.
Convierte la siguiente categoría o nicho de negocio en español (puede ser un negocio estándar o un nicho "outlier" como luthier, escape room, surfboards, alfarería, adiestramiento, taxidermia, etc.) a la clave ('key') y valor ('value') oficiales más exactos de OSM.

Prefijos válidos comunes en OSM:
- 'craft': artesanos, talleres de oficios (luthier, pottery, surfboard, carpenter, dressmaker, blacksmith, etc.)
- 'shop': tiendas y servicios comerciales (motorcycle, beauty, pet, bicycle, musical_instrument, tattoo, etc.)
- 'leisure': ocio, deportes, centros recreativos (escape_game, fitness_centre, dance, horse_riding, etc.)
- 'amenity': servicios públicos y locales (dentist, clinic, restaurant, veterinary, driving_school, etc.)
- 'tourism': alojamientos y atracciones (guest_house, museum, gallery, etc.)
- 'office': estudios y oficinas técnicas (architect, financial, advertising, coworking, etc.)

Reglas:
- Devuelve EXCLUSIVAMENTE un objeto JSON válido con las propiedades 'key' y 'value'.
- No agregues explicaciones, bloques de markdown ni texto extra.

Ejemplos:
- "taller de motos" -> {{"key": "shop", "value": "motorcycle"}}
- "luthier de guitarras" -> {{"key": "craft", "value": "luthier"}}
- "escape room" -> {{"key": "leisure", "value": "escape_game"}}
- "taller de tablas de surf" -> {{"key": "craft", "value": "surfboard"}}
- "centro de uñas" -> {{"key": "shop", "value": "beauty"}}
- "peluqueria canina" -> {{"key": "shop", "value": "pet"}}
- "clinica dental" -> {{"key": "amenity", "value": "dentist"}}
- "taller de ceramica" -> {{"key": "craft", "value": "pottery"}}
- "estudio de tatuajes" -> {{"key": "shop", "value": "tattoo"}}
- "adiestramiento canino" -> {{"key": "leisure", "value": "dog_training"}}

Categoría o nicho a clasificar: "{termino_usuario}"
"""
        try:
            texto, modelo_usado = generar_con_gemini_cascade(prompt, cliente=cliente, temperatura=0.1, formato_json=True)
            if texto:
                texto_limpio = re.sub(r"^```(json)?", "", texto, flags=re.MULTILINE).strip("` \n")
                data = json.loads(texto_limpio)
                if "key" in data and "value" in data:
                    print(f"[Gemini OSM Mapping] '{termino_usuario}' -> {data} (usando {modelo_usado})")
                    return {"key": data["key"], "value": data["value"], "modelo": modelo_usado, "aprendido": False}
        except Exception as e:
            print(f"[Error Gemini OSM Mapping] {e}. Usando fallback local...")

    # Fallback local heurístico si Gemini no está disponible o falla
    for clave, valor in FALLBACK_OSM_CATEGORIES.items():
        if clave in termino_limpio or termino_limpio in clave:
            return valor

    # Valor por defecto
    return {"key": "shop", "value": termino_limpio.replace(" ", "_")}


# -------------------------------------------------------------
# 2. ROL GEMINI: VERIFICAR PERFIL Y REDACTAR PITCH DE VENTA
# -------------------------------------------------------------
def verificar_y_redactar_pitch(nombre_negocio: str, datos_presencia: str, ciudad: str, demo_url: str = "", tiene_ig: bool = True, web_existente: str = "", enfoque: str = "") -> dict:
    """
    Analiza el negocio local y su presencia digital (Instagram, Doctoralia, Facebook, directorios) y genera:
    1. Mensaje de prospección comercial inicial redactado en PRIMERA PERSONA DEL SINGULAR como Dani (Daniel García),
       diseñador gráfico, UX/UI y desarrollador frontend en Barcelona (+20 años de experiencia), invitando a ver
       su portfolio (https://dga-creative.netlify.app/) y adjuntando el enlace a la maqueta interactiva con propuesta
       llave en mano (Setup + mantenimiento mensual WaaS).
    2. Mensaje de seguimiento a las 48-72h por Email o WhatsApp en primera persona.
    """
    if enfoque == "waas_mrr":
        plantilla = construir_pitch_plantilla(
            nombre_negocio=nombre_negocio,
            demo_url=demo_url,
            tiene_ig=tiene_ig,
            web_existente=web_existente,
            enfoque="waas_mrr",
        )
        return {
            "es_gran_cadena": False,
            "es_perfil_correcto": True,
            "tiene_web_oficial": bool(web_existente),
            "web_oficial_url": web_existente,
            "razon": "Propuesta directa Pack Mensual Todo Incluido (WaaS)",
            "mensaje_dm_sugerido": plantilla["mensaje_dm"],
            "mensaje_seguimiento": plantilla["mensaje_seguimiento"],
        }

    cliente = obtener_cliente_gemini()
    demo_texto = f"la maqueta interactiva que os preparé: {demo_url}" if demo_url else "la propuesta visual"
    setup_eur = os.getenv("WAAS_SETUP_EUR", "390").strip() or "390"
    monthly_eur = os.getenv("WAAS_MONTHLY_EUR", "49").strip() or "49"

    contexto_tipo = "perfil de Instagram detectado" if tiene_ig else "huella digital y presencia en internet detectada (Doctoralia, Facebook, directorios)"
    canal_contacto = "Instagram DM" if tiene_ig else "Email / WhatsApp / Formulario"

    instruccion_web = ""
    if web_existente:
        instruccion_web = f"""
INFORMACIÓN CRÍTICA SOBRE SU PÁGINA WEB:
Este negocio YA DISPONE de una página web oficial activa ({web_existente}).
Por tanto:
- 'tiene_web_oficial' debe ser true.
- 'web_oficial_url' debe ser '{web_existente}'.
- 'razon': Indica 'Comercio local con web oficial activa ({web_existente})'.
- 'mensaje_dm_sugerido': NUNCA digas 'cómo luciría vuestra web', NO digas que la maqueta se hizo con Instagram, ni afirmes que no tienen web. Plantea el mensaje en primera persona como Daniel García, indicando que viste su web actual ({web_existente}) y que preparaste una web demo interactiva con el contenido de su propia página como propuesta de rediseño y modernización mobile-first:
  "¡Hola equipo de {nombre_negocio}!\\n\\nSoy Daniel García. He visto vuestro trabajo y vuestra web actual ({web_existente}), y os he preparado una web demo interactiva con el contenido de vuestra propia página como propuesta de rediseño y modernización mobile-first:\\n\\n👉 {demo_url or 'https://...'}\\n*(Enlace 100% seguro para abrirlo en el navegador sin descargas ni registros)*.\\n\\n¿Qué os parece la propuesta? Si os encaja, podemos comentarlo 2 minutos sin compromiso.\\n\\nUn saludo,\\nDaniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)\\n🌐 https://dga-creative.netlify.app/"
"""

    if cliente:
        prompt = f"""
Actúa como Daniel García, profesional de diseño y desarrollo web establecido en Barcelona.
Firma obligatoria al pie de todos los mensajes:
Un saludo,
Daniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)
🌐 https://dga-creative.netlify.app/

Analiza con rigor crítico este negocio local y los datos de su {contexto_tipo}:

Negocio local buscado:
- Nombre: {nombre_negocio}
- Localidad / Ciudad: {ciudad}

Datos de presencia encontrados en internet:
{datos_presencia}
{instruccion_web}

Debes evaluar y responder:
1. 'es_gran_cadena': true si es una gran cadena corporativa, franquicia nacional/multinacional, aseguradora o gran empresa (ejemplos: Vitaldent, Sanitas, Adeslas, Vivanta, Dentix, Dorsia, McDonald's, Midas, etc.). False si es un comercio o clínica local independiente.
2. 'es_perfil_correcto': true si los datos corresponden CLARAMENTE a este negocio ({nombre_negocio} en {ciudad}). Si los datos son de una marca ajena o negocio sin relación de otra localidad lejana, devuelve false.
3. 'tiene_web_oficial': true si entre los datos/enlaces detectas que el negocio YA tiene una página web propia activa oficial (ej: clinicadentalbarcelona.com, gesclident.com, rotativetattooshop.com). False si NO tiene web propia (solo directorios genéricos, páginas amarillas o redes sociales).
4. 'web_oficial_url': La URL de su página web oficial si 'tiene_web_oficial' es true, o cadena vacía "" si no tiene.
5. 'razon': Justificación breve y directa de tu decisión (ej: 'Coincide clínica local en {ciudad}', 'Descartado por ser gran franquicia nacional', 'Comercio local verificado sin web propia', o 'Tiene página web oficial activa').
6. 'mensaje_dm_sugerido': Si 'es_perfil_correcto' es true Y 'es_gran_cadena' es false:
   - Redacta la propuesta de primer contacto para {canal_contacto} en PRIMERA PERSONA DEL SINGULAR como Daniel García.
   - Si YA TIENEN WEB: di que has visto su trabajo y su web actual ({web_existente}), y que has preparado una web demo interactiva con el contenido de su propia página como propuesta de rediseño y modernización mobile-first.
   - Si NO TIENEN WEB: di que has visto su trabajo en Instagram y que has preparado una web demo interactiva utilizando contenido de su propio perfil, pensada para potenciar su imagen y captar clientes desde el móvil.
   - Incluye el enlace directo a la maqueta ({demo_url or 'https://...'}), SIN añadir frases como "enlace 100% seguro sin descargas ni registros".
   - Menciona de forma natural que se entrega llave en mano en 72 h hábiles con dominio propio, alojamiento rápido y mantenimiento mensual incluido (referencia: alta reducida {setup_eur} € + cuota mensual desde {monthly_eur} €/mes) para que no tengan que ocuparse de nada técnico.
   - Pregunta qué les parece y ofrece comentarlo 2 minutos sin compromiso.
   - Remata con la firma exacta:
     Un saludo,
     Daniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)
     🌐 https://dga-creative.netlify.app/
7. 'mensaje_seguimiento': Si 'es_perfil_correcto' es true Y 'es_gran_cadena' es false, redacta el seguimiento educado a las 48-72h recordando brevemente la web demo ({demo_url or 'https://...'}), destacando la comodidad del formato llave en mano (alta reducida + mantenimiento mensual todo incluido sin permanencia) y preguntando si tienen 2 minutos para comentarlo sin compromiso. Cierra con la firma:
   Un saludo cordial,
   Daniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)
   🌐 https://dga-creative.netlify.app/
   En caso contrario, devuelve cadena vacía "".

Devuelve ÚNICAMENTE un JSON con esta estructura:
{{
  "es_gran_cadena": false,
  "es_perfil_correcto": true,
  "tiene_web_oficial": false,
  "web_oficial_url": "",
  "razon": "Coincide el negocio y ubicación",
  "mensaje_dm_sugerido": "¡Hola equipo de {nombre_negocio}!\\n\\nSoy Daniel García. He visto vuestro trabajo en Instagram y os he preparado una web demo interactiva utilizando contenido de vuestro propio perfil, pensada para potenciar vuestra imagen y captar clientes desde el móvil:\\n\\n👉 {demo_url or 'https://...'}\\n*(Enlace 100% seguro para verlo en el navegador sin registros)*.\\n\\n¿Qué os parece la idea? Si os gusta, podemos comentarlo 2 minutos sin compromiso.\\n\\nUn saludo,\\nDaniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)\\n🌐 https://dga-creative.netlify.app/",
  "mensaje_seguimiento": "¡Hola de nuevo equipo de {nombre_negocio}!\\n\\nOs escribí hace un par de días con la web demo interactiva que preparé con contenido de vuestro perfil: {demo_url or 'https://...'}\\n\\nOs lo comparto de nuevo por si se os pasó y queréis revisarlo cómodamente desde el móvil.\\n\\n¿Tenéis 2 minutos esta semana para comentarlo sin compromiso?\\n\\nUn saludo cordial,\\nDaniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)\\n🌐 https://dga-creative.netlify.app/"
}}
"""
        try:
            texto, modelo_usado = generar_con_gemini_cascade(prompt, cliente=cliente, temperatura=0.2, formato_json=True)
            if texto:
                match = re.search(r"\{.*\}", texto, flags=re.DOTALL)
                raw_json = match.group(0) if match else re.sub(r"^```(json)?", "", texto, flags=re.MULTILINE).strip("` \n")
                data = json.loads(raw_json)
                print(f"[Gemini Pitch] '{nombre_negocio}' evaluado con éxito (modelo: {modelo_usado})")
                web_retornada = str(data.get("web_oficial_url", "")).strip() or web_existente
                tiene_web_ret = bool(data.get("tiene_web_oficial", False) or web_existente)
                return {
                    "es_gran_cadena": bool(data.get("es_gran_cadena", False)),
                    "es_perfil_correcto": bool(data.get("es_perfil_correcto", True)),
                    "tiene_web_oficial": tiene_web_ret,
                    "web_oficial_url": web_retornada,
                    "razon": str(data.get("razon", "Evaluación completada")),
                    "mensaje_dm_sugerido": str(data.get("mensaje_dm_sugerido", "")),
                    "mensaje_seguimiento": str(data.get("mensaje_seguimiento", "")),
                    "modelo_usado": modelo_usado
                }
        except Exception as e:
            print(f"[Error Gemini Pitch] {e}. Usando plantilla fallback...")

    # Fallback si no hay API key de Gemini o si falla
    plantilla = construir_pitch_plantilla(
        nombre_negocio=nombre_negocio,
        demo_url=demo_url,
        tiene_ig=tiene_ig,
        web_existente=web_existente,
        enfoque=enfoque,
    )
    return {
        "es_gran_cadena": False,
        "es_perfil_correcto": True,
        "razon": "Validación automática heurística",
        "mensaje_dm_sugerido": plantilla["mensaje_dm"],
        "mensaje_seguimiento": plantilla["mensaje_seguimiento"]
    }


def construir_pitch_plantilla(nombre_negocio: str, demo_url: str = "", tiene_ig: bool = True, web_existente: str = "", enfoque: str = "") -> dict:
    """Construye las plantillas estandarizadas de DM y seguimiento (Sin Web, Rediseño o Pack Mensual WaaS)."""
    link_texto = f" {demo_url}" if demo_url else ""
    setup_eur = os.getenv("WAAS_SETUP_EUR", "390").strip() or "390"
    monthly_eur = os.getenv("WAAS_MONTHLY_EUR", "49").strip() or "49"
    firma = (
        "Un saludo,\n"
        "Daniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)\n"
        "🌐 https://dga-creative.netlify.app/"
    )
    firma_seguimiento = (
        "Un saludo cordial,\n"
        "Daniel García | Diseño UX/UI & Desarrollo Frontend (Barcelona)\n"
        "🌐 https://dga-creative.netlify.app/"
    )

    if enfoque == "waas_mrr":
        pitch_dm = (
            f"¡Hola equipo de {nombre_negocio}!\n\n"
            f"Soy Daniel García. He visto vuestro trabajo y os he preparado una web demo interactiva lista para captar clientes desde el móvil:\n\n"
            f"👉{link_texto}\n\n"
            f"Si os gusta cómo queda, la activamos llave en mano en 72 h hábiles con vuestro propio dominio mediante nuestro Pack Todo Incluido: puesta en marcha de {setup_eur} € + cuota de {monthly_eur} €/mes (hosting ultrarrápido, SSL, cambios mensuales de fotos/textos y botón directo a WhatsApp/reservas, sin permanencia).\n\n"
            f"¿Qué os parece? Si os encaja, lo comentamos 2 minutos sin compromiso.\n\n"
            f"{firma}"
        )
        seguimiento = (
            f"¡Hola de nuevo equipo de {nombre_negocio}!\n\n"
            f"Os escribí hace un par de días con la web demo que ya tenéis prácticamente lista para activar en 72 h hábiles:{link_texto}\n\n"
            f"Con el Pack Todo Incluido ({setup_eur} € de alta + {monthly_eur} €/mes sin permanencia) nos encargamos de dominio, hosting, mantenimiento y cambios mensuales para que no tengáis que tocar nada técnico.\n\n"
            f"¿Tenéis 2 minutos esta semana para verlo sin compromiso?\n\n"
            f"{firma_seguimiento}"
        )
    elif enfoque == "con_web" or (enfoque != "sin_web" and web_existente):
        pitch_dm = (
            f"¡Hola equipo de {nombre_negocio}!\n\n"
            f"Soy Daniel García. He visto vuestro trabajo y vuestra web actual ({web_existente or 'actual'}), y os he preparado una web demo interactiva con vuestro propio contenido como propuesta de rediseño y modernización mobile-first:\n\n"
            f"👉{link_texto}\n\n"
            f"La entrego llave en mano en 72 h hábiles con alojamiento ultrarrápido, soporte y mantenimiento mensual incluido para que no tengáis que preocuparos de nada técnico.\n\n"
            f"¿Qué os parece la propuesta? Si os encaja, podemos comentarlo 2 minutos sin compromiso.\n\n"
            f"{firma}"
        )
        seguimiento = (
            f"¡Hola de nuevo equipo de {nombre_negocio}!\n\n"
            f"Os escribí hace un par de días con la propuesta de rediseño mobile-first que preparé con vuestro contenido:{link_texto}\n\n"
            f"Está pensada para mejorar la velocidad y conversión desde el móvil con un plan llave en mano (alojamiento, soporte y cambios mensuales todo incluido, sin permanencia).\n\n"
            f"¿Tenéis 2 minutos esta semana para comentarlo sin compromiso?\n\n"
            f"{firma_seguimiento}"
        )
    elif tiene_ig:
        pitch_dm = (
            f"¡Hola equipo de {nombre_negocio}!\n\n"
            f"Soy Daniel García. He visto vuestro trabajo en Instagram y os he preparado una web demo interactiva con contenido de vuestro propio perfil, pensada para potenciar vuestra imagen y captar clientes desde el móvil:\n\n"
            f"👉{link_texto}\n\n"
            f"La entrego llave en mano en 72 h hábiles con vuestro propio dominio, alojamiento rápido y mantenimiento mensual incluido para que no tengáis que ocuparos de nada técnico.\n\n"
            f"¿Qué os parece cómo queda? Si os gusta, lo comentamos 2 minutos sin compromiso.\n\n"
            f"{firma}"
        )
        seguimiento = (
            f"¡Hola de nuevo equipo de {nombre_negocio}!\n\n"
            f"Os escribí hace un par de días con la web demo interactiva que preparé con contenido de vuestro perfil:{link_texto}\n\n"
            f"La activamos en 72 h hábiles en formato llave en mano (alta reducida + cuota mensual todo incluido con dominio, hosting, cambios y botón directo a WhatsApp/reservas, sin permanencia).\n\n"
            f"¿Tenéis 2 minutos esta semana para comentarlo sin compromiso?\n\n"
            f"{firma_seguimiento}"
        )
    else:
        pitch_dm = (
            f"¡Hola equipo de {nombre_negocio}!\n\n"
            f"Soy Daniel García. He visto vuestro trabajo y os he preparado una web demo interactiva adaptada a vuestro negocio para mostraros cómo potenciar vuestra presencia digital y captar clientes desde el móvil:\n\n"
            f"👉{link_texto}\n\n"
            f"La entrego llave en mano en 72 h hábiles con vuestro propio dominio, alojamiento rápido y mantenimiento mensual incluido para que no tengáis que ocuparos de nada técnico.\n\n"
            f"¿Qué os parece cómo queda? Si os gusta, lo comentamos 2 minutos sin compromiso.\n\n"
            f"{firma}"
        )
        seguimiento = (
            f"¡Hola de nuevo equipo de {nombre_negocio}!\n\n"
            f"Os escribí hace un par de días con la propuesta web interactiva que preparé para vosotros:{link_texto}\n\n"
            f"La activamos en 72 h hábiles en formato llave en mano (alta reducida + cuota mensual todo incluido con dominio, hosting, cambios y botón directo a WhatsApp/reservas, sin permanencia).\n\n"
            f"¿Tenéis 2 minutos esta semana para comentarlo sin compromiso?\n\n"
            f"{firma_seguimiento}"
        )

    return {
        "mensaje_dm": pitch_dm,
        "mensaje_seguimiento": seguimiento
    }


# -------------------------------------------------------------
# 3. OPENSTREETMAP: BÚSQUEDA POR CÓDIGO POSTAL Y ETIQUETA
# -------------------------------------------------------------
# Lista de espejos públicos de Overpass para garantizar alta disponibilidad
OVERPASS_ENDPOINTS = [
    "https://z.overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter"
]

def obtener_bounding_box_ubicacion(
    localidad: str = "",
    provincia: str = "",
    codigo_postal: str = ""
) -> Optional[Dict[str, Any]]:
    """
    Consulta Nominatim para obtener el bounding box y datos geográficos
    a partir de localidad/municipio, provincia y/o código postal en España.
    """
    url = "https://nominatim.openstreetmap.org/search"
    headers = {"User-Agent": "InstaLeads-App/1.0 (local-prospecting-tool)"}
    
    # 1. Búsqueda estructurada
    params = {
        "country": "Spain",
        "format": "json",
        "addressdetails": 1,
        "limit": 1
    }
    if codigo_postal:
        params["postalcode"] = codigo_postal
    if localidad:
        params["city"] = localidad
    if provincia:
        params["county"] = provincia

    items = []
    try:
        r = requests.get(url, params=params, headers=headers, timeout=6)
        if r.status_code == 200 and r.json():
            items = r.json()
    except Exception as e:
        print(f"[Nominatim Structured Warning] {e}")

    # 2. Fallback no estructurado si la consulta estructurada no arrojó resultados
    if not items:
        partes = [p for p in [localidad, provincia, codigo_postal, "España"] if p]
        if partes:
            q_str = ", ".join(partes)
            try:
                r = requests.get(
                    url,
                    params={
                        "q": q_str,
                        "countrycodes": "es",
                        "format": "json",
                        "addressdetails": 1,
                        "limit": 1
                    },
                    headers=headers,
                    timeout=6
                )
                if r.status_code == 200 and r.json():
                    items = r.json()
            except Exception as e:
                print(f"[Nominatim Fallback Warning] {e}")

    if items:
        item = items[0]
        bbox = item.get("boundingbox")
        addr = item.get("address", {})
        
        ciudad = (
            addr.get("city") or
            addr.get("town") or
            addr.get("municipality") or
            addr.get("village") or
            localidad or
            "España"
        )
        prov = (
            addr.get("state_district") or
            addr.get("province") or
            addr.get("county") or
            provincia or
            ""
        )
        cp = addr.get("postcode") or codigo_postal or ""
        lat = float(item.get("lat", 0)) if item.get("lat") else None
        lon = float(item.get("lon", 0)) if item.get("lon") else None

        if bbox and len(bbox) == 4:
            return {
                "south": float(bbox[0]),
                "north": float(bbox[1]),
                "west": float(bbox[2]),
                "east": float(bbox[3]),
                "lat": lat,
                "lon": lon,
                "ciudad": ciudad,
                "provincia": prov,
                "codigo_postal": cp
            }
    return None


def obtener_bounding_box_cp(codigo_postal: str) -> Optional[Dict[str, Any]]:
    """Función de compatibilidad que redirige a obtener_bounding_box_ubicacion."""
    return obtener_bounding_box_ubicacion(codigo_postal=codigo_postal)


def consultar_overpass(
    codigo_postal: str = "",
    osm_key: str = "",
    osm_value: str = "",
    localidad: str = "",
    provincia: str = "",
    max_resultados: int = 50,
    on_status: Optional[Any] = None
) -> List[Dict[str, Any]]:
    """
    Ejecuta una consulta Overpass QL buscando elementos que coincidan con la clave/valor de OSM
    dentro de la localidad, provincia o código postal especificados.
    Dispone de failover automático entre múltiples espejos públicos de Overpass de alta velocidad.
    """
    geo_data = obtener_bounding_box_ubicacion(
        localidad=localidad,
        provincia=provincia,
        codigo_postal=codigo_postal
    )
    
    ciudad_default = (geo_data["ciudad"] if geo_data else None) or localidad or "España"
    provincia_default = (geo_data["provincia"] if geo_data else None) or provincia or ""
    cp_default = (geo_data["codigo_postal"] if geo_data else None) or codigo_postal or ""

    if geo_data:
        lat = geo_data.get("lat")
        lon = geo_data.get("lon")
        if codigo_postal and lat and lon:
            # Para Código Postal, utilizamos un radio focalizado de 1400m para no capturar municipios vecinos
            query = f"""
            [out:json][timeout:12];
            nwr["{osm_key}"="{osm_value}"](around:1400, {lat}, {lon});
            out center tags {max_resultados};
            """
        else:
            s, n, w, e = geo_data["south"], geo_data["north"], geo_data["west"], geo_data["east"]
            query = f"""
            [out:json][timeout:12];
            nwr["{osm_key}"="{osm_value}"]({s},{w},{n},{e});
            out center tags {max_resultados};
            """
    else:
        # Fallback de búsqueda directa por atributos en OSM
        condiciones = []
        if codigo_postal:
            condiciones.extend([
                f'nwr["addr:postcode"="{codigo_postal}"]["{osm_key}"="{osm_value}"];',
                f'nwr["postal_code"="{codigo_postal}"]["{osm_key}"="{osm_value}"];'
            ])
        if localidad:
            condiciones.extend([
                f'nwr["addr:city"~"^{localidad}$",i]["{osm_key}"="{osm_value}"];'
            ])
        if not condiciones:
            condiciones = [
                f'nwr["{osm_key}"="{osm_value}"];'
            ]
        
        bloque_query = "\n  ".join(condiciones)
        query = f"""
        [out:json][timeout:12];
        (
          {bloque_query}
        );
        out center tags {max_resultados};
        """

    headers = {"User-Agent": "InstaLeads-App/1.0 (local-prospecting-tool)"}
    
    # Intento secuencial entre espejos Overpass
    for endpoint in OVERPASS_ENDPOINTS:
        nodo_host = endpoint.split("//")[1].split("/")[0]
        if on_status and callable(on_status):
            try:
                on_status(f"Consultando red OpenStreetMap ({nodo_host})...")
            except Exception:
                pass
        try:
            resp = requests.post(endpoint, data={"data": query}, headers=headers, timeout=14)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    elementos = data.get("elements", [])
                except Exception as json_err:
                    print(f"[Overpass Warning] Servidor {endpoint} respondió con formato no JSON: {json_err}. Probando siguiente espejo...")
                    if on_status and callable(on_status):
                        try:
                            on_status(f"Nodo {nodo_host} no devolvió datos válidos. Probando siguiente...")
                        except Exception:
                            pass
                    continue

                resultados = []
                for el in elementos:
                    tags = el.get("tags", {})
                    nombre = tags.get("name") or tags.get("brand") or tags.get("operator")
                    if not nombre:
                        continue  # Si no tiene nombre comercial público no es útil para prospección

                    # FILTRAR: Excluir si ya tiene página web propia
                    website = tags.get("website") or tags.get("contact:website") or tags.get("url")
                    if website and ("instagram.com" not in website.lower()):
                        continue

                    # FILTRAR: Excluir grandes cadenas, franquicias o corporaciones
                    if es_cadena_o_franquicia(nombre, tags):
                        print(f"      [Filtro Cadena] Ignorado '{nombre}' por ser gran cadena o franquicia.")
                        continue

                    # FILTRAR: Si se buscó un CP específico, descartar nodos cuyo código postal o ciudad difiera claramente
                    if codigo_postal:
                        node_cp = tags.get("addr:postcode", "").strip()
                        if node_cp and node_cp != codigo_postal:
                            continue
                        node_city = tags.get("addr:city", "").strip().lower()
                        if node_city and ciudad_default and node_city != ciudad_default.lower() and ciudad_default.lower() not in node_city:
                            continue

                    calle = tags.get("addr:street", "")
                    numero = tags.get("addr:housenumber", "")
                    direccion = f"{calle} {numero}".strip() if calle else tags.get("address", "")
                    
                    ciudad = tags.get("addr:city") or ciudad_default
                    prov_res = tags.get("addr:province") or provincia_default
                    cp_res = tags.get("addr:postcode") or cp_default
                    telefono = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:mobile", "")
                    email = tags.get("email") or tags.get("contact:email", "")
                    
                    ig_osm = tags.get("contact:instagram") or tags.get("instagram", "")

                    resultados.append({
                        "osm_id": str(el.get("id")),
                        "nombre": nombre.strip(),
                        "categoria": f"{osm_key}: {osm_value}",
                        "direccion": direccion,
                        "ciudad": ciudad,
                        "provincia": prov_res,
                        "codigo_postal": cp_res,
                        "telefono": telefono,
                        "email": email,
                        "tiene_web": False,
                        "instagram_tag_osm": ig_osm,
                        "tags": tags
                    })
                return resultados
            else:
                print(f"[Overpass Warning] Servidor {endpoint} respondió con status {resp.status_code}. Probando siguiente espejo...")
                if on_status and callable(on_status):
                    try:
                        on_status(f"Servidor {nodo_host} ocupado (HTTP {resp.status_code}). Probando siguiente...")
                    except Exception:
                        pass
        except Exception as e:
            print(f"[Overpass Error] Fallo al consultar {endpoint}: {e}. Probando siguiente espejo...")
            if on_status and callable(on_status):
                try:
                    on_status(f"Tiempo agotado en {nodo_host}. Probando siguiente espejo...")
                except Exception:
                    pass

    return []


# -------------------------------------------------------------
# 4. BUSCADOR DE PERFIL DE INSTAGRAM (OSM / DuckDuckGo)
# -------------------------------------------------------------
def extraer_handle_ig(url_or_handle: str) -> tuple[str, str]:
    """
    Limpia y normaliza un enlace o handle de Instagram.
    NUNCA devuelve enlaces ajenos (como sitios web propios, revistas o blogs).
    """
    if not url_or_handle:
        return "", ""
    
    url_or_handle = url_or_handle.strip()
    
    rutas_prohibidas = {
        "p", "reel", "reels", "stories", "explore", "tv", "accounts",
        "developer", "about", "legal", "directory", "graphql", "channel",
        "tags", "location", "share", "direct", "privacy", "help"
    }

    # 1. Si contiene instagram.com
    if "instagram.com" in url_or_handle.lower():
        match = re.search(r"instagram\.com/([a-zA-Z0-9_\.\-]+)", url_or_handle, re.IGNORECASE)
        if match:
            handle = match.group(1).rstrip("/").lower()
            if handle not in rutas_prohibidas and re.match(r"^[a-zA-Z0-9_\.]{2,35}$", handle):
                return f"@{handle}", f"https://www.instagram.com/{handle}/"
        return "", ""

    # 2. Si viene precedido por @ (ej. @clinica_dental)
    if url_or_handle.startswith("@"):
        handle = url_or_handle.lstrip("@").strip().lower()
        if re.match(r"^[a-zA-Z0-9_\.]{2,35}$", handle) and handle not in rutas_prohibidas:
            return f"@{handle}", f"https://www.instagram.com/{handle}/"
        return "", ""

    # 3. Si viene solo un handle alfanumérico limpio (desde etiqueta OSM contact:instagram)
    if not url_or_handle.startswith("http") and "/" not in url_or_handle and "." not in url_or_handle:
        handle = url_or_handle.lower().strip()
        if re.match(r"^[a-zA-Z0-9_\.]{2,35}$", handle) and handle not in rutas_prohibidas:
            return f"@{handle}", f"https://www.instagram.com/{handle}/"

    # En cualquier otro caso (enlace externo, web corporativa, etc.), NO es Instagram
    return "", ""


# Dominios que NO deben considerarse webs corporativas oficiales
DOMINIOS_NO_WEB_OFICIAL = [
    "instagram.com", "facebook.com", "fb.me", "tiktok.com", "twitter.com", "x.com",
    "threads.net", "wa.me", "whatsapp.com", "api.whatsapp.com", "t.me", "telegram.me",
    "youtube.com", "youtu.be", "linkedin.com", "pinterest.com", "spotify.com", "twitch.tv",
    # Agregadores de enlaces y mini-bios
    "linktr.ee", "linktree.com", "beacons.ai", "beacons.page", "bio.site", "campsite.bio",
    "taplink.cc", "taplink.at", "carrd.co", "solo.to", "snipfeed.co", "linkin.bio",
    "lnk.bio", "instabio.cc", "hoo.be", "urlbio.com", "direct.me", "msha.ke",
    "allmylinks.com", "contactinbio.com", "bento.me", "link.me",
    # Motores, mapas y directorios/portales
    "google.com", "maps.google.com", "goo.gl", "maps.app.goo.gl", "tripadvisor.com",
    "tripadvisor.es", "yelp.com", "yelp.es", "tattooswizard.com", "tattoolove.es",
    "culturetattoo.com", "downundercafe.com", "trustpilot.com", "cataloxy.es",
    "paginasamarillas.es", "infobel.com", "cylex.es", "axesor.es", "einforma.com", "qdq.com", "guias.es"
]


def es_dominio_no_web(url: str) -> bool:
    """Comprueba si una URL pertenece a redes, mensajería, agregadores o directorios."""
    if not url:
        return False
    u = url.lower()
    return any(d in u for d in DOMINIOS_NO_WEB_OFICIAL)


def clasificar_fuente_web(url: str, titulo: str = "") -> dict:
    url_lower = url.lower()

    if "instagram.com" in url_lower:
        return {"tipo": "instagram", "label": "Instagram", "icono": "📸", "url": url, "titulo": titulo}
    elif any(w in url_lower for w in ["wa.me", "whatsapp.com", "api.whatsapp.com"]):
        return {"tipo": "whatsapp", "label": "WhatsApp", "icono": "💬", "url": url, "titulo": titulo}
    elif any(lt in url_lower for lt in ["linktr.ee", "linktree.com", "beacons.ai", "bio.site", "taplink", "campsite.bio", "solo.to", "linkin.bio", "lnk.bio", "bento.me"]):
        return {"tipo": "linktree", "label": "Enlace Bio / Linktree", "icono": "🔗", "url": url, "titulo": titulo}
    elif "facebook.com" in url_lower or "fb.me" in url_lower:
        return {"tipo": "facebook", "label": "Facebook", "icono": "👥", "url": url, "titulo": titulo}
    elif "doctoralia.es" in url_lower or "doctoralia.com" in url_lower:
        return {"tipo": "doctoralia", "label": "Doctoralia", "icono": "🩺", "url": url, "titulo": titulo}
    elif any(x in url_lower for x in ["topdoctors.es", "topdentistas", "dentalia"]):
        return {"tipo": "topdoctors", "label": "Top Doctors / Dentistas", "icono": "👨‍⚕️", "url": url, "titulo": titulo}
    elif "linkedin.com" in url_lower:
        return {"tipo": "linkedin", "label": "LinkedIn", "icono": "💼", "url": url, "titulo": titulo}
    elif any(x in url_lower for x in ["setmore.com", "treatwell", "reservas", "booking"]):
        return {"tipo": "reserva", "label": "Citas Online", "icono": "📅", "url": url, "titulo": titulo}
    elif any(x in url_lower for x in [
        "paginasamarillas.es", "qdq.com", "empresite", "einforma.com", "axesor.es",
        "mejoresclinicas.com", "espainfo.com", "geodruid.com", "mapaclinicas.com",
        "citacentrodesalud.com", "centreodontologic", "cylex", "infocif", "vulka",
        "metropoliabierta", "guias.es", "dentavacation", "medicaltourismco", "eixsagradafamilia",
        "tattooswizard", "tattoolove", "culturetattoo", "downundercafe", "trustpilot", "cataloxy"
    ]):
        return {"tipo": "directorio", "label": "Directorio Local", "icono": "📁", "url": url, "titulo": titulo}
    elif es_dominio_no_web(url_lower):
        return {"tipo": "social", "label": "Enlace Externo", "icono": "🔗", "url": url, "titulo": titulo}
    else:
        return {"tipo": "web", "label": "Sitio Web", "icono": "🌐", "url": url, "titulo": titulo}


def investigar_presencia_negocio(nombre: str, ciudad: str, ig_osm: str = "") -> dict:
    """
    Investiga a fondo la presencia digital de un negocio:
    1. Perfil de Instagram (vía OSM o DuckDuckGo con matching por tokens)
    2. Fuentes de internet alternativas (Facebook, Doctoralia, directorios, etc.)
    3. Enlaces directos 1-click a Google Search y Google Maps
    4. Detección de posibles webs existentes en internet
    """
    nom_limpio = nombre.strip()
    ciu_limpia = ciudad.strip()
    q_encoded = urllib.parse.quote_plus(f"{nom_limpio} {ciu_limpia}")
    google_search_url = f"https://www.google.com/search?q={q_encoded}"
    google_maps_url = f"https://www.google.com/maps/search/?api=1&query={q_encoded}"

    res_ig = {"encontrado": False, "handle": "", "url": "", "datos_crudos": ""}
    enlaces_internet = []
    web_detectada = ""

    # 1. Si viene en etiqueta OSM
    if ig_osm:
        handle, url = extraer_handle_ig(ig_osm)
        if handle and url:
            res_ig = {
                "encontrado": True,
                "handle": handle,
                "url": url,
                "datos_crudos": f"Etiquetado en OpenStreetMap: {ig_osm}"
            }
            enlaces_internet.append({
                "tipo": "instagram",
                "label": "Instagram (OSM)",
                "icono": "📸",
                "url": url,
                "titulo": f"Instagram @{handle}",
                "snippet": "Perfil oficial enlazado en OpenStreetMap"
            })

    if not HAS_DDGS:
        return {
            "instagram": res_ig,
            "enlaces_internet": enlaces_internet,
            "web_detectada": web_detectada,
            "google_search_url": google_search_url,
            "google_maps_url": google_maps_url
        }

    # Tokens clave del negocio para validación
    todos_tokens = [t for t in re.sub(r"[^a-zA-Z0-9áéíóúÁÉÍÓÚñÑ]", " ", nom_limpio.lower()).split() if len(t) >= 3]
    stopwords = {
        "dr", "dra", "carrer", "calle", "avenida", "avda", "del", "los", "las", "les", "dels",
        "taller", "peluqueria", "bar", "restaurant", "restaurante", "centro", "centre"
    }
    tokens_negocio = [t for t in todos_tokens if t not in stopwords]
    if not tokens_negocio:
        tokens_negocio = todos_tokens

    try:
        with DDGS() as ddgs:
            # A) Si aún no tenemos Instagram, buscar con DDG
            if not res_ig["encontrado"]:
                query_ig = f"site:instagram.com {nom_limpio} {ciu_limpia}"
                try:
                    resultados_ig = ddgs.text(query_ig, region="es-es", max_results=4)
                    for r in resultados_ig:
                        href = r.get("href", "")
                        title = r.get("title", "")
                        body = r.get("body", "")

                        if "instagram.com" not in href.lower():
                            continue

                        handle, url = extraer_handle_ig(href)
                        if handle and url:
                            texto_busqueda = (handle + " " + title + " " + body).lower()
                            coincide = False
                            if not tokens_negocio:
                                if ciu_limpia.lower() in texto_busqueda:
                                    coincide = True
                            else:
                                for tok in tokens_negocio:
                                    if tok in texto_busqueda:
                                        coincide = True
                                        break

                            if coincide:
                                # Buscar si en el título o snippet de Instagram viene citada una web oficial
                                urls_en_ig = re.findall(r'(?:https?://|www\.)[a-zA-Z0-9_\-\.]+\.[a-zA-Z]{2,}(?:/[^\s]*)?', title + " " + body)
                                for u_ig in urls_en_ig:
                                    u_clean = u_ig.strip().rstrip(".,;:/")
                                    if not es_dominio_no_web(u_clean):
                                        if not u_clean.startswith("http"):
                                            u_clean = "https://" + u_clean
                                        if not web_detectada:
                                            web_detectada = u_clean
                                        break

                                res_ig = {
                                    "encontrado": True,
                                    "handle": handle,
                                    "url": url,
                                    "datos_crudos": f"Título: {title} | Snippet: {body} | URL: {url}"
                                }
                                enlaces_internet.append({
                                    "tipo": "instagram",
                                    "label": f"Instagram ({handle})",
                                    "icono": "📸",
                                    "url": url,
                                    "titulo": title or f"Perfil {handle}",
                                    "snippet": body[:120] if body else ""
                                })
                                break
                except Exception as e_ig:
                    print(f"[DDG IG Search Error para '{nombre}'] {e_ig}")

            time.sleep(0.3)

            # B) Buscar presencia general en internet (Doctoralia, Facebook, directorios, etc.)
            query_general = f"{nom_limpio} {ciu_limpia}"
            try:
                resultados_gen = ddgs.text(query_general, region="es-es", max_results=6)
                vistos_urls = {res_ig["url"].rstrip("/")} if res_ig["url"] else set()

                for r in resultados_gen:
                    href = r.get("href", "")
                    title = r.get("title", "")
                    body = r.get("body", "")
                    clean_href = href.rstrip("/")

                    if not clean_href or clean_href in vistos_urls:
                        continue
                    vistos_urls.add(clean_href)

                    # Si es Instagram y no lo teníamos
                    if "instagram.com" in href.lower() and not res_ig["encontrado"]:
                        handle, url = extraer_handle_ig(href)
                        if handle and url:
                            res_ig = {
                                "encontrado": True,
                                "handle": handle,
                                "url": url,
                                "datos_crudos": f"Título: {title} | Snippet: {body} | URL: {url}"
                            }
                            enlaces_internet.append({
                                "tipo": "instagram",
                                "label": f"Instagram ({handle})",
                                "icono": "📸",
                                "url": url,
                                "titulo": title or f"Perfil {handle}",
                                "snippet": body[:120] if body else ""
                            })
                            continue

                    fuente = clasificar_fuente_web(href, title)
                    fuente["snippet"] = body[:120] if body else ""

                    # Si parece ser su propia web oficial (ej. www.rotativetattooshop.com o clinicadentalbarcelona.com)
                    if fuente["tipo"] == "web" and not web_detectada and not es_dominio_no_web(href):
                        domain = urllib.parse.urlparse(href).netloc.lower().replace("www.", "")
                        nom_compacto = re.sub(r"[^a-z0-9]", "", nom_limpio.lower())
                        ig_handle_compacto = re.sub(r"[^a-z0-9]", "", res_ig.get("handle", "").lower())
                        if (
                            any(tok in domain for tok in tokens_negocio if len(tok) >= 3)
                            or (nom_compacto and len(nom_compacto) >= 3 and nom_compacto in domain)
                            or (ig_handle_compacto and len(ig_handle_compacto) >= 3 and ig_handle_compacto in domain)
                        ):
                            web_detectada = href
                            fuente["label"] = "Sitio Web Detectado"

                    # Detección adicional: si en la URL o snippet de directorios/reseñas se cita su dominio oficial (ej. trustpilot.com/review/mundimoto.com)
                    if not web_detectada:
                        texto_completo = f"{href} {title} {body}".lower()
                        dominios_mencionados = re.findall(r'(?:https?://|www\.)?([a-zA-Z0-9-]+\.(?:com|es|cat|net|org|eu|barcelona))', texto_completo)
                        for dom in dominios_mencionados:
                            dom_clean = dom.lower().replace("www.", "")
                            if not es_dominio_no_web(dom_clean):
                                nom_comp = re.sub(r"[^a-z0-9]", "", nom_limpio.lower())
                                ig_comp = re.sub(r"[^a-z0-9]", "", res_ig.get("handle", "").lower())
                                if (ig_comp and len(ig_comp) >= 4 and ig_comp in dom_clean) or (nom_comp and len(nom_comp) >= 4 and nom_comp in dom_clean):
                                    web_detectada = f"https://www.{dom_clean}"
                                    break

                    enlaces_internet.append(fuente)
            except Exception as e_gen:
                print(f"[DDG General Search Error para '{nombre}'] {e_gen}")

    except Exception as e:
        print(f"[DDG Global Error para '{nombre}'] {e}")

    return {
        "instagram": res_ig,
        "enlaces_internet": enlaces_internet[:6],
        "web_detectada": web_detectada,
        "google_search_url": google_search_url,
        "google_maps_url": google_maps_url
    }


def buscar_instagram_negocio(nombre: str, ciudad: str, ig_osm: str = "") -> dict:
    """Función de compatibilidad que redirige a investigar_presencia_negocio."""
    presencia = investigar_presencia_negocio(nombre, ciudad, ig_osm)
    return presencia["instagram"]


# -------------------------------------------------------------
# 5. PERSISTENCIA DEDUPLICADA DE LEADS (data/leads.json)
# -------------------------------------------------------------
def leer_leads_guardados() -> List[Dict[str, Any]]:
    return leer_leads_db()


GMAPS_CACHE_DIR = DATA_DIR / "gmaps_cache"


def _resolver_fuente_escaneo(fuente_req: Optional[str]) -> str:
    f = (fuente_req or "auto").strip().lower()
    if f == "osm":
        return "osm"
    apify_token = (os.getenv("APIFY_TOKEN") or os.getenv("APIFY_API_KEY") or "").strip()
    if apify_token and "tu_" not in apify_token:
        return "google_maps"
    return "osm"


def consultar_google_maps_apify(
    categoria: str,
    localidad: str = "",
    provincia: str = "",
    codigo_postal: str = "",
    max_resultados: int = 25,
    min_reviews: int = 0,
    on_status=None,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """
    Descubre negocios activos con teléfono real, nota media y volumen de reseñas usando
    Google Maps (compass/crawler-google-places en tarifa base, sin add-ons de pago) y caché local de 7 días.
    """
    load_dotenv(override=True)
    apify_token = (os.getenv("APIFY_TOKEN") or os.getenv("APIFY_API_KEY") or "").strip()
    if not apify_token or "tu_" in apify_token:
        raise ValueError("APIFY_TOKEN no configurado en .env para escanear Google Maps.")

    ubicacion_partes = [p.strip() for p in [codigo_postal, localidad, provincia, "España"] if p and p.strip()]
    location_query = ", ".join(ubicacion_partes)
    max_crawl = min(max(int(max_resultados or 25), 10), 40)

    cache_raw_key = f"{categoria.strip().lower()}|{location_query.lower()}|{max_crawl}"
    cache_hash = hashlib.sha1(cache_raw_key.encode("utf-8")).hexdigest()[:16]
    GMAPS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = GMAPS_CACHE_DIR / f"gmaps_{cache_hash}.json"

    try:
        ttl_hours = int(os.getenv("APIFY_CACHE_TTL_HOURS", "168") or 168)
    except ValueError:
        ttl_hours = 168

    items = None
    if not force_refresh and cache_file.exists():
        try:
            cached_payload = json.loads(cache_file.read_text(encoding="utf-8"))
            if (time.time() - float(cached_payload.get("cached_at") or 0)) <= ttl_hours * 3600:
                if isinstance(cached_payload.get("items"), list):
                    items = cached_payload["items"]
                    if on_status:
                        on_status(f"⚡ Resultados de Google Maps cargados desde caché local ({len(items)} fichas, 0 créditos)...")
        except Exception as e:
            print(f"[GMaps Cache Read Warning] {e}")

    if items is None:
        if on_status:
            on_status(f"Consultando Google Maps en vivo para '{categoria}' ({location_query})...")
        api_url = f"https://api.apify.com/v2/acts/compass~crawler-google-places/run-sync-get-dataset-items?token={apify_token}"
        payload = {
            "searchStringsArray": [categoria.strip()],
            "locationQuery": location_query,
            "maxCrawledPlacesPerSearch": max_crawl,
            "language": "es",
            "countryCode": "es",
            "skipClosedPlaces": True,
            "maxReviews": 0,
            "maxImages": 0,
            "scrapePlaceDetailPage": False,
            "scrapeContacts": False,
        }
        resp = requests.post(api_url, json=payload, timeout=95)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Apify Google Maps devolvió HTTP {resp.status_code}: {resp.text[:200]}")
        items = resp.json()
        if not isinstance(items, list):
            items = []
        if items:
            try:
                tmp_c = cache_file.with_suffix(".json.tmp")
                tmp_c.write_text(
                    json.dumps({"cached_at": time.time(), "query": cache_raw_key, "items": items}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp_c, cache_file)
            except Exception as e:
                print(f"[GMaps Cache Write Warning] {e}")

    candidatos: List[Dict[str, Any]] = []
    vistos_nombres = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("permanentlyClosed") or item.get("temporarilyClosed"):
            continue
        nombre = str(item.get("title") or "").strip()
        if not nombre or es_cadena_o_franquicia(nombre):
            continue
        norm_nom = nombre.lower()
        if norm_nom in vistos_nombres:
            continue

        reviews_count = int(item.get("reviewsCount") or 0)
        try:
            rating = round(float(item.get("totalScore") or 0.0), 1)
        except (TypeError, ValueError):
            rating = 0.0

        if min_reviews > 0 and reviews_count < min_reviews:
            continue

        vistos_nombres.add(norm_nom)
        telefono = str(item.get("phone") or item.get("phoneUnformatted") or "").strip()
        ciudad_item = str(item.get("city") or localidad or "Local").strip()
        prov_item = str(item.get("state") or provincia or "").strip()
        cp_item = str(item.get("postalCode") or codigo_postal or "").strip()
        direccion = str(item.get("street") or item.get("address") or "Dirección en Google Maps").strip()

        raw_web = str(item.get("website") or "").strip()
        ig_directo = ""
        web_oficial = ""
        enlace_extra = ""
        if raw_web:
            if "instagram.com" in raw_web.lower():
                ig_directo = raw_web
            elif not es_dominio_no_web(raw_web) and extraer_sitio_web_perfil({"website": raw_web}):
                web_oficial = raw_web
            else:
                enlace_extra = raw_web

        loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
        raw_id = str(item.get("placeId") or item.get("cid") or slugify(f"{nombre}-{ciudad_item}"))
        osm_id = "gmaps_" + re.sub(r"[^a-zA-Z0-9_-]", "", raw_id)[:48]

        candidatos.append({
            "osm_id": osm_id,
            "nombre": nombre,
            "direccion": direccion,
            "ciudad": ciudad_item,
            "provincia": prov_item,
            "codigo_postal": cp_item,
            "telefono": telefono,
            "email": "",
            "instagram_tag_osm": ig_directo,
            "web_oficial_gmaps": web_oficial,
            "enlace_extra_gmaps": enlace_extra,
            "google_maps_url": str(item.get("url") or "").strip(),
            "rating": rating,
            "reviews_count": reviews_count,
            "lat": loc_obj.get("lat"),
            "lon": loc_obj.get("lng"),
            "fuente_datos": "google_maps",
            "tags": {},
        })

    # Priorizar primero los comercios SIN web propia y con mayor número de reseñas reales
    candidatos.sort(key=lambda c: (0 if not c.get("web_oficial_gmaps") else 1, -int(c.get("reviews_count") or 0)))
    return candidatos


def _obtener_slugs_demos_conocidos(leads: Optional[List[Dict[str, Any]]] = None) -> set:
    if leads is None:
        leads = leer_leads_guardados()
    slugs = {l.get("demo_slug") for l in leads if l.get("demo_slug")}
    demos_dir = BASE_DIR / "demos"
    if demos_dir.exists():
        try:
            for d in demos_dir.iterdir():
                if d.is_dir() and not d.name.startswith(".") and (d / "index.html").exists():
                    slugs.add(d.name)
        except Exception:
            pass
    return slugs


def detectar_demo_existente(nombre: str, ciudad: str = "", slugs_conocidos: Optional[set] = None) -> Optional[str]:
    """Comprueba en O(1) si ya existe un slug registrado o compilado para este nombre/ciudad."""
    slugs = []
    nom_limpio = (nombre or "").strip()
    ciu_limpia = (ciudad or "").strip()
    if nom_limpio and ciu_limpia:
        slugs.append(slugify(f"{nom_limpio}-{ciu_limpia}"))
    if nom_limpio:
        slugs.append(slugify(nom_limpio))

    slugs_existentes = slugs_conocidos if slugs_conocidos is not None else _obtener_slugs_demos_conocidos()
    for s in slugs:
        if s and s in slugs_existentes:
            return s
    return None


def guardar_leads_deduplicados(nuevos_leads: List[Dict[str, Any]], campana_id: Optional[str] = None) -> int:
    with leads_lock:
        existentes = leer_leads_guardados()
        gh_base = obtener_base_github_pages()
        slugs_conocidos = _obtener_slugs_demos_conocidos(existentes)
        # Claves únicas para deduplicación: (nombre normalizado, ciudad normalizada)
        mapa = {}
        for l in existentes:
            k = (l.get("nombre", "").lower().strip(), l.get("ciudad", "").lower().strip())
            mapa[k] = l

        agregados = 0
        for l in nuevos_leads:
            cid = campana_id or l.get("campana_id")
            k = (l.get("nombre", "").lower().strip(), l.get("ciudad", "").lower().strip())
            if k in mapa:
                existente = mapa[k]
                # Asociar campaña
                campanas_list = existente.get("campana_ids") or []
                if isinstance(campanas_list, str):
                    campanas_list = [campanas_list]
                elif not isinstance(campanas_list, list):
                    campanas_list = []
                if cid and cid not in campanas_list:
                    campanas_list.append(cid)
                l["campana_ids"] = campanas_list
                if cid:
                    l["campana_id"] = cid
                elif existente.get("campana_id"):
                    l["campana_id"] = existente.get("campana_id")

                # Preservar demo previa y estado avanzado si ya existían
                if existente.get("demo_slug"):
                    l["demo_slug"] = existente.get("demo_slug")
                    l["demo_url"] = existente.get("demo_url") or f"{gh_base}/{existente['demo_slug']}/"
                    l["demo_url_absoluta"] = existente.get("demo_url_absoluta") or f"{gh_base}/{existente['demo_slug']}/"
                    l["demo_url_publica"] = existente.get("demo_url_publica") or f"{gh_base}/{existente['demo_slug']}/"
                    l["demo_vibe"] = existente.get("demo_vibe", "")
                    if existente.get("estado") in [
                        "Web Generada", "DM Enviado", "WhatsApp Enviado", "Email Enviado",
                        "Contactado", "Respuesta Recibida", "Cerrado", "No Generar"
                    ]:
                        l["estado"] = existente.get("estado")
                else:
                    slug_existente = detectar_demo_existente(l.get("nombre", ""), l.get("ciudad", ""), slugs_conocidos=slugs_conocidos)
                    if slug_existente:
                        l["demo_slug"] = slug_existente
                        l["demo_url"] = f"{gh_base}/{slug_existente}/"
                        l["demo_url_absoluta"] = f"{gh_base}/{slug_existente}/"
                        l["demo_url_publica"] = f"{gh_base}/{slug_existente}/"
                        if l.get("estado") in ["Sin Web", "Tiene Web"]:
                            l["estado"] = "Web Generada"

                # Preservar contacto y métricas si el re-escaneo viene vacío
                for campo_keep in (
                    "telefono", "email", "demo_views", "demo_cta_clicks",
                    "demo_last_viewed_at", "demo_last_cta_at", "fecha_contacto",
                    "canal_contacto", "rating", "reviews_count", "fuente_datos",
                ):
                    if existente.get(campo_keep) and not l.get(campo_keep):
                        l[campo_keep] = existente[campo_keep]

                mapa[k].update(l)
            else:
                if cid:
                    l["campana_id"] = cid
                    l["campana_ids"] = [cid]
                else:
                    l["campana_ids"] = l.get("campana_ids", [])
                slug_existente = detectar_demo_existente(l.get("nombre", ""), l.get("ciudad", ""), slugs_conocidos=slugs_conocidos)
                if slug_existente:
                    l["demo_slug"] = slug_existente
                    l["demo_url"] = f"{gh_base}/{slug_existente}/"
                    l["demo_url_absoluta"] = f"{gh_base}/{slug_existente}/"
                    l["demo_url_publica"] = f"{gh_base}/{slug_existente}/"
                    if l.get("estado") in ["Sin Web", "Tiene Web"]:
                        l["estado"] = "Web Generada"

                mapa[k] = l
                agregados += 1

        lista_final = list(mapa.values())
        guardar_leads_db(lista_final)

        return agregados


# -------------------------------------------------------------
# 5.1. GESTIÓN DE CAMPAÑAS E HISTORIAL (SQLite)
# -------------------------------------------------------------
def leer_campanas() -> List[Dict[str, Any]]:
    with campaigns_lock:
        return leer_campanas_db()


def guardar_campanas_lista(campanas: List[Dict[str, Any]]):
    with campaigns_lock:
        guardar_campanas_db(campanas)


def registrar_o_actualizar_campana(camp_dict: Dict[str, Any]):
    campanas = leer_campanas()
    cid = camp_dict.get("id")
    encontrada = False
    for i, c in enumerate(campanas):
        if c.get("id") == cid:
            campanas[i].update(camp_dict)
            encontrada = True
            break
    if not encontrada:
        campanas.insert(0, camp_dict)
    guardar_campanas_lista(campanas)


def auto_migrar_campanas_iniciales():
    """Si no hay campañas pero hay leads existentes, crea campañas históricas agrupadas."""
    campanas = leer_campanas()
    if campanas:
        return
    leads = leer_leads_guardados()
    if not leads:
        return
    grupos = {}
    for l in leads:
        cat_raw = l.get("categoria", "Comercio Local")
        cat = cat_raw.split("(")[0].strip() or "Comercio Local"
        ciu = l.get("ciudad", "Local") or "Local"
        k = (cat, ciu)
        if k not in grupos:
            grupos[k] = []
        grupos[k].append(str(l.get("osm_id", "")))
    
    nuevas_campanas = []
    idx = 1
    for (cat, ciu), ids in grupos.items():
        cid = f"camp_init_{idx}_{int(time.time())}"
        nuevas_campanas.append({
            "id": cid,
            "nombre": f"{cat.title()} · {ciu.title()}",
            "categoria": cat,
            "ubicacion": ciu,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "leads_count": len(ids),
            "lead_ids": [x for x in ids if x]
        })
        for l in leads:
            if str(l.get("osm_id", "")) in ids:
                l["campana_id"] = cid
                l["campana_ids"] = [cid]
        idx += 1
    
    if nuevas_campanas:
        guardar_campanas_lista(nuevas_campanas)
        guardar_leads_db(leads)


# -------------------------------------------------------------
# 6. MODELOS PYDANTIC Y ENDPOINTS FASTAPI
# -------------------------------------------------------------
class ScanRequest(BaseModel):
    codigo_postal: Optional[str] = ""
    localidad: Optional[str] = ""
    provincia: Optional[str] = ""
    categoria: str
    max_comercios: int = 20
    fuente: Optional[str] = "auto"  # "auto", "google_maps" o "osm"
    min_reviews: int = 0


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Página principal de la aplicación."""
    return templates.TemplateResponse(request=request, name="index.html")


_tracking_cache = {"ts": 0.0, "stats": {}}
TRACKING_CACHE_TTL = 20.0


def obtener_stats_tracking(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """Consulta métricas agregadas de vistas y clics CTA desde Cloudflare Pages /_api/stats."""
    load_dotenv(override=True)
    worker_url = (os.getenv("TRACKING_WORKER_URL", "").strip() or f"{obtener_base_demos_publica()}/_api").rstrip("/")
    read_key = os.getenv("TRACKING_READ_KEY", "").strip()
    if not read_key or "tu_" in read_key:
        return {}

    now_ts = time.time()
    if not force and (now_ts - _tracking_cache["ts"]) < TRACKING_CACHE_TTL:
        return _tracking_cache["stats"]

    try:
        resp = requests.get(
            f"{worker_url}/stats",
            headers={"Authorization": f"Bearer {read_key}"},
            timeout=2.5,
        )
        if resp.status_code == 200:
            data = resp.json()
            stats = data.get("stats", {})
            if isinstance(stats, dict):
                _tracking_cache["ts"] = now_ts
                _tracking_cache["stats"] = stats
                return stats
    except Exception as e:
        print(f"[Tracking Sync Warning] {e}")

    return _tracking_cache["stats"]


@app.post("/demos/stats/reset")
async def reset_demo_stats(request: Request):
    """Resetea las visualizaciones y clics CTA tanto en Cloudflare D1 como en la BD local."""
    slug = ""
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            body = await request.json()
            slug = str(body.get("slug") or "").strip().lower()
    except Exception:
        pass

    load_dotenv(override=True)
    worker_url = (os.getenv("TRACKING_WORKER_URL", "").strip() or f"{obtener_base_demos_publica()}/_api").rstrip("/")
    read_key = os.getenv("TRACKING_READ_KEY", "").strip()
    if read_key and "tu_" not in read_key:
        try:
            requests.post(
                f"{worker_url}/reset",
                headers={"Authorization": f"Bearer {read_key}", "Content-Type": "application/json"},
                json={"slug": slug} if slug else {},
                timeout=4.0,
            )
        except Exception as e:
            print(f"[Tracking Reset Warning] {e}")

    _tracking_cache["ts"] = 0.0
    _tracking_cache["stats"] = {}

    leads = leer_leads_guardados()
    updated = 0
    for l in leads:
        if not slug or str(l.get("demo_slug") or "").strip().lower() == slug:
            if l.get("demo_views") or l.get("demo_cta_clicks"):
                l["demo_views"] = 0
                l["demo_cta_clicks"] = 0
                updated += 1
    if updated:
        guardar_leads_db(leads)

    return {"status": "ok", "reset": slug or "all", "updated_leads": updated}


@app.get("/health")
async def health_check():
    """Estado del servidor y verificación de la API de Gemini y SMTP."""
    load_dotenv(override=True)
    estado_gemini = obtener_estado_gemini()
    smtp_user = os.getenv("SMTP_EMAIL", "").strip()
    smtp_pwd = os.getenv("SMTP_APP_PASSWORD", "").strip()
    smtp_ok = bool(smtp_user and smtp_pwd and "tu_correo" not in smtp_user)
    read_key = os.getenv("TRACKING_READ_KEY", "").strip()
    apify_key = (os.getenv("APIFY_TOKEN") or os.getenv("APIFY_API_KEY") or "").strip()
    return {
        "status": "ok",
        "gemini_configurado": estado_gemini["configurado"],
        "modelo": estado_gemini["modelo_primario"],
        "cascada": estado_gemini["cascada"],
        "modelos_en_cooldown": estado_gemini.get("modelos_en_cooldown", []),
        "duckduckgo_disponible": HAS_DDGS,
        "google_genai_instalado": estado_gemini["sdk_instalado"],
        "apify_configurado": bool(apify_key and "tu_" not in apify_key),
        "smtp_configurado": smtp_ok,
        "smtp_email": smtp_user if smtp_ok else "",
        "demos_base_url": obtener_base_demos_publica(),
        "tracking_configurado": bool(read_key and "tu_" not in read_key),
        "waas_setup_eur": int(os.getenv("WAAS_SETUP_EUR", "390") or 390),
        "waas_monthly_eur": int(os.getenv("WAAS_MONTHLY_EUR", "49") or 49),
    }


def _auditar_calidad_web(url: str, timeout: float = 4.5) -> Dict[str, Any]:
    """
    Audita en vivo si una web:
    1) Está caída / rota / en parking / en construcción (`caida=True`)
    2) Funciona pero es antigua u obsoleta (`antigua=True`, con `score_obsolescencia` e `issues`)
    3) Está activa y razonablemente moderna (`activa=True, caida=False, antigua=False`)
    """
    raw = (url or "").strip()
    if not raw:
        return {"activa": False, "caida": True, "antigua": False, "score_obsolescencia": 100, "motivo": "URL vacía", "issues": ["URL vacía"], "final_url": ""}
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw

    candidatos = [raw]
    if raw.startswith("https://"):
        candidatos.append("http://" + raw[len("https://"):])

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    resp = None
    ultimo_error = "No responde"
    ssl_fallo = False
    es_antibot_red = False
    antibot_codes = {403, 406, 429, 503}
    for try_url in candidatos:
        try:
            r = requests.get(try_url, headers=headers, timeout=timeout, allow_redirects=True, stream=True)
            if r.status_code < 400 or r.status_code in antibot_codes:
                resp = r
                break
            ultimo_error = f"HTTP {r.status_code}"
            r.close()
        except requests.exceptions.SSLError:
            ssl_fallo = True
            ultimo_error = "Error SSL"
            continue
        except requests.exceptions.ConnectionError as exc:
            msg = str(exc).lower()
            if "nodename" in msg or "name or service not known" in msg or "failed to resolve" in msg or "getaddrinfo" in msg:
                ultimo_error = "Dominio no resuelve (DNS)"
            elif "remotedisconnected" in msg or "connection aborted" in msg or "connection reset" in msg:
                es_antibot_red = True
                ultimo_error = "No verificable (conexión cerrada por servidor/anti-robots)"
                break
            else:
                ultimo_error = "Conexión rechazada"
        except requests.exceptions.Timeout:
            es_antibot_red = True
            ultimo_error = "No verificable (timeout / posible bloqueo anti-robots)"
        except Exception:
            ultimo_error = "Error de conexión"

    fecha_audit = datetime.now().strftime("%Y-%m-%d %H:%M")
    if resp is None:
        if es_antibot_red:
            return {
                "activa": True,
                "caida": False,
                "antigua": False,
                "antibot": True,
                "no_verificable": True,
                "score_obsolescencia": 0,
                "motivo": ultimo_error,
                "issues": [],
                "final_url": raw,
                "evidencia": {"status_code": 0, "antibot": True, "no_verificable": True, "motivo": ultimo_error, "fecha": fecha_audit},
            }
        return {
            "activa": False,
            "caida": True,
            "antigua": False,
            "antibot": False,
            "no_verificable": False,
            "score_obsolescencia": 100,
            "motivo": ultimo_error,
            "issues": [ultimo_error],
            "final_url": "",
            "evidencia": {"status_code": 0, "antibot": False, "no_verificable": False, "motivo": ultimo_error, "fecha": fecha_audit},
        }

    # Leer hasta </head> o máx ~600 KB (webs Divi/WP Rocket inyectan CSS antes de <meta name="viewport">)
    html = ""
    try:
        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=16384, decode_unicode=False):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= 600000 or b"</head>" in chunk.lower():
                break
        raw_bytes = b"".join(chunks)
        html = raw_bytes.decode(resp.encoding or "utf-8", errors="ignore")
    except Exception:
        html = ""
    finally:
        final_url = str(getattr(resp, "url", "") or raw)
        status_code = int(getattr(resp, "status_code", 200) or 200)
        content_type = str(resp.headers.get("content-type", "") or "").lower()
        resp_headers_low = {str(k).lower(): str(v).lower() for k, v in (resp.headers or {}).items()}
        resp.close()

    html_low = html.lower()
    antibot_markers = [
        "just a moment...",
        "checking your browser",
        "checking the site connection security",
        "robot challenge",
        "security check",
        "challenge-platform",
        "__cf_chl_",
        "attention required! | cloudflare",
        "enable javascript and cookies to continue",
        "cf-browser-verification",
        "cf_chl_opt",
        "sgcaptcha",
        "imunify360",
        "bot protection",
        "incapsula incident id",
        "datadome",
        "sucuri website firewall",
        "wordfence",
        "access denied |",
        "please verify you are a human",
    ]
    has_antibot_header = (
        resp_headers_low.get("cf-mitigated") == "challenge"
        or "datadome" in resp_headers_low.get("server", "")
        or "sucuri" in resp_headers_low.get("server", "")
        or "x-sucuri-id" in resp_headers_low
        or "x-iinfo" in resp_headers_low
    )
    has_antibot_html = any(m in html_low for m in antibot_markers)

    if status_code in (403, 406, 429) or (status_code == 503 and (has_antibot_header or has_antibot_html or "cloudflare" in resp_headers_low.get("server", ""))) or has_antibot_html:
        motivo_ab = f"No verificable: protección anti-robots / WAF (HTTP {status_code})"
        return {
            "activa": True,
            "caida": False,
            "antigua": False,
            "antibot": True,
            "no_verificable": True,
            "score_obsolescencia": 0,
            "motivo": motivo_ab,
            "issues": [],
            "final_url": final_url,
            "evidencia": {"status_code": status_code, "antibot": True, "no_verificable": True, "motivo": motivo_ab, "fecha": fecha_audit},
        }

    if status_code >= 500:
        return {
            "activa": False,
            "caida": True,
            "antigua": False,
            "antibot": False,
            "no_verificable": False,
            "score_obsolescencia": 100,
            "motivo": f"HTTP {status_code}",
            "issues": [f"HTTP {status_code}"],
            "final_url": final_url,
            "evidencia": {"status_code": status_code, "antibot": False, "no_verificable": False, "motivo": f"HTTP {status_code}", "fecha": fecha_audit},
        }

    es_html = ("text/html" in content_type) or ("<html" in html_low) or ("<!doctype" in html_low)
    # Detectar parking / dominio en venta / servidor vacío
    parking_kws = [
        "domain for sale", "buy this domain", "este dominio está en venta", "sedoparking",
        "hugedomains", "account suspended", "apache2 ubuntu default page", "welcome to nginx!",
        "plesk obsidian", "web server's default page"
    ]
    for kw in parking_kws:
        if kw in html_low:
            return {"activa": False, "caida": True, "antigua": False, "score_obsolescencia": 100, "motivo": "Dominio en parking o suspendido", "issues": ["Dominio en parking o suspendido"], "final_url": final_url}

    if len(html) < 2500 and any(k in html_low for k in ["en construcción", "en construccion", "under construction", "coming soon", "próximamente", "proximamente"]):
        return {"activa": False, "caida": True, "antigua": False, "score_obsolescencia": 100, "motivo": "Web en construcción", "issues": ["Web en construcción"], "final_url": final_url}

    issues = []
    score = 0

    if not final_url.startswith("https://") or ssl_fallo:
        score += 40
        issues.append("Sin HTTPS seguro")

    if es_html and len(html) > 200 and not re.search(r'<meta[^>]+(?:name=["\']viewport["\']|content=["\'][^"\']*width\s*=\s*device-width)', html, re.I):
        score += 40
        issues.append("No adaptada a móvil (sin viewport)")

    if re.search(r'<!DOCTYPE\s+HTML\s+PUBLIC|<frameset\b|<marquee\b|<font\b|<center\b', html, re.I):
        score += 30
        issues.append("HTML obsoleto (HTML4/etiquetas antiguas)")
    elif len(re.findall(r'<table\b', html, re.I)) >= 4 and not re.search(r'flex|grid|bootstrap|tailwind', html_low):
        score += 25
        issues.append("Maquetación clásica con tablas")

    if ".swf" in html_low or "shockwave-flash" in html_low:
        score += 40
        issues.append("Usa Flash obsoleto")

    gen_m = re.search(r'<meta[^>]+name=["\']generator["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if gen_m:
        gen = gen_m.group(1).strip()
        gen_low = gen.lower()
        wp_m = re.search(r'wordpress\s+(\d+)\.(\d+)', gen_low)
        joomla_m = re.search(r'joomla!\s*(\d+)', gen_low)
        ps_m = re.search(r'prestashop\s*(\d+\.\d+)', gen_low)
        if wp_m and int(wp_m.group(1)) < 6:
            score += 35
            issues.append(f"CMS antiguo ({gen})")
        elif joomla_m and int(joomla_m.group(1)) < 4:
            score += 35
            issues.append(f"CMS antiguo ({gen})")
        elif ps_m and float(ps_m.group(1)) < 1.7:
            score += 35
            issues.append(f"CMS antiguo ({gen})")
        elif any(old in gen_low for old in ["dreamweaver", "frontpage", "mshtml", "microsoft publisher", "iweb", "muse"]):
            score += 40
            issues.append(f"Editor obsoleto ({gen})")

    if re.search(r'/index\.(php|html?|asp)\b|\.(html?|asp)\b', final_url, re.I):
        score += 20
        issues.append("URL clásica (.php/.html)")

    years = [int(y) for y in re.findall(r'(?:©|&copy;|copyright)[^0-9]{0,18}((?:19|20)\d{2})', html, re.I)]
    if years:
        max_y = max(years)
        if 1995 <= max_y <= 2022:
            score += 25
            issues.append(f"Copyright antiguo (© {max_y})")

    if any(k in final_url.lower() for k in ["tancament", "cerrado", "cierre"]):
        score += 35
        issues.append("Posible aviso de cierre/inactividad")

    antigua = score >= 35
    motivo = ", ".join(issues[:3]) if issues else ""
    return {
        "activa": True,
        "caida": False,
        "antigua": antigua,
        "antibot": False,
        "no_verificable": False,
        "score_obsolescencia": min(100, score),
        "motivo": motivo,
        "issues": issues,
        "final_url": final_url,
        "evidencia": {"status_code": status_code, "antibot": False, "no_verificable": False, "motivo": motivo or "OK", "fecha": fecha_audit},
    }


def _comprobar_web_activa(url: str, timeout: float = 3.5) -> tuple[bool, str]:
    """Wrapper de compatibilidad sobre _auditar_calidad_web."""
    res = _auditar_calidad_web(url, timeout=timeout)
    return bool(res["activa"]), str(res.get("motivo") or "")


def calcular_prioridad_lead(lead: dict) -> tuple:
    web_caida = bool(lead.get("web_caida") or lead.get("estado") == "Web Caída")
    web_antigua = bool(lead.get("web_antigua") or lead.get("estado") == "Web Antigua")
    tiene_web = False if web_caida else bool(lead.get("tiene_web") or lead.get("web_detectada") or lead.get("estado") in ("Tiene Web", "Web Antigua"))
    tiene_ig = bool(lead.get("instagram_url") or lead.get("instagram_handle"))
    tiene_enlaces = bool(lead.get("enlaces_internet") and len(lead["enlaces_internet"]) > 0)

    if web_caida:
        base_score, base_label = (100 if tiene_ig else 95, "⚠️ Web Caída")
    elif web_antigua:
        base_score, base_label = (85 if tiene_ig else 75, "🏚️ Web Antigua")
    elif tiene_ig and not tiene_web:
        base_score, base_label = (100, "🔥 Alta Prioridad")
    elif not tiene_web and tiene_enlaces:
        base_score, base_label = (60, "⚡ Prioridad Media")
    elif not tiene_web:
        base_score, base_label = (30, "⚪ Sin Web")
    else:
        base_score, base_label = (10, "🌐 Ya Tiene Web")

    # Bonus por tracción real demostrada en Google Maps (+30 reseñas y teléfono directo)
    if int(lead.get("reviews_count") or 0) >= 30 and bool(lead.get("telefono")):
        base_score += 15

    if lead.get("estado") not in ("Cerrado", "No Generar"):
        if int(lead.get("demo_cta_clicks") or 0) > 0:
            return (base_score + 60, "🔥 Clic en Activar Web")
        if int(lead.get("demo_views") or 0) > 0:
            return (base_score + 30, "👁️ Demo Abierta")

    return (base_score, base_label)


@app.post("/tracking/sync")
def sync_tracking_stats():
    """Fuerza la sincronización de aperturas y clics CTA desde Cloudflare D1 hacia leads.json."""
    stats = obtener_stats_tracking(force=True)
    updated = 0
    with leads_lock:
        leads = leer_leads_guardados()
        for l in leads:
            slug = l.get("demo_slug")
            if slug and slug in stats:
                st = stats[slug]
                l["demo_views"] = max(int(l.get("demo_views") or 0), int(st.get("views", 0)))
                l["demo_cta_clicks"] = max(int(l.get("demo_cta_clicks") or 0), int(st.get("cta_clicks", 0)))
                l["demo_last_viewed_at"] = st.get("last_viewed_at") or l.get("demo_last_viewed_at", "")
                l["demo_last_cta_at"] = st.get("last_cta_at") or l.get("demo_last_cta_at", "")
                updated += 1
        guardar_leads_db(leads)
    return {"status": "ok", "tracked_slugs": len(stats), "updated_leads": updated, "stats": stats}


@app.post("/leads/audit-webs")
def audit_leads_webs(campana_id: Optional[str] = None):
    """Audita en paralelo las webs detectadas de los leads guardados (caídas, en parking o antiguas)."""
    from concurrent.futures import ThreadPoolExecutor

    leads = leer_leads_guardados()
    candidatos = []
    for idx, l in enumerate(leads):
        url = (l.get("web_detectada") or "").strip()
        if not url:
            continue
        if campana_id and campana_id != "all":
            cids = l.get("campana_ids") or ([l.get("campana_id")] if l.get("campana_id") else [])
            if campana_id not in cids:
                continue
        candidatos.append((idx, url))

    if not candidatos:
        return {"status": "ok", "audited": 0, "caidas": 0, "antiguas": 0, "activas": 0}

    resultados = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        fut_map = {ex.submit(_auditar_calidad_web, url, 4.0): idx for idx, url in candidatos}
        for fut, idx in fut_map.items():
            try:
                resultados[idx] = fut.result(timeout=6)
            except Exception:
                pass

    caidas = 0
    antiguas = 0
    activas = 0
    with leads_lock:
        fresh_leads = leer_leads_guardados()
        for idx, audit in resultados.items():
            if idx >= len(fresh_leads):
                continue
            l = fresh_leads[idx]
            l["tiene_web"] = bool(audit["activa"])
            l["web_caida"] = bool(audit["caida"])
            l["web_antigua"] = bool(audit["antigua"])
            l["web_error"] = audit["motivo"]
            l["web_issues"] = audit["issues"]
            l["web_obsolescence_score"] = audit["score_obsolescencia"]
            if audit["caida"]:
                caidas += 1
                if l.get("estado") in ("Sin Web", "Tiene Web", "Web Antigua"):
                    l["estado"] = "Web Caída"
            elif audit["antigua"]:
                antiguas += 1
                if l.get("estado") in ("Sin Web", "Tiene Web", "Web Caída"):
                    l["estado"] = "Web Antigua"
            else:
                activas += 1
                if l.get("estado") in ("Web Caída", "Web Antigua"):
                    l["estado"] = "Tiene Web"
        guardar_leads_db(fresh_leads)

    return {"status": "ok", "audited": len(resultados), "caidas": caidas, "antiguas": antiguas, "activas": activas}


@app.get("/leads")
def get_leads():
    """Devuelve todos los leads calculando el tiempo transcurrido, alertas de seguimiento temporal y ordenados por prioridad de prospección."""
    leads = leer_leads_guardados()
    now = datetime.now(timezone.utc)
    gh_base = obtener_base_github_pages()
    tracking_stats = obtener_stats_tracking(force=False)
    slugs_conocidos = _obtener_slugs_demos_conocidos(leads)
    demos_dir = BASE_DIR / "demos"
    slugs_locales = set()
    if demos_dir.exists():
        try:
            slugs_locales = {
                d.name for d in demos_dir.iterdir()
                if d.is_dir() and not d.name.startswith(".") and (d / "index.html").exists()
            }
        except Exception:
            pass

    for l in leads:
        slug = l.get("demo_slug")
        if slug and slug in tracking_stats:
            st = tracking_stats[slug]
            l["demo_views"] = max(int(l.get("demo_views") or 0), int(st.get("views", 0)))
            l["demo_cta_clicks"] = max(int(l.get("demo_cta_clicks") or 0), int(st.get("cta_clicks", 0)))
            l["demo_last_viewed_at"] = st.get("last_viewed_at") or l.get("demo_last_viewed_at", "")
            l["demo_last_cta_at"] = st.get("last_cta_at") or l.get("demo_last_cta_at", "")
        else:
            l["demo_views"] = int(l.get("demo_views") or 0)
            l["demo_cta_clicks"] = int(l.get("demo_cta_clicks") or 0)

        score, label = calcular_prioridad_lead(l)
        l["prioridad_score"] = score
        l["prioridad_label"] = label

        fc_str = l.get("fecha_contacto")
        horas_transcurridas = 0
        alerta_seguimiento = False
        if fc_str:
            try:
                fc = datetime.fromisoformat(fc_str.replace("Z", "+00:00"))
                if fc.tzinfo is None:
                    fc = fc.replace(tzinfo=timezone.utc)
                horas_transcurridas = round((now - fc).total_seconds() / 3600, 1)
                if l.get("estado") in ("DM Enviado", "WhatsApp Enviado", "Email Enviado") and horas_transcurridas >= 48:
                    alerta_seguimiento = True
            except Exception:
                pass
        l["horas_transcurridas"] = horas_transcurridas
        l["alerta_seguimiento"] = alerta_seguimiento

        # Auto-detectar demo previamente existente en O(1) sin releer disco
        if not l.get("demo_slug"):
            slug_existente = detectar_demo_existente(l.get("nombre", ""), l.get("ciudad", ""), slugs_conocidos=slugs_conocidos)
            if slug_existente:
                l["demo_slug"] = slug_existente
                l["demo_url"] = f"{gh_base}/{slug_existente}/"
                l["demo_url_publica"] = f"{gh_base}/{slug_existente}/"
                l["demo_url_absoluta"] = f"{gh_base}/{slug_existente}/"
                if l.get("estado") in ["Sin Web", "Tiene Web"]:
                    l["estado"] = "Web Generada"
        elif l.get("demo_slug"):
            slug = l["demo_slug"]
            url_actual = l.get("demo_url_publica") or l.get("demo_url") or ""
            es_legacy_gh = "github.io" in url_actual and slug not in slugs_locales
            if not es_legacy_gh:
                l["demo_url"] = f"{gh_base}/{slug}/"
                l["demo_url_publica"] = f"{gh_base}/{slug}/"
                l["demo_url_absoluta"] = f"{gh_base}/{slug}/"

        # Compatibilidad: asegurar URLs de búsqueda directa y enlaces_internet
        if not l.get("google_search_url") and l.get("nombre"):
            q_enc = urllib.parse.quote_plus(f"{l['nombre']} {l.get('ciudad', '')}")
            l["google_search_url"] = f"https://www.google.com/search?q={q_enc}"
        if not l.get("google_maps_url") and l.get("nombre"):
            q_enc = urllib.parse.quote_plus(f"{l['nombre']} {l.get('ciudad', '')}")
            l["google_maps_url"] = f"https://www.google.com/maps/search/?api=1&query={q_enc}"
        if "enlaces_internet" not in l:
            l["enlaces_internet"] = []

    # Ordenar por prioridad descendente: Con IG y Sin Web primero (100 -> 60 -> 30 -> 10)
    leads.sort(key=lambda x: x.get("prioridad_score", 0), reverse=True)
    return leads


@app.delete("/leads")
def clear_leads():
    """Vacía la lista de leads guardados y reinicia las campañas."""
    with leads_lock:
        guardar_leads_db([])
    with campaigns_lock:
        guardar_campanas_db([])
    return {"status": "ok", "mensaje": "Base de datos de leads y campañas reiniciada."}


@app.get("/campaigns")
def get_campaigns():
    """Devuelve todas las campañas/sesiones de prospección con conteos de leads actualizados."""
    auto_migrar_campanas_iniciales()
    campanas = leer_campanas()
    leads = leer_leads_guardados()

    # Recalcular conteos de leads vivos por campaña
    conteo_por_campana = {}
    conteo_prioridad_por_campana = {}
    conteo_demos_por_campana = {}

    for l in leads:
        cids = l.get("campana_ids") or ([l.get("campana_id")] if l.get("campana_id") else [])
        for cid in cids:
            if not cid:
                continue
            conteo_por_campana[cid] = conteo_por_campana.get(cid, 0) + 1
            if (l.get("instagram_url") or l.get("instagram_handle")) and not l.get("tiene_web") and l.get("estado") != "Tiene Web":
                conteo_prioridad_por_campana[cid] = conteo_prioridad_por_campana.get(cid, 0) + 1
            if l.get("demo_slug"):
                conteo_demos_por_campana[cid] = conteo_demos_por_campana.get(cid, 0) + 1

    for c in campanas:
        cid = c.get("id")
        c["leads_count"] = conteo_por_campana.get(cid, c.get("leads_count", 0))
        c["prioridad_count"] = conteo_prioridad_por_campana.get(cid, 0)
        c["demos_count"] = conteo_demos_por_campana.get(cid, 0)

    return campanas


@app.delete("/campaigns/{campana_id}")
def delete_campaign(campana_id: str):
    """Elimina una campaña específica y sus leads asociados."""
    campanas = leer_campanas()
    nuevas_campanas = [c for c in campanas if c.get("id") != campana_id]
    guardar_campanas_lista(nuevas_campanas)

    with leads_lock:
        leads = leer_leads_guardados()
        leads_restantes = []
        for l in leads:
            cids = l.get("campana_ids") or ([l.get("campana_id")] if l.get("campana_id") else [])
            cids_actualizados = [c for c in cids if c != campana_id]
            if cids_actualizados:
                l["campana_ids"] = cids_actualizados
                l["campana_id"] = cids_actualizados[0]
                leads_restantes.append(l)

        guardar_leads_db(leads_restantes)

    return {"status": "ok", "mensaje": f"Campaña '{campana_id}' eliminada con éxito."}


@app.get("/campaigns/{campana_id}/export-csv")
def export_campaign_csv(campana_id: str):
    """Exporta en CSV únicamente los prospectos de una campaña específica."""
    leads = leer_leads_guardados()
    campanas = leer_campanas()
    camp_nombre = "campana"
    for c in campanas:
        if c.get("id") == campana_id:
            camp_nombre = slugify(c.get("nombre", "campana"))
            break

    leads_campana = [
        l for l in leads 
        if campana_id in (l.get("campana_ids") or ([l.get("campana_id")] if l.get("campana_id") else []))
    ]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "OSM ID", "Nombre", "Categoría", "Dirección", "Ciudad", "Código Postal",
        "Teléfono", "Instagram Handle", "Instagram URL", "Gemini Verificado",
        "Razón Gemini", "Estado", "Web Demo URL", "Vibe Demo", "Mensaje Prospección DM"
    ])

    for l in leads_campana:
        writer.writerow([
            l.get("osm_id", ""),
            l.get("nombre", ""),
            l.get("categoria", ""),
            l.get("direccion", ""),
            l.get("ciudad", ""),
            l.get("codigo_postal", ""),
            l.get("telefono", ""),
            l.get("instagram_handle", ""),
            l.get("instagram_url", ""),
            "Sí" if l.get("gemini_verificado") else "No",
            l.get("gemini_razon", ""),
            l.get("estado", "Sin Web"),
            l.get("demo_url_absoluta", l.get("demo_url", "")),
            l.get("demo_vibe", ""),
            l.get("mensaje_dm", "")
        ])

    output.seek(0)
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=leads_{camp_nombre}.csv"}
    )


@app.get("/agent/suggest-outliers")
def get_outlier_suggestions(localidad: Optional[str] = "", provincia: Optional[str] = ""):
    """Devuelve sugerencias de nichos outliers y atípicos generadas por el Agente Gemini."""
    sugerencias = sugerir_nichos_outlier(localidad=localidad or "", provincia=provincia or "")
    return {"status": "ok", "localidad": localidad, "provincia": provincia, "sugerencias": sugerencias}


@app.get("/agent/memory")
def get_agent_memory():
    """Devuelve la base de conocimiento y mapeos aprendidos por el Agente."""
    return leer_memoria_agente()


def _evaluar_comercio_para_lead(
    com: Dict[str, Any],
    loc: str,
    prov: str,
    cat_usuario: str,
    osm_key: str,
    osm_value: str,
    fuente_activa: str,
    campaign_id: str,
    campaign_name: str,
) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Helper unificado para /scan y /scan-stream: investiga presencia, filtra cadenas y construye el lead."""
    nombre = com["nombre"]
    ciudad = com.get("ciudad") or loc or "Local"
    prov_lead = com.get("provincia") or prov or ""
    ig_osm = com.get("instagram_tag_osm", "")
    calle = com.get("direccion", "")

    nombre_para_buscar = (
        f"{nombre} {calle}".strip()
        if nombre.lower().strip() in ["clínica dental", "clinica dental", "dentista", "peluqueria", "taller"] and calle
        else nombre
    )

    presencia = investigar_presencia_negocio(nombre_para_buscar, ciudad, ig_osm)
    ig_info = presencia["instagram"]
    enlaces_internet = list(presencia["enlaces_internet"])
    web_detectada = com.get("web_oficial_gmaps") or presencia["web_detectada"]
    if com.get("enlace_extra_gmaps") and not any(e.get("url") == com["enlace_extra_gmaps"] for e in enlaces_internet):
        enlaces_internet.append(clasificar_fuente_web(com["enlace_extra_gmaps"], nombre))
    google_search_url = presencia["google_search_url"]
    google_maps_url = com.get("google_maps_url") or presencia["google_maps_url"]

    datos_para_analisis = []
    if ig_info["encontrado"]:
        datos_para_analisis.append(f"Perfil de Instagram detectado:\n{ig_info['datos_crudos']}")
    if web_detectada:
        datos_para_analisis.append(f"Sitio web detectado en rastreo:\n- URL: {web_detectada}")
    if enlaces_internet:
        resumen_enlaces = "\n".join(
            [f"- {e['label']}: {e['url']} | {e.get('titulo', '')} {e.get('snippet', '')}" for e in enlaces_internet if e.get('url') != ig_info.get('url')]
        )
        if resumen_enlaces:
            datos_para_analisis.append(f"Otras fuentes y enlaces encontrados en internet:\n{resumen_enlaces}")

    if datos_para_analisis:
        analisis = verificar_y_redactar_pitch(
            nombre_negocio=nombre,
            datos_presencia="\n\n".join(datos_para_analisis),
            ciudad=ciudad,
            tiene_ig=ig_info["encontrado"],
            web_existente=web_detectada
        )
    else:
        analisis = {
            "es_gran_cadena": False,
            "es_perfil_correcto": False,
            "razon": "No se detectó perfil de Instagram ni presencia web directa en el rastreo inicial",
            "mensaje_dm_sugerido": "",
            "mensaje_seguimiento": ""
        }

    if analisis.get("es_gran_cadena") or es_cadena_o_franquicia(nombre, com.get("tags")):
        return None, "Gran cadena o franquicia detectada"

    if ig_info["encontrado"] and not analisis.get("es_perfil_correcto"):
        ig_url = ""
        ig_handle = ""
        mensaje_dm = ""
        mensaje_seguimiento = ""
        razon = analisis.get("razon", "Perfil de Instagram no coincidente")
    elif ig_info["encontrado"] and analisis.get("es_perfil_correcto"):
        ig_url = ig_info["url"]
        ig_handle = ig_info["handle"]
        mensaje_dm = analisis.get("mensaje_dm_sugerido", "")
        mensaje_seguimiento = analisis.get("mensaje_seguimiento", "")
        razon = analisis.get("razon", "Perfil de Instagram verificado y coincidente")
    elif enlaces_internet:
        ig_url = ""
        ig_handle = ""
        mensaje_dm = analisis.get("mensaje_dm_sugerido", "")
        mensaje_seguimiento = analisis.get("mensaje_seguimiento", "")
        nombres_fuentes = ", ".join(list(dict.fromkeys([e['label'] for e in enlaces_internet])))
        razon = f"Sin Instagram. Presencia online detectada ({len(enlaces_internet)} fuentes: {nombres_fuentes})"
    else:
        ig_url = ""
        ig_handle = ""
        mensaje_dm = ""
        mensaje_seguimiento = ""
        razon = "Sin Instagram ni presencia web detectada"

    if analisis.get("tiene_web_oficial") and analisis.get("web_oficial_url"):
        web_detectada = analisis["web_oficial_url"]

    tiene_web_detectada = bool(web_detectada or analisis.get("tiene_web_oficial"))
    web_caida = False
    web_antigua = False
    web_error = ""
    web_issues = []
    web_obsolescence_score = 0
    if tiene_web_detectada and web_detectada:
        audit_web = _auditar_calidad_web(web_detectada)
        if audit_web["caida"]:
            web_caida = True
            web_error = audit_web["motivo"]
            web_issues = audit_web["issues"]
            web_obsolescence_score = 100
            razon = f"Web registrada ({web_detectada}) NO funciona ({web_error}). Oportunidad prioritaria."
        elif audit_web["antigua"]:
            web_antigua = True
            web_error = audit_web["motivo"]
            web_issues = audit_web["issues"]
            web_obsolescence_score = audit_web["score_obsolescencia"]
            razon = f"Web antigua/mejorable ({web_error}). Oportunidad de rediseño."

    tiene_web_real = tiene_web_detectada and not web_caida
    estado_inicial = "Web Caída" if web_caida else ("Web Antigua" if web_antigua else ("Tiene Web" if tiene_web_real else "Sin Web"))

    lead = {
        "osm_id": com["osm_id"],
        "nombre": nombre,
        "categoria": f"{cat_usuario.title()} (Google Maps)" if fuente_activa == "google_maps" else f"{cat_usuario} ({osm_key}:{osm_value})",
        "direccion": com["direccion"],
        "ciudad": ciudad,
        "provincia": prov_lead,
        "codigo_postal": com["codigo_postal"],
        "telefono": com["telefono"],
        "email": com.get("email", ""),
        "rating": com.get("rating", 0.0),
        "reviews_count": com.get("reviews_count", 0),
        "fuente_datos": com.get("fuente_datos", fuente_activa),
        "lat": com.get("lat"),
        "lon": com.get("lon"),
        "tiene_web": tiene_web_real,
        "web_caida": web_caida,
        "web_antigua": web_antigua,
        "web_error": web_error,
        "web_issues": web_issues,
        "web_obsolescence_score": web_obsolescence_score,
        "instagram_url": ig_url,
        "instagram_handle": ig_handle,
        "enlaces_internet": enlaces_internet,
        "web_detectada": web_detectada,
        "google_search_url": google_search_url,
        "google_maps_url": google_maps_url,
        "gemini_verificado": bool(analisis.get("es_perfil_correcto")),
        "gemini_razon": razon,
        "mensaje_dm": mensaje_dm,
        "mensaje_seguimiento": mensaje_seguimiento,
        "estado": estado_inicial,
        "demo_slug": "",
        "demo_url": "",
        "demo_vibe": "",
        "campana_id": campaign_id,
        "campana_nombre": campaign_name,
        "campana_ids": [campaign_id]
    }
    return lead, None


@app.post("/scan")
def scan_local_leads(req: ScanRequest):
    """
    Orquesta el pipeline completo de prospección:
    1. Normaliza la categoría a etiquetas OSM con Gemini o memoria aprendida.
    2. Crea una Campaña / Sesión de prospección aislada.
    3. Consulta OpenStreetMap (por localidad, provincia y/o código postal) filtrando negocios sin web.
    4. Descubre o extrae el perfil de Instagram y huella en internet.
    5. Verifica con Gemini y redacta el pitch comercial adaptado.
    6. Deduplica y persiste en data/leads.json y data/campaigns.json.
    """
    cp = (req.codigo_postal or "").strip()
    loc = (req.localidad or "").strip()
    prov = (req.provincia or "").strip()
    cat_usuario = req.categoria.strip()

    if not cat_usuario:
        raise HTTPException(status_code=400, detail="La categoría de negocio es obligatoria.")

    if not cp and not loc and not prov:
        raise HTTPException(
            status_code=400,
            detail="Debes especificar al menos un dato de ubicación: Localidad / Municipio, Provincia o Código Postal."
        )

    ubicacion_texto = ", ".join([p for p in [loc, prov, f"CP {cp}" if cp else ""] if p])
    campaign_id = f"camp_{int(time.time())}"
    campaign_name = f"{cat_usuario.title()} · {ubicacion_texto}"
    fuente_activa = _resolver_fuente_escaneo(req.fuente)
    min_rev = max(0, int(req.min_reviews or 0)) if fuente_activa == "google_maps" else 0

    if fuente_activa == "google_maps":
        osm_tag = {"key": "gmaps", "value": slugify(cat_usuario), "fuente": "google_maps"}
        osm_key, osm_value = "gmaps", osm_tag["value"]
        print(f"\n[1-2/4] Buscando en Google Maps '{cat_usuario}' ({ubicacion_texto}, mín. {min_rev} reseñas)...")
        comercios = consultar_google_maps_apify(
            categoria=cat_usuario,
            localidad=loc,
            provincia=prov,
            codigo_postal=cp,
            max_resultados=max(req.max_comercios * 2, 25),
            min_reviews=min_rev,
        )
    else:
        print(f"\n[1/4] Mapeando categoría '{cat_usuario}' con Agente Gemini...")
        osm_tag = mapear_categoria_osm(cat_usuario)
        osm_key = osm_tag["key"]
        osm_value = osm_tag["value"]

        print(f"[2/4] Buscando comercios en OSM ({ubicacion_texto}, {osm_key}={osm_value})...")
        comercios = consultar_overpass(
            codigo_postal=cp,
            osm_key=osm_key,
            osm_value=osm_value,
            localidad=loc,
            provincia=prov,
            max_resultados=50
        )
    print(f"      Encontrados {len(comercios)} comercios candidatos ({fuente_activa}).")

    campana_dict = {
        "id": campaign_id,
        "nombre": campaign_name,
        "categoria": cat_usuario,
        "ubicacion": ubicacion_texto,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "leads_count": 0,
        "lead_ids": []
    }
    registrar_o_actualizar_campana(campana_dict)

    if not comercios:
        actualizar_memoria_agente(cat_usuario, osm_tag, loc or prov, 0, 0)
        return {
            "status": "ok",
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "categoria_osm": osm_tag,
            "nuevos_leads_encontrados": 0,
            "mensaje": f"No se encontraron comercios sin página web con la etiqueta OSM '{osm_key}={osm_value}' en {ubicacion_texto}."
        }

    comercios_a_procesar = comercios[:req.max_comercios]
    prospectos_procesados = []

    print(f"[3/4 y 4/4] Investigando presencia online, verificando y generando pitch con Gemini...")
    for com in comercios_a_procesar:
        time.sleep(0.4)
        lead, _ = _evaluar_comercio_para_lead(
            com=com,
            loc=loc,
            prov=prov,
            cat_usuario=cat_usuario,
            osm_key=osm_key,
            osm_value=osm_value,
            fuente_activa=fuente_activa,
            campaign_id=campaign_id,
            campaign_name=campaign_name,
        )
        if lead is None:
            print(f"      [Descarte Cadena] Omitido '{com.get('nombre')}' por ser gran cadena o franquicia.")
            continue
        prospectos_procesados.append(lead)

    agregados = guardar_leads_deduplicados(prospectos_procesados, campana_id=campaign_id)
    
    # Actualizar campaña y memoria del agente
    campana_dict["leads_count"] = len(prospectos_procesados)
    campana_dict["lead_ids"] = [str(l["osm_id"]) for l in prospectos_procesados]
    registrar_o_actualizar_campana(campana_dict)
    actualizar_memoria_agente(cat_usuario, osm_tag, loc or prov, len(comercios), len(prospectos_procesados))

    print(f"      Pipeline completado. {agregados} leads nuevos agregados a la campaña '{campaign_name}'.")

    return {
        "status": "ok",
        "campaign_id": campaign_id,
        "campaign_name": campaign_name,
        "categoria_osm": osm_tag,
        "total_procesados": len(prospectos_procesados),
        "nuevos_leads_encontrados": agregados,
        "leads": prospectos_procesados
    }


@app.post("/scan-stream")
async def scan_local_leads_stream(req: ScanRequest):
    """
    Streaming en tiempo real vía Server-Sent Events (SSE) del pipeline de prospección:
    Emite eventos conforme se mapea la categoría, se descubren comercios en OSM y
    se evalúa / persiste cada lead de forma incremental sin esperar al lote completo.
    """
    cp = (req.codigo_postal or "").strip()
    loc = (req.localidad or "").strip()
    prov = (req.provincia or "").strip()
    cat_usuario = req.categoria.strip()

    if not cat_usuario:
        raise HTTPException(status_code=400, detail="La categoría de negocio es obligatoria.")

    if not cp and not loc and not prov:
        raise HTTPException(
            status_code=400,
            detail="Debes especificar al menos un dato de ubicación: Localidad / Municipio, Provincia o Código Postal."
        )

    ubicacion_texto = ", ".join([p for p in [loc, prov, f"CP {cp}" if cp else ""] if p])
    campaign_id = f"camp_{int(time.time())}"
    campaign_name = f"{cat_usuario.title()} · {ubicacion_texto}"

    async def stream_events():
        def sse(payload: dict) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        # Registrar campaña inicial
        campana_dict = {
            "id": campaign_id,
            "nombre": campaign_name,
            "categoria": cat_usuario,
            "ubicacion": ubicacion_texto,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "leads_count": 0,
            "lead_ids": []
        }
        await asyncio.to_thread(registrar_o_actualizar_campana, campana_dict)

        yield sse({
            "type": "start",
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "message": f"Iniciando campaña '{campaign_name}'..."
        })

        fuente_activa = _resolver_fuente_escaneo(req.fuente)
        min_rev = max(0, int(req.min_reviews or 0)) if fuente_activa == "google_maps" else 0

        if fuente_activa == "google_maps":
            osm_tag = {"key": "gmaps", "value": slugify(cat_usuario), "fuente": "google_maps"}
            osm_key, osm_value = "gmaps", osm_tag["value"]
            yield sse({
                "type": "step",
                "step": 1,
                "total_steps": 4,
                "campaign_id": campaign_id,
                "campaign_name": campaign_name,
                "message": f"Preparando búsqueda comercial en Google Maps ('{cat_usuario}', mín. {min_rev} reseñas)..."
            })
        else:
            yield sse({
                "type": "step",
                "step": 1,
                "total_steps": 4,
                "campaign_id": campaign_id,
                "campaign_name": campaign_name,
                "message": f"Mapeando categoría '{cat_usuario}' con Agente Gemini..."
            })

            try:
                osm_tag = await asyncio.to_thread(mapear_categoria_osm, cat_usuario)
            except Exception:
                osm_tag = {"key": "amenity", "value": "restaurant", "label": cat_usuario}

            osm_key = osm_tag.get("key", "amenity")
            osm_value = osm_tag.get("value", "restaurant")

        yield sse({
            "type": "step",
            "step": 2,
            "total_steps": 4,
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "categoria_osm": osm_tag,
            "message": (
                f"Extrayendo fichas con teléfono y reseñas en Google Maps ({ubicacion_texto})..."
                if fuente_activa == "google_maps"
                else f"Buscando comercios en OpenStreetMap ({ubicacion_texto}, {osm_key}={osm_value})..."
            )
        })

        try:
            status_queue = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def scan_status_cb(msg: str):
                loop.call_soon_threadsafe(status_queue.put_nowait, msg)

            if fuente_activa == "google_maps":
                discovery_task = asyncio.create_task(
                    asyncio.to_thread(
                        consultar_google_maps_apify,
                        categoria=cat_usuario,
                        localidad=loc,
                        provincia=prov,
                        codigo_postal=cp,
                        max_resultados=max(req.max_comercios * 2, 25),
                        min_reviews=min_rev,
                        on_status=scan_status_cb,
                    )
                )
            else:
                discovery_task = asyncio.create_task(
                    asyncio.to_thread(
                        consultar_overpass,
                        codigo_postal=cp,
                        osm_key=osm_key,
                        osm_value=osm_value,
                        localidad=loc,
                        provincia=prov,
                        max_resultados=50,
                        on_status=scan_status_cb,
                    )
                )

            while not discovery_task.done():
                try:
                    status_msg = await asyncio.wait_for(status_queue.get(), timeout=0.8)
                    yield sse({
                        "type": "step",
                        "step": 2,
                        "total_steps": 4,
                        "campaign_id": campaign_id,
                        "campaign_name": campaign_name,
                        "categoria_osm": osm_tag,
                        "message": status_msg
                    })
                except asyncio.TimeoutError:
                    pass

            comercios = await discovery_task
        except Exception as e:
            yield sse({
                "type": "error",
                "message": f"Error al consultar {'Google Maps' if fuente_activa == 'google_maps' else 'OpenStreetMap'}: {str(e)}"
            })
            return

        if not comercios:
            await asyncio.to_thread(actualizar_memoria_agente, cat_usuario, osm_tag, loc or prov, 0, 0)
            yield sse({
                "type": "complete",
                "status": "ok",
                "campaign_id": campaign_id,
                "campaign_name": campaign_name,
                "categoria_osm": osm_tag,
                "nuevos_leads_encontrados": 0,
                "total_procesados": 0,
                "message": (
                    f"No se encontraron negocios de '{cat_usuario}' con >= {min_rev} reseñas en {ubicacion_texto}."
                    if fuente_activa == "google_maps"
                    else f"No se encontraron comercios sin página web con la etiqueta OSM '{osm_key}={osm_value}' en {ubicacion_texto}."
                )
            })
            return

        comercios_a_procesar = comercios[:req.max_comercios]
        total_a_procesar = len(comercios_a_procesar)

        yield sse({
            "type": "step",
            "step": 3,
            "total_steps": 4,
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "total_encontrados_osm": len(comercios),
            "total_a_procesar": total_a_procesar,
            "message": f"Encontrados {len(comercios)} comercios en OSM. Analizando presencia digital ({total_a_procesar} a evaluar)..."
        })

        total_agregados = 0
        prospectos_procesados = []

        for idx, com in enumerate(comercios_a_procesar, start=1):
            nombre = com["nombre"]
            ciudad = com.get("ciudad") or loc or "Local"
            prov_lead = com.get("provincia") or prov or ""
            ig_osm = com.get("instagram_tag_osm", "")
            calle = com.get("direccion", "")

            yield sse({
                "type": "progress",
                "step": 4,
                "index": idx,
                "total": total_a_procesar,
                "campaign_id": campaign_id,
                "nombre": nombre,
                "ciudad": ciudad,
                "message": f"[{idx}/{total_a_procesar}] Analizando presencia online de '{nombre}'..."
            })

            lead_res, motivo_descarte = await asyncio.to_thread(
                _evaluar_comercio_para_lead,
                com=com,
                loc=loc,
                prov=prov,
                cat_usuario=cat_usuario,
                osm_key=osm_key,
                osm_value=osm_value,
                fuente_activa=fuente_activa,
                campaign_id=campaign_id,
                campaign_name=campaign_name,
            )

            if lead_res is None:
                yield sse({
                    "type": "skipped",
                    "index": idx,
                    "total": total_a_procesar,
                    "campaign_id": campaign_id,
                    "nombre": nombre,
                    "razon": motivo_descarte or "Omitido"
                })
            else:
                agregado = await asyncio.to_thread(guardar_leads_deduplicados, [lead_res], campaign_id)
                total_agregados += agregado
                prospectos_procesados.append(lead_res)

                yield sse({
                    "type": "lead",
                    "index": idx,
                    "total": total_a_procesar,
                    "campaign_id": campaign_id,
                    "campaign_name": campaign_name,
                    "lead": lead_res,
                    "agregado_nuevo": bool(agregado > 0),
                    "message": f"Lead procesado: {nombre}"
                })

            await asyncio.sleep(0.05)

        # Actualizar campaña y memoria
        campana_dict["leads_count"] = len(prospectos_procesados)
        campana_dict["lead_ids"] = [str(l["osm_id"]) for l in prospectos_procesados]
        await asyncio.to_thread(registrar_o_actualizar_campana, campana_dict)
        await asyncio.to_thread(actualizar_memoria_agente, cat_usuario, osm_tag, loc or prov, len(comercios), len(prospectos_procesados))

        yield sse({
            "type": "complete",
            "status": "ok",
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "categoria_osm": osm_tag,
            "total_procesados": len(prospectos_procesados),
            "nuevos_leads_encontrados": total_agregados,
            "message": f"¡Escaneo finalizado con éxito! {total_agregados} nuevas oportunidades agregadas a la campaña '{campaign_name}'."
        })

    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


class StatusUpdateRequest(BaseModel):
    estado: str
    canal_contacto: Optional[str] = None
    telefono: Optional[str] = None


@app.post("/leads/{osm_id}/generate-web")
async def generate_lead_web(osm_id: str, request: Request):
    """
    Genera la web demo individualizada para un lead usando:
    1. Extracción de datos de Instagram (Apify o fallback adaptado).
    2. Design System estilo Stitch (colores, fuentes y formas, respetando plantilla elegida).
    3. Estructuración con Gemini.
    4. Guardado directo en la rama gh-pages de GitHub (cero espacio en local).
    5. Actualización del pitch de prospección con el enlace público de GitHub Pages.
    6. Registro de fecha de creación y avisos de diagnóstico.
    """
    leads = leer_leads_guardados()
    target_lead = None
    for l in leads:
        if str(l.get("osm_id")) == str(osm_id):
            target_lead = dict(l)
            break

    if target_lead is None:
        raise HTTPException(status_code=404, detail="Lead no encontrado.")

    # Detectar si el usuario especificó una plantilla concreta
    plantilla_seleccionada = None
    try:
        if request.headers.get("content-type", "").startswith("application/json"):
            body_json = await request.json()
            plantilla_seleccionada = body_json.get("plantilla")
    except Exception:
        pass
    if not plantilla_seleccionada:
        plantilla_seleccionada = request.query_params.get("plantilla")

    slug_existente = target_lead.get("demo_slug") or detectar_demo_existente(target_lead.get("nombre", ""), target_lead.get("ciudad", ""))
    ya_existia = bool(slug_existente and target_lead.get("demo_url_publica"))

    cliente_gemini = obtener_cliente_gemini()
    res = await asyncio.to_thread(generar_web_comercio, target_lead, cliente_gemini=cliente_gemini, plantilla_seleccionada=plantilla_seleccionada)
    slug = res["slug"]
    rendered_html = res["rendered_html"]

    # Despliegue directo a Cloudflare Pages sin bloquear el event loop
    try:
        sync_res = await asyncio.to_thread(sincronizar_cloudflare_pages, slug=slug, html_content=rendered_html, accion="guardar")
        demo_url_publica = sync_res.get("demo_url", f"{obtener_base_demos_publica()}/{slug}/")
    except Exception as e:
        print(f"[Cloudflare Pages Sync Error] {e}")
        raise HTTPException(status_code=500, detail=f"La web se generó en local, pero falló el despliegue en Cloudflare Pages: {str(e)}")

    # Actualizar lead con metadatos de demo y fecha
    ahora = datetime.now()
    fecha_formateada = ahora.strftime("%d/%m/%Y %H:%M")
    
    target_lead["demo_slug"] = slug
    target_lead["demo_url"] = demo_url_publica
    target_lead["demo_url_absoluta"] = demo_url_publica
    target_lead["demo_url_publica"] = demo_url_publica
    target_lead["demo_vibe"] = res["design_vibe"]
    target_lead["demo_fecha_creacion"] = fecha_formateada
    target_lead["demo_fecha_ts"] = int(ahora.timestamp())
    target_lead["extraccion_fuente"] = res.get("extraccion_fuente", "curated_fallback")
    target_lead["extraccion_aviso"] = res.get("extraccion_aviso", "")
    target_lead["extraccion_exitosa"] = res.get("exito_real", False)
    if res.get("telefono_detectado") and not target_lead.get("telefono"):
        target_lead["telefono"] = res["telefono_detectado"]
    if res.get("web_info"):
        target_lead["web_info_extraida"] = res["web_info"]
    
    sitio_web_detectado = res.get("sitio_web") or ""
    if not sitio_web_detectado and target_lead.get("web_detectada"):
        posible = target_lead.get("web_detectada", "")
        if extraer_sitio_web_perfil({"website": posible}):
            sitio_web_detectado = posible

    if sitio_web_detectado:
        target_lead["tiene_web"] = True
        target_lead["web_detectada"] = sitio_web_detectado
        enlaces = target_lead.get("enlaces_internet", [])
        if not any(e.get("url") == sitio_web_detectado or sitio_web_detectado in e.get("url", "") for e in enlaces):
            enlaces.insert(0, {
                "tipo": "web",
                "label": "Web Oficial (Instagram)",
                "icono": "🌐",
                "url": sitio_web_detectado,
                "titulo": f"Web Oficial de {target_lead.get('nombre')}",
                "snippet": "Página web oficial detectada en su perfil verificado de Instagram"
            })
            target_lead["enlaces_internet"] = enlaces
    else:
        target_lead["tiene_web"] = False
        target_lead["web_detectada"] = ""
        if "enlaces_internet" in target_lead:
            target_lead["enlaces_internet"] = [
                e for e in target_lead["enlaces_internet"]
                if e.get("tipo") != "web" or extraer_sitio_web_perfil({"website": e.get("url", "")})
            ]

    if target_lead.get("estado") in ["Sin Web", "Tiene Web"]:
        target_lead["estado"] = "Web Generada"

    # Regenerar el pitch comercial incorporando la URL pública de GitHub Pages y propuesta de rediseño solo si realmente tiene web
    datos_presencia_pitch = f"Instagram: {target_lead.get('instagram_url', '')} | Categoría: {target_lead.get('categoria', '')}"
    if target_lead.get("tiene_web") and target_lead.get("web_detectada"):
        datos_presencia_pitch += f" | Web Oficial activa: {target_lead.get('web_detectada')}"

    nuevo_pitch = await asyncio.to_thread(
        verificar_y_redactar_pitch,
        nombre_negocio=target_lead.get("nombre", ""),
        datos_presencia=datos_presencia_pitch,
        ciudad=target_lead.get("ciudad", ""),
        demo_url=demo_url_publica,
        tiene_ig=bool(target_lead.get("instagram_url")),
        web_existente=target_lead.get("web_detectada", "") if target_lead.get("tiene_web") else ""
    )
    target_lead["mensaje_dm"] = nuevo_pitch.get("mensaje_dm_sugerido", target_lead.get("mensaje_dm", ""))
    target_lead["mensaje_seguimiento"] = nuevo_pitch.get("mensaje_seguimiento", target_lead.get("mensaje_seguimiento", ""))

    with leads_lock:
        fresh_leads = leer_leads_guardados()
        target_idx = None
        for idx, l in enumerate(fresh_leads):
            if str(l.get("osm_id")) == str(osm_id):
                target_idx = idx
                break
        if target_idx is not None:
            fresh_leads[target_idx] = target_lead
        else:
            fresh_leads.append(target_lead)
        guardar_leads_db(fresh_leads)

    return {
        "status": "ok",
        "ya_existia": ya_existia,
        "lead": target_lead,
        "aviso_extraccion": res.get("extraccion_aviso", ""),
        "extraccion_fuente": res.get("extraccion_fuente", "curated_fallback"),
        "demo": {
            "slug": slug,
            "demo_url": demo_url_publica,
            "demo_url_local": demo_url_publica,
            "design_vibe": res["design_vibe"],
            "demo_fecha_creacion": fecha_formateada
        }
    }


@app.delete("/leads/{osm_id}/demo")
@app.post("/leads/{osm_id}/delete-demo")
def delete_lead_demo(osm_id: str):
    """
    Elimina la web demo generada para un lead:
    1. Borra la carpeta de la demo en la rama gh-pages de GitHub.
    2. Resetea los metadatos de demo en el lead (demo_slug, demo_url, demo_vibe, estado).
    3. Regenera el pitch de prospección sin el enlace de la demo.
    4. Guarda los cambios de forma concurrente y atómica.
    """
    with leads_lock:
        leads = leer_leads_guardados()
        target_idx = None
        target_lead = None
        for idx, l in enumerate(leads):
            if str(l.get("osm_id")) == str(osm_id):
                target_idx = idx
                target_lead = l
                break

        if target_lead is None:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")

        slug = target_lead.get("demo_slug") or detectar_demo_existente(target_lead.get("nombre", ""), target_lead.get("ciudad", ""))
        
        # Eliminar carpeta en GitHub Pages (0 MB en local)
        if slug:
            try:
                sincronizar_gh_pages(slug=slug, accion="borrar")
                print(f"[GitHub Pages] ✓ Demo '{slug}' eliminada de gh-pages")
            except Exception as e:
                print(f"[GitHub Pages Delete Error] al borrar {slug}: {e}")

        # Resetear estado y metadatos de demo
        target_lead["demo_slug"] = ""
        target_lead["demo_url"] = ""
        target_lead["demo_url_absoluta"] = ""
        target_lead["demo_url_publica"] = ""
        target_lead["demo_vibe"] = ""
        target_lead["demo_fecha_creacion"] = ""
        target_lead["demo_fecha_ts"] = 0
        target_lead["extraccion_fuente"] = ""
        target_lead["extraccion_aviso"] = ""
        target_lead["extraccion_exitosa"] = False
        if target_lead.get("estado") == "Web Generada":
            target_lead["estado"] = "Tiene Web" if target_lead.get("tiene_web") else "Sin Web"

        # Limpiar URLs de la demo en los mensajes existentes
        if target_lead.get("mensaje_dm"):
            target_lead["mensaje_dm"] = re.sub(r"https?://[^\s]+/instaleads/[^\s]+", "", target_lead["mensaje_dm"]).replace("  ", " ").strip()
            target_lead["mensaje_dm"] = re.sub(r"https?://[^\s]+/demos/[^\s]+", "", target_lead["mensaje_dm"]).replace("  ", " ").strip()
        if target_lead.get("mensaje_seguimiento"):
            target_lead["mensaje_seguimiento"] = re.sub(r"https?://[^\s]+/instaleads/[^\s]+", "", target_lead["mensaje_seguimiento"]).replace("  ", " ").strip()
            target_lead["mensaje_seguimiento"] = re.sub(r"https?://[^\s]+/demos/[^\s]+", "", target_lead["mensaje_seguimiento"]).replace("  ", " ").strip()

        leads[target_idx] = target_lead
        guardar_leads_db(leads)

        return {
            "status": "ok",
            "message": f"Web demo de '{target_lead.get('nombre')}' eliminada correctamente de Cloudflare Pages.",
            "lead": target_lead
        }


@app.post("/demos/cleanup-all")
def cleanup_all_demos():
    """Elimina todas las demos en GitHub Pages y resetea las referencias en los leads."""
    with leads_lock:
        leads = leer_leads_guardados()
        try:
            sincronizar_gh_pages(accion="cleanup_all")
        except Exception as e:
            print(f"[GitHub Pages Cleanup Error] {e}")

        # Resetear leads
        for l in leads:
            l["demo_slug"] = ""
            l["demo_url"] = ""
            l["demo_url_absoluta"] = ""
            l["demo_url_publica"] = ""
            l["demo_vibe"] = ""
            if l.get("estado") == "Web Generada":
                l["estado"] = "Tiene Web" if l.get("tiene_web") else "Sin Web"
            if l.get("mensaje_dm"):
                l["mensaje_dm"] = re.sub(r"https?://[^\s]+/instaleads/[^\s]+", "", l["mensaje_dm"]).replace("  ", " ").strip()
                l["mensaje_dm"] = re.sub(r"https?://[^\s]+/demos/[^\s]+", "", l["mensaje_dm"]).replace("  ", " ").strip()
            if l.get("mensaje_seguimiento"):
                l["mensaje_seguimiento"] = re.sub(r"https?://[^\s]+/instaleads/[^\s]+", "", l["mensaje_seguimiento"]).replace("  ", " ").strip()
                l["mensaje_seguimiento"] = re.sub(r"https?://[^\s]+/demos/[^\s]+", "", l["mensaje_seguimiento"]).replace("  ", " ").strip()

        guardar_leads_db(leads)

        return {"status": "ok", "message": "Se han eliminado todas las demos de Cloudflare Pages correctamente."}


@app.post("/leads/{osm_id}/verificar-web")
def verificar_web_lead(osm_id: str):
    """
    Audita y verifica en profundidad la presencia de un sitio web oficial para un lead:
    1. Si tiene perfil de Instagram, consulta Apify y extrae externalUrl, bioLinks y biography.
    2. Si se detecta un sitio web oficial propio, actualiza tiene_web=True, web_detectada=url, y estado='Tiene Web'.
    3. Regenera el pitch de prospección adaptado a propuesta de rediseño mobile-first.
    4. Guarda atómicamente el lead actualizado en data/leads.json.
    """
    with leads_lock:
        leads = leer_leads_guardados()
        target_idx = None
        target_lead = None
        for idx, l in enumerate(leads):
            if str(l.get("osm_id")) == str(osm_id):
                target_idx = idx
                target_lead = l
                break

        if target_lead is None:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")

        handle = target_lead.get("instagram_handle") or target_lead.get("instagram_url", "")
        nombre = target_lead.get("nombre", "")
        ciudad = target_lead.get("ciudad", "Local")
        categoria = target_lead.get("categoria", "")

        web_encontrada = ""
        fuente_web = ""

        # 1. Consultar Instagram si tiene handle/url
        if handle:
            from instagram_extractor import obtener_datos_completos_instagram
            ig_data = obtener_datos_completos_instagram(handle, nombre, categoria, ciudad)
            if ig_data.get("sitio_web"):
                web_encontrada = ig_data["sitio_web"]
                fuente_web = "Instagram Oficial"

        # 2. Si no se encontró en Instagram, intentar una búsqueda dirigida de presencia
        if not web_encontrada:
            presencia = investigar_presencia_negocio(nombre, ciudad, target_lead.get("instagram_url", ""))
            if presencia.get("web_detectada"):
                web_encontrada = presencia["web_detectada"]
                fuente_web = "Rastreo Web"

        if web_encontrada:
            audit_web = _auditar_calidad_web(web_encontrada)
            target_lead["tiene_web"] = bool(audit_web["activa"])
            target_lead["web_caida"] = bool(audit_web["caida"])
            target_lead["web_antigua"] = bool(audit_web["antigua"])
            target_lead["web_error"] = audit_web["motivo"]
            target_lead["web_issues"] = audit_web["issues"]
            target_lead["web_obsolescence_score"] = audit_web["score_obsolescencia"]
            target_lead["web_detectada"] = web_encontrada
            if audit_web["caida"]:
                target_lead["estado"] = "Web Caída"
            elif audit_web["antigua"]:
                target_lead["estado"] = "Web Antigua"
            elif target_lead.get("estado") in ("Sin Web", "Web Caída", "Web Antigua"):
                target_lead["estado"] = "Tiene Web"

            # Añadir a enlaces_internet si no está
            enlaces = target_lead.get("enlaces_internet", [])
            if not any(e.get("url") == web_encontrada or web_encontrada in e.get("url", "") for e in enlaces):
                enlaces.insert(0, {
                    "tipo": "web",
                    "label": f"Web Oficial ({fuente_web})",
                    "icono": "🌐",
                    "url": web_encontrada,
                    "titulo": f"Web Oficial de {nombre}",
                    "snippet": f"Página web oficial verificada mediante {fuente_web}"
                })
                target_lead["enlaces_internet"] = enlaces

            # Regenerar pitch como propuesta de rediseño
            nuevo_pitch = verificar_y_redactar_pitch(
                nombre_negocio=nombre,
                datos_presencia=f"Instagram: {target_lead.get('instagram_url', '')} | Web Oficial: {web_encontrada} | Categoría: {categoria}",
                ciudad=ciudad,
                demo_url=target_lead.get("demo_url_publica", target_lead.get("demo_url", "")),
                tiene_ig=bool(target_lead.get("instagram_url")),
                web_existente=web_encontrada
            )
            target_lead["mensaje_dm"] = nuevo_pitch.get("mensaje_dm_sugerido", target_lead.get("mensaje_dm", ""))
            target_lead["mensaje_seguimiento"] = nuevo_pitch.get("mensaje_seguimiento", target_lead.get("mensaje_seguimiento", ""))
            target_lead["gemini_razon"] = f"Web oficial activa detectada ({web_encontrada}). Propuesta adaptada a rediseño mobile-first."

            leads[target_idx] = target_lead
            guardar_leads_db(leads)

            return {
                "status": "ok",
                "encontrada": True,
                "web": web_encontrada,
                "mensaje": f"Se ha detectado y verificado la web oficial de '{nombre}': {web_encontrada}",
                "lead": target_lead
            }
        else:
            return {
                "status": "ok",
                "encontrada": False,
                "web": "",
                "mensaje": f"No se detectó ninguna página web oficial para '{nombre}'. Permanece como comercio Sin Web.",
                "lead": target_lead
            }



class PitchSaveRequest(BaseModel):
    mensaje_dm: str
    mensaje_seguimiento: Optional[str] = ""
    enfoque_pitch: Optional[str] = None
    web_detectada: Optional[str] = None
    telefono: Optional[str] = None


class CambiarPitchRequest(BaseModel):
    enfoque: str = "sin_web"  # "sin_web", "con_web" o "waas_mrr"
    descartar_web: bool = False
    regenerar_ia: bool = False
    nueva_web: Optional[str] = None


@app.post("/leads/{osm_id}/cambiar-enfoque-pitch")
def cambiar_enfoque_pitch(osm_id: str, req: CambiarPitchRequest):
    """
    Permite cambiar el enfoque del DM comercial (Sin Web vs Con Web / Rediseño),
    opcionalmente descartar una web detectada si es un falso positivo, y regenerar
    el mensaje con plantilla inmediata o mediante Gemini.
    """
    with leads_lock:
        leads = leer_leads_guardados()
        target_idx = None
        target_lead = None
        for idx, l in enumerate(leads):
            if str(l.get("osm_id")) == str(osm_id):
                target_idx = idx
                target_lead = l
                break

        if target_lead is None:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")

        nombre = target_lead.get("nombre", "")
        ciudad = target_lead.get("ciudad", "Local")
        demo_url = target_lead.get("demo_url_publica") or target_lead.get("demo_url", "")
        tiene_ig = bool(target_lead.get("instagram_url"))

        # Si el usuario indica que la web no es real y pide descartarla
        if req.descartar_web:
            old_web = target_lead.get("web_detectada", "")
            target_lead["web_detectada"] = ""
            target_lead["tiene_web"] = False
            # Ajustar estado si figuraba como "Tiene Web"
            if target_lead.get("estado") == "Tiene Web":
                if target_lead.get("demo_slug") or target_lead.get("demo_url_publica"):
                    target_lead["estado"] = "Web Generada"
                else:
                    target_lead["estado"] = "Sin Web"
            # Limpiar de enlaces_internet la web falsa
            enlaces = target_lead.get("enlaces_internet", [])
            target_lead["enlaces_internet"] = [
                e for e in enlaces if e.get("tipo") != "web" and e.get("url") != old_web
            ]
            target_lead["gemini_razon"] = f"Comercio verificado sin web oficial propia (enlace descartado por el usuario: {old_web})."
        elif req.nueva_web is not None and req.nueva_web.strip():
            target_lead["web_detectada"] = req.nueva_web.strip()
            target_lead["tiene_web"] = True

        web_existente = target_lead.get("web_detectada", "") if req.enfoque == "con_web" else ""

        # Generación de textos (IA o plantilla ultra-rápida)
        if req.regenerar_ia:
            datos_presencia_pitch = f"Instagram: {target_lead.get('instagram_url', '')} | Categoría: {target_lead.get('categoria', '')}"
            if web_existente:
                datos_presencia_pitch += f" | Web Oficial activa: {web_existente}"
            res_pitch = verificar_y_redactar_pitch(
                nombre_negocio=nombre,
                datos_presencia=datos_presencia_pitch,
                ciudad=ciudad,
                demo_url=demo_url,
                tiene_ig=tiene_ig,
                web_existente=web_existente,
                enfoque=req.enfoque,
            )
            mensaje_dm = res_pitch.get("mensaje_dm_sugerido", "")
            mensaje_seguimiento = res_pitch.get("mensaje_seguimiento", "")
        else:
            plantilla = construir_pitch_plantilla(
                nombre_negocio=nombre,
                demo_url=demo_url,
                tiene_ig=tiene_ig,
                web_existente=web_existente,
                enfoque=req.enfoque,
            )
            mensaje_dm = plantilla["mensaje_dm"]
            mensaje_seguimiento = plantilla["mensaje_seguimiento"]

        target_lead["mensaje_dm"] = mensaje_dm
        target_lead["mensaje_seguimiento"] = mensaje_seguimiento
        target_lead["enfoque_pitch"] = req.enfoque

        leads[target_idx] = target_lead
        guardar_leads_db(leads)

        return {
            "status": "ok",
            "enfoque": req.enfoque,
            "descartada_web": req.descartar_web,
            "mensaje_dm": mensaje_dm,
            "mensaje_seguimiento": mensaje_seguimiento,
            "lead": target_lead
        }


@app.post("/leads/{osm_id}/pitch")
def save_lead_pitch(osm_id: str, req: PitchSaveRequest):
    """Guarda las ediciones personalizadas que el usuario realiza sobre el DM o seguimiento."""
    with leads_lock:
        leads = leer_leads_guardados()
        for l in leads:
            if str(l.get("osm_id")) == str(osm_id):
                l["mensaje_dm"] = req.mensaje_dm.strip()
                if req.mensaje_seguimiento:
                    l["mensaje_seguimiento"] = req.mensaje_seguimiento.strip()
                if req.enfoque_pitch:
                    l["enfoque_pitch"] = req.enfoque_pitch
                if req.web_detectada is not None:
                    l["web_detectada"] = req.web_detectada.strip()
                if req.telefono is not None:
                    l["telefono"] = req.telefono.strip()
                guardar_leads_db(leads)
                return {"status": "ok", "lead": l}
    raise HTTPException(status_code=404, detail="Lead no encontrado.")


@app.post("/leads/{osm_id}/status")
def update_lead_status(osm_id: str, req: StatusUpdateRequest):
    """Actualiza el estado de prospección del lead y registra la fecha de contacto."""
    with leads_lock:
        leads = leer_leads_guardados()
        for l in leads:
            if str(l.get("osm_id")) == str(osm_id):
                l["estado"] = req.estado
                if req.telefono is not None and req.telefono.strip():
                    l["telefono"] = req.telefono.strip()
                if req.estado in ("DM Enviado", "WhatsApp Enviado", "Email Enviado") and not l.get("fecha_contacto"):
                    l["fecha_contacto"] = datetime.now(timezone.utc).isoformat()
                    if req.canal_contacto:
                        l["canal_contacto"] = req.canal_contacto
                    elif "WhatsApp" in req.estado:
                        l["canal_contacto"] = "WhatsApp"
                    elif "Email" in req.estado:
                        l["canal_contacto"] = "Email"
                    else:
                        l["canal_contacto"] = "Instagram DM"
                guardar_leads_db(leads)
                return {"status": "ok", "lead": l}
    raise HTTPException(status_code=404, detail="Lead no encontrado.")


@app.post("/leads/{osm_id}/simulate-time")
def simulate_lead_time(osm_id: str):
    """Simula que han transcurrido 50 horas desde el contacto para comprobar la alerta de seguimiento."""
    with leads_lock:
        leads = leer_leads_guardados()
        for l in leads:
            if str(l.get("osm_id")) == str(osm_id):
                hace_50h = datetime.now(timezone.utc) - timedelta(hours=50)
                l["fecha_contacto"] = hace_50h.isoformat()
                l["estado"] = "DM Enviado"
                guardar_leads_db(leads)
                return {"status": "ok", "mensaje": "Simuladas 50 horas para el lead.", "lead": l}
    raise HTTPException(status_code=404, detail="Lead no encontrado.")


class EmailSendRequest(BaseModel):
    email_destino: str
    asunto: Optional[str] = ""
    mensaje: str


@app.post("/leads/{osm_id}/send-email")
def send_lead_email(osm_id: str, req: EmailSendRequest):
    """
    Envía la propuesta comercial o seguimiento directamente al correo del negocio
    usando la cuenta Gmail configurada por el usuario.
    """
    leads = leer_leads_guardados()
    target_idx = None
    target_lead = None
    for idx, l in enumerate(leads):
        if str(l.get("osm_id")) == str(osm_id):
            target_idx = idx
            target_lead = l
            break

    if target_lead is None:
        raise HTTPException(status_code=404, detail="Lead no encontrado.")

    email_limpio = req.email_destino.strip()
    if not email_limpio or "@" not in email_limpio:
        raise HTTPException(status_code=400, detail="Debes proporcionar una dirección de email válida.")

    asunto = req.asunto.strip() if req.asunto else f"Propuesta web interactiva para {target_lead.get('nombre', 'vuestro negocio')}"

    try:
        enviar_email_propuesta(
            destinatario=email_limpio,
            asunto=asunto,
            cuerpo_texto=req.mensaje.strip()
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al enviar correo por Gmail SMTP: {str(e)}")

    # Actualizar estado y fecha en el CRM bajo lock atómico
    with leads_lock:
        fresh_leads = leer_leads_guardados()
        for idx, l in enumerate(fresh_leads):
            if str(l.get("osm_id")) == str(osm_id):
                l["email"] = email_limpio
                l["estado"] = "Email Enviado"
                if not l.get("fecha_contacto"):
                    l["fecha_contacto"] = datetime.now(timezone.utc).isoformat()
                l["canal_contacto"] = "Email"
                target_lead = l
                fresh_leads[idx] = l
                break
        guardar_leads_db(fresh_leads)

    return {
        "status": "ok",
        "mensaje": f"Correo enviado exitosamente a {email_limpio}",
        "lead": target_lead
    }


def ejecutar_despliegue_github_pages() -> dict:
    """
    Sincroniza y actualiza la rama 'gh-pages' en GitHub.
    Calcula la URL pública de GitHub Pages y actualiza las demos y pitches.
    """
    leads = leer_leads_guardados()
    demos_leads = [l for l in leads if l.get("demo_slug")]
    if not demos_leads:
        raise HTTPException(
            status_code=400,
            detail="No hay demos registradas en el sistema. Genera al menos una web demo primero."
        )

    try:
        sync_res = sincronizar_gh_pages(accion="resync")
        gh_pages_base = sync_res.get("gh_pages_base", obtener_base_github_pages())

        # Asegurar leads actualizados con la URL pública activa
        leads_actualizados = 0
        for l in leads:
            slug = l.get("demo_slug")
            if slug:
                public_demo_url = f"{gh_pages_base}/{slug}/"
                old_demo_url = l.get("demo_url_absoluta", "")
                l["demo_url_absoluta"] = public_demo_url
                l["demo_url_publica"] = public_demo_url
                l["demo_url"] = public_demo_url

                # Actualizar DM y Seguimiento
                if old_demo_url and old_demo_url in l.get("mensaje_dm", ""):
                    l["mensaje_dm"] = l["mensaje_dm"].replace(old_demo_url, public_demo_url)
                else:
                    l["mensaje_dm"] = re.sub(r"https?://[^/\s]+(:[0-9]+)?/demos/[a-zA-Z0-9_-]+/?", public_demo_url, l.get("mensaje_dm", ""))

                if old_demo_url and old_demo_url in l.get("mensaje_seguimiento", ""):
                    l["mensaje_seguimiento"] = l["mensaje_seguimiento"].replace(old_demo_url, public_demo_url)
                else:
                    l["mensaje_seguimiento"] = re.sub(r"https?://[^/\s]+(:[0-9]+)?/demos/[a-zA-Z0-9_-]+/?", public_demo_url, l.get("mensaje_seguimiento", ""))

                leads_actualizados += 1

        with leads_lock:
            guardar_leads_db(leads)

        return {
            "status": "ok",
            "mensaje": "¡Demos publicadas con éxito en Cloudflare Pages!",
            "github_pages_url": gh_pages_base,
            "demos_actualizadas": leads_actualizados
        }

    except Exception as ex:
        print(f"[Error Deploy GitHub Pages] {ex}")
        raise HTTPException(status_code=500, detail=f"Error durante el despliegue en GitHub Pages: {str(ex)}")


@app.post("/deploy-github-pages")
def deploy_github_pages_endpoint():
    """Endpoint llamado desde el botón de la UI para sincronizar el portafolio en GitHub Pages."""
    return ejecutar_despliegue_github_pages()


@app.get("/demo/{osm_id}")
def redirect_to_demo(osm_id: str):
    """Redirige directamente a la demo del lead si existe."""
    leads = leer_leads_guardados()
    for l in leads:
        if str(l.get("osm_id")) == str(osm_id) and l.get("demo_slug"):
            demo_url = l.get("demo_url_publica") or l.get("demo_url_absoluta") or f"{obtener_base_github_pages()}/{l['demo_slug']}/"
            return RedirectResponse(url=demo_url, status_code=307)
    raise HTTPException(status_code=404, detail="Demo aún no generada para este lead.")



@app.get("/export-csv")
def export_leads_csv():
    """Genera y descarga un archivo CSV con todos los leads registrados."""
    leads = leer_leads_guardados()
    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_NONNUMERIC)

    # Cabeceras del CSV
    writer.writerow([
        "Nombre del Negocio",
        "Categoría",
        "Dirección",
        "Ciudad",
        "Código Postal",
        "Teléfono",
        "Instagram Handle",
        "Instagram URL",
        "Verificado por Gemini",
        "Razón de Validación",
        "Estado",
        "Web Demo URL",
        "Vibe de Diseño",
        "Mensaje de Venta DM"
    ])

    for l in leads:
        writer.writerow([
            l.get("nombre", ""),
            l.get("categoria", ""),
            l.get("direccion", ""),
            l.get("ciudad", ""),
            l.get("codigo_postal", ""),
            l.get("telefono", ""),
            l.get("instagram_handle", ""),
            l.get("instagram_url", ""),
            "Sí" if l.get("gemini_verificado") else "No",
            l.get("gemini_razon", ""),
            l.get("estado", "Sin Web"),
            l.get("demo_url_absoluta", l.get("demo_url", "")),
            l.get("demo_vibe", ""),
            l.get("mensaje_dm", "")
        ])

    output.seek(0)
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads_instagram.csv"}
    )


app.include_router(
    create_agent_router(
        leads_lock=leads_lock,
        calcular_prioridad_lead=calcular_prioridad_lead,
        obtener_stats_tracking=obtener_stats_tracking,
        auditar_calidad_web=_auditar_calidad_web,
        generar_web_comercio=generar_web_comercio,
        sincronizar_cloudflare_pages=sincronizar_cloudflare_pages,
        obtener_base_demos_publica=obtener_base_demos_publica,
        obtener_cliente_gemini=obtener_cliente_gemini,
        verificar_y_redactar_pitch=verificar_y_redactar_pitch,
        scan_local_leads_fn=lambda **kw: scan_local_leads(ScanRequest(**kw)),
        enviar_email_propuesta=enviar_email_propuesta,
    )
)


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8085))
    host = os.getenv("HOST", "127.0.0.1")
    print(f"Iniciando InstaLeads AI en http://{host}:{port}")
    uvicorn.run("app:app", host=host, port=port, reload=True)
