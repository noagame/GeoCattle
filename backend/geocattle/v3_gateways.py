"""Endpoints y lógica de inventario e historial de gateways LoRa V3."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from .audit_log import audit
from .db import get_db
from .farm_access import farm_scope, owner
from .gateway_detection import check_gateway_eui, ensure_node_available, lock_gateway_farm
from .security import current_user
from .v3_schemas import GatewayArchiveIn, GatewayIn, GatewayPatch, listing
from .v3_security import execute, one, rows

router = APIRouter(prefix='/api/v1/v3', tags=['Role workspaces V3'])

GATEWAY_FIELDS = (
    'g.id,g.farm_id,g.gateway_eui,g.node_id,g.name,g.status,g.installed_at,g.last_seen_at,'
    'g.archived_at,g.archived_by,g.version,ST_X(g.position) AS longitude,ST_Y(g.position) AS latitude'
)


def gateway_record(db, ident, user, lock=False):
    result = one(
        db,
        f'SELECT {GATEWAY_FIELDS} FROM gateways g WHERE g.id=:i AND g.farm_id=:f'
        + (' FOR UPDATE OF g' if lock else ''),
        i=ident,
        f=farm_scope(user),
    )
    if not result:
        raise HTTPException(403, 'Gateway no autorizado en este predio')
    return result


@router.get('/gateways')
def gateways(include_archived: bool = False, user=Depends(current_user), db=Depends(get_db, scope='function')):
    return listing(
        rows(
            db,
            f'SELECT {GATEWAY_FIELDS} FROM gateways g WHERE g.farm_id=:f AND (:include OR g.archived_at IS NULL) ORDER BY g.name,g.id',
            f=farm_scope(user),
            include=include_archived,
        )
    )


@router.get('/gateways/{ident}')
def gateway_detail(ident: UUID, user=Depends(current_user), db=Depends(get_db, scope='function')):
    result = gateway_record(db, ident, user)
    result['reception_count'] = one(
        db,
        'SELECT count(*) AS count FROM telemetry_receptions WHERE farm_id=:f AND gateway_id=:i',
        f=farm_scope(user),
        i=ident,
    )['count']
    return result


@router.get('/gateways/{ident}/receptions')
def gateway_receptions(
    ident: UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    gateway_record(db, ident, user)
    params = {'f': farm_scope(user), 'i': ident, 'limit': limit, 'offset': offset}
    total = one(
        db,
        'SELECT count(*) AS count FROM telemetry_receptions WHERE farm_id=:f AND gateway_id=:i',
        **params,
    )['count']
    items = rows(
        db,
        """SELECT r.telemetry_id,r.gateway_id,r.received_at AS reception_at,r.rssi_dbm,r.snr_db,
        t.observed_at,t.received_at AS server_received_at,t.device_id,t.animal_id,t.source,d.hardware_id
        FROM telemetry_receptions r JOIN telemetry t ON t.id=r.telemetry_id AND t.farm_id=r.farm_id
        JOIN devices d ON d.id=t.device_id AND d.farm_id=r.farm_id
        WHERE r.farm_id=:f AND r.gateway_id=:i ORDER BY r.received_at DESC,r.telemetry_id DESC LIMIT :limit OFFSET :offset""",
        **params,
    )
    return {'items': items, 'total': total}


@router.post('/gateways', status_code=201)
def create_gateway(body: GatewayIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    return insert_gateway(db, user, body.gateway_eui, body.name, body.longitude, body.latitude)


def insert_gateway(db, user, gateway_eui, name, longitude, latitude, node_id=None, candidate_id=None):
    farm = farm_scope(user)
    lock_gateway_farm(db, farm)
    check_gateway_eui(db, gateway_eui)
    if node_id is not None:
        ensure_node_available(db, farm, node_id, candidate_id=candidate_id)
    inserted = one(
        db,
        """INSERT INTO gateways(farm_id,gateway_eui,node_id,node_linked_at,name,position,status,installed_at)
        VALUES(:f,:e,:node,CASE WHEN CAST(:node AS smallint) IS NOT NULL THEN now() END,
          :n,ST_SetSRID(ST_Point(CAST(:lon AS double precision),CAST(:lat AS double precision)),4326),'installed',now())
        ON CONFLICT DO NOTHING RETURNING id""",
        f=farm,
        e=gateway_eui,
        node=node_id,
        n=name,
        lon=longitude,
        lat=latitude,
    )
    if not inserted:
        check_gateway_eui(db, gateway_eui)
        raise HTTPException(409, 'El nodo de radio ya está ocupado en este predio')
    result = gateway_record(db, inserted['id'], user)
    audit(db, user, 'create', 'gateway', result['id'], after=result)
    return result


@router.patch('/gateways/{ident}')
def update_gateway(ident: UUID, body: GatewayPatch, user=Depends(owner), db=Depends(get_db, scope='function')):
    farm = farm_scope(user)
    lock_gateway_farm(db, farm)
    before = gateway_record(db, ident, user, True)
    if before['archived_at']:
        raise HTTPException(409, 'Un gateway archivado conserva su historial y no se puede editar')
    if before['version'] != body.expected_version:
        raise HTTPException(409, 'El gateway cambió; recarga su versión antes de guardar')
    changes = body.model_dump(exclude_unset=True, exclude={'expected_version'})
    if not any(before[key] != value for key, value in changes.items()):
        return before
    node = changes.get('node_id', before['node_id'])
    if node != before['node_id']:
        if before['node_id'] is not None:
            raise HTTPException(409, 'El nodo de un gateway vinculado no se puede cambiar')
        ensure_node_available(db, farm, node, gateway_id=ident)
    execute(
        db,
        """UPDATE gateways SET name=:name,status=:status,node_id=:node,
        node_linked_at=CASE WHEN node_id IS DISTINCT FROM CAST(:node AS smallint) THEN now() ELSE node_linked_at END,
        position=CASE WHEN :move THEN ST_SetSRID(ST_Point(CAST(:lon AS double precision),CAST(:lat AS double precision)),4326) ELSE position END,
        version=version+1 WHERE id=:i AND farm_id=:f""",
        name=changes.get('name', before['name']),
        status=changes.get('status', before['status']),
        move='latitude' in changes,
        lon=changes.get('longitude'),
        lat=changes.get('latitude'),
        i=ident,
        f=farm,
        node=node,
    )
    result = gateway_record(db, ident, user)
    audit(db, user, 'update', 'gateway', ident, before=before, after=result)
    if node != before['node_id']:
        candidate = one(
            db,
            """UPDATE gateway_candidates SET status='approved', resolved_at=now(), resolved_by=:actor,
            gateway_id=:gateway WHERE farm_id=:farm AND node_id=:node AND status='pending' AND source='radio' RETURNING *""",
            actor=user.id,
            gateway=ident,
            farm=farm,
            node=node,
        )
        if candidate:
            audit(db, user, 'approve', 'gateway_candidate', candidate['id'], after=candidate)
    return result


@router.delete('/gateways/{ident}')
def archive_gateway(ident: UUID, body: GatewayArchiveIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    lock_gateway_farm(db, farm_scope(user))
    before = gateway_record(db, ident, user, True)
    if before['archived_at']:
        return before
    if before['version'] != body.expected_version:
        raise HTTPException(409, 'El gateway cambió; recarga antes de archivar')
    execute(
        db,
        'UPDATE gateways SET archived_at=now(),archived_by=:u,version=version+1 WHERE id=:i AND farm_id=:f',
        u=user.id,
        i=ident,
        f=farm_scope(user),
    )
    result = gateway_record(db, ident, user)
    audit(db, user, 'archive', 'gateway', ident, before=before, after=result)
    return result
