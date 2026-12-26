"""
Capa de API segura para agentes externos (Muse) y servidor MCP remoto (Streamable HTTP).
No expone endpoints destructivos ni envío directo sin guardrails.
"""

import asyncio
import json
import os
import secrets
import requests
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from storage_sqlite import leer_leads_db, obtener_lead_db, upsert_lead_db


ALLOWED_TICKETS = {"", "bajo", "medio", "alto"}


class LeadPatchRequest(BaseModel):
    ticket_estimado: Optional[Literal["", "bajo", "medio", "alto"]] = None
    do_not_contact: Optional[bool] = None
    estado: Optional[str] = Field(default=None, max_length=60)
    notas: Optional[str] = Field(default=None, max_length=2000)


class AuditWebRequest(BaseModel):
    url: Optional[str] = Field(default=None, max_length=500)


class GenerateDemoRequest(BaseModel):
    plantilla: Optional[str] = Field(default=None, max_length=80)
    force: bool = False
    contenido_enriquecido: Optional[Dict[str, Any]] = None


def verify_agent_auth(request: Request) -> str:
    """Valida Bearer token o X-API-Key contra AGENT_API_KEY."""
    expected_key = os.getenv("AGENT_API_KEY", "").strip()
    if not expected_key:
        raise HTTPException(
            status_code=503,
            detail="AGENT_API_KEY no configurada en el servidor. Configúrala en .env antes de habilitar el acceso de agentes.",
        )

    auth_header = request.headers.get("authorization", "").strip()
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    elif request.headers.get("x-api-key"):
        token = request.headers.get("x-api-key", "").strip()

    if not token or not secrets.compare_digest(token, expected_key):
        raise HTTPException(status_code=401, detail="No autorizado: token de agente inválido o ausente.")
    return token


def _lead_summary(lead: Dict[str, Any]) -> Dict[str, Any]:
    """Proyección compacta de un lead para no saturar el contexto del agente."""
    return {
        "osm_id": str(lead.get("osm_id", "")),
        "nombre": lead.get("nombre", ""),
        "categoria": lead.get("categoria", ""),
        "ciudad": lead.get("ciudad", ""),
        "provincia": lead.get("provincia", ""),
        "ticket_estimado": lead.get("ticket_estimado", ""),
        "do_not_contact": bool(lead.get("do_not_contact", False)),
        "estado": lead.get("estado", ""),
        "prioridad_score": lead.get("prioridad_score", 0),
        "prioridad_label": lead.get("prioridad_label", ""),
        "tiene_web": bool(lead.get("tiene_web", False)),
        "web_detectada": lead.get("web_detectada", ""),
        "web_caida": bool(lead.get("web_caida", False)),
        "web_antigua": bool(lead.get("web_antigua", False)),
        "web_audit_score": lead.get("web_audit_score"),
        "web_audit_issues": lead.get("web_audit_issues", []),
        "instagram_handle": lead.get("instagram_handle", ""),
        "instagram_url": lead.get("instagram_url", ""),
        "telefono": lead.get("telefono", ""),
        "email": lead.get("email", ""),
        "reviews_count": lead.get("reviews_count", 0),
        "demo_slug": lead.get("demo_slug", ""),
        "demo_url_publica": lead.get("demo_url_publica") or lead.get("demo_url", ""),
        "demo_views": int(lead.get("demo_views") or 0),
        "demo_cta_clicks": int(lead.get("demo_cta_clicks") or 0),
        "demo_last_viewed_at": lead.get("demo_last_viewed_at", ""),
        "notas": lead.get("notas", ""),
    }


def _enrich_lead(
    lead: Dict[str, Any],
    tracking_stats: Dict[str, Dict[str, Any]],
    calcular_prioridad_lead: Callable[[dict], tuple],
) -> Dict[str, Any]:
    item = dict(lead)
    item.setdefault("ticket_estimado", "")
    item.setdefault("do_not_contact", False)
    item.setdefault("notas", "")

    slug = item.get("demo_slug")
    if slug and slug in tracking_stats:
        st = tracking_stats[slug]
        item["demo_views"] = max(int(item.get("demo_views") or 0), int(st.get("views", 0)))
        item["demo_cta_clicks"] = max(int(item.get("demo_cta_clicks") or 0), int(st.get("cta_clicks", 0)))
        item["demo_last_viewed_at"] = st.get("last_viewed_at") or item.get("demo_last_viewed_at", "")
        item["demo_last_cta_at"] = st.get("last_cta_at") or item.get("demo_last_cta_at", "")
    else:
        item["demo_views"] = int(item.get("demo_views") or 0)
        item["demo_cta_clicks"] = int(item.get("demo_cta_clicks") or 0)

    score, label = calcular_prioridad_lead(item)
    item["prioridad_score"] = score
    item["prioridad_label"] = label
    return item


def create_agent_router(
    *,
    leads_lock: Any,
    calcular_prioridad_lead: Callable[[dict], tuple],
    obtener_stats_tracking: Callable[..., Dict[str, Dict[str, Any]]],
    auditar_calidad_web: Callable[[str], Dict[str, Any]],
    generar_web_comercio: Callable[..., Dict[str, Any]],
    sincronizar_cloudflare_pages: Callable[..., Dict[str, Any]],
    obtener_base_demos_publica: Callable[[], str],
    obtener_cliente_gemini: Callable[[], Any],
    verificar_y_redactar_pitch: Callable[..., Dict[str, Any]],
    scan_local_leads_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    enviar_email_propuesta: Optional[Callable[[str, str, str], Dict[str, Any]]] = None,
) -> APIRouter:
    """Crea el router `/agent/*` y `/mcp` reutilizando la lógica de negocio de app.py."""

    router = APIRouter(tags=["Agent & MCP"])

    def _search_leads_impl(
        ciudad: Optional[str] = None,
        categoria: Optional[str] = None,
        estado: Optional[str] = None,
        ticket_estimado: Optional[str] = None,
        web_caida: Optional[bool] = None,
        web_antigua: Optional[bool] = None,
        tiene_web: Optional[bool] = None,
        tiene_ig: Optional[bool] = None,
        tiene_demo: Optional[bool] = None,
        exclude_do_not_contact: bool = True,
        min_score: Optional[int] = None,
        q: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit or 20), 100))
        offset = max(0, int(offset or 0))
        tracking_stats = obtener_stats_tracking(force=False)
        raw_leads = leer_leads_db()

        estados_set = None
        if estado:
            estados_set = {e.strip().lower() for e in estado.split(",") if e.strip()}

        filtered: List[Dict[str, Any]] = []
        for raw in raw_leads:
            lead = _enrich_lead(raw, tracking_stats, calcular_prioridad_lead)

            if exclude_do_not_contact and lead.get("do_not_contact"):
                continue
            if ciudad and ciudad.strip().lower() not in str(lead.get("ciudad") or "").lower():
                continue
            if categoria and categoria.strip().lower() not in str(lead.get("categoria") or "").lower():
                continue
            if estados_set and str(lead.get("estado") or "").strip().lower() not in estados_set:
                continue
            if ticket_estimado is not None and str(lead.get("ticket_estimado") or "").lower() != ticket_estimado.strip().lower():
                continue
            if web_caida is not None and bool(lead.get("web_caida")) is not web_caida:
                continue
            if web_antigua is not None and bool(lead.get("web_antigua")) is not web_antigua:
                continue
            if tiene_web is not None and bool(lead.get("tiene_web")) is not tiene_web:
                continue
            if tiene_ig is not None:
                has_ig = bool(lead.get("instagram_url") or lead.get("instagram_handle"))
                if has_ig is not tiene_ig:
                    continue
            if tiene_demo is not None:
                has_demo = bool(lead.get("demo_slug") or lead.get("demo_url_publica"))
                if has_demo is not tiene_demo:
                    continue
            if min_score is not None and int(lead.get("prioridad_score") or 0) < min_score:
                continue
            if q:
                needle = q.strip().lower()
                haystack = " ".join(
                    str(lead.get(k) or "")
                    for k in ("nombre", "ciudad", "categoria", "direccion", "instagram_handle", "web_detectada")
                ).lower()
                if needle not in haystack:
                    continue

            filtered.append(lead)

        filtered.sort(key=lambda x: x.get("prioridad_score", 0), reverse=True)
        total = len(filtered)
        page = [_lead_summary(item) for item in filtered[offset : offset + limit]]
        return {
            "status": "ok",
            "total": total,
            "limit": limit,
            "offset": offset,
            "leads": page,
        }

    def _scan_leads_impl(
        categoria: str,
        localidad: str = "",
        provincia: str = "",
        codigo_postal: str = "",
        max_comercios: int = 15,
        fuente: str = "auto",
        min_reviews: int = 0,
    ) -> Dict[str, Any]:
        if not scan_local_leads_fn:
            raise HTTPException(status_code=501, detail="Escaneo de leads no habilitado en este servidor.")
        cat = str(categoria or "").strip()
        if not cat:
            raise HTTPException(status_code=400, detail="categoria es obligatoria.")
        loc = str(localidad or "").strip()
        prov = str(provincia or "").strip()
        cp = str(codigo_postal or "").strip()
        if not (loc or prov or cp):
            raise HTTPException(status_code=400, detail="Debes indicar localidad, provincia o codigo_postal.")
        capped_max = max(1, min(int(max_comercios or 15), 30))
        res = scan_local_leads_fn(
            categoria=cat,
            localidad=loc,
            provincia=prov,
            codigo_postal=cp,
            max_comercios=capped_max,
            fuente=(fuente or "auto").strip(),
            min_reviews=max(0, int(min_reviews or 0)),
        )
        raw_found = res.get("leads") or res.get("nuevos_leads") or []
        tracking_stats = obtener_stats_tracking(force=False)
        summaries = [_lead_summary(_enrich_lead(item, tracking_stats, calcular_prioridad_lead)) for item in raw_found[:30]]
        return {
            "status": "ok",
            "campana_id": res.get("campana_id", ""),
            "campana_nombre": res.get("campana_nombre", ""),
            "nuevos_leads_encontrados": res.get("nuevos_leads_encontrados", len(summaries)),
            "message": res.get("message", ""),
            "leads": summaries,
        }

    def _send_lead_email_impl(
        osm_id: str,
        mensaje: str,
        asunto: str = "",
        email_destino: str = "",
        force: bool = False,
    ) -> Dict[str, Any]:
        if not enviar_email_propuesta:
            raise HTTPException(status_code=501, detail="Envío SMTP no habilitado en este servidor.")
        lead = obtener_lead_db(str(osm_id))
        if not lead:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")
        if lead.get("do_not_contact"):
            raise HTTPException(status_code=403, detail="Este lead está marcado como do_not_contact. Envío bloqueado.")
        if not force and (str(lead.get("estado") or "").strip().lower() == "email enviado"):
            return {
                "status": "skipped",
                "already_sent": True,
                "message": "Ya se había enviado un email a este lead. Usa force=true solo si quieres reenviar.",
                "osm_id": str(osm_id),
                "email": lead.get("email", ""),
            }
        destino = (email_destino or lead.get("email") or "").strip()
        if not destino or "@" not in destino:
            raise HTTPException(status_code=400, detail="El lead no tiene un email válido. Proporciona email_destino.")
        cuerpo = str(mensaje or "").strip()
        if not cuerpo:
            raise HTTPException(status_code=400, detail="El campo mensaje es obligatorio.")
        asunto_final = (asunto or "").strip() or f"Propuesta web interactiva para {lead.get('nombre', 'vuestro negocio')}"

        try:
            enviar_email_propuesta(destino, asunto_final, cuerpo)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Error enviando correo SMTP: {exc}")

        now_iso = datetime.now(timezone.utc).isoformat()
        with leads_lock:
            fresh = obtener_lead_db(str(osm_id)) or dict(lead)
            fresh["email"] = destino
            fresh["estado"] = "Email Enviado"
            fresh["canal_contacto"] = "Email"
            if not fresh.get("fecha_contacto"):
                fresh["fecha_contacto"] = now_iso
            fresh["email_enviado_at"] = now_iso
            upsert_lead_db(fresh)

        return {
            "status": "ok",
            "osm_id": str(osm_id),
            "nombre": lead.get("nombre", ""),
            "email": destino,
            "asunto": asunto_final,
            "enviado_at": now_iso,
        }

    def _get_lead_detail_impl(osm_id: str) -> Dict[str, Any]:
        lead = obtener_lead_db(osm_id)
        if not lead:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")
        tracking_stats = obtener_stats_tracking(force=False)
        enriched = _enrich_lead(lead, tracking_stats, calcular_prioridad_lead)
        return {"status": "ok", "lead": enriched}

    def _patch_lead_impl(osm_id: str, patch: LeadPatchRequest) -> Dict[str, Any]:
        with leads_lock:
            lead = obtener_lead_db(osm_id)
            if not lead:
                raise HTTPException(status_code=404, detail="Lead no encontrado.")

            if patch.ticket_estimado is not None:
                if patch.ticket_estimado not in ALLOWED_TICKETS:
                    raise HTTPException(status_code=400, detail="ticket_estimado debe ser bajo, medio, alto o vacío.")
                lead["ticket_estimado"] = patch.ticket_estimado
            if patch.do_not_contact is not None:
                lead["do_not_contact"] = bool(patch.do_not_contact)
                if lead["do_not_contact"] and lead.get("estado") not in ("Cerrado", "No Generar"):
                    lead["estado"] = "No Generar"
            if patch.estado is not None and patch.estado.strip():
                lead["estado"] = patch.estado.strip()
            if patch.notas is not None:
                lead["notas"] = patch.notas.strip()

            upsert_lead_db(lead)

        tracking_stats = obtener_stats_tracking(force=False)
        return {"status": "ok", "lead": _lead_summary(_enrich_lead(lead, tracking_stats, calcular_prioridad_lead))}

    def _audit_lead_web_impl(osm_id: str, url_override: Optional[str] = None) -> Dict[str, Any]:
        with leads_lock:
            lead = obtener_lead_db(osm_id)
            if not lead:
                raise HTTPException(status_code=404, detail="Lead no encontrado.")

            target_url = (url_override or lead.get("web_detectada") or "").strip()
            if not target_url:
                return {
                    "status": "ok",
                    "osm_id": str(osm_id),
                    "audit": {"activa": False, "caida": False, "antigua": False, "motivo": "Sin web registrada"},
                    "lead": _lead_summary(lead),
                }

            audit = auditar_calidad_web(target_url)
            lead["web_detectada"] = audit.get("final_url") or target_url
            lead["tiene_web"] = bool(audit.get("activa"))
            lead["web_caida"] = bool(audit.get("caida"))
            lead["web_antigua"] = bool(audit.get("antigua"))
            lead["web_no_verificable"] = bool(audit.get("no_verificable") or audit.get("antibot"))
            lead["web_audit_score"] = int(audit.get("score_obsolescencia") or 0)
            lead["web_audit_issues"] = audit.get("issues") or []
            lead["web_audit_motivo"] = audit.get("motivo") or ""
            if audit.get("evidencia"):
                lead["web_audit_evidencia"] = audit["evidencia"]

            if lead["web_no_verificable"]:
                lead["web_caida"] = False
                lead["estado"] = "No Verificable"
            elif lead["web_caida"]:
                lead["estado"] = "Web Caída"
            elif lead["web_antigua"]:
                lead["estado"] = "Web Antigua"
            elif lead["tiene_web"] and lead.get("estado") in ("Sin Web", "Web Caída", "Web Antigua", "No Verificable"):
                lead["estado"] = "Tiene Web"

            upsert_lead_db(lead)

        tracking_stats = obtener_stats_tracking(force=False)
        return {
            "status": "ok",
            "osm_id": str(osm_id),
            "audit": audit,
            "lead": _lead_summary(_enrich_lead(lead, tracking_stats, calcular_prioridad_lead)),
        }

    async def _generate_demo_impl(
        osm_id: str,
        plantilla: Optional[str] = None,
        force: bool = False,
        contenido_enriquecido: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        lead = obtener_lead_db(osm_id)
        if not lead:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")

        if lead.get("do_not_contact") and not force:
            raise HTTPException(status_code=409, detail="Lead marcado como do_not_contact. Usa force=true para omitir.")

        existing_url = lead.get("demo_url_publica") or lead.get("demo_url")
        if lead.get("demo_slug") and existing_url and not force:
            url_ok = False
            try:
                resp_head = await asyncio.to_thread(requests.head, existing_url, timeout=4, allow_redirects=True)
                url_ok = resp_head.status_code == 200
            except Exception:
                url_ok = False
            if url_ok:
                return {
                    "status": "ok",
                    "ya_existia": True,
                    "regenerated": False,
                    "demo": {
                        "slug": lead.get("demo_slug"),
                        "demo_url": existing_url,
                        "design_vibe": lead.get("demo_vibe", ""),
                    },
                    "lead": _lead_summary(lead),
                }

        cliente_gemini = obtener_cliente_gemini()
        res = await asyncio.to_thread(
            generar_web_comercio,
            dict(lead),
            cliente_gemini=cliente_gemini,
            plantilla_seleccionada=plantilla,
            contenido_enriquecido=contenido_enriquecido,
        )
        slug = res["slug"]
        rendered_html = res["rendered_html"]

        sync_res = await asyncio.to_thread(
            sincronizar_cloudflare_pages,
            slug=slug,
            html_content=rendered_html,
            accion="guardar",
        )
        demo_url_publica = sync_res.get("demo_url", f"{obtener_base_demos_publica()}/{slug}/")

        # Esperar breve propagación en Cloudflare Pages antes de responder a Muse
        for _ in range(3):
            try:
                chk = await asyncio.to_thread(requests.head, demo_url_publica, timeout=4, allow_redirects=True)
                if chk.status_code == 200:
                    break
            except Exception:
                pass
            await asyncio.sleep(2.0)

        ahora = datetime.now()
        fecha_formateada = ahora.strftime("%d/%m/%Y %H:%M")

        datos_presencia = f"Instagram: {lead.get('instagram_url', '')} | Categoría: {lead.get('categoria', '')}"
        if lead.get("tiene_web") and lead.get("web_detectada"):
            datos_presencia += f" | Web Oficial activa: {lead.get('web_detectada')}"

        nuevo_pitch = await asyncio.to_thread(
            verificar_y_redactar_pitch,
            nombre_negocio=lead.get("nombre", ""),
            datos_presencia=datos_presencia,
            ciudad=lead.get("ciudad", ""),
            demo_url=demo_url_publica,
            tiene_ig=bool(lead.get("instagram_url")),
            web_existente=lead.get("web_detectada", "") if lead.get("tiene_web") else "",
        )

        with leads_lock:
            fresh = obtener_lead_db(osm_id) or dict(lead)
            if isinstance(contenido_enriquecido, dict):
                for k_persist in ("telefono", "email", "direccion", "codigo_postal", "horario", "web_detectada", "instagram_url"):
                    val_p = contenido_enriquecido.get(k_persist)
                    if val_p not in (None, "", []):
                        fresh[k_persist] = val_p
                        if k_persist == "web_detectada":
                            fresh["tiene_web"] = True
            fresh["demo_slug"] = slug
            fresh["demo_url"] = demo_url_publica
            fresh["demo_url_absoluta"] = demo_url_publica
            fresh["demo_url_publica"] = demo_url_publica
            fresh["demo_vibe"] = res.get("design_vibe", "")
            fresh["demo_fecha_creacion"] = fecha_formateada
            fresh["demo_fecha_ts"] = int(ahora.timestamp())
            fresh["extraccion_fuente"] = res.get("extraccion_fuente", "curated_fallback")
            fresh["extraccion_exitosa"] = res.get("exito_real", False)
            if fresh.get("estado") in ("Sin Web", "Tiene Web", "Web Caída", "Web Antigua"):
                fresh["estado"] = "Web Generada"
            fresh["mensaje_dm"] = nuevo_pitch.get("mensaje_dm_sugerido", fresh.get("mensaje_dm", ""))
            fresh["mensaje_seguimiento"] = nuevo_pitch.get("mensaje_seguimiento", fresh.get("mensaje_seguimiento", ""))
            upsert_lead_db(fresh)

        return {
            "status": "ok",
            "ya_existia": False,
            "regenerated": True,
            "demo": {
                "slug": slug,
                "demo_url": demo_url_publica,
                "design_vibe": res.get("design_vibe", ""),
                "demo_fecha_creacion": fecha_formateada,
            },
            "lead": _lead_summary(fresh),
        }

    def _get_tracking_impl(
        sync: bool = False,
        only_opened: bool = False,
        only_cta: bool = False,
        limit: int = 50,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit or 50), 200))
        tracking_stats = obtener_stats_tracking(force=sync)
        raw_leads = leer_leads_db()

        tracked = []
        for raw in raw_leads:
            if not (raw.get("demo_slug") or raw.get("demo_url_publica")):
                continue
            lead = _enrich_lead(raw, tracking_stats, calcular_prioridad_lead)
            if only_opened and lead["demo_views"] <= 0:
                continue
            if only_cta and lead["demo_cta_clicks"] <= 0:
                continue
            tracked.append(_lead_summary(lead))

        tracked.sort(key=lambda x: (x["demo_cta_clicks"], x["demo_views"]), reverse=True)
        return {
            "status": "ok",
            "total": len(tracked),
            "demos": tracked[:limit],
        }

    # --- Endpoints REST para Agentes (/agent/*) ---

    @router.get("/agent/health", dependencies=[Depends(verify_agent_auth)])
    def agent_health():
        return {"status": "ok", "service": "instaleads-agent-api", "mcp_endpoint": "/mcp"}

    @router.get("/agent/leads", dependencies=[Depends(verify_agent_auth)])
    def agent_list_leads(
        ciudad: Optional[str] = None,
        categoria: Optional[str] = None,
        estado: Optional[str] = None,
        ticket_estimado: Optional[str] = None,
        web_caida: Optional[bool] = None,
        web_antigua: Optional[bool] = None,
        tiene_web: Optional[bool] = None,
        tiene_ig: Optional[bool] = None,
        tiene_demo: Optional[bool] = None,
        exclude_do_not_contact: bool = True,
        min_score: Optional[int] = None,
        q: Optional[str] = None,
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ):
        return _search_leads_impl(
            ciudad=ciudad,
            categoria=categoria,
            estado=estado,
            ticket_estimado=ticket_estimado,
            web_caida=web_caida,
            web_antigua=web_antigua,
            tiene_web=tiene_web,
            tiene_ig=tiene_ig,
            tiene_demo=tiene_demo,
            exclude_do_not_contact=exclude_do_not_contact,
            min_score=min_score,
            q=q,
            limit=limit,
            offset=offset,
        )

    @router.get("/agent/leads/{osm_id}", dependencies=[Depends(verify_agent_auth)])
    def agent_get_lead(osm_id: str):
        return _get_lead_detail_impl(osm_id)

    @router.patch("/agent/leads/{osm_id}", dependencies=[Depends(verify_agent_auth)])
    def agent_patch_lead(osm_id: str, body: LeadPatchRequest):
        return _patch_lead_impl(osm_id, body)

    @router.post("/agent/leads/{osm_id}/audit-web", dependencies=[Depends(verify_agent_auth)])
    def agent_audit_lead_web(osm_id: str, body: Optional[AuditWebRequest] = None):
        return _audit_lead_web_impl(osm_id, url_override=body.url if body else None)

    def _extract_website_assets_impl(osm_id: str, url_override: Optional[str] = None) -> Dict[str, Any]:
        from web_generator import extraer_contenido_web_existente
        lead = obtener_lead_db(osm_id)
        if not lead:
            raise HTTPException(status_code=404, detail="Lead no encontrado.")
        target_url = (url_override or lead.get("web_detectada") or "").strip()
        if not target_url:
            return {"status": "ok", "osm_id": osm_id, "url": "", "assets": {}, "aviso": "El lead no tiene web_detectada; pasa 'url' explícitamente si conoces su web antigua."}
        if not target_url.startswith(("http://", "https://")):
            target_url = "https://" + target_url
        assets = extraer_contenido_web_existente(target_url)
        return {
            "status": "ok",
            "osm_id": osm_id,
            "nombre": lead.get("nombre", ""),
            "url": target_url,
            "assets": assets,
        }

    @router.get("/agent/leads/{osm_id}/website-assets", dependencies=[Depends(verify_agent_auth)])
    def agent_extract_website_assets(osm_id: str, url: Optional[str] = Query(default=None)):
        return _extract_website_assets_impl(osm_id, url_override=url)

    @router.post("/agent/leads/{osm_id}/generate-demo", dependencies=[Depends(verify_agent_auth)])
    async def agent_generate_demo(osm_id: str, body: Optional[GenerateDemoRequest] = None):
        return await _generate_demo_impl(
            osm_id,
            plantilla=body.plantilla if body else None,
            force=bool(body.force) if body else False,
            contenido_enriquecido=body.contenido_enriquecido if body else None,
        )

    @router.get("/agent/tracking", dependencies=[Depends(verify_agent_auth)])
    def agent_get_tracking(
        sync: bool = False,
        only_opened: bool = False,
        only_cta: bool = False,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        return _get_tracking_impl(sync=sync, only_opened=only_opened, only_cta=only_cta, limit=limit)

    # --- Servidor MCP Remoto (Streamable HTTP / JSON-RPC 2.0) ---

    MCP_TOOLS = [
        {
            "name": "search_leads",
            "description": "Filtra leads del CRM de InstaLeads por ciudad, categoría, estado, ticket estimado, estado de la web (caída, antigua, sin web), Instagram, demo o puntuación mínima.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "ciudad": {"type": "string"},
                    "categoria": {"type": "string"},
                    "estado": {"type": "string", "description": "Uno o varios estados separados por coma"},
                    "ticket_estimado": {"type": "string", "enum": ["bajo", "medio", "alto"]},
                    "web_caida": {"type": "boolean"},
                    "web_antigua": {"type": "boolean"},
                    "tiene_web": {"type": "boolean"},
                    "tiene_ig": {"type": "boolean"},
                    "tiene_demo": {"type": "boolean"},
                    "exclude_do_not_contact": {"type": "boolean", "default": True},
                    "min_score": {"type": "integer"},
                    "q": {"type": "string"},
                    "limit": {"type": "integer", "default": 20, "maximum": 100},
                    "offset": {"type": "integer", "default": 0},
                },
            },
        },
        {
            "name": "get_lead_detail",
            "description": "Obtiene toda la ficha de un lead concreto por su osm_id, incluyendo pitch sugerido, enlaces e historial de tracking.",
            "inputSchema": {
                "type": "object",
                "properties": {"osm_id": {"type": "string"}},
                "required": ["osm_id"],
            },
        },
        {
            "name": "update_lead_flags",
            "description": "Actualiza ticket_estimado (bajo/medio/alto), do_not_contact, estado o notas de un lead.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "osm_id": {"type": "string"},
                    "ticket_estimado": {"type": "string", "enum": ["", "bajo", "medio", "alto"]},
                    "do_not_contact": {"type": "boolean"},
                    "estado": {"type": "string"},
                    "notas": {"type": "string"},
                },
                "required": ["osm_id"],
            },
        },
        {
            "name": "audit_lead_web",
            "description": "Audita en vivo si la web de un lead está caída, sin HTTPS, sin viewport móvil o técnicamente obsoleta.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "osm_id": {"type": "string"},
                    "url": {"type": "string", "description": "URL opcional si quieres auditar una URL distinta a la guardada"},
                },
                "required": ["osm_id"],
            },
        },
        {
            "name": "extract_website_assets",
            "description": "Extrae de la web antigua de un lead todas las imágenes reales (incluyendo lazy-load y subpáginas), logo, encabezados, textos, servicios, teléfonos, emails, horarios y redes sociales para poder inyectarlos en generate_demo_site.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "osm_id": {"type": "string"},
                    "url": {"type": "string", "description": "URL opcional de la web antigua si no está guardada en el lead"},
                },
                "required": ["osm_id"],
            },
        },
        {
            "name": "generate_demo_site",
            "description": "Genera y publica en Cloudflare Pages la web demo personalizada de un lead (idempotente por defecto; usa force=true para regenerar). Acepta contenido_enriquecido con datos e imágenes reales (equipo, tratamientos, instalaciones, logo, horarios, reseñas, teléfonos). Las imágenes pasan un filtro automático de calidad y si alguna falla o es de baja resolución se sustituye por stock editorial europeo.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "osm_id": {"type": "string"},
                    "plantilla": {"type": "string"},
                    "force": {"type": "boolean", "default": False},
                    "contenido_enriquecido": {
                        "type": "object",
                        "description": "Datos e imágenes reales investigados por el agente para personalizar la web sin datos genéricos.",
                        "properties": {
                            "idioma": {"type": "string", "enum": ["es", "ca"], "description": "Idioma de los textos fijos de la plantilla y banner ('es' castellano o 'ca' catalán)."},
                            "nombre": {"type": "string"},
                            "direccion": {"type": "string"},
                            "ciudad": {"type": "string"},
                            "codigo_postal": {"type": "string"},
                            "telefono": {"type": "string"},
                            "email": {"type": "string"},
                            "horario": {"type": "string"},
                            "horarios_lista": {"type": "array", "items": {"type": "string"}, "description": "Tramos horarios detallados (ej. ['L-J: 9:30–14:00 / 16:00–20:00', 'V: 9:30–15:00'])"},
                            "rating": {"type": "number"},
                            "reviews_count": {"type": "integer"},
                            "instagram_url": {"type": "string"},
                            "web_detectada": {"type": "string"},
                            "google_maps_url": {"type": "string"},
                            "redes_sociales": {"type": "object", "description": "Mapa de redes: {instagram, facebook, linkedin, tiktok, whatsapp}"},
                            "registro_sanitario": {"type": "string", "description": "Número de registro sanitario o colegiado si consta en la web"},
                            "mutuas": {"type": "array", "items": {"type": "string"}, "description": "Aseguradoras o mutuas aceptadas"},
                            "financiacion": {"type": "string", "description": "Texto breve de facilidades de financiación"},
                            "logo_url": {"type": "string", "description": "URL del logotipo real de la clínica (PNG/WEBP/JPG)"},
                            "hero_image_url": {"type": "string", "description": "URL de portada de alta resolución (>=1000px horizontal); dejar vacío para usar portada editorial europea"},
                            "about_image_url": {"type": "string", "description": "URL de foto real para sección Nosotros (>=360px)"},
                            "cta_image_url": {"type": "string", "description": "URL de banner inferior (>=1000px horizontal); dejar vacío para stock editorial europeo"},
                            "testimonial_photos": {"type": "array", "items": {"type": "string"}, "description": "Hasta 2 fotos clínicas/pacientes para el bento de testimonios"},
                            "galeria": {"type": "array", "items": {"type": "object"}, "description": "Fotos reales de instalaciones: [{url, caption}]"},
                            "titular_normal": {"type": "string"},
                            "titular_cursiva": {"type": "string"},
                            "subtitulo": {"type": "string"},
                            "about_titular_antes": {"type": "string"},
                            "about_titular_cursiva": {"type": "string"},
                            "about_titular_despues": {"type": "string"},
                            "about_texto": {"type": "string"},
                            "cta_titular": {"type": "string"},
                            "cta_subtitulo": {"type": "string"},
                            "tagline_footer": {"type": "string"},
                            "banner_texto": {"type": "string", "description": "Texto opcional para el subtítulo del banner comercial (por defecto sin plazo ni precio; también acepta objeto {es, ca})."},
                            "servicios": {"type": "array", "items": {"type": "object"}, "description": "Lista de tratamientos: [{nombre, nombre_normal, nombre_cursiva, descripcion, imagen}]"},
                            "equipo": {"type": "array", "items": {"type": "object"}, "description": "Lista de profesionales: [{nombre, cargo, descripcion, foto, titulo?, especialidades?}]. Si falta foto o falla descarga se muestra avatar de iniciales (nunca foto de stock)."},
                            "testimonios": {"type": "array", "items": {"type": "object"}, "description": "Lista de reseñas: [{nombre, tratamiento, puntuacion, texto, avatar}]"},
                            "por_que_nosotros": {"type": "array", "items": {"type": "object"}, "description": "4 pilares: [{numero, titulo, etiqueta, descripcion, imagen}]"},
                            "skip_gemini": {"type": "boolean", "default": False}
                        }
                    }
                },
                "required": ["osm_id"],
            },
        },
        {
            "name": "get_demo_tracking",
            "description": "Consulta aperturas (views) y clics en 'Activar web' (cta_clicks) de las demos publicadas.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sync": {"type": "boolean", "default": False},
                    "only_opened": {"type": "boolean", "default": False},
                    "only_cta": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "default": 50},
                },
            },
        },
        {
            "name": "scan_leads",
            "description": "Busca negocios nuevos en vivo (Google Maps / OpenStreetMap + Instagram + auditoría web) por categoría y ubicación, y los guarda en el CRM de InstaLeads.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "categoria": {"type": "string", "description": "Ej: 'clinica dental', 'clinica estetica', 'reformas', 'taller motos'"},
                    "localidad": {"type": "string", "description": "Ciudad o municipio, ej: 'Madrid', 'Terrassa', 'Barcelona'"},
                    "provincia": {"type": "string", "description": "Provincia opcional"},
                    "codigo_postal": {"type": "string", "description": "Código postal opcional"},
                    "max_comercios": {"type": "integer", "default": 15, "maximum": 30},
                    "fuente": {"type": "string", "enum": ["auto", "google_maps", "osm"], "default": "auto"},
                    "min_reviews": {"type": "integer", "default": 0},
                },
                "required": ["categoria"],
            },
        },
        {
            "name": "send_lead_email",
            "description": "Envía un correo personalizado vía Gmail SMTP a un lead y marca el lead como 'Email Enviado'. Bloquea envíos a do_not_contact o duplicados (salvo force=true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "osm_id": {"type": "string"},
                    "asunto": {"type": "string", "description": "Asunto del correo (opcional)"},
                    "mensaje": {"type": "string", "description": "Cuerpo personalizado del correo"},
                    "email_destino": {"type": "string", "description": "Email opcional si no está guardado en la ficha del lead"},
                    "force": {"type": "boolean", "default": False},
                },
                "required": ["osm_id", "mensaje"],
            },
        },
    ]

    @router.post("/mcp", dependencies=[Depends(verify_agent_auth)])
    async def mcp_endpoint(request: Request):
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                status_code=400,
            )

        req_id = payload.get("id")
        method = payload.get("method", "")
        params = payload.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "instaleads-mcp", "version": "1.0.0"},
                },
            }

        if method == "notifications/initialized":
            return JSONResponse(status_code=202, content={"status": "accepted"})

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments") or {}
            try:
                if tool_name == "search_leads":
                    result = _search_leads_impl(**args)
                elif tool_name == "get_lead_detail":
                    result = _get_lead_detail_impl(str(args["osm_id"]))
                elif tool_name == "update_lead_flags":
                    osm_id = str(args["osm_id"])
                    patch = LeadPatchRequest(
                        ticket_estimado=args.get("ticket_estimado"),
                        do_not_contact=args.get("do_not_contact"),
                        estado=args.get("estado"),
                        notas=args.get("notas"),
                    )
                    result = _patch_lead_impl(osm_id, patch)
                elif tool_name == "audit_lead_web":
                    result = _audit_lead_web_impl(str(args["osm_id"]), url_override=args.get("url"))
                elif tool_name == "extract_website_assets":
                    result = await asyncio.to_thread(
                        _extract_website_assets_impl,
                        str(args["osm_id"]),
                        url_override=args.get("url"),
                    )
                elif tool_name == "generate_demo_site":
                    enriched_payload = args.get("contenido_enriquecido") or args.get("custom_data")
                    result = await _generate_demo_impl(
                        str(args["osm_id"]),
                        plantilla=args.get("plantilla"),
                        force=bool(args.get("force", False)),
                        contenido_enriquecido=enriched_payload,
                    )
                elif tool_name == "get_demo_tracking":
                    result = _get_tracking_impl(
                        sync=bool(args.get("sync", False)),
                        only_opened=bool(args.get("only_opened", False)),
                        only_cta=bool(args.get("only_cta", False)),
                        limit=int(args.get("limit", 50)),
                    )
                elif tool_name == "scan_leads":
                    result = await asyncio.to_thread(
                        _scan_leads_impl,
                        categoria=str(args["categoria"]),
                        localidad=str(args.get("localidad") or ""),
                        provincia=str(args.get("provincia") or ""),
                        codigo_postal=str(args.get("codigo_postal") or ""),
                        max_comercios=int(args.get("max_comercios", 15)),
                        fuente=str(args.get("fuente") or "auto"),
                        min_reviews=int(args.get("min_reviews", 0)),
                    )
                elif tool_name == "send_lead_email":
                    result = await asyncio.to_thread(
                        _send_lead_email_impl,
                        osm_id=str(args["osm_id"]),
                        mensaje=str(args["mensaje"]),
                        asunto=str(args.get("asunto") or ""),
                        email_destino=str(args.get("email_destino") or ""),
                        force=bool(args.get("force", False)),
                    )
                else:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Tool desconocida: {tool_name}"},
                    }

                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                        "isError": False,
                    },
                }
            except HTTPException as he:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": he.detail, "status_code": he.status_code}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Método no soportado: {method}"},
        }

    return router
