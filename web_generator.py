import os
import re
import io
import json
import base64
import hashlib
import ipaddress
import socket
import urllib.parse
import unicodedata
from pathlib import Path
from typing import Dict, Any, List, Optional
from concurrent.futures import ThreadPoolExecutor

import requests
from dotenv import load_dotenv
from jinja2 import Environment, FileSystemLoader
from PIL import Image, ImageOps

from instagram_extractor import obtener_datos_completos_instagram, generar_datos_instagram_mock
from stitch_designer import sintetizar_design_system

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)

env = Environment(loader=FileSystemLoader(str(BASE_DIR / "templates")), autoescape=True)

def slugify(text: str) -> str:
    """Convierte texto en slug URL seguro (ej: 'Taller Dani & Hijos' -> 'taller-dani-hijos')."""
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('utf-8')
    text = re.sub(r'[^\w\s-]', '', text.lower()).strip()
    return re.sub(r'[-\s]+', '-', text)

def limpiar_categoria(cat: str) -> str:
    """Elimina etiquetas OSM como (shop:tattoo), (amenity:dentist) y devuelve un nombre limpio y formal."""
    if not cat:
        return "Comercio Local"
    limpio = re.sub(r'\(.*?\)', '', cat).strip()
    limpio = re.sub(r'[:_]', ' ', limpio).strip()
    return limpio.title() if limpio else "Comercio Local"

def descargar_imagen_a_base64(url: str, timeout: int = 12) -> str:
    """
    Descarga una imagen de Instagram CDN o externa y la convierte en data URI base64.
    Esto es ESENCIAL porque los servidores CDN de Instagram envían 'cross-origin-resource-policy: same-origin',
    lo que provoca que Chrome y otros navegadores bloqueen las imágenes al abrirlas desde GitHub Pages o dominios externos.
    Además, evita que las imágenes expiren por token temporal (parámetro oe).
    """
    if not url or not isinstance(url, str):
        return ""
    if url.startswith("data:image"):
        return url
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Referer": "https://www.instagram.com/",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 200 and resp.content and len(resp.content) > 200:
            mime = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            if not mime.startswith("image/"):
                mime = "image/jpeg"
            b64_str = base64.b64encode(resp.content).decode("utf-8")
            return f"data:{mime};base64,{b64_str}"
    except Exception as e:
        print(f"[Base64 Inliner] No se pudo incrustar imagen ({e}). Se mantiene URL original.")
    
    return url

DIRECTORY_DOMAINS = [
    "google.", "maps.", "boe.es", "wikipedia", "facebook.com", "instagram.com", 
    "linkedin.com", "mispelus.com", "fresha.com", "mapcarta.com", "callejero.club", 
    "peluqueriaesteticamireia.es", "booksy.com", "treatwell.", "qdq.com", 
    "paginasamarillas.es", "tripadvisor.com", "bing.com", "yelp.", "bodista.es", 
    "infobel.com", "cylex.es", "einforma.com", "axesor.es", "beautynailhairsalons.com", 
    "peluqueriamaster.com", "badalona.infoisinfo.es", "elflequillo.com", "peluquerialolas.es"
]

def _es_url_publica_segura(url_web: str) -> bool:
    """Valida que la URL apunte a un host HTTP(S) público (evita SSRF hacia localhost o IPs privadas)."""
    try:
        parsed = urllib.parse.urlparse(url_web)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.lower()
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return False
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def extraer_contenido_web_existente(url_web: str) -> Dict[str, Any]:
    """
    Rastrea y extrae la información clave del sitio web oficial existente del comercio:
    - Título del sitio y meta-descripción.
    - Encabezados (h1, h2, h3, h4) con nombres de servicios y propuesta de valor.
    - Párrafos principales (sobre nosotros, historia, especialidades) de cualquier constructor web.
    - Imágenes destacadas, logo y fotos reales del negocio.
    - Teléfonos, emails, dirección y productos/precios detectados.
    - Color de marca corporativo.
    """
    if not url_web or not isinstance(url_web, str) or not url_web.startswith("http"):
        return {}

    if not _es_url_publica_segura(url_web):
        return {}
    
    url_low = url_web.lower()
    if any(ign in url_low for ign in DIRECTORY_DOMAINS):
        return {}
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,ca;q=0.8,en;q=0.7"
    }

    # Probar URL con fallback automático HTTP <-> HTTPS si una falla
    urls_to_try = [url_web]
    if url_web.startswith("http://"):
        urls_to_try.append(url_web.replace("http://", "https://"))
    elif url_web.startswith("https://"):
        urls_to_try.append(url_web.replace("https://", "http://"))

    resp = None
    for try_url in urls_to_try:
        try:
            resp = requests.get(try_url, headers=headers, timeout=10, verify=True)
            if resp.status_code == 200 and resp.text:
                url_web = try_url
                break
        except Exception:
            continue

    if not resp or resp.status_code != 200 or not resp.text:
        return {}

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")

        # Extraer enlaces a subpáginas clave en el mismo dominio (hasta 5)
        sub_urls = []
        domain = urllib.parse.urlparse(url_web).netloc
        subpage_keywords = [
            "contacto", "contact", "servicios", "services", "tratamientos",
            "especialidades", "equipo", "doctores", "clinica", "instalaciones",
            "about", "nosotros", "quienes-somos", "precios", "tarifas",
            "salon", "horarios", "carta", "menu", "taller"
        ]
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            if any(k in href.lower() for k in subpage_keywords):
                full_sub = urllib.parse.urljoin(url_web, href).split("#")[0]
                if urllib.parse.urlparse(full_sub).netloc == domain and full_sub not in sub_urls and full_sub != url_web:
                    sub_urls.append(full_sub)
            if len(sub_urls) >= 5:
                break

        # Extraer color de marca corporativo desde meta tags o variables CSS del sitio
        color_marca = ""
        theme_tag = soup.find("meta", attrs={"name": "theme-color"})
        if theme_tag and theme_tag.get("content"):
            color_marca = theme_tag["content"].strip()
        
        if not color_marca:
            for s in soup.find_all("style"):
                css_text = s.get_text()
                m_color = re.search(r'--(?:primary|brand|main|header)[-_]color\s*:\s*(#[0-9a-fA-F]{3,6})', css_text, re.I)
                if not m_color:
                    m_color = re.search(r'\.(?:header-bg-color|header-bg|brand-bg)\s*\{[^}]*background(?:-color)?\s*:\s*(#[0-9a-fA-F]{3,6})', css_text, re.I)
                if m_color:
                    color_marca = m_color.group(1).upper()
                    break

        titulo = soup.title.string.strip() if soup.title and soup.title.string else ""
        
        meta_desc = ""
        desc_tag = soup.find("meta", attrs={"name": re.compile(r"description", re.I)}) or soup.find("meta", attrs={"property": "og:description"})
        if desc_tag and desc_tag.get("content"):
            meta_desc = desc_tag["content"].strip()

        def _extraer_imgs_de_soup(target_soup, base_url: str, max_count: int = 24):
            found_imgs = []
            found_logo = ""
            bad_tokens = ["dummy", "spacer", "pixel", "placeholder", "blank", "1x1", "loader", "revslider", "gravatar", "emoji", "wp-includes"]

            def _pick_best_srcset(raw_srcset: str) -> str:
                parts = [p.strip() for p in raw_srcset.split(",") if p.strip()]
                if not parts:
                    return ""
                # Elegir la última entrada (normalmente mayor resolución)
                return parts[-1].split(" ")[0].strip()

            def _add_candidate(raw_src: str, alt_txt: str = "", is_logo_hint: bool = False):
                nonlocal found_logo
                if not raw_src or raw_src.startswith("data:"):
                    return
                if "," in raw_src and " " in raw_src:
                    raw_src = _pick_best_srcset(raw_src)
                full_img = urllib.parse.urljoin(base_url, raw_src.strip())
                low = full_img.lower()
                if any(b in low for b in bad_tokens):
                    return
                if not any(ext in low for ext in [".jpg", ".jpeg", ".png", ".webp", "unsplash.com", "googleusercontent.com", "wp-content/uploads"]):
                    return
                if is_logo_hint or "logo" in low or "logo" in (alt_txt or "").lower():
                    if not found_logo:
                        found_logo = full_img
                    return
                if full_img not in found_imgs and len(found_imgs) < max_count:
                    found_imgs.append(full_img)

            og_img = target_soup.find("meta", attrs={"property": "og:image"})
            if og_img and og_img.get("content"):
                _add_candidate(og_img["content"])

            for source in target_soup.find_all("source"):
                ss = source.get("srcset") or source.get("data-srcset") or source.get("data-lazy-srcset")
                if ss:
                    _add_candidate(ss)

            for img in target_soup.find_all("img"):
                src = (
                    img.get("data-lazy-src")
                    or img.get("data-src")
                    or img.get("data-original")
                    or img.get("data-orig-file")
                    or img.get("srcset")
                    or img.get("data-srcset")
                    or img.get("src")
                )
                if not src:
                    continue
                w = img.get("width")
                if w and str(w).isdigit() and int(w) < 40:
                    continue
                alt_txt = img.get("alt", "")
                cls_txt = " ".join(img.get("class") or []).lower()
                in_header = bool(img.find_parent(["header", "nav"]))
                is_logo = ("logo" in cls_txt) or ("logo" in alt_txt.lower()) or (in_header and "custom-logo" in cls_txt)
                _add_candidate(src, alt_txt=alt_txt, is_logo_hint=is_logo)

            # También capturar background-image inline (Elementor / Divi / Webflow)
            for tag_bg in target_soup.find_all(style=re.compile(r"background-image\s*:\s*url", re.I)):
                m_bg = re.search(r"url\(['\"]?([^'\")]+)['\"]?\)", tag_bg.get("style", ""), re.I)
                if m_bg:
                    _add_candidate(m_bg.group(1))

            return found_imgs, found_logo

        imagenes, logo_url = _extraer_imgs_de_soup(soup, url_web, max_count=24)

        # Redes sociales detectadas en la web
        redes_sociales: Dict[str, str] = {}
        for a in soup.find_all("a", href=True):
            h_low = a["href"].strip().lower()
            if "instagram.com/" in h_low and "instagram" not in redes_sociales:
                redes_sociales["instagram"] = a["href"].strip()
            elif "facebook.com/" in h_low and "facebook" not in redes_sociales:
                redes_sociales["facebook"] = a["href"].strip()
            elif "linkedin.com/" in h_low and "linkedin" not in redes_sociales:
                redes_sociales["linkedin"] = a["href"].strip()
            elif "tiktok.com/" in h_low and "tiktok" not in redes_sociales:
                redes_sociales["tiktok"] = a["href"].strip()
            elif ("wa.me/" in h_low or "api.whatsapp.com" in h_low) and "whatsapp" not in redes_sociales:
                redes_sociales["whatsapp"] = a["href"].strip()

        # Teléfonos detectados en la web
        telefonos = []
        for t in soup.find_all("a", href=re.compile(r"^tel:", re.I)):
            raw_tel = t["href"].replace("tel:", "").strip()
            if raw_tel and raw_tel not in telefonos:
                telefonos.append(raw_tel)

        # Emails detectados en la web
        emails = []
        for m in soup.find_all("a", href=re.compile(r"^mailto:", re.I)):
            raw_mail = m["href"].replace("mailto:", "").split("?")[0].strip()
            if raw_mail and "@" in raw_mail and raw_mail not in emails:
                emails.append(raw_mail)

        # Eliminar scripts y elementos irrelevantes para extracción de texto
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()

        # Encabezados
        encabezados = []
        for h in soup.find_all(["h1", "h2", "h3", "h4"]):
            txt = h.get_text(separator=" ", strip=True)
            if txt and len(txt) > 3 and len(txt) < 120 and txt not in encabezados:
                encabezados.append(txt)

        # Párrafos informativos (soporta Elementor, Divi, WP Bakery, Webflow)
        parrafos = []
        for elem in soup.find_all(["p", "article", "section", "blockquote", "li"]):
            txt = elem.get_text(separator=" ", strip=True)
            if txt and len(txt) > 25 and len(txt) < 500 and txt not in parrafos:
                if not any(ign in txt.lower() for ign in ["cookie", "política de privacidad", "aviso legal", "rights reserved", "todos los derechos"]):
                    parrafos.append(txt)

        # Si parrafos está vacío (debido a divs de constructores visuales), extraer stripped_strings
        if len(parrafos) < 2:
            for s in soup.stripped_strings:
                txt = s.strip()
                if len(txt) > 30 and len(txt) < 450 and txt not in parrafos:
                    if not any(ign in txt.lower() for ign in ["cookie", "política", "aviso legal", "rights reserved"]):
                        parrafos.append(txt)

        # Horarios detectados
        horarios_detectados = []
        for txt in encabezados + parrafos:
            if re.search(r'(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|horario).{0,45}\d{1,2}[:h]\d{2}', txt, re.I):
                if len(txt) < 160 and txt not in horarios_detectados:
                    horarios_detectados.append(txt)

        # Detección de servicios y precios en el texto
        servicios_detectados = []
        for item in encabezados + parrafos:
            if re.search(r'\d+\s*(?:€|euros?)\b', item, re.I) or any(k in item.lower() for k in [
                "corte", "color", "balayage", "peinado", "mechas", "alisado", "tratamiento", "keratina", "manicura", "facial", "barba",
                "implante", "ortodoncia", "invisalign", "carillas", "blanqueamiento", "endodoncia", "periodoncia", "cirugía", "prótesis", "odontopediatría", "estética dental", "higiene"
            ]):
                if len(item) < 120 and item not in servicios_detectados:
                    servicios_detectados.append(item)

        # Consultar hasta 5 subpáginas clave (equipo, tratamientos, clínica, contacto)
        for sub_url in sub_urls[:5]:
            if not _es_url_publica_segura(sub_url):
                continue
            try:
                sub_resp = requests.get(sub_url, headers=headers, timeout=6, verify=True)
                if sub_resp.status_code == 200:
                    sub_soup = BeautifulSoup(sub_resp.text, "html.parser")
                    sub_imgs, sub_logo = _extraer_imgs_de_soup(sub_soup, sub_url, max_count=12)
                    if not logo_url and sub_logo:
                        logo_url = sub_logo
                    for si in sub_imgs:
                        if si not in imagenes and len(imagenes) < 28:
                            imagenes.append(si)
                    for t in sub_soup.find_all("a", href=re.compile(r"^tel:", re.I)):
                        raw = t["href"].replace("tel:", "").strip()
                        if raw and raw not in telefonos:
                            telefonos.append(raw)
                    for m in sub_soup.find_all("a", href=re.compile(r"^mailto:", re.I)):
                        raw = m["href"].replace("mailto:", "").split("?")[0].strip()
                        if raw and "@" in raw and raw not in emails:
                            emails.append(raw)
                    for tag in sub_soup(["script", "style", "noscript", "svg", "iframe"]):
                        tag.decompose()
                    for h in sub_soup.find_all(["h1", "h2", "h3"]):
                        txt = h.get_text(separator=" ", strip=True)
                        if txt and 3 < len(txt) < 120 and txt not in encabezados and len(encabezados) < 35:
                            encabezados.append(txt)
                    for elem in sub_soup.find_all(["p", "article", "section", "li"]):
                        txt = elem.get_text(separator=" ", strip=True)
                        if txt and 25 < len(txt) < 400 and txt not in parrafos and len(parrafos) < 30:
                            if not any(ign in txt.lower() for ign in ["cookie", "política", "aviso legal"]):
                                parrafos.append(txt)
                                if re.search(r'(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|horario).{0,45}\d{1,2}[:h]\d{2}', txt, re.I):
                                    if len(txt) < 160 and txt not in horarios_detectados:
                                        horarios_detectados.append(txt)
            except Exception:
                pass

        print(f"[Web Extractor] ✓ Extraído de {url_web}: {len(encabezados)} títulos, {len(parrafos)} párrafos, {len(imagenes)} imágenes, logo={'sí' if logo_url else 'no'}, {len(telefonos)} teléfonos, {len(emails)} emails")
        return {
            "url": url_web,
            "titulo": titulo,
            "meta_descripcion": meta_desc,
            "logo_url": logo_url,
            "encabezados": encabezados[:28],
            "parrafos": parrafos[:24],
            "servicios_detectados": servicios_detectados[:18],
            "horarios_detectados": horarios_detectados[:6],
            "imagenes": imagenes[:28],
            "telefonos": telefonos,
            "emails": emails,
            "redes_sociales": redes_sociales,
            "subpaginas_rastreadas": sub_urls[:5],
            "color_marca": color_marca
        }
    except Exception as e:
        print(f"[Web Extractor Warning] No se pudo extraer datos de {url_web}: {e}")
        return {}


def _recortar_retrato_4_5(img: Image.Image, target_w: int = 640, target_h: int = 800) -> Image.Image:
    """
    Recorta automáticamente retratos de equipo a proporción 4:5 centrada en el tercio superior
    (cabeza y hombros, estilo Nova Dental), evitando cortar la frente o dejar demasiado fondo.
    """
    w, h = img.size
    if w <= 0 or h <= 0:
        return img
    # Si la imagen es muy ancha (horizontal), centrar horizontalmente y priorizar tercio superior (y=0.22)
    return ImageOps.fit(img, (target_w, target_h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.22))


def _guardar_bytes_como_webp(
    raw_bytes: bytes,
    dest_path: Path,
    max_width: int = 1000,
    quality: int = 82,
    min_width: int = 0,
    min_height: int = 0,
    require_landscape: bool = False,
    crop_portrait: bool = False,
) -> bool:
    """Convierte bytes de imagen a WebP redimensionado aplicando filtro opcional de calidad/resolución."""
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if min_width and img.width < min_width:
                return False
            if min_height and img.height < min_height:
                return False
            if require_landscape and img.width < img.height:
                return False
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                img = img.convert("RGBA")
            else:
                img = img.convert("RGB")
            if crop_portrait:
                img = _recortar_retrato_4_5(img, target_w=min(640, max_width), target_h=int(min(640, max_width) * 1.25))
            elif img.width > max_width:
                new_h = max(1, int(img.height * (max_width / img.width)))
                img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
            img.save(dest_path, format="WEBP", quality=quality, method=4)
        return dest_path.exists() and dest_path.stat().st_size > 0
    except Exception as e:
        print(f"[WebP Optimizer] Error convirtiendo imagen: {e}")
        return False


def descargar_y_optimizar_webp(
    url: str,
    images_dir: Path,
    prefix: str = "img",
    max_width: int = 1000,
    quality: int = 82,
    timeout: int = 12,
    min_width: int = 0,
    min_height: int = 0,
    require_landscape: bool = False,
    crop_portrait: bool = False,
) -> str:
    """
    Descarga una imagen (o decodifica data:image) con Referer dinámico, verifica calidad mínima con Pillow
    y la guarda en images_dir como .webp optimizado. Devuelve 'images/<archivo>.webp' o '' si falla/no cumple.
    """
    if not url or not isinstance(url, str):
        return ""

    rule_sig = f"{url}|{min_width}|{min_height}|{int(require_landscape)}|{int(crop_portrait)}"
    digest = hashlib.sha1(rule_sig.encode("utf-8")).hexdigest()[:10]
    filename = f"{prefix}_{digest}.webp"
    dest_path = images_dir / filename
    if dest_path.exists() and dest_path.stat().st_size > 0:
        return f"images/{filename}"

    raw_bytes = None
    if url.startswith("data:image"):
        try:
            _, b64_data = url.split(",", 1)
            raw_bytes = base64.b64decode(b64_data)
        except Exception:
            return ""
    else:
        parsed = urllib.parse.urlparse(url)
        host_low = (parsed.netloc or "").lower()
        if any(k in host_low for k in ("cdninstagram", "fbcdn", "instagram")):
            referer = "https://www.instagram.com/"
        elif parsed.scheme in ("http", "https") and parsed.netloc:
            referer = f"{parsed.scheme}://{parsed.netloc}/"
        else:
            referer = ""

        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 200 and resp.content and len(resp.content) > 200:
                raw_bytes = resp.content
        except Exception as e:
            print(f"[WebP Downloader] No se pudo descargar {url[:80]} ({e})")
            return ""

    if raw_bytes and _guardar_bytes_como_webp(
        raw_bytes,
        dest_path,
        max_width=max_width,
        quality=quality,
        min_width=min_width,
        min_height=min_height,
        require_landscape=require_landscape,
        crop_portrait=crop_portrait,
    ):
        return f"images/{filename}"
    return ""


def optimizar_imagenes_en_paralelo(
    urls: List[str],
    images_dir: Path,
    max_width: int = 1000,
    url_rules: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """Descarga y optimiza a WebP todas las URLs en paralelo, aplicando reglas opcionales de calidad por URL."""
    unique_urls = list(dict.fromkeys([u for u in urls if u and isinstance(u, str)]))
    if not unique_urls:
        return {}

    url_rules = url_rules or {}
    images_dir.mkdir(parents=True, exist_ok=True)
    mapping: Dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(12, len(unique_urls))) as pool:
        futures = {}
        for u in unique_urls:
            rule = url_rules.get(u, {})
            futures[
                pool.submit(
                    descargar_y_optimizar_webp,
                    u,
                    images_dir,
                    rule.get("prefix", "media"),
                    rule.get("max_width", max_width),
                    82,
                    int(rule.get("timeout", 6)),
                    int(rule.get("min_width", 0)),
                    int(rule.get("min_height", 0)),
                    bool(rule.get("require_landscape", False)),
                    bool(rule.get("crop_portrait", False)),
                )
            ] = u
        for f in futures:
            orig = futures[f]
            try:
                rel = f.result()
                if rel:
                    mapping[orig] = rel
            except Exception:
                pass
    return mapping


def descargar_imagenes_en_paralelo(urls: List[str]) -> Dict[str, str]:
    """Descarga de forma concurrente todas las imágenes necesarias en menos de un segundo."""
    unique_urls = list(dict.fromkeys([u for u in urls if u and isinstance(u, str) and not u.startswith("data:image")]))
    if not unique_urls:
        return {}

    mapping = {}
    with ThreadPoolExecutor(max_workers=min(12, len(unique_urls))) as pool:
        futures = {pool.submit(descargar_imagen_a_base64, u): u for u in unique_urls}
        for f in futures:
            orig = futures[f]
            try:
                mapping[orig] = f.result()
            except Exception:
                mapping[orig] = orig
    return mapping

def generar_servicios_inteligentes_categoria(
    categoria: str,
    nombre: str,
    ciudad: str,
    ig_bio: str,
    ig_posts: list
) -> List[Dict[str, Any]]:
    """
    Genera un catálogo comercial creíble, profesional y adaptado al nicho del negocio
    aprovechando fotos reales de Instagram y palabras clave de la biografía.
    """
    text_corpus = f"{categoria} {nombre} {ig_bio}".lower()

    if any(k in text_corpus for k in ["tattoo", "tatuaj", "piercing", "ink", "tatu"]):
        servicios = [
            {
                "nombre": "Tatuajes Personalizados & Custom",
                "descripcion": "Diseños exclusivos y asesoramiento de visagismo adaptado a tu estilo y anatomía.",
                "precio_o_duracion": "Desde 60€ / Presupuesto a medida"
            }
        ]
        if "piercing" in text_corpus or "anillad" in text_corpus or "perforac" in text_corpus:
            servicios.append({
                "nombre": "Piercing & Joyería Estéril",
                "descripcion": "Perforaciones con técnica aséptica, agujas americanas y titanio grado implante F-136.",
                "precio_o_duracion": "Desde 20€ / Cita previa"
            })
        else:
            servicios.append({
                "nombre": "Realismo, Blackwork & Fine Line",
                "descripcion": "Líneas de precisión milimétrica, degradados suaves y máxima fijación de pigmentos.",
                "precio_o_duracion": "Consultar sesión"
            })

        if "walk" in text_corpus or "walk-ins" in text_corpus:
            servicios.append({
                "nombre": "Walk-Ins & Flash Tattoos",
                "descripcion": "Atención directa sin cita previa sujeta a disponibilidad de artistas en el box.",
                "precio_o_duracion": "Atención inmediata"
            })
        else:
            servicios.append({
                "nombre": "Cover-Up & Restauración",
                "descripcion": "Transformación y cobertura experta de piezas antiguas con estudio previo.",
                "precio_o_duracion": "Valoración gratuita"
            })

    elif any(k in text_corpus for k in ["peluquer", "hair", "salon", "peinado", "balayage", "colorist", "estilist", "mechas", "alisad"]):
        servicios = [
            {
                "nombre": "Corte de Autor & Visagismo",
                "descripcion": "Estudio morfológico personalizado, lavado sensorial con masaje capilar y secado styling.",
                "precio_o_duracion": "Desde 38€ / 45 min"
            },
            {
                "nombre": "Balayage Signature & Babylights",
                "descripcion": "Degradados sutiles de alta fidelidad, matización gloss y protección molecular de fibra.",
                "precio_o_duracion": "Desde 85€ / Asesoramiento previo"
            },
            {
                "nombre": "Tratamiento de Keratina & Bótox Capilar",
                "descripcion": "Sellado de cutícula, brillo espejo, eliminación total del encrespamiento y nutrición profunda.",
                "precio_o_duracion": "Desde 65€ / 90 min"
            }
        ]

    elif any(k in text_corpus for k in ["barber", "fade", "afeitad", "barba"]):
        servicios = [
            {
                "nombre": "Corte de Precisión & Skin Fade",
                "descripcion": "Degradados milimétricos a navaja y tijera con lavado y peinado con cera prémium.",
                "precio_o_duracion": "Desde 16€"
            },
            {
                "nombre": "Ritual Tradicional de Barba",
                "descripcion": "Toalla caliente aromatizada, perfilado al detalle y tratamiento de aceites orgánicos.",
                "precio_o_duracion": "Desde 12€"
            },
            {
                "nombre": "Pack Signature (Corte + Barba)",
                "descripcion": "La experiencia completa de cuidado masculino con masaje capilar y asesoramiento.",
                "precio_o_duracion": "Desde 25€"
            }
        ]

    elif any(k in text_corpus for k in ["uña", "nail", "estetic", "belleza", "beauty", "spa", "pestañ", "lash", "laser"]):
        servicios = [
            {
                "nombre": "Manicura Rusa & Nivelación",
                "descripcion": "Limpieza minuciosa de cutículas con torno y esmaltado semipermanente de alta duración.",
                "precio_o_duracion": "Desde 25€"
            },
            {
                "nombre": "Pedicura Spa & Cuidado Profundo",
                "descripcion": "Exfoliación hidratante, retirada de durezas y acabado perfecto para tus pies.",
                "precio_o_duracion": "Desde 35€"
            },
            {
                "nombre": "Lifting de Pestañas & Laminado de Cejas",
                "descripcion": "Potencia tu mirada de forma natural con curvatura definida y nutrición de queratina.",
                "precio_o_duracion": "Desde 30€"
            }
        ]

    elif any(k in text_corpus for k in ["cafe", "cafeter", "panader", "obrador", "bakery", "restauran", "bistro", "brunch", "gastro"]):
        servicios = [
            {
                "nombre": "Café de Especialidad Calibrado",
                "descripcion": "Granos seleccionados de fincas de origen único con extracción barista profesional.",
                "precio_o_duracion": "Desde 2.20€"
            },
            {
                "nombre": "Obrador & Masa Madre Diaria",
                "descripcion": "Panes de larga fermentación y bollería artesana horneada cada mañana.",
                "precio_o_duracion": "Elaboración diaria"
            },
            {
                "nombre": "Brunch & Tostas de Autor",
                "descripcion": "Combinaciones saludables con productos de proximidad, aguacate, huevos de campo y masa madre.",
                "precio_o_duracion": "Carta completa"
            }
        ]

    elif any(k in text_corpus for k in ["dent", "clinic", "odont", "fisio", "podolog", "salud", "medic", "veterinar"]):
        servicios = [
            {
                "nombre": "Estética dental",
                "nombre_normal": "Estética",
                "nombre_cursiva": "dental",
                "descripcion": "Diseño digital de sonrisa y restauraciones mínimamente invasivas con acabados 100% naturales.",
                "precio_o_duracion": "1ª valoración sin compromiso"
            },
            {
                "nombre": "Carillas dentales",
                "nombre_normal": "Carillas",
                "nombre_cursiva": "dentales",
                "descripcion": "Láminas ultrafinas de porcelana y composite de alta estética para armonizar color y forma.",
                "precio_o_duracion": "Estudio digital 3D"
            },
            {
                "nombre": "Extracción de muelas del juicio",
                "nombre_normal": "Muelas del",
                "nombre_cursiva": "juicio",
                "descripcion": "Cirugía atraumática con anestesia indolora y seguimiento postoperatorio cercano.",
                "precio_o_duracion": "Protocolo indoloro"
            },
            {
                "nombre": "Implantología avanzada",
                "nombre_normal": "Implantología",
                "nombre_cursiva": "avanzada",
                "descripcion": "Implantes de titanio biocompatibles guiados por ordenador para recuperar función y estética.",
                "precio_o_duracion": "Financiación a medida"
            },
            {
                "nombre": "Ortodoncia invisible",
                "nombre_normal": "Ortodoncia",
                "nombre_cursiva": "invisible",
                "descripcion": "Alineadores transparentes removibles diseñados en 3D para corregir tu sonrisa con discreción.",
                "precio_o_duracion": "Escáner intraoral 3D"
            },
            {
                "nombre": "Higiene profesional",
                "nombre_normal": "Higiene",
                "nombre_cursiva": "profesional",
                "descripcion": "Profilaxis ultrasónica y pulido con aeropulidor para encías sanas y prevención continua.",
                "precio_o_duracion": "Sesión 45 min"
            },
            {
                "nombre": "Blanqueamiento dental",
                "nombre_normal": "Blanqueamiento",
                "nombre_cursiva": "dental",
                "descripcion": "Aclaramiento clínico combinado seguro para el esmalte con luminosidad inmediata y natural.",
                "precio_o_duracion": "Resultados desde 1ª sesión"
            },
            {
                "nombre": "Cirugía oral",
                "nombre_normal": "Cirugía",
                "nombre_cursiva": "oral",
                "descripcion": "Intervenciones periodontales y regeneración ósea con microscopía y mínima invasión.",
                "precio_o_duracion": "Equipo especialista"
            },
            {
                "nombre": "Ortodoncia estética",
                "nombre_normal": "Ortodoncia",
                "nombre_cursiva": "estética",
                "descripcion": "Brackets estéticos de zafiro y ortodoncia interceptiva infantil y juvenil a medida.",
                "precio_o_duracion": "Plan personalizado"
            }
        ]

    elif any(k in text_corpus for k in ["reforma", "construc", "interiorism", "arquitect", "cocina", "piscina", "pergola", "cerramient", "carpinter", "fontaner", "climatiz", "electric"]):
        servicios = [
            {
                "nombre": "Reformas Integrales Llave en Mano",
                "descripcion": "Gestión integral desde el plano hasta la entrega de llaves con plazos garantizados por contrato.",
                "precio_o_duracion": "Presupuesto cerrado"
            },
            {
                "nombre": "Renovación de Cocinas y Baños",
                "descripcion": "Diseño funcional, alicatados porcelánicos y fontanería de última generación.",
                "precio_o_duracion": "Garantía oficial 2 años"
            },
            {
                "nombre": "Climatización, Suelos & Acabados",
                "descripcion": "Instalaciones certificadas de aerotermia, parquet, pintura y carpintería a medida.",
                "precio_o_duracion": "Asesoramiento gratuito"
            }
        ]

    elif any(k in text_corpus for k in ["taller", "moto", "mecanic", "coche", "automov", "chapa", "neumatic"]):
        servicios = [
            {
                "nombre": "Mantenimiento Oficial & Pre-ITV",
                "descripcion": "Diagnosis electrónica, cambio de aceite, filtros y chequeo completo de seguridad.",
                "precio_o_duracion": "Desde 65€"
            },
            {
                "nombre": "Frenos, Neumáticos & Suspensión",
                "descripcion": "Montaje y equilibrado con recambios de primeros fabricantes homologados.",
                "precio_o_duracion": "Presupuesto inmediato"
            },
            {
                "nombre": "Mecánica Rápida & Electrónica",
                "descripcion": "Reparaciones urgentes y resolución de averías complejas en banco de diagnosis.",
                "precio_o_duracion": "Cita en el día"
            }
        ]

    else:
        servicios = [
            {
                "nombre": f"Atención Personalizada en {ciudad}",
                "descripcion": "Servicio profesional diseñado a medida para cumplir con tus máximas expectativas.",
                "precio_o_duracion": "Presupuesto sin compromiso"
            },
            {
                "nombre": "Garantía de Calidad & Asesoramiento",
                "descripcion": "Equipo especializado con amplia trayectoria y materiales de primera línea.",
                "precio_o_duracion": "Cita previa"
            },
            {
                "nombre": "Servicio Rápido & Eficaz",
                "descripcion": "Compromiso de puntualidad y transparencia absoluta en cada trabajo realizado.",
                "precio_o_duracion": "Atención directa"
            }
        ]

    for i, s in enumerate(servicios):
        if i < len(ig_posts):
            s["imagen"] = ig_posts[i].get("image_url")

    return servicios

DENTAL_EDITORIAL_STOCK = {
    "hero": "https://images.unsplash.com/photo-1520813792240-56fc4a3765a7?w=1600&auto=format&fit=crop&q=85",
    "about": "https://images.unsplash.com/photo-1580489944761-15a19d654956?w=900&auto=format&fit=crop&q=85",
    "cta": "https://images.unsplash.com/photo-1508214751196-bcfd4ca60f91?w=1600&auto=format&fit=crop&q=85",
    "why_us": [
        "https://images.unsplash.com/photo-1606811841689-23dfddce3e95?w=1000&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1588776814546-1ffcf47267a5?w=1000&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1629909613654-28e377c37b09?w=1000&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1588776813677-77aaf5595b83?w=1000&auto=format&fit=crop&q=85",
    ],
    "testimonial_photos": [
        "https://images.unsplash.com/photo-1606811841689-23dfddce3e95?w=1000&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1609840114035-3c981b782dfe?w=800&auto=format&fit=crop&q=85",
    ],
    "team": [
        "https://images.unsplash.com/photo-1594824476967-48c8b964273f?w=800&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1560250097-0b93528c311a?w=800&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1559839734-2b71ea197ec2?w=800&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1588776813677-77aaf5595b83?w=800&auto=format&fit=crop&q=85",
        "https://images.unsplash.com/photo-1573496359142-b8d87734a5a2?w=800&auto=format&fit=crop&q=85",
    ],
    "avatars": [
        "https://images.unsplash.com/photo-1494790108377-be9c29b29330?w=240&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1500648767791-00dcc994a43e?w=240&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1438761681033-6461ffad8d80?w=240&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1544005313-94ddf0286df2?w=240&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1580489944761-15a19d654956?w=240&auto=format&fit=crop&q=80",
    ],
    "treatments": [
        "https://images.unsplash.com/photo-1580489944761-15a19d654956?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1606811971618-4486d14f3f99?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1588776814546-1ffcf47267a5?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1606811841689-23dfddce3e95?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1609840114035-3c981b782dfe?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1629909613654-28e377c37b09?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1494790108377-be9c29b29330?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1588776813677-77aaf5595b83?w=600&auto=format&fit=crop&q=80",
        "https://images.unsplash.com/photo-1598256989800-fe5f95da9787?w=600&auto=format&fit=crop&q=80",
    ],
}


DENTAL_I18N: Dict[str, Dict[str, str]] = {
    "es": {
        "lang": "es",
        "nav_about": "Nosotros",
        "nav_services": "Tratamientos",
        "nav_why": "¿Por qué?",
        "nav_testimonials": "Testimonios",
        "nav_team": "Equipo",
        "nav_contact": "Contacto",
        "cta_book": "( Pedir Cita )",
        "cta_book_now": "( Pedir Cita Ahora )",
        "cta_explore": "Explorar tratamientos",
        "cta_clinic": "( Conoce la clínica )",
        "cta_card_book": "Pedir Cita",
        "cta_call": "Llamar",
        "reviews_word": "reseñas",
        "sec_about": "Nosotros",
        "sec_services": "Tratamientos",
        "sec_why": "¿Por qué nosotros?",
        "sec_testimonials": "Testimonios",
        "sec_team": "Equipo",
        "sec_gallery": "Instalaciones",
        "srv_h2_a": "Transformando sonrisas con",
        "srv_h2_b": "tratamientos modernos",
        "srv_sub": "Cada tratamiento se planifica de forma individualizada para cuidar tu salud bucodental y tu comodidad.",
        "why_h2_a": "Soluciones expertas",
        "why_h2_b": "con un toque de innovación",
        "why_sub": "Combinamos criterio médico, tecnología digital y trato humano para que cuidar tu sonrisa sea sencillo.",
        "why_default_tag": "(Excelencia Clínica)",
        "tst_h2_a": "Detrás de cada sonrisa hay una",
        "tst_h2_b": "historia",
        "tst_sub_prefix": "Opiniones de pacientes que han confiado su salud bucodental a",
        "verified_patient": "Paciente verificado",
        "team_h2_a": "Nuestro equipo de especialistas está comprometido con ofrecerte una",
        "team_h2_b": "atención dental personalizada",
        "team_h2_c": "y de máxima calidad.",
        "team_spec_label": "(Especialización)",
        "team_book_with": "Pedir cita con",
        "team_prev": "Especialista anterior",
        "team_next": "Siguiente especialista",
        "gal_h2_a": "Espacios reales pensados para tu",
        "gal_h2_b": "tranquilidad",
        "mutuas_label": "(Mutuas)",
        "footer_menu": "Menú",
        "footer_contact": "Contacto",
        "footer_directions": "Cómo llegar",
        "footer_rights": "Todos los derechos reservados.",
        "footer_wa": "WhatsApp Directo",
        "modal_title_a": "Pedir",
        "modal_title_b": "Cita",
        "modal_s1": "Tratamiento",
        "modal_s2": "Tus datos",
        "modal_s3": "Confirmación",
        "modal_pick_svc": "1. Selecciona el tratamiento",
        "modal_pick_doc": "2. Elige especialista (opcional)",
        "modal_no_pref": "Sin preferencia",
        "modal_no_pref_val": "Primer especialista disponible",
        "modal_next": "( Siguiente )",
        "modal_back": "( Atrás )",
        "modal_name": "Nombre completo *",
        "modal_phone": "Teléfono móvil *",
        "modal_email": "Correo electrónico",
        "modal_notes": "Preferencia de horario o comentario",
        "modal_notes_ph": "Ej. Prefiero mañanas o tardes a partir de las 17:00...",
        "modal_err": "Por favor, indica tu nombre y teléfono para continuar.",
        "modal_ready": "Solicitud preparada",
        "modal_thanks": "¡Gracias,",
        "modal_summary": "Revisa el resumen de tu cita y confírmala al instante por WhatsApp o teléfono.",
        "modal_lbl_svc": "Tratamiento",
        "modal_lbl_doc": "Especialista",
        "modal_lbl_phone": "Teléfono",
        "modal_confirm_wa": "Confirmar cita por WhatsApp",
        "modal_edit": "( Editar datos )",
        "bar_title_tpl": "Propuesta para {nombre}, contacta por WhatsApp y hablamos",
        "bar_offer": "Propuesta preparada para tu negocio · Dominio + mantenimiento incluido",
        "bar_cta": "¿Hablamos?",
    },
    "ca": {
        "lang": "ca",
        "nav_about": "Nosaltres",
        "nav_services": "Tractaments",
        "nav_why": "Per què?",
        "nav_testimonials": "Testimonis",
        "nav_team": "Equip",
        "nav_contact": "Contacte",
        "cta_book": "( Demanar Cita )",
        "cta_book_now": "( Demanar Cita Ara )",
        "cta_explore": "Explorar tractaments",
        "cta_clinic": "( Coneix la clínica )",
        "cta_card_book": "Demanar Cita",
        "cta_call": "Trucar",
        "reviews_word": "ressenyes",
        "sec_about": "Nosaltres",
        "sec_services": "Tractaments",
        "sec_why": "Per què nosaltres?",
        "sec_testimonials": "Testimonis",
        "sec_team": "Equip",
        "sec_gallery": "Instal·lacions",
        "srv_h2_a": "Transformant somriures amb",
        "srv_h2_b": "tractaments moderns",
        "srv_sub": "Cada tractament es planifica de manera individualitzada per cuidar la teva salut bucodental i la teva comoditat.",
        "why_h2_a": "Solucions expertes",
        "why_h2_b": "amb un toc d'innovació",
        "why_sub": "Combinem criteri mèdic, tecnologia digital i tracte humà perquè cuidar el teu somriure sigui senzill.",
        "why_default_tag": "(Excel·lència Clínica)",
        "tst_h2_a": "Darrere de cada somriure hi ha una",
        "tst_h2_b": "història",
        "tst_sub_prefix": "Opinions de pacients que han confiat la seva salut bucodental a",
        "verified_patient": "Pacient verificat",
        "team_h2_a": "El nostre equip de professionals està compromès a oferir-te una",
        "team_h2_b": "atenció dental personalitzada",
        "team_h2_c": "i de màxima qualitat.",
        "team_spec_label": "(Especialització)",
        "team_book_with": "Demanar cita amb",
        "team_prev": "Especialista anterior",
        "team_next": "Següent especialista",
        "gal_h2_a": "Espais reals pensats per a la teva",
        "gal_h2_b": "tranquil·litat",
        "mutuas_label": "(Mútues)",
        "footer_menu": "Menú",
        "footer_contact": "Contacte",
        "footer_directions": "Com arribar-hi",
        "footer_rights": "Tots els drets reservats.",
        "footer_wa": "WhatsApp Directe",
        "modal_title_a": "Demanar",
        "modal_title_b": "Cita",
        "modal_s1": "Tractament",
        "modal_s2": "Les teves dades",
        "modal_s3": "Confirmació",
        "modal_pick_svc": "1. Selecciona el tractament",
        "modal_pick_doc": "2. Tria especialista (opcional)",
        "modal_no_pref": "Sense preferència",
        "modal_no_pref_val": "Primer especialista disponible",
        "modal_next": "( Següent )",
        "modal_back": "( Enrere )",
        "modal_name": "Nom complet *",
        "modal_phone": "Telèfon mòbil *",
        "modal_email": "Correu electrònic",
        "modal_notes": "Preferència d'horari o comentari",
        "modal_notes_ph": "Ex. Prefereixo matins o tardes a partir de les 17:00...",
        "modal_err": "Si us plau, indica el teu nom i telèfon per continuar.",
        "modal_ready": "Sol·licitud preparada",
        "modal_thanks": "Gràcies,",
        "modal_summary": "Revisa el resum de la teva cita i confirma-la a l'instant per WhatsApp o telèfon.",
        "modal_lbl_svc": "Tractament",
        "modal_lbl_doc": "Especialista",
        "modal_lbl_phone": "Telèfon",
        "modal_confirm_wa": "Confirmar cita per WhatsApp",
        "modal_edit": "( Editar dades )",
        "bar_title_tpl": "Proposta per a {nombre}, contacta per WhatsApp i en parlem",
        "bar_offer": "Proposta preparada per al teu negoci · Domini + manteniment inclòs",
        "bar_cta": "En parlem?",
    },
}


def _resolver_idioma(enr: Dict[str, Any]) -> str:
    explicit = str(enr.get("idioma") or "").strip().lower()
    if explicit.startswith("ca"):
        return "ca"
    if explicit.startswith("es"):
        return "es"
    # Detección suave si Muse inyecta contenido en catalán sin indicar idioma explícito
    sample = " ".join([
        str(enr.get("horario") or ""),
        str(enr.get("subtitulo") or ""),
        str(enr.get("about_texto") or ""),
        json.dumps(enr.get("equipo") or [], ensure_ascii=False)[:400],
    ]).lower()
    ca_hits = sum(1 for tok in ("dilluns", "divendres", "odontòleg", "odontòloga", "estètica", "somriure", "nosaltres", "tractaments", "mèdica", "amb ") if tok in sample)
    return "ca" if ca_hits >= 2 else "es"


def _es_clinica_dental(categoria: str = "", nombre: str = "", subnicho: str = "", plantilla: str = "") -> bool:
    if plantilla in ("clinical_trust", "dental_nova", "clinica_dental", "fresh_clinical"):
        return True
    corpus = f"{categoria} {nombre} {subnicho}".lower()
    return any(k in corpus for k in ["dental", "dentist", "odont", "ortodon", "implant", "sonrisa", "bucodental"])


def _generar_datos_dentales_fallback(nombre: str, ciudad: str, ig_bio: str = "", web_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Genera contenido editorial completo en español estilo Nova Dental adaptado a cada clínica."""
    web_info = web_info or {}
    seed = int(hashlib.md5(f"{nombre}-{ciudad}".encode("utf-8")).hexdigest()[:8], 16)

    doctores_pool = [
        {
            "prefijo": "Dra.",
            "nombre": "Elena Morales",
            "cargo": "Directora Médica & Estética Dental",
            "especialidades": ["Estética dental", "Carillas de porcelana", "Diseño de sonrisa"],
            "bio": f"Licenciada en Odontología con máster en Estética y Rehabilitación Oral. En {nombre} lidera cada plan de tratamiento combinando precisión digital y naturalidad.",
        },
        {
            "prefijo": "Dr.",
            "nombre": "Marcos Navarro",
            "cargo": "Especialista en Implantología & Cirugía Oral",
            "especialidades": ["Implantología guiada", "Cirugía oral", "Regeneración ósea"],
            "bio": f"Más de 12 años de experiencia en cirugía mínimamente invasiva e implantes de carga inmediata. Enfoque tranquilo y transparente en cada intervención en {ciudad}.",
        },
        {
            "prefijo": "Dra.",
            "nombre": "Sofía Serrano",
            "cargo": "Especialista en Ortodoncia Invisible",
            "especialidades": ["Ortodoncia invisible", "Ortodoncia estética", "Ortopedia infantil"],
            "bio": "Certificada en alineadores transparentes y planificación 3D. Diseña tratamientos discretos y cómodos adaptados al ritmo de vida de adultos, jóvenes y niños.",
        },
        {
            "prefijo": "Dr.",
            "nombre": "Javier Delgado",
            "cargo": "Especialista en Endodoncia & Conservadora",
            "especialidades": ["Endodoncia microscópica", "Odontología conservadora", "Urgencias dentales"],
            "bio": "Dedicado a preservar la estructura natural del diente mediante microscopía clínica y técnicas indoloras de máxima precisión.",
        },
        {
            "prefijo": "Dra.",
            "nombre": "Carmen Vidal",
            "cargo": "Periodoncia & Odontología Preventiva",
            "especialidades": ["Periodoncia", "Higiene avanzada", "Mantenimiento bucodental"],
            "bio": f"Acompaña a cada paciente de {nombre} en el cuidado integral de sus encías y la prevención a largo plazo con protocolos suaves y personalizados.",
        },
    ]
    # Rotar sutilmente según el cliente para variedad natural
    rot = seed % len(doctores_pool)
    equipo = []
    for idx in range(len(doctores_pool)):
        doc = dict(doctores_pool[(idx + rot) % len(doctores_pool)])
        doc["imagen"] = DENTAL_EDITORIAL_STOCK["team"][idx % len(DENTAL_EDITORIAL_STOCK["team"])]
        equipo.append(doc)

    testimonios_pool = [
        {
            "nombre": "Lucía Gómez",
            "tratamiento": "Implantología avanzada",
            "puntuacion": 5.0,
            "texto": f"Desde la primera visita en {nombre} me sentí escuchada y tranquila. Me explicaron el estudio 3D paso a paso y el resultado ha superado todas mis expectativas.",
        },
        {
            "nombre": "Carlos Martín",
            "tratamiento": "Cirugía oral",
            "puntuacion": 5.0,
            "texto": "Tenía mucho respeto a ir al dentista y la experiencia fue totalmente indolora. Un equipo humano cercano, puntual y con unas instalaciones impecables.",
        },
        {
            "nombre": "Marta Domínguez",
            "tratamiento": "Muelas del juicio",
            "puntuacion": 4.9,
            "texto": f"Rápidos, cuidadosos y muy pendientes de mi recuperación. Sin duda mi clínica dental de confianza en {ciudad}.",
        },
        {
            "nombre": "Alejandro Ruiz",
            "tratamiento": "Carillas dentales",
            "puntuacion": 5.0,
            "texto": "Buscaba un resultado natural y armónico, nada artificial. El diseño previo me dio muchísima seguridad y hoy no paro de sonreír.",
        },
        {
            "nombre": "Paula Sánchez",
            "tratamiento": "Ortodoncia invisible",
            "puntuacion": 5.0,
            "texto": "Todo facilidades con las revisiones y el seguimiento digital. Se nota cuando un equipo cuida cada detalle del paciente.",
        },
    ]
    testimonios = []
    for idx, t in enumerate(testimonios_pool):
        item = dict(t)
        item["avatar"] = DENTAL_EDITORIAL_STOCK["avatars"][idx % len(DENTAL_EDITORIAL_STOCK["avatars"])]
        testimonios.append(item)

    por_que_nosotros = [
        {
            "numero": "(01)",
            "titulo": "Profesionales con experiencia",
            "etiqueta": "(Precisión y Confianza)",
            "descripcion": f"Nuestro equipo colegiado en {ciudad} se forma de manera continua para ofrecer tratamientos basados en evidencia clínica, criterio honesto y manos expertas.",
            "imagen": DENTAL_EDITORIAL_STOCK["why_us"][0],
        },
        {
            "numero": "(02)",
            "titulo": "Tecnología de vanguardia",
            "etiqueta": "(Diagnóstico Digital 3D)",
            "descripcion": "Trabajamos con escáner intraoral 3D, radiología digital de baja radiación y planificación guiada para lograr procedimientos más rápidos, precisos y cómodos.",
            "imagen": DENTAL_EDITORIAL_STOCK["why_us"][1],
        },
        {
            "numero": "(03)",
            "titulo": "Cuidado enfocado en tu confort",
            "etiqueta": "(Sonrisas sin Miedo)",
            "descripcion": "Diseñamos cada visita sin prisas, con protocolos de odontología mínimamente invasiva y un ambiente luminoso pensado para que te sientas como en casa.",
            "imagen": DENTAL_EDITORIAL_STOCK["why_us"][2],
        },
        {
            "numero": "(04)",
            "titulo": "Trato centrado en cada persona",
            "etiqueta": "(Pensado para Ti)",
            "descripcion": "Cada sonrisa es única. Escuchamos tus objetivos, te presentamos opciones claras con presupuesto cerrado y te acompañamos antes, durante y después.",
            "imagen": DENTAL_EDITORIAL_STOCK["why_us"][3],
        },
    ]

    about_texto = (
        web_info.get("meta_descripcion")
        or (web_info.get("parrafos", [""])[0] if web_info.get("parrafos") else "")
        or ig_bio.strip()
        or f"Ofrecemos odontología de primer nivel en un espacio cálido y moderno en {ciudad}. Combinamos diagnóstico digital avanzado con un trato cercano para que cada visita sea una experiencia serena y transparente."
    )

    return {
        "titular_normal": "Tu sonrisa, nuestro compromiso",
        "titular_cursiva": "con la excelencia",
        "about_titular_antes": f"En {nombre}, cuidamos tu salud bucodental con ",
        "about_titular_cursiva": "odontología de precisión y cercanía",
        "about_titular_despues": f" en un entorno cálido en {ciudad}.",
        "about_texto": about_texto[:320],
        "cta_titular": "Vive la odontología, redefinida.",
        "cta_subtitulo": f"Da el primer paso hacia una sonrisa más sana y segura en {ciudad}. Reserva hoy tu valoración personalizada.",
        "tagline_footer": "Excelencia en cada sonrisa.",
        "por_que_nosotros": por_que_nosotros,
        "testimonios": testimonios,
        "equipo": equipo,
        "about_image_url": DENTAL_EDITORIAL_STOCK["about"],
        "cta_image_url": DENTAL_EDITORIAL_STOCK["cta"],
        "testimonial_photos": list(DENTAL_EDITORIAL_STOCK["testimonial_photos"]),
    }


def estructurar_contenido_con_gemini(
    nombre: str,
    categoria: str,
    ciudad: str,
    ig_bio: str,
    ig_posts: list,
    cliente_gemini=None,
    web_info: Optional[Dict[str, Any]] = None,
    lead: Optional[Dict[str, Any]] = None,
    plantilla_seleccionada: Optional[str] = None,
    skip_gemini: bool = False
) -> Dict[str, Any]:
    """
    Convierte la identidad de Instagram o la información de la web oficial existente en una arquitectura web completa y persuasiva.
    Si Gemini está saturado o sin cuota (o skip_gemini=True por fast-path de agente), aplica el motor semántico local por categoría.
    """
    categoria_clean = limpiar_categoria(categoria)

    # Si tenemos cliente Gemini disponible (y no estamos en fast-path con contenido enriquecido de agente)
    es_dental = _es_clinica_dental(categoria, nombre, "", plantilla_seleccionada or "")
    lead = lead or {}
    gmaps_context = ""
    if lead.get("rating") or lead.get("reviews_count") or lead.get("direccion"):
        gmaps_context = f"""
DATOS DE GOOGLE / GOOGLE MAPS:
- Dirección: {lead.get('direccion', '')} {lead.get('codigo_postal', '')} {ciudad}
- Valoración Google: {lead.get('rating', '')} ({lead.get('reviews_count', 0)} reseñas)
"""
    try:
        if skip_gemini:
            raise RuntimeError("Fast-path activo: contenido_enriquecido provisto por agente")
        from gemini_service import generar_con_gemini_cascade
        posts_text = "\n".join([f"- Post {i+1}: {p.get('caption', '')[:100]}" for i, p in enumerate(ig_posts[:6])])
        
        web_context_prompt = ""
        if web_info:
            encabezados_str = ", ".join(web_info.get("encabezados", []))
            parrafos_str = "\n".join([f"  • {p}" for p in web_info.get("parrafos", [])[:4]])
            color_marca_str = f"- Color de marca corporativo detectado: {web_info.get('color_marca')}\n" if web_info.get("color_marca") else ""
            web_context_prompt = f"""
INFORMACIÓN REAL EXTRAÍDA DE SU SITIO WEB OFICIAL ACTUAL ({web_info.get('url', '')}):
- Título actual de su web: {web_info.get('titulo', '')}
{color_marca_str}- Meta-descripción actual: {web_info.get('meta_descripcion', '')}
- Secciones/Servicios reales detectados en su web: {encabezados_str}
- Contenido textual y propuesta de valor de su web:
{parrafos_str}

REGLA CRÍTICA DE REDISEÑO:
Este proyecto es una PROPUESTA DE REDISEÑO de su página web oficial actual.
Debes tomar y respetar los SERVICIOS REALES, color corporativo, textos y especialidades extraídas de su página web oficial para adaptarlos a la nueva arquitectura mobile-first moderna de alta conversión.
"""

        if es_dental:
            prompt = f"""
Actúa como Director Creativo y Copywriter Editorial especializado en clínicas dentales de alto nivel en España (estilo minimalista editorial tipo Nova Dental).
Usa TODOS los datos reales encontrados en Instagram, su web antigua y Google/Google Maps. Para cualquier dato que falte (tratamientos adicionales hasta completar 9, cuadro médico realista español, testimonios de pacientes locales, textos editoriales), invéntalo de forma coherente, natural y creíble para esta clínica concreta en {ciudad}.

Datos reales del cliente:
- Nombre de la clínica: {nombre}
- Categoría: {categoria_clean}
- Ciudad: {ciudad}
- Biografía de Instagram: {ig_bio}
{gmaps_context}{web_context_prompt}
Publicaciones recientes en Instagram:
{posts_text}

Devuelve ÚNICAMENTE un JSON válido con esta estructura exacta (todo en español natural de España):
{{
  "tema_predeterminado": "light",
  "arquetipo_diseno": "clinical_trust",
  "subnicho_cultural": "clinica_dental",
  "categoria_clean": "Clínica Dental",
  "titular": "Tu sonrisa, nuestro compromiso con la excelencia",
  "titular_normal": "Frase inicial del H1 (4-6 palabras, adaptada a la clínica)",
  "titular_cursiva": "Remate en cursiva serif del H1 (2-3 palabras, ej. 'con la excelencia')",
  "subtitulo": "Frase serena y persuasiva de máx 20 palabras invitando a pedir cita en {ciudad}.",
  "about_titular_antes": "Inicio del titular editorial de Sobre Nosotros mencionando {nombre} ",
  "about_titular_cursiva": "parte central en cursiva serif (4-6 palabras)",
  "about_titular_despues": " cierre del titular editorial en {ciudad}.",
  "about_texto": "Párrafo cercano y editorial (máx 45 palabras) basado en su web/IG o adaptado a {nombre}.",
  "servicios": [
    {{
      "nombre": "Nombre completo del tratamiento",
      "nombre_normal": "Primera parte del título",
      "nombre_cursiva": "Palabra clave en cursiva serif (opcional)",
      "descripcion": "Descripción clara y empática (máx 22 palabras).",
      "precio_o_duracion": "Etiqueta breve (ej. 'Estudio digital 3D', '1ª valoración', 'Sesión 45 min')"
    }}
  ],
  "por_que_nosotros": [
    {{
      "numero": "(01)",
      "titulo": "Título del pilar (3-5 palabras)",
      "etiqueta": "(Etiqueta entre paréntesis)",
      "descripcion": "Descripción clara de máx 28 palabras."
    }}
  ],
  "testimonios": [
    {{
      "nombre": "Nombre y apellido español realista",
      "tratamiento": "Tratamiento recibido",
      "puntuacion": 5.0,
      "texto": "Reseña natural, breve y creíble de un paciente en {ciudad} (máx 28 palabras)."
    }}
  ],
  "equipo": [
    {{
      "prefijo": "Dra. o Dr.",
      "nombre": "Nombre real si aparece en su web/IG o nombre español realista",
      "cargo": "Especialidad principal",
      "especialidades": ["Especialidad 1", "Especialidad 2", "Especialidad 3"],
      "bio": "Breve biografía clínica cercana (máx 30 palabras)."
    }}
  ],
  "cta_titular": "Vive la odontología, redefinida.",
  "cta_subtitulo": "Frase breve invitando a reservar primera consulta en {ciudad}.",
  "tagline_footer": "Frase breve de marca (ej. 'Excelencia en cada sonrisa.')"
}}

REGLAS:
- 'servicios' debe tener exactamente 9 tratamientos (priorizando los reales de su web/IG y completando con especialidades dentales habituales).
- 'por_que_nosotros' debe tener exactamente 4 pilares ((01) a (04)).
- 'testimonios' debe tener exactamente 5 reseñas realistas.
- 'equipo' debe tener 5 doctores/especialistas con nombres españoles realistas (o reales si constan en su web/IG).
"""
        else:
            prompt = f"""
Actúa como Diseñador Principal UX/UI y Director Creativo de élite para comercios locales.
Tu objetivo es diseñar la identidad visual, el modo cromático y la arquitectura de contenidos de una landing page mobile-first de máxima conversión para este negocio.

Datos del negocio:
- Nombre: {nombre}
- Categoría: {categoria_clean}
- Ciudad: {ciudad}
- Biografía de Instagram: {ig_bio}
{web_context_prompt}

Publicaciones recientes en Instagram:
{posts_text}

Tu misión como Director de Diseño y Copywriting es decidir y estructurar el contenido en JSON:
1. 'tema_predeterminado': Modo visual inicial ideal ("light" o "dark").
2. 'arquetipo_diseno': Arquetipo visual más idóneo: "salon_etch" (peluquerías de autor, salones de belleza, estilistas, coloristas, balayage, estética capilar y centros de estética), "tattoo_2_0" (estudios de tatuajes de autor, fine line, micro-realismo, blackwork, piercing y arte corporal), "boulangerie_artisan" (panaderías de autor, forns de pa, obradores de masa madre, pastelerías y repostería artesanal), "urban_edge" (talleres, coches, motos, detailing, lavado, barberías, fitness/gimnasios), "luxury_glow" (estética, uñas, pestañas, alta cosmética, joyería, moda), "warm_artisan" (cafeterías, restaurantes, bistrós, gastrobares), "clinical_trust" (dentistas, clínicas médicas, fisioterapia, veterinarias), "craft_build" (reformas, interiorismo, cocinas, baños, arquitectura, piscinas, cerramientos, construcción, carpintería).
3. 'subnicho_cultural': Identifica el concepto cultural, gastronómico o especialidad exacta (ej. "colombiano", "mexicano", "italiano", "japones", "hamburgueseria", "panaderia_artesanal", "cafeteria_especialidad", "taller_motos", "taller_coches", "clinica_dental", "barberia", "peluqueria", "estetica_unas", "tatuajes", "reformas", "general").
4. 'badge_status': Una frase de estado con emoji para el header (ej. "⚡ BOX DE TALLER ACTIVO • CITA RÁPIDA", "✨ CITAS ABIERTAS • AGENDA ONLINE").
5. 'hero_badge_pill': Frase corta para la píldora superior del Hero adaptada exactamente a la especialidad u origen del negocio (ej. "🇨🇴 SABOR AUTÉNTICO COLOMBIANO • HECHO CON AMOR", "🥖 MASA MADRE & FERMENTACIÓN LENTA").
6. 'hero_stat_number': Cifra de impacto (ej. "+10.000", "+1.200", "100%").
7. 'hero_stat_label': Etiqueta de la cifra adaptada al servicio del negocio (ej. "arepas & especialidades servidas", "sonrisas transformadas", "motos puestas a punto").
8. 'hero_stat_icon': Nombre de icono de Google Material Symbols (ej. "restaurant", "local_cafe", "verified", "star", "health_and_safety").
9. 'hero_float_tag': Etiqueta pequeña flotante (ej. "Especialidad Criolla", "Tratamiento Estrella", "Garantía Oficial").
10. 'hero_float_title': Título del elemento flotante (ej. "Arepas con Queso & Empanadas", "Diagnóstico 3D Digital").
11. 'hero_status_pill': Píldora de estado (ej. "Cocina abierta hoy", "Citas disponibles hoy").
12. 'prompt_foto_hero': Prompt fotográfico en inglés hiper-realista, descriptivo y apetitoso para la imagen principal del hero, adaptado exactamente al tipo de negocio y su propuesta cultural/gastronómica o técnica.
13. 'prompt_foto_detalle': Prompt fotográfico en inglés para la foto de detalle secundario.
14. 'titular': Un título potente y persuasivo para el Hero (máx 8 palabras).
15. 'subtitulo': Una frase que explique el valor diferencial y anime a contactar (máx 20 palabras).
16. 'servicios': Lista de 3 servicios clave detectados ('nombre', 'descripcion', 'precio_o_duracion'). Si se aportó información de su web actual, utiliza prioritariamente sus servicios reales.
17. 'sobre_nosotros': Párrafo cercano y profesional resumiendo su propuesta de valor (máx 40 palabras).
18. 'categoria_clean': Nombre corto y limpio de la categoría.

Responde ÚNICAMENTE con el objeto JSON válido:
"""
        texto, modelo_usado = generar_con_gemini_cascade(prompt, cliente=cliente_gemini, formato_json=True)
        if texto:
            match = re.search(r"\{.*\}", texto, flags=re.DOTALL)
            raw_json = match.group(0) if match else re.sub(r"^```(json)?", "", texto, flags=re.MULTILINE).strip("` \n")
            data = json.loads(raw_json)
            if "titular" in data and "servicios" in data and isinstance(data["servicios"], list) and len(data["servicios"]) > 0:
                print(f"[Gemini Web Structuring] Contenido y diseño UX/UI generados con modelo {modelo_usado} (Subnicho: {data.get('subnicho_cultural', 'general')})")
                if es_dental:
                    dental_fb = _generar_datos_dentales_fallback(nombre, ciudad, ig_bio, web_info)
                    for k, v in dental_fb.items():
                        if not data.get(k):
                            data[k] = v
                    # Completar hasta 9 servicios si Gemini devolvió menos
                    if len(data["servicios"]) < 9:
                        base_srv = generar_servicios_inteligentes_categoria(categoria, nombre, ciudad, ig_bio, [])
                        existing_names = {s.get("nombre", "").lower() for s in data["servicios"]}
                        for s_fb in base_srv:
                            if len(data["servicios"]) >= 9:
                                break
                            if s_fb["nombre"].lower() not in existing_names:
                                data["servicios"].append(s_fb)
                    # Asignar imágenes de stock editorial europeo a tratamientos, pilares, testimonios y equipo
                    for i, s in enumerate(data["servicios"][:9]):
                        s["imagen"] = DENTAL_EDITORIAL_STOCK["treatments"][i % len(DENTAL_EDITORIAL_STOCK["treatments"])]
                    for i, item in enumerate(data.get("por_que_nosotros", [])[:4]):
                        item["imagen"] = DENTAL_EDITORIAL_STOCK["why_us"][i % len(DENTAL_EDITORIAL_STOCK["why_us"])]
                    for i, item in enumerate(data.get("testimonios", [])[:5]):
                        item["avatar"] = DENTAL_EDITORIAL_STOCK["avatars"][i % len(DENTAL_EDITORIAL_STOCK["avatars"])]
                    for i, item in enumerate(data.get("equipo", [])[:5]):
                        item["imagen"] = DENTAL_EDITORIAL_STOCK["team"][i % len(DENTAL_EDITORIAL_STOCK["team"])]
                    data["hero_image_url"] = DENTAL_EDITORIAL_STOCK["hero"]
                    data["about_image_url"] = DENTAL_EDITORIAL_STOCK["about"]
                    data["cta_image_url"] = DENTAL_EDITORIAL_STOCK["cta"]
                    data["testimonial_photos"] = list(DENTAL_EDITORIAL_STOCK["testimonial_photos"])
                else:
                    for i, s in enumerate(data.get("servicios", [])):
                        if i < len(ig_posts):
                            s["imagen"] = ig_posts[i].get("image_url")
                data["categoria_clean"] = data.get("categoria_clean") or categoria_clean
                return data
    except Exception as e:
        print(f"[Gemini Web Structuring Warning] {e}. Usando catálogo inteligente por categoría.")

    # Motor inteligente local por nicho
    servicios_base = generar_servicios_inteligentes_categoria(categoria, nombre, ciudad, ig_bio, ig_posts)

    cat_low = (categoria + " " + nombre).lower()
    default_theme = "light" if any(k in cat_low for k in ["dental", "dentist", "clinic", "salud", "fisioterap", "uña", "belleza", "spa", "cafe", "panader", "peluquer"]) else "dark"

    subtitulo = ig_bio.strip() if ig_bio else f"Calidad, profesionalidad y trato cercano en {ciudad}. Descubre nuestros servicios y reserva tu cita en segundos."
    sobre_nosotros = ig_bio or f"En {nombre} nos dedicamos con pasión a ofrecer la mejor experiencia a nuestros clientes en {ciudad}. Cuidamos cada detalle para garantizar los mejores resultados."

    if web_info:
        if web_info.get("meta_descripcion"):
            subtitulo = web_info["meta_descripcion"]
        elif web_info.get("parrafos"):
            subtitulo = web_info["parrafos"][0]
        
        # Párrafos de historia / sobre nosotros auténticos
        if web_info.get("parrafos"):
            valid_p = [p for p in web_info["parrafos"] if len(p) > 35]
            if valid_p:
                sobre_nosotros = " ".join(valid_p[:2])
                
        # Servicios reales detectados de la web existente
        serv_reales = web_info.get("servicios_detectados", []) or web_info.get("encabezados", [])
        if serv_reales:
            for idx, serv_txt in enumerate(serv_reales[:3]):
                if idx < len(servicios_base):
                    m_price = re.search(r'(\d+[\d\.,]*\s*(?:€|euros?))', serv_txt, re.I)
                    clean_name = re.sub(r'[\d\.,]+\s*(?:€|euros?)', '', serv_txt).strip(" :-|•\t\n")
                    if clean_name and len(clean_name) > 3:
                        servicios_base[idx]["nombre"] = clean_name.title()
                    if m_price:
                        servicios_base[idx]["precio_o_duracion"] = m_price.group(1).strip()

    subtitulo = re.sub(r'\n{3,}', '\n\n', subtitulo)

    badge_status = f"• {categoria_clean.upper()} EN {ciudad.upper()}"

    if any(k in cat_low for k in ["tattoo", "tatuaj", "piercing", "ink", "body art"]):
        titular = f"{nombre} • Arte & Tatuajes de Autor"
    elif any(k in cat_low for k in ["panader", "forn", "bakery", "pasteler", "obrador"]):
        titular = f"{nombre} • Obrador Artesanal de Masa Madre"
    elif any(k in cat_low for k in ["peluquer", "hair", "salon", "estilist"]):
        titular = f"{nombre} • Alta Peluquería & Estética"
    else:
        titular = f"{nombre} en {ciudad}"

    res_fallback = {
        "tema_predeterminado": default_theme,
        "badge_status": badge_status,
        "titular": titular,
        "subtitulo": subtitulo,
        "servicios": servicios_base,
        "sobre_nosotros": sobre_nosotros,
        "categoria_clean": categoria_clean
    }
    if es_dental:
        dental_fb = _generar_datos_dentales_fallback(nombre, ciudad, ig_bio, web_info)
        res_fallback.update(dental_fb)
        res_fallback["titular"] = f"{dental_fb['titular_normal']} {dental_fb['titular_cursiva']}"
        res_fallback["hero_image_url"] = DENTAL_EDITORIAL_STOCK["hero"]
        for i, s in enumerate(res_fallback["servicios"][:9]):
            s["imagen"] = DENTAL_EDITORIAL_STOCK["treatments"][i % len(DENTAL_EDITORIAL_STOCK["treatments"])]
    return res_fallback

def generar_web_comercio(
    lead: Dict[str, Any],
    cliente_gemini=None,
    plantilla_seleccionada: str = None,
    contenido_enriquecido: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Ejecuta el pipeline completo de generación de Web Demo:
    1. Si se aporta contenido_enriquecido (desde Muse/agente), enriquece los datos base del lead.
    2. Si tiene web oficial propia, extrae contenidos y fotos de su sitio web actual.
    3. Extrae fotos, bio y datos de Instagram (Apify / Curated).
    4. Estructura el contenido persuasivo y decisiones UX/UI con Gemini (priorizando contenido_enriquecido si viene).
    5. Sintetiza el Design System estilo Stitch con tokens cromáticos y tipográficos (respetando plantilla elegida).
    6. Compila el index.html y lo prepara para despliegue en Cloudflare Pages.
    """
    lead = dict(lead or {})
    enr = dict(contenido_enriquecido or {}) if isinstance(contenido_enriquecido, dict) else {}

    # Aplicar overrides de ficha de negocio enviados por el agente (IG, Maps, web antigua, etc.)
    for k_lead in (
        "nombre", "categoria", "ciudad", "direccion", "codigo_postal",
        "telefono", "email", "horario", "rating", "reviews_count",
        "instagram_url", "instagram_handle", "web_detectada", "google_maps_url"
    ):
        val = enr.get(k_lead)
        if val not in (None, "", []):
            lead[k_lead] = val
            if k_lead == "web_detectada":
                lead["tiene_web"] = True

    nombre = lead.get("nombre", "Comercio Local")
    categoria = lead.get("categoria", "Comercio")
    ciudad = lead.get("ciudad", "España")
    handle = lead.get("instagram_handle") or lead.get("instagram_url", "")
    if not handle and lead.get("enlaces_internet"):
        for enl in lead["enlaces_internet"]:
            if enl.get("tipo") == "instagram" and enl.get("url"):
                handle = enl["url"]
                lead["instagram_url"] = enl["url"]
                break
    telefono = lead.get("telefono", "")

    # 1. Si el comercio tiene página web oficial detectada o en enlaces de internet, extraer su contenido real para el rediseño
    web_existente = lead.get("web_detectada", "") or lead.get("website", "") or lead.get("contact:website", "")
    if web_existente and any(ign in web_existente.lower() for ign in DIRECTORY_DOMAINS):
        web_existente = ""

    if not web_existente and lead.get("enlaces_internet"):
        for enl in lead["enlaces_internet"]:
            if enl.get("tipo") in ["web", "oficial"] and enl.get("url"):
                url_enl = enl["url"].lower()
                if not any(ign in url_enl for ign in DIRECTORY_DOMAINS):
                    web_existente = enl["url"]
                    lead["web_detectada"] = web_existente
                    lead["tiene_web"] = True
                    break

    # Determinar fast-path desde el inicio para evitar scrapeos lentos (Apify/subpáginas/Gemini) cuando el agente ya aporta datos
    use_fast_path = bool(enr.get("skip_gemini")) or (
        bool(enr)
        and (
            (isinstance(enr.get("servicios"), list) and len(enr["servicios"]) > 0)
            or bool(enr.get("about_texto") or enr.get("equipo") or enr.get("subtitulo"))
        )
    )

    web_info = {}
    if web_existente and not use_fast_path:
        web_info = extraer_contenido_web_existente(web_existente)
        if not telefono and web_info.get("telefonos"):
            telefono = web_info["telefonos"][0]
            lead["telefono"] = telefono
        if not lead.get("email") and web_info.get("emails"):
            lead["email"] = web_info["emails"][0]

    # 2. Extraer datos del perfil de Instagram (saltar Apify en fast-path cuando Muse ya aporta contenido enriquecido)
    if use_fast_path:
        clean_h = handle.lstrip("@").strip("/").split("/")[-1] if handle else ""
        ig_data = {
            "username": clean_h,
            "biografia": enr.get("about_texto") or enr.get("subtitulo") or "",
            "avatar_url": enr.get("logo_url") or "",
            "avatar": enr.get("logo_url") or "",
            "posts": [],
            "fuente": "agent_enriched",
            "exito_real": True,
        }
    else:
        ig_data = obtener_datos_completos_instagram(handle, nombre, categoria, ciudad)

    # Si no se encontró web en lead pero el perfil de Instagram tiene una web propia
    if (not use_fast_path) and (not web_existente or any(ign in web_existente.lower() for ign in DIRECTORY_DOMAINS)):
        ig_web = ig_data.get("sitio_web") or ig_data.get("external_url")
        if ig_web and ig_web.startswith("http") and not any(ign in ig_web.lower() for ign in DIRECTORY_DOMAINS):
            web_existente = ig_web
            lead["web_detectada"] = web_existente
            lead["tiene_web"] = True
            web_info = extraer_contenido_web_existente(web_existente)
            if not telefono and web_info.get("telefonos"):
                telefono = web_info["telefonos"][0]
                lead["telefono"] = telefono
            if not lead.get("email") and web_info.get("emails"):
                lead["email"] = web_info["emails"][0]

    # Incorporar y priorizar imágenes de su web existente
    if web_info.get("imagenes"):
        real_web_posts = [{"image_url": u, "caption": web_info.get("titulo", f"{nombre} - Servicio Oficial")} for u in web_info["imagenes"]]
        ig_data["posts"] = real_web_posts + [p for p in ig_data.get("posts", []) if p.get("image_url") not in web_info["imagenes"]]
        if not ig_data.get("avatar_url") and len(web_info["imagenes"]) > 0:
            ig_data["avatar_url"] = web_info["imagenes"][0]
            ig_data["avatar"] = web_info["imagenes"][0]

    # 3. Estructurar contenidos, copy persuasivo y decisiones de diseño con Gemini (o fast-path si Muse ya envió contenido estructurado)
    web_content = estructurar_contenido_con_gemini(
        nombre=nombre,
        categoria=categoria,
        ciudad=ciudad,
        ig_bio=ig_data.get("biografia", ""),
        ig_posts=ig_data.get("posts", []),
        cliente_gemini=cliente_gemini,
        web_info=web_info,
        lead=lead,
        plantilla_seleccionada=plantilla_seleccionada,
        skip_gemini=use_fast_path
    )

    # Propagar logo / horarios / redes detectados de la web antigua si existen
    if web_info.get("logo_url") and not web_content.get("logo_url"):
        web_content["logo_url"] = web_info["logo_url"]
    if web_info.get("horarios_detectados") and not web_content.get("horarios_lista"):
        web_content["horarios_lista"] = web_info["horarios_detectados"][:4]
    if web_info.get("redes_sociales") and not web_content.get("redes_sociales"):
        web_content["redes_sociales"] = dict(web_info["redes_sociales"])

    es_dental_ctx = _es_clinica_dental(categoria, nombre, web_content.get("subnicho_cultural", ""), plantilla_seleccionada or "")

    # 3.0 Inyectar contenido enriquecido enviado explícitamente por el agente (Muse)
    if enr:
        for k_txt in (
            "titular", "titular_ca", "titular_es", "titular_normal", "titular_cursiva",
            "subtitulo", "subtitulo_ca", "subtitulo_es",
            "about_titular_antes", "about_titular_cursiva", "about_titular_despues",
            "about_texto", "sobre_nosotros", "sobre_nosotros_ca", "sobre_nosotros_es",
            "cta_titular", "cta_subtitulo",
            "tagline_footer", "categoria_clean", "categoria_clean_ca", "categoria_clean_es",
            "badge_status", "registro_sanitario", "financiacion"
        ):
            if enr.get(k_txt):
                web_content[k_txt] = enr[k_txt]

        # Imágenes explícitas de Muse (pasarán por el filtro de calidad Pillow en el paso 4)
        for k_img in ("logo_url", "hero_image_url", "about_image_url", "cta_image_url"):
            if isinstance(enr.get(k_img), str) and enr[k_img].strip().startswith("http"):
                web_content[k_img] = enr[k_img].strip()

        if isinstance(enr.get("testimonial_photos"), list) and len(enr["testimonial_photos"]) > 0:
            tp_clean = [u.strip() for u in enr["testimonial_photos"] if isinstance(u, str) and u.strip().startswith("http")]
            if tp_clean:
                web_content["testimonial_photos"] = tp_clean[:2]

        if isinstance(enr.get("horarios_lista"), list) and len(enr["horarios_lista"]) > 0:
            web_content["horarios_lista"] = [str(h).strip() for h in enr["horarios_lista"] if str(h).strip()][:6]

        if isinstance(enr.get("mutuas"), list) and len(enr["mutuas"]) > 0:
            web_content["mutuas"] = [str(m).strip() for m in enr["mutuas"] if str(m).strip()][:12]

        if isinstance(enr.get("redes_sociales"), dict) and enr["redes_sociales"]:
            merged_rs = dict(web_content.get("redes_sociales") or {})
            for rk, rv in enr["redes_sociales"].items():
                if isinstance(rv, str) and rv.strip().startswith("http"):
                    merged_rs[rk.lower()] = rv.strip()
            web_content["redes_sociales"] = merged_rs

        if isinstance(enr.get("galeria"), list) and len(enr["galeria"]) > 0:
            gal_in = []
            _is_ca_enr = str(enr.get("idioma") or "").strip().lower().startswith("ca")
            _gal_fb_prefix = "Instal·lacions de " if _is_ca_enr else "Instalaciones de "
            for g_item in enr["galeria"][:8]:
                if isinstance(g_item, str) and g_item.strip().startswith("http"):
                    gal_in.append({"url": g_item.strip(), "caption": f"{_gal_fb_prefix}{nombre}"})
                elif isinstance(g_item, dict):
                    g_url = (g_item.get("url") or g_item.get("imagen") or g_item.get("image_url") or "").strip()
                    if g_url.startswith("http"):
                        gal_entry = {
                            "url": g_url,
                            "caption": (g_item.get("caption") or g_item.get("titulo") or f"{_gal_fb_prefix}{nombre}").strip(),
                        }
                        if g_item.get("caption_ca"):
                            gal_entry["caption_ca"] = str(g_item["caption_ca"]).strip()
                        if g_item.get("caption_es"):
                            gal_entry["caption_es"] = str(g_item["caption_es"]).strip()
                        gal_in.append(gal_entry)
            if gal_in:
                web_content["galeria"] = gal_in

        if isinstance(enr.get("servicios"), list) and len(enr["servicios"]) > 0:
            srv_in = []
            for idx, item in enumerate(enr["servicios"]):
                if isinstance(item, str):
                    item = {"nombre": item, "descripcion": ""}
                elif isinstance(item, dict):
                    item = dict(item)
                else:
                    continue
                if not item.get("imagen") and es_dental_ctx:
                    item["imagen"] = DENTAL_EDITORIAL_STOCK["treatments"][idx % len(DENTAL_EDITORIAL_STOCK["treatments"])]
                elif not item.get("imagen") and web_content.get("galeria") and idx < len(web_content["galeria"]):
                    item["imagen"] = web_content["galeria"][idx].get("url", "")
                elif not item.get("imagen") and idx < len(ig_data.get("posts", [])):
                    item["imagen"] = ig_data["posts"][idx].get("image_url", "")
                srv_in.append(item)
            if srv_in:
                web_content["servicios"] = srv_in

        if isinstance(enr.get("equipo"), list) and len(enr["equipo"]) > 0:
            eq_in = []
            for idx, item in enumerate(enr["equipo"]):
                if not isinstance(item, dict):
                    continue
                foto_real = (
                    item.get("foto")
                    or item.get("imagen")
                    or item.get("image_url")
                    or item.get("photo_url")
                    or ""
                ).strip()
                bio_real = (item.get("descripcion") or item.get("bio") or "").strip()
                titulo_real = (item.get("titulo") or item.get("prefijo") or "").strip()
                esps_raw = item.get("especialidades")
                if isinstance(esps_raw, list):
                    esps_clean = [str(e).strip() for e in esps_raw if str(e).strip()]
                elif isinstance(esps_raw, str) and esps_raw.strip():
                    esps_clean = [e.strip() for e in esps_raw.split(",") if e.strip()]
                else:
                    esps_clean = []
                doc = {
                    "prefijo": titulo_real,
                    "titulo": titulo_real,
                    "nombre": (item.get("nombre") or "").strip(),
                    "cargo": (item.get("cargo") or "").strip(),
                    "especialidades": esps_clean,
                    "bio": bio_real,
                    "descripcion": bio_real,
                    "imagen": foto_real,
                    "es_real": True,
                }
                if doc["nombre"]:
                    eq_in.append(doc)
            web_content["equipo"] = eq_in
        else:
            # Si Muse envió contenido_enriquecido sin equipo (o equipo=[]), omitir sección en lugar de inventar
            web_content["equipo"] = []

        if isinstance(enr.get("testimonios"), list) and len(enr["testimonios"]) > 0:
            tst_in = []
            for idx, item in enumerate(enr["testimonios"]):
                if not isinstance(item, dict):
                    continue
                t_item = dict(item)
                if not t_item.get("avatar") and es_dental_ctx:
                    t_item["avatar"] = DENTAL_EDITORIAL_STOCK["avatars"][idx % len(DENTAL_EDITORIAL_STOCK["avatars"])]
                tst_in.append(t_item)
            web_content["testimonios"] = tst_in
        else:
            # Si Muse envió contenido_enriquecido sin testimonios (o testimonios=[]), omitir sección en lugar de inventar
            web_content["testimonios"] = []

        if not enr.get("horario") and not (isinstance(enr.get("horarios_lista"), list) and len(enr["horarios_lista"]) > 0):
            lead["horario"] = ""
            web_content["horarios_lista"] = []

        if isinstance(enr.get("por_que_nosotros"), list) and len(enr["por_que_nosotros"]) > 0:
            why_in = []
            for idx, item in enumerate(enr["por_que_nosotros"]):
                if not isinstance(item, dict):
                    continue
                w_item = dict(item)
                if not w_item.get("numero"):
                    w_item["numero"] = f"(0{idx + 1})"
                if not w_item.get("imagen") and es_dental_ctx:
                    w_item["imagen"] = DENTAL_EDITORIAL_STOCK["why_us"][idx % len(DENTAL_EDITORIAL_STOCK["why_us"])]
                why_in.append(w_item)
            if why_in:
                web_content["por_que_nosotros"] = why_in

    if plantilla_seleccionada:
        web_content["arquetipo_diseno"] = plantilla_seleccionada

    # 3. Sintetizar tokens de diseño (Google Stitch) aplicando las decisiones del Agente Diseñador o la plantilla forzada
    design_tokens = sintetizar_design_system(
        categoria=categoria, 
        nombre_negocio=nombre, 
        sugerencia_gemini=web_content,
        arquetipo_forzado=plantilla_seleccionada
    )

    # Si la web original tiene un color de marca corporativo detectado, priorizarlo en los tokens
    if web_info.get("color_marca"):
        design_tokens["color_seed"] = web_info["color_marca"]
        design_tokens["primary_container"] = web_info["color_marca"]

    # 3.1 Detección semántica de subnicho cultural / gastronómico y sincronización fotográfica
    subnicho = web_content.get("subnicho_cultural", "")
    clean_handle = ig_data.get("username") or handle.lstrip("@").strip("/").split("/")[-1]

    # Si ig_data es un fallback curado o no tiene posts reales de Instagram,
    # re-sincronizar el catálogo temático con el subnicho cultural y gastronómico exacto detectado por Gemini
    if ig_data.get("fuente") == "curated_fallback" or not ig_data.get("exito_real") or not ig_data.get("posts"):
        mock_adaptado = generar_datos_instagram_mock(nombre, categoria, ciudad, clean_handle, subnicho=subnicho)
        ig_data["posts"] = mock_adaptado.get("posts", [])
        if not ig_data.get("avatar_url") or not ig_data.get("exito_real"):
            ig_data["avatar_url"] = mock_adaptado.get("avatar_url")
            ig_data["avatar"] = mock_adaptado.get("avatar_url")
        if not ig_data.get("biografia") or not ig_data.get("exito_real"):
            ig_data["biografia"] = mock_adaptado.get("biografia")
        # Asignar imágenes adaptadas a los servicios si venían vacías
        for i, s in enumerate(web_content.get("servicios", [])):
            if not s.get("imagen") and i < len(ig_data["posts"]):
                s["imagen"] = ig_data["posts"][i].get("image_url")

    # Asignar fotos Hero y Detalle contextuales basadas en el subnicho o publicaciones
    if not web_content.get("hero_image_url"):
        if ig_data.get("posts") and len(ig_data["posts"]) > 0:
            web_content["hero_image_url"] = ig_data["posts"][0].get("image_url", "")
    if not web_content.get("detalle_image_url"):
        if ig_data.get("posts") and len(ig_data["posts"]) > 1:
            web_content["detalle_image_url"] = ig_data["posts"][1].get("image_url", "")
        else:
            web_content["detalle_image_url"] = ig_data.get("avatar_url", "")

    # 4. Descargar y optimizar todas las imágenes a WebP local (evita CORS/CORP y HTMLs de 5-11 MB)
    slug = slugify(f"{nombre}-{ciudad}")
    demo_dir = BASE_DIR / "demos" / slug
    images_dir = demo_dir / "images"

    urls_a_descargar = []
    url_rules: Dict[str, Dict[str, Any]] = {}

    def _queue_img(u: Optional[str], min_width: int = 0, require_landscape: bool = False, max_width: int = 1200, prefix: str = "media", crop_portrait: bool = False):
        if not u or not isinstance(u, str):
            return
        urls_a_descargar.append(u)
        if u not in url_rules:
            url_rules[u] = {
                "min_width": min_width,
                "require_landscape": require_landscape,
                "max_width": max_width,
                "prefix": prefix,
                "crop_portrait": crop_portrait,
            }

    # Portada y CTA exigen alta resolución horizontal (>=1000px) en clínicas dentales
    _queue_img(web_content.get("hero_image_url"), min_width=1000 if es_dental_ctx else 0, require_landscape=es_dental_ctx, max_width=1400, prefix="hero")
    _queue_img(web_content.get("cta_image_url"), min_width=1000 if es_dental_ctx else 0, require_landscape=es_dental_ctx, max_width=1400, prefix="cta")
    _queue_img(web_content.get("about_image_url"), min_width=360 if es_dental_ctx else 0, max_width=1000, prefix="about")
    _queue_img(web_content.get("logo_url"), min_width=100, max_width=480, prefix="logo")
    _queue_img(web_content.get("detalle_image_url"), max_width=1000)

    for tp in web_content.get("testimonial_photos", []):
        _queue_img(tp, min_width=360 if es_dental_ctx else 0, max_width=1000, prefix="test")
    for g_item in web_content.get("galeria", []):
        _queue_img(g_item.get("url"), min_width=360, max_width=1100, prefix="gal")
    for w_item in web_content.get("por_que_nosotros", []):
        _queue_img(w_item.get("imagen"), min_width=360 if es_dental_ctx else 0, max_width=1000, prefix="why")
    for t_item in web_content.get("testimonios", []):
        _queue_img(t_item.get("avatar"), min_width=100, max_width=300, prefix="av")
    for eq_item in web_content.get("equipo", []):
        _queue_img(eq_item.get("imagen"), min_width=120 if eq_item.get("es_real") else (320 if es_dental_ctx else 0), max_width=640, prefix="team", crop_portrait=True)
    _queue_img(ig_data.get("avatar_url"), max_width=512, prefix="avatar")
    _queue_img(ig_data.get("avatar"), max_width=512, prefix="avatar")
    for p in ig_data.get("posts", []):
        _queue_img(p.get("image_url"), max_width=1000, prefix="post")
    for s in web_content.get("servicios", []):
        _queue_img(s.get("imagen"), min_width=320 if es_dental_ctx else 0, max_width=800, prefix="srv")

    # Descarga y conversión concurrente a WebP aplicando reglas de calidad Pillow por slot
    webp_map = optimizar_imagenes_en_paralelo(urls_a_descargar, images_dir, max_width=1200, url_rules=url_rules)

    def _is_local_img(val: str) -> bool:
        return bool(val and val.startswith("images/") and (demo_dir / val).exists())

    for k_single in ("hero_image_url", "detalle_image_url", "about_image_url", "cta_image_url", "logo_url"):
        if web_content.get(k_single) in webp_map:
            web_content[k_single] = webp_map[web_content[k_single]]
        elif k_single == "logo_url" and web_content.get("logo_url") and not _is_local_img(web_content["logo_url"]):
            web_content["logo_url"] = ""

    if web_content.get("testimonial_photos"):
        web_content["testimonial_photos"] = [
            webp_map.get(tp, "") for tp in web_content["testimonial_photos"]
        ]
    if web_content.get("galeria"):
        gal_ok = []
        for g_item in web_content["galeria"]:
            rel_g = webp_map.get(g_item.get("url", ""), "")
            if _is_local_img(rel_g):
                gal_ok.append({"url": rel_g, "caption": g_item.get("caption", "")})
        web_content["galeria"] = gal_ok

    for w_item in web_content.get("por_que_nosotros", []):
        if w_item.get("imagen") in webp_map:
            w_item["imagen"] = webp_map[w_item["imagen"]]
    for t_item in web_content.get("testimonios", []):
        if t_item.get("avatar") in webp_map:
            t_item["avatar"] = webp_map[t_item["avatar"]]
    for eq_item in web_content.get("equipo", []):
        if eq_item.get("imagen") in webp_map:
            eq_item["imagen"] = webp_map[eq_item["imagen"]]

    if ig_data.get("avatar_url") in webp_map:
        ig_data["avatar_url"] = webp_map[ig_data["avatar_url"]]
    if ig_data.get("avatar") in webp_map:
        ig_data["avatar"] = webp_map[ig_data["avatar"]]
    if not ig_data.get("avatar_url") and ig_data.get("avatar"):
        ig_data["avatar_url"] = ig_data["avatar"]
    elif not ig_data.get("avatar") and ig_data.get("avatar_url"):
        ig_data["avatar"] = ig_data["avatar_url"]

    for p in ig_data.get("posts", []):
        if p.get("image_url") in webp_map:
            p["image_url"] = webp_map[p["image_url"]]

    for s in web_content.get("servicios", []):
        if s.get("imagen") in webp_map:
            s["imagen"] = webp_map[s["imagen"]]

    # 4.1 Garantía absoluta contra imágenes rotas o en blanco:
    # Si alguna imagen falló al descargarse, usar catálogo temático curado y optimizarlo a WebP.
    mock_dataset = None

    def obtener_mock():
        nonlocal mock_dataset
        if mock_dataset is None:
            mock_dataset = generar_datos_instagram_mock(nombre, categoria, ciudad, clean_handle, subnicho=subnicho)
        return mock_dataset

    # Validar avatar
    avatar_val = ig_data.get("avatar_url") or ig_data.get("avatar") or ""
    if not _is_local_img(avatar_val):
        fallback_avatar = obtener_mock().get("avatar_url")
        if fallback_avatar:
            rel_av = descargar_y_optimizar_webp(fallback_avatar, images_dir, prefix="avatar", max_width=512, timeout=10)
            if rel_av:
                ig_data["avatar_url"] = rel_av
                ig_data["avatar"] = rel_av

    # Validar posts
    posts_validos = []
    for i, p in enumerate(ig_data.get("posts", [])):
        img = p.get("image_url", "")
        if not _is_local_img(img):
            mock_posts = obtener_mock().get("posts", [])
            if mock_posts:
                fallback_post = mock_posts[i % len(mock_posts)]
                fallback_img = fallback_post.get("image_url", "")
                rel_post = descargar_y_optimizar_webp(fallback_img, images_dir, prefix="post", max_width=1000, timeout=10)
                if rel_post:
                    p["image_url"] = rel_post
                if not p.get("caption"):
                    p["caption"] = fallback_post.get("caption", "")
        posts_validos.append(p)

    # Si hay menos de 6 publicaciones, rellenar con el catálogo temático curado
    if len(posts_validos) < 6:
        mock_posts = obtener_mock().get("posts", [])
        for i in range(len(posts_validos), min(8, len(mock_posts))):
            extra_post = dict(mock_posts[i])
            rel_extra = descargar_y_optimizar_webp(extra_post["image_url"], images_dir, prefix="post", max_width=1000, timeout=10)
            if rel_extra:
                extra_post["image_url"] = rel_extra
            posts_validos.append(extra_post)

    ig_data["posts"] = posts_validos

    # Garantía de calidad editorial en clínicas dentales:
    # Si alguna foto real de la web antigua falló o no superó el filtro de resolución Pillow, usar stock europeo-español en WebP local.
    if es_dental_ctx:
        if not _is_local_img(web_content.get("hero_image_url", "")):
            rel = descargar_y_optimizar_webp(DENTAL_EDITORIAL_STOCK["hero"], images_dir, prefix="hero", max_width=1400, timeout=10)
            if rel:
                web_content["hero_image_url"] = rel
        if not _is_local_img(web_content.get("about_image_url", "")):
            rel = descargar_y_optimizar_webp(DENTAL_EDITORIAL_STOCK["about"], images_dir, prefix="about", max_width=1000, timeout=10)
            if rel:
                web_content["about_image_url"] = rel
        if not _is_local_img(web_content.get("cta_image_url", "")):
            rel = descargar_y_optimizar_webp(DENTAL_EDITORIAL_STOCK["cta"], images_dir, prefix="cta", max_width=1400, timeout=10)
            if rel:
                web_content["cta_image_url"] = rel
        for idx, eq_item in enumerate(web_content.get("equipo", [])):
            if not _is_local_img(eq_item.get("imagen", "")):
                if eq_item.get("es_real"):
                    # NUNCA sustituir a un profesional real por una cara de stock: la plantilla renderizará sus iniciales
                    eq_item["imagen"] = ""
                else:
                    fb_u = DENTAL_EDITORIAL_STOCK["team"][idx % len(DENTAL_EDITORIAL_STOCK["team"])]
                    rel = descargar_y_optimizar_webp(fb_u, images_dir, prefix="team", max_width=900, timeout=6)
                    if rel:
                        eq_item["imagen"] = rel
        for idx, w_item in enumerate(web_content.get("por_que_nosotros", [])):
            if not _is_local_img(w_item.get("imagen", "")):
                fb_u = DENTAL_EDITORIAL_STOCK["why_us"][idx % len(DENTAL_EDITORIAL_STOCK["why_us"])]
                rel = descargar_y_optimizar_webp(fb_u, images_dir, prefix="why", max_width=1000, timeout=10)
                if rel:
                    w_item["imagen"] = rel
        for idx, t_item in enumerate(web_content.get("testimonios", [])):
            if not _is_local_img(t_item.get("avatar", "")):
                fb_u = DENTAL_EDITORIAL_STOCK["avatars"][idx % len(DENTAL_EDITORIAL_STOCK["avatars"])]
                rel = descargar_y_optimizar_webp(fb_u, images_dir, prefix="av", max_width=300, timeout=10)
                if rel:
                    t_item["avatar"] = rel
        tp_list = list(web_content.get("testimonial_photos") or [])
        while len(tp_list) < 2:
            tp_list.append("")
        for idx in range(2):
            if not _is_local_img(tp_list[idx]):
                fb_u = DENTAL_EDITORIAL_STOCK["testimonial_photos"][idx % len(DENTAL_EDITORIAL_STOCK["testimonial_photos"])]
                rel = descargar_y_optimizar_webp(fb_u, images_dir, prefix="test", max_width=1000, timeout=10)
                if rel:
                    tp_list[idx] = rel
        web_content["testimonial_photos"] = tp_list

    # Validar hero / detalle con los posts locales disponibles si quedaron sin optimizar
    if not _is_local_img(web_content.get("hero_image_url", "")) and posts_validos:
        web_content["hero_image_url"] = posts_validos[0].get("image_url", "")
    if not _is_local_img(web_content.get("detalle_image_url", "")) and len(posts_validos) > 1:
        web_content["detalle_image_url"] = posts_validos[1].get("image_url", "")

    # Validar servicios
    for i, s in enumerate(web_content.get("servicios", [])):
        if not _is_local_img(s.get("imagen", "")):
            mock_posts = obtener_mock().get("posts", [])
            if mock_posts:
                fallback_img = mock_posts[i % len(mock_posts)].get("image_url", "")
                rel_srv = descargar_y_optimizar_webp(fallback_img, images_dir, prefix="srv", max_width=800, timeout=10)
                if rel_srv:
                    s["imagen"] = rel_srv

    # 5. Generar enlaces de acción rápida (Teléfono / WhatsApp / Instagram Direct)
    clean_phone = re.sub(r"[^\d+]", "", telefono or "")
    if not clean_phone and ig_data.get("biografia"):
        # Buscar número español en la biografía de Instagram si OSM no tenía teléfono
        match_tel = re.search(r'(?:\+?34\s?)?([6-9]\d{8})', ig_data.get("biografia", ""))
        if match_tel:
            clean_phone = "34" + match_tel.group(1)
            telefono = f"+34 {match_tel.group(1)}"

    whatsapp_url = ""
    clean_handle = ig_data.get("username") or handle.lstrip("@").strip("/").split("/")[-1]
    instagram_url = lead.get("instagram_url") or (f"https://www.instagram.com/{clean_handle}/" if clean_handle else "")

    if clean_phone:
        num_wa = clean_phone.lstrip("+")
        if not num_wa.startswith("34") and len(num_wa) == 9:
            num_wa = "34" + num_wa
        msg_prefilled = f"¡Hola equipo de {nombre}! Os contacto desde vuestra web para pedir información o cita."
        whatsapp_url = f"https://api.whatsapp.com/send?phone={num_wa}&text={urllib.parse.quote(msg_prefilled)}"
    elif clean_handle:
        whatsapp_url = f"https://ig.me/m/{clean_handle}"
    else:
        whatsapp_url = "#contacto"

    categoria_clean = web_content.get("categoria_clean") or limpiar_categoria(categoria)
    public_base_url = os.getenv("CLOUDFLARE_PAGES_BASE_URL", "https://instaleads-demos.pages.dev").rstrip("/")
    demo_public_url = f"{public_base_url}/{slug}/"
    og_rel = web_content.get("hero_image_url") or ig_data.get("avatar_url") or ""
    og_image_url = f"{demo_public_url}{og_rel}" if og_rel and not og_rel.startswith("http") else og_rel

    tracking_url = (os.getenv("TRACKING_WORKER_URL", "").strip() or f"{public_base_url}/_api").rstrip("/")
    prop_wa_raw = os.getenv("PROPOSAL_WHATSAPP_PHONE", "").strip()
    prop_wa_digits = re.sub(r"[^\d]", "", prop_wa_raw)
    if prop_wa_digits and "tu_" not in prop_wa_raw:
        if len(prop_wa_digits) == 9 and prop_wa_digits[0] in ("6", "7", "8", "9"):
            prop_wa_digits = "34" + prop_wa_digits
        cta_msg = f"¡Hola Daniel! He visto la propuesta web interactiva para {nombre} y quiero consultar cómo activarla con nuestro dominio."
        cta_url = f"https://api.whatsapp.com/send?phone={prop_wa_digits}&text={urllib.parse.quote(cta_msg)}"
    else:
        cta_url = os.getenv("PROPOSAL_CTA_URL", "https://dga-creative.netlify.app/").strip() or "https://dga-creative.netlify.app/"
    idioma_demo = _resolver_idioma(enr)
    i18n_ctx = dict(DENTAL_I18N.get(idioma_demo, DENTAL_I18N["es"]))

    default_offer_es = DENTAL_I18N["es"]["bar_offer"]
    default_offer_ca = DENTAL_I18N["ca"]["bar_offer"]

    raw_env_offer = os.getenv("PROPOSAL_OFFER_TAG", "").strip()
    env_has_legacy_deadline = bool(
        re.search(r"\b(48|72)\s*(h\b|horas?\b|hores?\b)", raw_env_offer, re.IGNORECASE)
    )
    if raw_env_offer and not env_has_legacy_deadline:
        base_offer_es = raw_env_offer
    else:
        base_offer_es = default_offer_es
    base_offer_ca = default_offer_ca

    raw_banner_texto = enr.get("banner_texto")
    if isinstance(raw_banner_texto, dict):
        oferta_resumen_es = str(raw_banner_texto.get("es") or "").strip() or base_offer_es
        oferta_resumen_ca = str(raw_banner_texto.get("ca") or "").strip() or base_offer_ca
        oferta_resumen = oferta_resumen_ca if idioma_demo == "ca" else oferta_resumen_es
    elif isinstance(raw_banner_texto, str) and raw_banner_texto.strip():
        custom_banner = raw_banner_texto.strip()
        oferta_resumen = custom_banner
        oferta_resumen_es = custom_banner
        oferta_resumen_ca = custom_banner
    else:
        oferta_resumen_es = base_offer_es
        oferta_resumen_ca = base_offer_ca
        oferta_resumen = oferta_resumen_ca if idioma_demo == "ca" else oferta_resumen_es

    titulo_barra_es = DENTAL_I18N["es"]["bar_title_tpl"].format(nombre=nombre)
    titulo_barra_ca = DENTAL_I18N["ca"]["bar_title_tpl"].format(nombre=nombre)
    titulo_barra = titulo_barra_ca if idioma_demo == "ca" else titulo_barra_es

    cta_texto_es = DENTAL_I18N["es"]["bar_cta"]
    cta_texto_ca = DENTAL_I18N["ca"]["bar_cta"]
    cta_texto_barra = cta_texto_ca if idioma_demo == "ca" else cta_texto_es

    # Preparar datos para la plantilla Jinja2 según el arquetipo oficial de Stitch
    template_name = design_tokens.get("template_file", "stitch_luxury_glow.html")
    try:
        template = env.get_template(template_name)
    except Exception as e:
        print(f"[Web Generator Warning] No se pudo cargar {template_name}: {e}. Usando stitch_luxury_glow.html como fallback.")
        template = env.get_template("stitch_luxury_glow.html")

    rendered_html = template.render(
        negocio={
            "nombre": nombre,
            "categoria": categoria,
            "categoria_clean": categoria_clean,
            "direccion": lead.get("direccion", ""),
            "ciudad": ciudad,
            "codigo_postal": lead.get("codigo_postal", ""),
            "telefono": telefono,
            "email": lead.get("email") or (web_info.get("emails", [""])[0] if web_info.get("emails") else ""),
            "rating": lead.get("rating") or 4.9,
            "reviews_count": int(lead.get("reviews_count") or 0),
            "google_maps_url": lead.get("google_maps_url") or f"https://www.google.com/maps/search/?api=1&query={urllib.parse.quote(f'{nombre} {ciudad}')}",
            "horario": lead.get("horario") or ("" if enr else "Lunes a Viernes: 09:30 – 20:00"),
            "whatsapp_url": whatsapp_url,
            "instagram_url": instagram_url,
            "lat": float(lead.get("lat") or 41.3851),
            "lon": float(lead.get("lon") or 2.1734),
            "demo_public_url": demo_public_url,
            "og_image_url": og_image_url,
        },
        ig=ig_data,
        design=design_tokens,
        web=web_content,
        web_info=web_info,
        i18n=i18n_ctx,
        propuesta={
            "tracking_url": tracking_url,
            "slug": slug,
            "cta_url": cta_url,
            "oferta_resumen": oferta_resumen,
            "oferta_resumen_es": oferta_resumen_es,
            "oferta_resumen_ca": oferta_resumen_ca,
            "titulo_barra": titulo_barra,
            "titulo_barra_es": titulo_barra_es,
            "titulo_barra_ca": titulo_barra_ca,
            "cta_texto": cta_texto_barra,
            "cta_texto_es": cta_texto_es,
            "cta_texto_ca": cta_texto_ca,
        },
    )

    demo_dir.mkdir(parents=True, exist_ok=True)
    (demo_dir / "index.html").write_text(rendered_html, encoding="utf-8")

    print(f"[Web Generator] ✓ Demo generada para '{nombre}' (slug: {slug}, plantilla: {design_tokens.get('template_file')}, html: {len(rendered_html)//1024}KB)")

    return {
        "slug": slug,
        "rendered_html": rendered_html,
        "design_vibe": design_tokens.get("vibe_name"),
        "template_file": design_tokens.get("template_file"),
        "servicios_count": len(web_content.get("servicios", [])),
        "extraccion_fuente": ig_data.get("fuente", "curated_fallback"),
        "extraccion_aviso": ig_data.get("aviso_extraccion", ""),
        "exito_real": ig_data.get("exito_real", False),
        "sitio_web": ig_data.get("sitio_web", ""),
        "external_url": ig_data.get("external_url", ""),
        "web_info": web_info,
        "telefono_detectado": telefono,
    }

