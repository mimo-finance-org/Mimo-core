"""
MCP Streamable HTTP Endpoint (/mcp) — Strictly Read-Only.

Exposes 4 read-only financial tools over JSON-RPC 2.0 (MCP Streamable HTTP,
stateless — ideal for serverless Cloud Run minScale=0 and Meta Muse / Claude).

Authentication:
- Header `Authorization: Bearer <MCP_API_TOKEN>` (verified via compare_digest)
- Fail-closed: if MCP_API_TOKEN is empty, every call returns HTTP 503.
"""
import json
import secrets
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logger import logger
from app.database import get_db
from app.services.mcp_service import McpReadOnlyService

router = APIRouter(tags=["MCP"])

SUPPORTED_PROTOCOL_VERSION = "2025-03-26"

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "resume_finances",
        "description": (
            "Retourne le résumé financier global en lecture seule : patrimoine total, "
            "trésorerie disponible, épargne/placements, répartition par type de compte "
            "(sans IBAN ni libellé bancaire), reste à vivre avant prochain revenu "
            "(Safe-to-Spend), revenus/charges mensuels moyens, projets actifs et objectifs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "depenses_par_categorie",
        "description": (
            "Retourne les totaux agrégés par mois et par catégorie (dépenses et revenus) "
            "sur les N derniers mois ou sur une année/un mois précis. "
            "N'expose jamais les libellés bancaires individuels ni d'IBAN."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "months": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 12,
                    "default": 3,
                    "description": "Nombre de mois récents à analyser (1 à 12, défaut 3).",
                },
                "year": {
                    "type": "integer",
                    "minimum": 2000,
                    "maximum": 2100,
                    "description": "Année précise optionnelle (ex. 2026).",
                },
                "month": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 12,
                    "description": "Mois précis optionnel (1-12, utilisé avec year).",
                },
                "include_projected": {
                    "type": "boolean",
                    "default": False,
                    "description": "Inclure les opérations prévues/en attente en plus des opérations réalisées.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "projection",
        "description": (
            "Calcule les projections financières exactes via le moteur Mimo sur 1 à 60 mois "
            "ou entre deux dates (start_date -> end_date). Retourne pour chaque mois : "
            "revenus, dépenses, flux net, point bas avant salaire et solde fin de mois."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "months": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 60,
                    "default": 6,
                    "description": "Nombre de mois à projeter à partir du mois courant (1 à 60, défaut 6).",
                },
                "start_date": {
                    "type": "string",
                    "format": "date",
                    "description": "Date de début personnalisée optionnelle (YYYY-MM-DD).",
                },
                "end_date": {
                    "type": "string",
                    "format": "date",
                    "description": "Date de fin personnalisée optionnelle (YYYY-MM-DD, ex. juste avant un salaire).",
                },
                "exclude_future_income": {
                    "type": "boolean",
                    "default": False,
                    "description": "Si true, projette uniquement avec l'argent actuel sans compter les revenus futurs.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "simuler_achat",
        "description": (
            "Simule l'impact financier d'un achat ou d'un effort d'épargne (comptant, "
            "en plusieurs fois ou mensuel) sur 12 mois SANS RIEN enregistrer dans Mimo. "
            "Retourne la faisabilité (SUCCESS/WARNING/DANGER), le solde minimum projeté, "
            "le mois le plus bas, le coussin en mois de charges et la comparaison avant/après."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "nom": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 120,
                    "description": "Libellé de l'achat ou projet simulé (ex. 'Vélo électrique').",
                },
                "montant": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Montant total en euros (DIRECT ou INSTALLMENTS) ou mensualité (RECURRING).",
                },
                "mode_paiement": {
                    "type": "string",
                    "enum": ["DIRECT", "INSTALLMENTS", "RECURRING"],
                    "default": "DIRECT",
                    "description": "DIRECT (comptant), INSTALLMENTS (plusieurs fois), ou RECURRING (mensuel).",
                },
                "nombre_mensualites": {
                    "type": "integer",
                    "minimum": 2,
                    "maximum": 60,
                    "description": "Nombre de mensualités ou de mois (pour INSTALLMENTS ou RECURRING).",
                },
                "date_debut": {
                    "type": "string",
                    "format": "date",
                    "description": "Date prévue de l'achat ou du 1er versement (YYYY-MM-DD, défaut aujourd'hui).",
                },
                "est_epargne": {
                    "type": "boolean",
                    "default": False,
                    "description": "True si c'est un effort d'épargne mensuel, false pour un achat/dépense.",
                },
            },
            "required": ["nom", "montant"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]


def _verify_mcp_bearer_token(authorization: Optional[str]) -> None:
    expected = (settings.MCP_API_TOKEN or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Le serveur MCP n'est pas configuré sur cette instance.",
        )

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token Bearer requis pour accéder au serveur MCP.",
            headers={"WWW-Authenticate": 'Bearer realm="mimo-mcp"'},
        )

    provided = authorization.split(" ", 1)[1].strip()
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token Bearer MCP invalide.",
            headers={"WWW-Authenticate": 'Bearer realm="mimo-mcp"'},
        )


def _jsonrpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _parse_optional_date(val: Any, field_name: str) -> Optional[date]:
    if val is None or val == "":
        return None
    if not isinstance(val, str):
        raise ValueError(f"{field_name} doit être une date au format YYYY-MM-DD.")
    try:
        return date.fromisoformat(val[:10])
    except ValueError as exc:
        raise ValueError(f"{field_name} invalide (attendu YYYY-MM-DD).") from exc


async def _dispatch_tool_call(
    db: AsyncSession,
    name: str,
    arguments: Dict[str, Any],
) -> Dict[str, Any]:
    household_id, user_id = await McpReadOnlyService.resolve_target_context(db)

    if name == "resume_finances":
        data = await McpReadOnlyService.resume_finances(
            db=db, household_id=household_id, user_id=user_id
        )
    elif name == "depenses_par_categorie":
        data = await McpReadOnlyService.depenses_par_categorie(
            db=db,
            household_id=household_id,
            months=int(arguments.get("months", 3)),
            year=int(arguments["year"]) if arguments.get("year") is not None else None,
            month=int(arguments["month"]) if arguments.get("month") is not None else None,
            include_projected=bool(arguments.get("include_projected", False)),
        )
    elif name == "projection":
        data = await McpReadOnlyService.projection(
            db=db,
            household_id=household_id,
            months=int(arguments.get("months", 6)),
            start_date=_parse_optional_date(arguments.get("start_date"), "start_date"),
            end_date=_parse_optional_date(arguments.get("end_date"), "end_date"),
            exclude_future_income=bool(arguments.get("exclude_future_income", False)),
        )
    elif name == "simuler_achat":
        nom = arguments.get("nom")
        montant = arguments.get("montant")
        if not nom or not isinstance(nom, str):
            raise ValueError("Le paramètre 'nom' (chaîne non vide) est requis.")
        if montant is None:
            raise ValueError("Le paramètre 'montant' (nombre > 0) est requis.")
        data = await McpReadOnlyService.simuler_achat(
            db=db,
            household_id=household_id,
            nom=nom,
            montant=float(montant),
            mode_paiement=str(arguments.get("mode_paiement", "DIRECT")),
            nombre_mensualites=(
                int(arguments["nombre_mensualites"])
                if arguments.get("nombre_mensualites") is not None
                else None
            ),
            date_debut=_parse_optional_date(arguments.get("date_debut"), "date_debut"),
            est_epargne=bool(arguments.get("est_epargne", False)),
        )
    else:
        raise KeyError(f"Outil inconnu : {name}")

    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(data, ensure_ascii=False, indent=2),
            }
        ],
        "structuredContent": data,
        "isError": False,
    }


@router.post("/mcp")
async def mcp_streamable_http(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """
    MCP Streamable HTTP (JSON-RPC 2.0) endpoint — strictly read-only.
    """
    _verify_mcp_bearer_token(authorization)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=_jsonrpc_error(None, -32700, "Parse error: JSON invalide."),
        )

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not body.get("method"):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=_jsonrpc_error(
                body.get("id") if isinstance(body, dict) else None,
                -32600,
                "Invalid Request: requête JSON-RPC 2.0 attendue.",
            ),
        )

    req_id = body.get("id")
    method = str(body["method"])
    params = body.get("params") or {}
    if not isinstance(params, dict):
        params = {}

    # Notifications JSON-RPC (pas d'id) -> HTTP 202 Accepted
    if req_id is None:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    if method == "initialize":
        client_version = params.get("protocolVersion")
        negotiated = (
            str(client_version)
            if isinstance(client_version, str) and client_version
            else SUPPORTED_PROTOCOL_VERSION
        )
        return JSONResponse(
            content=_jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "mimo-finance-mcp",
                        "version": "1.0.0",
                    },
                    "instructions": (
                        "Serveur MCP Mimo Finance en lecture seule. "
                        "Pour toute question financière, appelle toujours ces outils, "
                        "ne recalcule jamais toi-même les soldes ou projections et cite "
                        "les chiffres exacts renvoyés par Mimo."
                    ),
                },
            )
        )

    if method == "ping":
        return JSONResponse(content=_jsonrpc_result(req_id, {}))

    if method == "tools/list":
        return JSONResponse(
            content=_jsonrpc_result(req_id, {"tools": MCP_TOOLS})
        )

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not tool_name:
            return JSONResponse(
                content=_jsonrpc_error(req_id, -32602, "Paramètre 'name' manquant.")
            )
        if not isinstance(arguments, dict):
            return JSONResponse(
                content=_jsonrpc_error(req_id, -32602, "Paramètre 'arguments' doit être un objet.")
            )

        try:
            tool_result = await _dispatch_tool_call(db, tool_name, arguments)
            return JSONResponse(content=_jsonrpc_result(req_id, tool_result))
        except KeyError as exc:
            return JSONResponse(content=_jsonrpc_error(req_id, -32602, str(exc)))
        except ValueError as exc:
            return JSONResponse(
                content=_jsonrpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"Erreur de paramètre : {exc}"}],
                        "isError": True,
                    },
                )
            )
        except Exception as exc:
            logger.exception("MCP tool '%s' failed: %s", tool_name, exc)
            return JSONResponse(
                content=_jsonrpc_result(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": "Erreur interne lors de la lecture des données Mimo.",
                            }
                        ],
                        "isError": True,
                    },
                )
            )

    return JSONResponse(
        content=_jsonrpc_error(req_id, -32601, f"Méthode MCP non supportée : {method}")
    )


@router.get("/mcp")
async def mcp_get_not_supported(
    authorization: Optional[str] = Header(default=None),
):
    """Stateless Streamable HTTP server: GET SSE stream is not opened unsolicited."""
    _verify_mcp_bearer_token(authorization)
    return Response(
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
        headers={"Allow": "POST, DELETE"},
    )


@router.delete("/mcp")
async def mcp_delete_session(
    authorization: Optional[str] = Header(default=None),
):
    """Stateless session teardown acknowledgment."""
    _verify_mcp_bearer_token(authorization)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
