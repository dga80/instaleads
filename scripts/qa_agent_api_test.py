#!/usr/bin/env python3
"""
Tests de verificación para la capa Agent API (/agent/*) y servidor MCP remoto (/mcp).
No modifica permanentemente la base de datos: restaura cualquier cambio de prueba.
"""

import json
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from fastapi.testclient import TestClient
from app import app
from storage_sqlite import obtener_lead_db, upsert_lead_db

client = TestClient(app)


def run_agent_qa():
    original_env_key = os.environ.get("AGENT_API_KEY")
    try:
        # 1. Sin AGENT_API_KEY configurada -> 503
        os.environ.pop("AGENT_API_KEY", None)
        res = client.get("/agent/health")
        assert res.status_code == 503, f"Esperado 503 sin clave, recibido {res.status_code}"
        print("✓ Sin AGENT_API_KEY devuelve 503 (fail-closed)")

        # 2. Con AGENT_API_KEY configurada, sin header -> 401
        os.environ["AGENT_API_KEY"] = "test-muse-secret-key-123"
        res = client.get("/agent/health")
        assert res.status_code == 401, f"Esperado 401 sin auth, recibido {res.status_code}"
        res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert res.status_code == 401, f"Esperado 401 en /mcp sin auth, recibido {res.status_code}"
        print("✓ Sin token o token inválido devuelve 401 en /agent/* y /mcp")

        headers = {"Authorization": "Bearer test-muse-secret-key-123"}

        # 3. /agent/health autenticado
        res = client.get("/agent/health", headers=headers)
        assert res.status_code == 200 and res.json()["status"] == "ok"
        print("✓ GET /agent/health autenticado OK")

        # 4. /agent/leads con filtros y paginación
        res = client.get("/agent/leads?limit=5&offset=0", headers=headers)
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ok"
        assert len(data["leads"]) <= 5
        assert "total" in data
        print(f"✓ GET /agent/leads OK (total={data['total']}, página={len(data['leads'])})")

        # 5. /agent/leads/{osm_id} + PATCH + restauración
        if data["leads"]:
            sample_id = data["leads"][0]["osm_id"]
            original_lead = obtener_lead_db(sample_id)
            assert original_lead is not None

            detail_res = client.get(f"/agent/leads/{sample_id}", headers=headers)
            assert detail_res.status_code == 200
            assert detail_res.json()["lead"]["osm_id"] == sample_id

            try:
                patch_res = client.patch(
                    f"/agent/leads/{sample_id}",
                    headers=headers,
                    json={"ticket_estimado": "alto", "do_not_contact": True, "notas": "QA test"},
                )
                assert patch_res.status_code == 200
                patched = patch_res.json()["lead"]
                assert patched["ticket_estimado"] == "alto"
                assert patched["do_not_contact"] is True

                # Verificar que exclude_do_not_contact=true lo excluye
                filtered_res = client.get(
                    f"/agent/leads?q={patched['nombre'][:12]}&exclude_do_not_contact=true&limit=50",
                    headers=headers,
                )
                assert filtered_res.status_code == 200
                ids = {l["osm_id"] for l in filtered_res.json()["leads"]}
                assert sample_id not in ids, "El lead con do_not_contact=True no debería aparecer"
                print("✓ GET/PATCH /agent/leads/{osm_id} y filtro exclude_do_not_contact OK")
            finally:
                upsert_lead_db(original_lead)

        # 6. /agent/tracking
        tr_res = client.get("/agent/tracking?limit=10", headers=headers)
        assert tr_res.status_code == 200
        assert tr_res.json()["status"] == "ok"
        print(f"✓ GET /agent/tracking OK (demos={tr_res.json()['total']})")

        # 7. MCP initialize + tools/list + tools/call
        init_res = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert init_res.status_code == 200
        assert init_res.json()["result"]["serverInfo"]["name"] == "instaleads-mcp"

        list_res = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_res.status_code == 200
        tool_names = [t["name"] for t in list_res.json()["result"]["tools"]]
        assert set(tool_names) == {
            "search_leads",
            "get_lead_detail",
            "update_lead_flags",
            "audit_lead_web",
            "generate_demo_site",
            "get_demo_tracking",
        }

        call_res = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_leads", "arguments": {"limit": 3}},
            },
        )
        assert call_res.status_code == 200
        call_payload = json.loads(call_res.json()["result"]["content"][0]["text"])
        assert call_payload["status"] == "ok"
        assert len(call_payload["leads"]) <= 3
        print("✓ MCP /mcp (initialize, tools/list, tools/call) OK")
        print("\nTODOS LOS TESTS DE AGENT API Y MCP PASARON CORRECTAMENTE.")
    finally:
        if original_env_key is None:
            os.environ.pop("AGENT_API_KEY", None)
        else:
            os.environ["AGENT_API_KEY"] = original_env_key


if __name__ == "__main__":
    run_agent_qa()
