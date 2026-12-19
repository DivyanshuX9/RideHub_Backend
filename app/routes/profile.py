from datetime import datetime, timezone
import uuid
from typing import Any, Optional
import httpx
from fastapi import APIRouter, Header, HTTPException, Request

from app.database import rest, supabase_headers
from app.http_client import managed_http_client
from app.models.schemas import (
    ProfileResponse,
    ProfileUpdateRequest,
    SavedLocationCreate,
    SavedLocationResponse,
    SavedLocationUpdate,
)
from app.routes.auth import verify_token

router = APIRouter(prefix="/profile", tags=["profile"])

MAX_SAVED_LOCATIONS = 25


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_authenticated_user(
    request: Request,
    x_user_id: Optional[str] = None,
    authorization: Optional[str] = None,
) -> str:
    """Strictly authenticate caller via Bearer token or session_token cookie."""
    token: Optional[str] = None
    if authorization:
        parts = authorization.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            candidate = parts[1].strip()
            if candidate:
                token = candidate

    if not token:
        cookie_val = (request.cookies.get("session_token") or "").strip()
        if cookie_val:
            token = cookie_val

    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    caller_id = verify_token(token)
    if not caller_id or caller_id == "guest":
        raise HTTPException(status_code=401, detail="Authentication required")

    if x_user_id is not None and x_user_id.strip() and x_user_id.strip() != caller_id:
        raise HTTPException(status_code=403, detail="X-User-Id does not match authenticated token")

    return caller_id


def _validate_location_uuid(location_id: str) -> str:
    try:
        parsed = uuid.UUID((location_id or "").strip())
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Invalid location_id UUID")
    return str(parsed)


def _to_saved_location_response(row: dict[str, Any]) -> SavedLocationResponse:
    return SavedLocationResponse(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        label=str(row["label"]),
        address=str(row["address"]),
        lat=float(row["lat"]),
        lon=float(row["lon"]),
        is_primary=bool(row.get("is_primary", False)),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


async def _supabase_request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    try:
        res = await client.request(
            method=method,
            url=rest(path),
            params=params,
            json=body,
            headers=supabase_headers(),
        )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Database connection unavailable")

    data: Any = None
    if res.text:
        try:
            data = res.json()
        except ValueError:
            data = None
    return res.status_code, data


async def _fetch_saved_locations(client: httpx.AsyncClient, user_id: str) -> list[dict[str, Any]]:
    status, data = await _supabase_request(
        client,
        "GET",
        "saved_locations",
        params={
            "user_id": f"eq.{user_id}",
            "order": "is_primary.desc,updated_at.desc,created_at.asc",
        },
    )
    if status != 200 or not isinstance(data, list):
        raise HTTPException(status_code=500, detail="Failed to fetch saved locations")
    return data


async def _restore_primary(
    client: httpx.AsyncClient,
    user_id: str,
    prev_primary_id: Optional[str],
) -> None:
    if not prev_primary_id:
        return
    try:
        await _supabase_request(
            client,
            "PATCH",
            "saved_locations",
            params={"id": f"eq.{prev_primary_id}", "user_id": f"eq.{user_id}"},
            body={"is_primary": True, "updated_at": _utc_now_iso()},
        )
    except HTTPException:
        pass


async def _promote_to_primary(
    client: httpx.AsyncClient,
    user_id: str,
    location_id: str,
    prev_primary_id: Optional[str] = None,
) -> dict[str, Any]:
    """
    Atomically promote location_id to primary for user_id via Postgres RPC
    (retrying once on 409 conflict), with safe REST clear-then-set fallback
    (1 retry on 409 + prev_primary_id recovery).
    """
    rpc_status = 500
    rpc_data: Any = None
    for rpc_attempt in range(2):
        rpc_status, rpc_data = await _supabase_request(
            client,
            "POST",
            "rpc/set_primary_saved_location",
            body={"p_user_id": user_id, "p_location_id": location_id},
        )
        if rpc_status == 409 and rpc_attempt == 0:
            continue
        break

    if rpc_status in (200, 201) and isinstance(rpc_data, list) and rpc_data:
        return rpc_data[0]

    if rpc_status == 409:
        raise HTTPException(status_code=409, detail="Concurrent primary location update conflict")

    if rpc_status not in (400, 404, 405, 501):
        raise HTTPException(status_code=500, detail="Failed to set primary saved location")

    # REST fallback: discover prev_primary_id if caller did not supply it
    if prev_primary_id is None:
        g_status, g_data = await _supabase_request(
            client,
            "GET",
            "saved_locations",
            params={"user_id": f"eq.{user_id}", "is_primary": "eq.true", "select": "id"},
        )
        if g_status == 200 and isinstance(g_data, list):
            for r in g_data:
                rid = str(r.get("id", ""))
                if rid and rid != location_id:
                    prev_primary_id = rid
                    break

    now_iso = _utc_now_iso()
    patch_payload = {"is_primary": True, "updated_at": now_iso}

    for attempt in range(2):
        clear_status, _ = await _supabase_request(
            client,
            "PATCH",
            "saved_locations",
            params={
                "user_id": f"eq.{user_id}",
                "is_primary": "eq.true",
                "id": f"neq.{location_id}",
            },
            body={"is_primary": False, "updated_at": _utc_now_iso()},
        )
        if clear_status not in (200, 204):
            if attempt == 0:
                continue
            raise HTTPException(status_code=500, detail="Failed to clear previous primary location")

        set_status, set_data = await _supabase_request(
            client,
            "PATCH",
            "saved_locations",
            params={"id": f"eq.{location_id}", "user_id": f"eq.{user_id}"},
            body=patch_payload,
        )
        if set_status == 409 and attempt == 0:
            continue
        if set_status in (200, 201) and isinstance(set_data, list) and set_data:
            return set_data[0]
        if set_status == 204:
            r_status, r_data = await _supabase_request(
                client,
                "GET",
                "saved_locations",
                params={"id": f"eq.{location_id}", "user_id": f"eq.{user_id}", "select": "*"},
            )
            if r_status == 200 and isinstance(r_data, list) and r_data:
                return r_data[0]

        await _restore_primary(client, user_id, prev_primary_id)
        raise HTTPException(status_code=500, detail="Failed to set primary saved location")

    await _restore_primary(client, user_id, prev_primary_id)
    raise HTTPException(status_code=500, detail="Failed to set primary saved location")


@router.get("", response_model=ProfileResponse)
@router.get("/", response_model=ProfileResponse, include_in_schema=False)
async def get_profile(
    request: Request,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_authenticated_user(request, x_user_id, authorization)
    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        u_status, u_data = await _supabase_request(
            client,
            "GET",
            "users",
            params={"id": f"eq.{caller_id}", "select": "id,username,display_name,created_at"},
        )
        if u_status != 200 or not isinstance(u_data, list):
            raise HTTPException(status_code=500, detail="Failed to fetch profile")
        if not u_data:
            raise HTTPException(status_code=404, detail="User not found")
        user_row = u_data[0]
        loc_rows = await _fetch_saved_locations(client, caller_id)

    return ProfileResponse(
        id=str(user_row["id"]),
        username=str(user_row["username"]),
        display_name=user_row.get("display_name"),
        created_at=user_row.get("created_at"),
        saved_locations=[_to_saved_location_response(row) for row in loc_rows],
    )


@router.patch("", response_model=ProfileResponse)
@router.patch("/", response_model=ProfileResponse, include_in_schema=False)
async def update_profile(
    request: Request,
    body: ProfileUpdateRequest,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_authenticated_user(request, x_user_id, authorization)
    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        u_status, u_data = await _supabase_request(
            client,
            "PATCH",
            "users",
            params={"id": f"eq.{caller_id}"},
            body={"display_name": body.display_name},
        )
        if u_status not in (200, 204):
            raise HTTPException(status_code=500, detail="Failed to update profile")

        user_row: Optional[dict[str, Any]] = None
        if u_status == 200 and isinstance(u_data, list):
            if not u_data:
                raise HTTPException(status_code=404, detail="User not found")
            user_row = u_data[0]
        else:
            g_status, g_data = await _supabase_request(
                client,
                "GET",
                "users",
                params={"id": f"eq.{caller_id}", "select": "id,username,display_name,created_at"},
            )
            if g_status != 200 or not isinstance(g_data, list):
                raise HTTPException(status_code=500, detail="Failed to fetch updated profile")
            if not g_data:
                raise HTTPException(status_code=404, detail="User not found")
            user_row = g_data[0]

        loc_rows = await _fetch_saved_locations(client, caller_id)

    return ProfileResponse(
        id=str(user_row["id"]),
        username=str(user_row["username"]),
        display_name=user_row.get("display_name"),
        created_at=user_row.get("created_at"),
        saved_locations=[_to_saved_location_response(row) for row in loc_rows],
    )


@router.get("/locations", response_model=list[SavedLocationResponse])
async def list_saved_locations(
    request: Request,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_authenticated_user(request, x_user_id, authorization)
    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        rows = await _fetch_saved_locations(client, caller_id)
    return [_to_saved_location_response(row) for row in rows]


@router.post("/locations", response_model=SavedLocationResponse, status_code=201)
async def create_saved_location(
    request: Request,
    body: SavedLocationCreate,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_authenticated_user(request, x_user_id, authorization)
    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        # Check 25-location cap BEFORE modifying any existing primary row
        c_status, existing = await _supabase_request(
            client,
            "GET",
            "saved_locations",
            params={"user_id": f"eq.{caller_id}", "select": "id,is_primary"},
        )
        if c_status != 200 or not isinstance(existing, list):
            raise HTTPException(status_code=500, detail="Failed to inspect saved locations")
        if len(existing) >= MAX_SAVED_LOCATIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum of {MAX_SAVED_LOCATIONS} saved locations allowed",
            )

        prev_primary_id = next(
            (str(r["id"]) for r in existing if r.get("is_primary") and r.get("id")),
            None,
        )

        new_id = str(uuid.uuid4())
        now_iso = _utc_now_iso()
        insert_payload = {
            "id": new_id,
            "user_id": caller_id,
            "label": body.label,
            "address": body.address,
            "lat": body.lat,
            "lon": body.lon,
            "is_primary": False,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        ins_status, ins_data = await _supabase_request(
            client,
            "POST",
            "saved_locations",
            body=insert_payload,
        )
        if ins_status not in (200, 201) or not isinstance(ins_data, list) or not ins_data:
            raise HTTPException(status_code=500, detail="Failed to create saved location")

        created_row = ins_data[0]
        if body.is_primary:
            try:
                created_row = await _promote_to_primary(
                    client,
                    caller_id,
                    str(created_row["id"]),
                    prev_primary_id=prev_primary_id,
                )
            except HTTPException:
                # Avoid leaving an orphaned non-primary row if primary promotion failed
                try:
                    await _supabase_request(
                        client,
                        "DELETE",
                        "saved_locations",
                        params={"id": f"eq.{created_row['id']}", "user_id": f"eq.{caller_id}"},
                    )
                except HTTPException:
                    pass
                raise

    return _to_saved_location_response(created_row)


@router.patch("/locations/{location_id}", response_model=SavedLocationResponse)
async def update_saved_location(
    request: Request,
    location_id: str,
    body: SavedLocationUpdate,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_authenticated_user(request, x_user_id, authorization)
    location_uuid = _validate_location_uuid(location_id)

    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        # Verify target row exists & belongs to caller BEFORE modifying any primary row
        g_status, g_data = await _supabase_request(
            client,
            "GET",
            "saved_locations",
            params={"id": f"eq.{location_uuid}", "user_id": f"eq.{caller_id}", "select": "*"},
        )
        if g_status != 200 or not isinstance(g_data, list):
            raise HTTPException(status_code=500, detail="Failed to fetch saved location")
        if not g_data:
            raise HTTPException(status_code=404, detail="Saved location not found")
        existing_row = g_data[0]

        update_fields: dict[str, Any] = {}
        if body.label is not None:
            update_fields["label"] = body.label
        if body.address is not None:
            update_fields["address"] = body.address
        if body.lat is not None and body.lon is not None:
            update_fields["lat"] = body.lat
            update_fields["lon"] = body.lon

        if body.is_primary is True:
            # Apply field updates BEFORE promoting via RPC so a failing field update
            # never leaves is_primary=True committed.
            if update_fields:
                pre_patch = {**update_fields, "updated_at": _utc_now_iso()}
                p_status, p_data = await _supabase_request(
                    client,
                    "PATCH",
                    "saved_locations",
                    params={"id": f"eq.{location_uuid}", "user_id": f"eq.{caller_id}"},
                    body=pre_patch,
                )
                if p_status not in (200, 201, 204):
                    raise HTTPException(status_code=500, detail="Failed to update saved location")
                if p_status == 200 and isinstance(p_data, list) and not p_data:
                    raise HTTPException(status_code=404, detail="Saved location not found")

            updated_row = await _promote_to_primary(
                client,
                caller_id,
                location_uuid,
            )
            return _to_saved_location_response(updated_row)

        if body.is_primary is False:
            update_fields["is_primary"] = False

        if not update_fields:
            return _to_saved_location_response(existing_row)

        update_fields["updated_at"] = _utc_now_iso()
        p_status, p_data = await _supabase_request(
            client,
            "PATCH",
            "saved_locations",
            params={"id": f"eq.{location_uuid}", "user_id": f"eq.{caller_id}"},
            body=update_fields,
        )
        if p_status not in (200, 201, 204):
            raise HTTPException(status_code=500, detail="Failed to update saved location")
        if isinstance(p_data, list) and p_data:
            return _to_saved_location_response(p_data[0])
        if p_status == 200 and isinstance(p_data, list) and not p_data:
            raise HTTPException(status_code=404, detail="Saved location not found")

        return _to_saved_location_response({**existing_row, **update_fields})


@router.delete("/locations/{location_id}")
async def delete_saved_location(
    request: Request,
    location_id: str,
    x_user_id: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
):
    caller_id = _resolve_authenticated_user(request, x_user_id, authorization)
    location_uuid = _validate_location_uuid(location_id)

    async with managed_http_client(timeout=10.0, httpx_module=httpx) as client:
        g_status, g_data = await _supabase_request(
            client,
            "GET",
            "saved_locations",
            params={"id": f"eq.{location_uuid}", "user_id": f"eq.{caller_id}", "select": "id"},
        )
        if g_status != 200 or not isinstance(g_data, list):
            raise HTTPException(status_code=500, detail="Failed to fetch saved location")
        if not g_data:
            raise HTTPException(status_code=404, detail="Saved location not found")

        d_status, _ = await _supabase_request(
            client,
            "DELETE",
            "saved_locations",
            params={"id": f"eq.{location_uuid}", "user_id": f"eq.{caller_id}"},
        )
        if d_status not in (200, 204):
            raise HTTPException(status_code=500, detail="Failed to delete saved location")

    return {"deleted": True, "id": location_uuid}
