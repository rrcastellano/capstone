"""
Camada de compatibilidade HTTP com os endpoints do Supabase usados pelo app
EVChargeLog_ALL (Android Automotive OS / Tablet):

- Auth (GoTrue):
    POST /auth/v1/token?grant_type=password
    POST /auth/v1/token?grant_type=refresh_token
    POST /auth/v1/signup
    POST /auth/v1/logout

- Data API (PostgREST):
    GET    /rest/v1/<table>?select=*&order=<col>.<asc|desc>
    POST   /rest/v1/<table>[?on_conflict=<col1,col2>]
    DELETE /rest/v1/<table>?id=eq.<id>

Segurança:
- Autenticação JWT HS256 assinada com SECRET_KEY (sem dependências externas).
- Isolamento estrito por `owner_id` (equivalente à RLS): nenhum usuário pode
  ler, atualizar ou apagar registros de outro `owner_id`.
- Allowlist fechada de tabelas, colunas e chaves `on_conflict` (sem SQL dinâmico
  a partir de entrada arbitrária).
"""

from __future__ import annotations

import base64
import datetime
import decimal
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)

ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 dias

# Allowlist fechada das 6 tabelas usadas pelo EVChargeLog_ALL
TABLE_SCHEMAS: dict[str, dict[str, Any]] = {
    "core_vehicle": {
        "columns": {
            "id", "user_id", "owner_id", "nome", "marca", "modelo", "ano",
            "placa", "vin", "tipo_conector", "capacidade_bateria_kwh",
            "potencia_max_ac_kw", "potencia_max_dc_kw", "is_default",
            "cor_identificador", "fabrica_montagem", "created_at", "updated_at",
        },
        "on_conflict": {
            ("id",),
            ("owner_id", "vin"),
        },
        "has_user_id": True,
    },
    "core_recharge": {
        "columns": {
            "id", "data", "kwh", "custo", "isento", "odometro", "user_id",
            "observacoes", "local", "latitude", "longitude", "bateria_antes",
            "bateria_depois", "tipo_recarga", "potencia_pico_kw",
            "temperatura_externa_c", "duracao_segundos", "duracao_str",
            "vehicle_id", "raw_session_id", "temperatura_bateria_c",
            "owner_id", "vehicle_vin", "ownership_period_id", "charge_location_id",
        },
        "on_conflict": {
            ("id",),
        },
        "has_user_id": True,
    },
    "core_recharge_raw": {
        "columns": {
            "id", "vehicle_id", "user_id", "owner_id", "session_uuid",
            "session_start_timestamp", "session_end_timestamp",
            "duracao_segundos", "soc_inicial", "soc_final", "bms_energia_kwh",
            "potencia_pico_kw", "temperatura_media_c", "is_ac", "latitude",
            "longitude", "odometro_km", "status", "processed_recharge_id",
            "created_at",
        },
        "on_conflict": {
            ("id",),
            ("session_uuid",),
        },
        "has_user_id": True,
    },
    "core_charge_location": {
        "columns": {
            "id", "owner_id", "nome", "latitude", "longitude", "endereco",
            "created_at", "updated_at",
        },
        "on_conflict": {
            ("id",),
        },
        "has_user_id": False,
    },
    "core_vehicle_ownership": {
        "columns": {
            "id", "vin", "owner_id", "started_at", "ended_at", "created_at",
        },
        "on_conflict": {
            ("id",),
            ("vin", "owner_id", "started_at"),
        },
        "has_user_id": False,
    },
    "core_settings": {
        "columns": {
            "id", "preco_gasolina", "consumo_km_l", "user_id",
            "preco_kwh_medio", "owner_id", "vehicle_id", "updated_at",
        },
        "on_conflict": {
            ("id",),
            ("owner_id", "vehicle_id"),
        },
        "has_user_id": True,
    },
}


# ---------------------------------------------------------------------------
# Helpers de JWT (HS256 com stdlib) e verificação de apikey
# ---------------------------------------------------------------------------

def _jwt_secret() -> bytes:
    key = getattr(settings, "COMPAT_JWT_SECRET", "") or settings.SECRET_KEY
    return hashlib.sha256(f"evchargelog-jwt:{key}".encode("utf-8")).digest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def encode_jwt(payload: dict[str, Any]) -> str:
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{body}".encode("ascii")
    sig = _b64url_encode(hmac.new(_jwt_secret(), signing_input, hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def decode_jwt(token: str, expected_type: str) -> dict[str, Any] | None:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header_b64, body_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{body_b64}".encode("ascii")
        expected_sig = _b64url_encode(hmac.new(_jwt_secret(), signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(sig_b64, expected_sig):
            return None
        payload = json.loads(_b64url_decode(body_b64).decode("utf-8"))
        if payload.get("type") != expected_type:
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _check_apikey(request: HttpRequest) -> JsonResponse | None:
    expected = getattr(settings, "COMPAT_ANON_KEY", "")
    if not expected:
        return None
    provided = request.headers.get("apikey", "")
    if not provided or not secrets.compare_digest(provided, expected):
        return JsonResponse({"error": "invalid_apikey", "message": "Chave de API inválida."}, status=401)
    return None


def _parse_json_body(request: HttpRequest) -> dict[str, Any] | None:
    try:
        if not request.body:
            return {}
        data = json.loads(request.body.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Mapeamento auth_user.id <-> owner_id (UUID)
# ---------------------------------------------------------------------------

def get_or_create_owner_id(user_id: int) -> str:
    """Devolve o UUID owner_id do usuário, preservando UUID já existente em core_recharge."""
    with connection.cursor() as cur:
        cur.execute("SELECT owner_id FROM core_user_owner WHERE user_id = %s;", [user_id])
        row = cur.fetchone()
        if row:
            return str(row[0])

        # Se o usuário já tem recargas migradas do Supabase, preserva o mesmo owner_id UUID
        existing_uuid: str | None = None
        try:
            cur.execute(
                "SELECT owner_id FROM core_recharge WHERE user_id = %s AND owner_id IS NOT NULL LIMIT 1;",
                [user_id],
            )
            r = cur.fetchone()
            if r and r[0]:
                existing_uuid = str(r[0])
        except Exception:
            pass

        owner_uuid = existing_uuid or str(uuid.uuid5(uuid.NAMESPACE_URL, f"evchargelog:user:{user_id}"))
        cur.execute(
            "INSERT INTO core_user_owner (user_id, owner_id) VALUES (%s, %s) ON CONFLICT (user_id) DO NOTHING;",
            [user_id, owner_uuid],
        )
        cur.execute("SELECT owner_id FROM core_user_owner WHERE user_id = %s;", [user_id])
        final_row = cur.fetchone()
        return str(final_row[0]) if final_row else owner_uuid


def _is_token_revoked(user_id: int, iat: int) -> bool:
    with connection.cursor() as cur:
        cur.execute("SELECT revoked_before FROM core_user_owner WHERE user_id = %s;", [user_id])
        row = cur.fetchone()
        if not row:
            return False
        return iat < int(row[0])


def _issue_session_response(user) -> JsonResponse:
    now = int(time.time())
    owner_id = get_or_create_owner_id(user.id)
    access_exp = now + ACCESS_TOKEN_TTL_SECONDS
    refresh_exp = now + REFRESH_TOKEN_TTL_SECONDS

    access_token = encode_jwt({
        "sub": owner_id,
        "user_id": user.id,
        "email": user.email or "",
        "role": "authenticated",
        "type": "access",
        "iat": now,
        "exp": access_exp,
    })
    refresh_token = encode_jwt({
        "sub": owner_id,
        "user_id": user.id,
        "email": user.email or "",
        "type": "refresh",
        "iat": now,
        "exp": refresh_exp,
    })
    return JsonResponse({
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_TTL_SECONDS,
        "expires_at": access_exp,
        "refresh_token": refresh_token,
        "user": {
            "id": owner_id,
            "email": user.email or "",
        },
    })


def _authenticate_bearer(request: HttpRequest) -> tuple[int, str] | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    payload = decode_jwt(token, expected_type="access")
    if not payload:
        return None
    user_id = payload.get("user_id")
    owner_id = payload.get("sub")
    iat = int(payload.get("iat", 0))
    if not isinstance(user_id, int) or not isinstance(owner_id, str) or not owner_id:
        return None
    if _is_token_revoked(user_id, iat):
        return None
    return user_id, owner_id


# ---------------------------------------------------------------------------
# Endpoints /auth/v1/*
# ---------------------------------------------------------------------------

@csrf_exempt
def auth_token(request: HttpRequest) -> HttpResponse:
    if err := _check_apikey(request):
        return err
    if request.method != "POST":
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _parse_json_body(request)
    if body is None:
        return JsonResponse({"error": "invalid_json"}, status=400)

    grant_type = request.GET.get("grant_type", "")
    User = get_user_model()

    if grant_type == "password":
        email = str(body.get("email", "")).strip()
        password = str(body.get("password", ""))
        if not email or not password:
            return JsonResponse({"error": "invalid_grant", "error_description": "E-mail e senha são obrigatórios."}, status=400)

        user = (
            User.objects.filter(email__iexact=email).first()
            or User.objects.filter(username__iexact=email).first()
        )
        if user is None or not user.is_active or not user.check_password(password):
            return JsonResponse({"error": "invalid_grant", "error_description": "Credenciais inválidas."}, status=400)
        return _issue_session_response(user)

    if grant_type == "refresh_token":
        refresh_tok = str(body.get("refresh_token", "")).strip()
        payload = decode_jwt(refresh_tok, expected_type="refresh")
        if not payload:
            return JsonResponse({"error": "invalid_grant", "error_description": "Refresh token inválido ou expirado."}, status=401)
        user_id = payload.get("user_id")
        iat = int(payload.get("iat", 0))
        if not isinstance(user_id, int) or _is_token_revoked(user_id, iat):
            return JsonResponse({"error": "invalid_grant", "error_description": "Sessão revogada."}, status=401)
        user = User.objects.filter(id=user_id, is_active=True).first()
        if user is None:
            return JsonResponse({"error": "invalid_grant", "error_description": "Usuário não encontrado."}, status=401)
        return _issue_session_response(user)

    return JsonResponse({"error": "unsupported_grant_type"}, status=400)


@csrf_exempt
def auth_signup(request: HttpRequest) -> HttpResponse:
    if err := _check_apikey(request):
        return err
    if request.method != "POST":
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    body = _parse_json_body(request)
    if body is None:
        return JsonResponse({"error": "invalid_json"}, status=400)

    email = str(body.get("email", "")).strip().lower()
    password = str(body.get("password", ""))
    if not email or "@" not in email:
        return JsonResponse({"error": "validation_failed", "msg": "E-mail inválido."}, status=422)
    if len(password) < 6:
        return JsonResponse({"error": "weak_password", "msg": "A senha deve ter pelo menos 6 caracteres."}, status=422)

    User = get_user_model()
    if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
        return JsonResponse({"error": "user_already_exists", "msg": "Usuário já cadastrado."}, status=422)

    user = User.objects.create_user(username=email, email=email, password=password)
    return _issue_session_response(user)


@csrf_exempt
def auth_logout(request: HttpRequest) -> HttpResponse:
    if err := _check_apikey(request):
        return err
    if request.method != "POST":
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    identity = _authenticate_bearer(request)
    if identity is None:
        return JsonResponse({"error": "unauthorized"}, status=401)

    user_id, _ = identity
    now_ts = int(time.time()) + 1
    with connection.cursor() as cur:
        cur.execute(
            "UPDATE core_user_owner SET revoked_before = %s WHERE user_id = %s;",
            [now_ts, user_id],
        )
    return HttpResponse(status=204)


# ---------------------------------------------------------------------------
# Endpoints /rest/v1/<table>
# ---------------------------------------------------------------------------

def _serialize_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=datetime.timezone.utc)
        return val.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(val, datetime.date):
        return val.isoformat()
    if isinstance(val, decimal.Decimal):
        return float(val)
    if isinstance(val, uuid.UUID):
        return str(val)
    return val


def _rows_to_dicts(cursor) -> list[dict[str, Any]]:
    col_names = [col[0] for col in cursor.description]
    return [
        {col_names[i]: _serialize_value(val) for i, val in enumerate(row)}
        for row in cursor.fetchall()
    ]


def _get_existing_columns(table: str, allowed: set[str]) -> set[str]:
    """Intersecção entre allowlist estática e colunas reais da tabela no banco."""
    with connection.cursor() as cur:
        desc = connection.introspection.get_table_description(cur, table)
    return {col.name for col in desc} & allowed


@csrf_exempt
def rest_table(request: HttpRequest, table: str) -> HttpResponse:
    if err := _check_apikey(request):
        return err
    if table not in TABLE_SCHEMAS:
        return JsonResponse({"error": "not_found", "message": "Recurso não disponível."}, status=404)

    identity = _authenticate_bearer(request)
    if identity is None:
        return JsonResponse({"error": "unauthorized", "message": "Token inválido ou ausente."}, status=401)

    user_id, owner_id = identity
    spec = TABLE_SCHEMAS[table]

    if request.method == "GET":
        return _handle_rest_get(request, table, spec, user_id, owner_id)
    if request.method == "POST":
        return _handle_rest_post(request, table, spec, user_id, owner_id)
    if request.method == "DELETE":
        return _handle_rest_delete(request, table, spec, user_id, owner_id)

    return JsonResponse({"error": "method_not_allowed"}, status=405)


def _handle_rest_get(
    request: HttpRequest,
    table: str,
    spec: dict[str, Any],
    user_id: int,
    owner_id: str,
) -> HttpResponse:
    existing_cols = _get_existing_columns(table, spec["columns"])
    order_clause = ""
    order_param = request.GET.get("order", "").strip()
    if order_param:
        parts = order_param.split(".")
        col = parts[0]
        direction = parts[1].upper() if len(parts) > 1 else "ASC"
        if col in existing_cols and direction in ("ASC", "DESC"):
            order_clause = f" ORDER BY {col} {direction}"

    with connection.cursor() as cur:
        if spec.get("has_user_id") and "user_id" in existing_cols:
            cur.execute(
                f"SELECT * FROM {table} WHERE (owner_id = %s OR (owner_id IS NULL AND user_id = %s)){order_clause};",
                [owner_id, user_id],
            )
        else:
            cur.execute(f"SELECT * FROM {table} WHERE owner_id = %s{order_clause};", [owner_id])
        rows = _rows_to_dicts(cur)
    return JsonResponse(rows, safe=False)


def _handle_rest_post(
    request: HttpRequest,
    table: str,
    spec: dict[str, Any],
    user_id: int,
    owner_id: str,
) -> HttpResponse:
    body = _parse_json_body(request)
    if body is None:
        return JsonResponse({"error": "invalid_json"}, status=400)

    existing_cols = _get_existing_columns(table, spec["columns"])

    # Filtra apenas colunas permitidas e existentes
    data: dict[str, Any] = {k: v for k, v in body.items() if k in existing_cols}

    # Força isolamento de dono (nunca confia no owner_id/user_id arbitrário do cliente)
    if "owner_id" in existing_cols:
        data["owner_id"] = owner_id
    if spec.get("has_user_id") and "user_id" in existing_cols:
        data["user_id"] = user_id

    # core_settings exige NOT NULL em preco_gasolina e consumo_km_l no Postgres
    if table == "core_settings":
        if "preco_gasolina" in existing_cols and data.get("preco_gasolina") is None:
            data["preco_gasolina"] = 0.0
        if "consumo_km_l" in existing_cols and data.get("consumo_km_l") is None:
            data["consumo_km_l"] = 0.0

    if not data:
        return JsonResponse({"error": "empty_payload"}, status=400)

    prefer = request.headers.get("Prefer", "")
    merge_duplicates = "resolution=merge-duplicates" in prefer
    on_conflict_raw = request.GET.get("on_conflict", "").strip()

    conflict_cols: tuple[str, ...] | None = None
    if merge_duplicates and on_conflict_raw:
        requested = tuple(c.strip() for c in on_conflict_raw.split(",") if c.strip())
        if requested not in spec["on_conflict"]:
            return JsonResponse({"error": "invalid_on_conflict", "message": "Chave on_conflict não permitida."}, status=400)
        conflict_cols = requested

    cols = list(data.keys())
    values = [data[c] for c in cols]
    cols_sql = ", ".join(cols)
    placeholders = ", ".join(["%s"] * len(cols))

    if conflict_cols:
        conflict_sql = ", ".join(conflict_cols)
        update_cols = [c for c in cols if c not in conflict_cols and c != "id"]
        if update_cols:
            set_sql = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        else:
            # No-op update para garantir RETURNING * mesmo quando todas as colunas fazem parte da chave
            set_sql = "owner_id = EXCLUDED.owner_id"
        # WHERE na cláusula DO UPDATE impede sobrescrever registro de outro owner_id
        sql = (
            f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict_sql}) DO UPDATE SET {set_sql} "
            f"WHERE {table}.owner_id = %s "
            f"RETURNING *;"
        )
        params = values + [owner_id]
    else:
        sql = f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders}) RETURNING *;"
        params = values

    try:
        with connection.cursor() as cur:
            cur.execute(sql, params)
            rows = _rows_to_dicts(cur)
    except IntegrityError as exc:
        logger.warning("IntegrityError em POST /rest/v1/%s: %s", table, exc)
        return JsonResponse({"error": "conflict", "message": "Conflito de integridade ao gravar registro."}, status=409)

    if not rows:
        # Conflito contra linha pertencente a outro owner_id (bloqueado pelo WHERE)
        return JsonResponse({"error": "forbidden", "message": "Registro não pertence ao usuário autenticado."}, status=403)

    return JsonResponse(rows, safe=False, status=201)


def _handle_rest_delete(
    request: HttpRequest,
    table: str,
    spec: dict[str, Any],
    user_id: int,
    owner_id: str,
) -> HttpResponse:
    id_filter = request.GET.get("id", "").strip()
    if not id_filter.startswith("eq."):
        return JsonResponse({"error": "invalid_filter", "message": "Filtro id=eq.<id> obrigatório."}, status=400)
    raw_id = id_filter[3:]
    try:
        row_id = int(raw_id)
    except ValueError:
        return JsonResponse({"error": "invalid_id"}, status=400)

    existing_cols = _get_existing_columns(table, spec["columns"])
    with connection.cursor() as cur:
        if spec.get("has_user_id") and "user_id" in existing_cols:
            cur.execute(
                f"DELETE FROM {table} WHERE id = %s AND (owner_id = %s OR (owner_id IS NULL AND user_id = %s));",
                [row_id, owner_id, user_id],
            )
        else:
            cur.execute(f"DELETE FROM {table} WHERE id = %s AND owner_id = %s;", [row_id, owner_id])
    return HttpResponse(status=204)
