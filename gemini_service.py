"""
Servicio centralizado de Google Gemini con soporte para la última versión (gemini-3.8-flash),
reutilización de cliente HTTP y desescalado automático con circuit-breaker (cooldown) entre versiones
para evitar reintentos fallidos repetidos en bucle.
"""

import os
import time
from typing import Tuple, Optional, Any, Dict
from dotenv import load_dotenv

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    genai = None
    types = None
    HAS_GENAI = False

# Cascada de modelos verificados por orden de prioridad
GEMINI_MODELS_CASCADE = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
    "gemini-flash-latest",
]

_CLIENT_CACHE: Dict[str, Any] = {"api_key": None, "client": None}
_MODEL_COOLDOWN_UNTIL: Dict[str, float] = {}


def obtener_cliente_gemini():
    """Obtiene y reutiliza una instancia del cliente oficial google-genai si la API key está configurada."""
    if _CLIENT_CACHE["client"] is None:
        load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not HAS_GENAI or not api_key or api_key == "tu_api_key_aqui":
        return None
    if _CLIENT_CACHE["client"] is not None and _CLIENT_CACHE["api_key"] == api_key:
        return _CLIENT_CACHE["client"]
    try:
        client = genai.Client(api_key=api_key)
        _CLIENT_CACHE["api_key"] = api_key
        _CLIENT_CACHE["client"] = client
        return client
    except Exception as e:
        print(f"[Aviso Gemini] Error al inicializar cliente: {e}")
        return None


def _registrar_fallo_modelo(modelo: str, error: Exception) -> None:
    """Aplica circuit-breaker temporal al modelo según el tipo de fallo para no repetir timeouts/404 en bucle."""
    err_upper = str(error).upper()
    now = time.time()
    if any(k in err_upper for k in ("404", "NOT_FOUND", "INVALID_ARGUMENT", "PERMISSION_DENIED")):
        _MODEL_COOLDOWN_UNTIL[modelo] = now + 3600.0
    elif any(k in err_upper for k in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE_EXCEEDED", "TIMEOUT")):
        _MODEL_COOLDOWN_UNTIL[modelo] = now + 60.0
    else:
        _MODEL_COOLDOWN_UNTIL[modelo] = now + 30.0


def generar_con_gemini_cascade(
    prompt: str,
    cliente=None,
    temperatura: float = 0.2,
    formato_json: bool = False
) -> Tuple[Optional[str], Optional[str]]:
    """
    Ejecuta una consulta contra Gemini saltando instantáneamente modelos en cooldown (circuit-breaker).
    Retorna (texto_respuesta, modelo_utilizado) o (None, None) si ninguno responde.
    """
    if cliente is None:
        cliente = obtener_cliente_gemini()
    if cliente is None:
        return None, None

    config = None
    if HAS_GENAI and types and hasattr(types, "GenerateContentConfig"):
        kwargs = {"temperature": temperatura}
        if formato_json:
            kwargs["response_mime_type"] = "application/json"
        config = types.GenerateContentConfig(**kwargs)

    now = time.time()
    modelos_disponibles = [m for m in GEMINI_MODELS_CASCADE if now >= _MODEL_COOLDOWN_UNTIL.get(m, 0.0)]
    if not modelos_disponibles:
        # Si todos están en enfriamiento corto simultáneo, probar un único modelo estable de respaldo
        modelos_disponibles = ["gemini-2.5-flash"]

    for modelo in modelos_disponibles:
        try:
            res = cliente.models.generate_content(
                model=modelo,
                contents=prompt,
                config=config
            )
            if res and res.text:
                _MODEL_COOLDOWN_UNTIL.pop(modelo, None)
                return res.text.strip(), modelo
        except Exception as e:
            _registrar_fallo_modelo(modelo, e)
            print(f"[Gemini Circuit-Breaker] Modelo '{modelo}' en enfriamiento tras fallo ({e}). Pasando al siguiente...")
            continue

    print("[Gemini Error Crítico] Ningún modelo disponible de la cascada respondió.")
    return None, None


def obtener_estado_gemini() -> Dict[str, Any]:
    """Retorna información sobre la disponibilidad de Gemini y el estado del circuit-breaker."""
    cliente = obtener_cliente_gemini()
    configurado = cliente is not None
    now = time.time()
    en_cooldown = [m for m, ts in _MODEL_COOLDOWN_UNTIL.items() if ts > now]
    activos = [m for m in GEMINI_MODELS_CASCADE if m not in en_cooldown]
    return {
        "configurado": configurado,
        "modelo_primario": activos[0] if activos else GEMINI_MODELS_CASCADE[0],
        "cascada": GEMINI_MODELS_CASCADE,
        "modelos_en_cooldown": en_cooldown,
        "sdk_instalado": HAS_GENAI
    }
