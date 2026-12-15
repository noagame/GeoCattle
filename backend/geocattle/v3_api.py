"""Role panels backed by real, tenant-scoped persistence and atomic change review."""
import json
import os
import shutil
from pathlib import Path
import secrets
from datetime import datetime
from typing import Literal
from types import SimpleNamespace
from uuid import UUID,uuid4
from zoneinfo import ZoneInfo
from fastapi import APIRouter,Depends,HTTPException,Query,Request
from pydantic import BaseModel,ConfigDict,Field,field_validator,model_validator
from sqlalchemy import select,text
from . import change_requests as change_rules
from .change_requests import (HEALTH_PRODUCT_POLICIES, PAYLOAD_MODELS, TechnicalPayload, StatusPayload,
    ReportPayload, BatteryPayload, TreatmentPayload, HealthPayload, SchedulePayload)
from .db import get_db
from .gateway_detection import check_gateway_eui, ensure_node_available, lock_gateway_farm
from .invitation_mail import invitation_public_url,invitation_url,queue_acceptance,queue_invitation
from .mirror_api import queue_write
from .mirror_policy import WRITE_DENIED,mirror_write
from .mirror_reads import mark_notice_read,notice_source
from .mirror_replay import replay_for
from .domain import clear_animal_monitoring,end_collar_assignment
from .models import User,Farm,Animal,Assignment,Device,PastureAssignment,RuleSettings,utcnow
from .report_exports import CsvDelimiter,EXPORT_LIMIT,ExportFormat,export_response
from .security import AttemptLimiter, current_user, hash_password, invitation_hash, public_origin, token_hash, verify_password
from . import farm_access as access
from .farm_period import instant_range as query_period
from .farm_access import can,ensure,farm_scope,is_platform_admin,owner,platform_admin,team_manager
from .settings import settings
from .audit_log import audit,global_audit
from .v3_security import VISIBLE_FARM_ENVIRONMENT,farms_for,rows,one,execute
from .v3_operation_auth import require_operation
router=APIRouter(prefix='/api/v1/v3',tags=['Role workspaces V3'])
_enrol_preview_ip_limiter = AttemptLimiter(max_attempts=20, window_seconds=300, max_buckets=10_000)
_enrol_preview_token_limiter = AttemptLimiter(max_attempts=10, window_seconds=300, max_buckets=10_000)
_enrol_ip_limiter = AttemptLimiter(max_attempts=30, window_seconds=300, max_buckets=10_000)
_enrol_token_limiter = AttemptLimiter(max_attempts=10, window_seconds=300, max_buckets=10_000)
_enrol_account_limiter = AttemptLimiter(max_attempts=10, window_seconds=300, max_buckets=10_000)
class Strict(BaseModel):model_config=ConfigDict(extra='forbid')
class ProfileIn(Strict):
    full_name:str=Field(min_length=1,max_length=150)
    phone:str|None=Field(default=None,max_length=40)
class FarmIn(Strict):
    name:str=Field(min_length=1,max_length=150)
    rup:str|None=Field(default=None,max_length=30)
    address:str|None=Field(default=None,max_length=300)
class FarmPatch(Strict):
    name:str|None=Field(default=None,min_length=1,max_length=150)
    rup:str|None=Field(default=None,max_length=30)
    address:str|None=Field(default=None,max_length=300)
    active:bool|None=None
class OwnerIn(Strict):
    email:str=Field(min_length=5,max_length=254,pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
    full_name:str=Field(min_length=1,max_length=150)
    password:str=Field(min_length=12,max_length=256)
    max_farms:int=Field(default=1,ge=1,le=1000)
class OwnerPatch(Strict):
    active:bool|None=None
    full_name:str|None=Field(default=None,min_length=1,max_length=150)
    max_farms:int|None=Field(default=None,ge=1,le=1000)

class OwnerConversion(Strict):
    max_farms:int=Field(default=1,ge=1,le=1000)
class InviteIn(Strict):
    email:str=Field(min_length=5,max_length=254,pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
    role_code:Literal['worker','veterinarian']
    farm_ids:list[UUID]|None=Field(default=None,min_length=1,max_length=1000)
class EnrolTokenIn(Strict):
    token:str=Field(min_length=20,max_length=200)
class EnrolIn(EnrolTokenIn):
    password:str=Field(min_length=1,max_length=256)
    full_name:str|None=Field(default=None,min_length=1,max_length=150)
class MembershipPatch(Strict):
    role_code:Literal['worker','veterinarian']|None=None
    active:bool|None=None
class TrustIn(Strict):
    membership_id:UUID
    action:Literal['animal_status','animal_report','health_record','battery_replacement']
class DecisionIn(Strict):
    decision:Literal['approved','rejected']
    reason:str|None=Field(default=None,max_length=2000)
class ChangeIn(Strict):
    action:Literal['animal_profile','animal_status','animal_report','health_record','battery_replacement','health_schedule']
    animal_id:UUID|None=None
    device_id:UUID|None=None
    expected_version:int|None=Field(default=None,ge=1)
    payload:dict
    idempotency_key:UUID
class GatewayIn(Strict):
    gateway_eui:str=Field(pattern=r'^[0-9a-fA-F]{16}$')
    name:str=Field(min_length=1,max_length=150)
    longitude:float=Field(ge=-180,le=180,allow_inf_nan=False,strict=True)
    latitude:float=Field(ge=-90,le=90,allow_inf_nan=False,strict=True)
    @field_validator('gateway_eui')
    @classmethod
    def normalize_eui(cls,value):return value.lower()
    @field_validator('name')
    @classmethod
    def nonblank_name(cls,value):
        value=value.strip()
        if not value:raise ValueError('Nombre requerido')
        return value
class GatewayPatch(Strict):
    expected_version:int=Field(ge=1)
    name:str|None=Field(default=None,min_length=1,max_length=150)
    status:Literal['installed','maintenance','retired']|None=None
    longitude:float|None=Field(default=None,ge=-180,le=180,allow_inf_nan=False,strict=True)
    latitude:float|None=Field(default=None,ge=-90,le=90,allow_inf_nan=False,strict=True)
    node_id:int|None=Field(default=None,strict=True,ge=1,le=2)
    @model_validator(mode='after')
    def valid_changes(self):
        changes=self.model_fields_set-{'expected_version'}
        if any(getattr(self,key) is None for key in changes):raise ValueError('Los campos enviados no pueden ser nulos')
        if ('latitude' in changes)!=('longitude' in changes):raise ValueError('Latitud y longitud se actualizan juntas')
        if self.name is not None:
            self.name=self.name.strip()
            if not self.name:raise ValueError('Nombre requerido')
        return self
class GatewayArchiveIn(Strict):
    expected_version:int=Field(ge=1)
    confirm:Literal[True]


def listing(data):return {'items':data,'total':len(data)}
def owned_account(db,user):
    result=one(db,'SELECT * FROM owner_accounts WHERE owner_user_id=:u AND active FOR UPDATE',u=user.id)
    if not result:raise HTTPException(403,'Cuenta de dueño no disponible')
    return result

def membership(db,user):
    return one(db,'SELECT * FROM farm_memberships WHERE user_id=:u AND farm_id=:f AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now())',u=user.id,f=farm_scope(user))

def active_holding(db,animal_id,farm_id):
    result=one(db,'SELECT * FROM animal_holdings WHERE animal_id=:a AND farm_id=:f AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now()) FOR UPDATE',a=animal_id,f=farm_id)
    if not result:raise HTTPException(403,'Animal sin permanencia vigente en este predio')
    return result

def notify(db,farm_id,recipient,message,request_id=None,schedule_id=None):
    execute(db,"INSERT INTO notifications(id,farm_id,recipient_id,request_id,schedule_id,channel,status,message,next_attempt_at,created_at) VALUES(:i,:f,:u,:r,:s,'in_app','pending',:m,now(),now())",i=uuid4(),f=farm_id,u=recipient,r=request_id,s=schedule_id,m=message)

def owner_id(db,farm_id):
    result=one(db,'SELECT a.owner_user_id FROM farms f JOIN owner_accounts a ON a.id=f.account_id WHERE f.id=:f',f=farm_id)
    return result['owner_user_id'] if result else None



@router.get('/profile')
def profile(user=Depends(current_user)):
    return {k:getattr(user,k) for k in ('id','username','email','full_name','phone')}
@router.patch('/profile')
def update_profile(body:ProfileIn,user=Depends(current_user),db=Depends(get_db,scope='function')):
    dbuser=db.get(User,user.id);dbuser.full_name=body.full_name;dbuser.phone=body.phone;dbuser.version+=1
    audit(db,user,'profile_update','user',user.id,after=body.model_dump())
    return {**profile(user),**body.model_dump()}

@router.get('/farms')
def farms(user=Depends(current_user),db=Depends(get_db,scope='function')):
    if user.base_role=='admin':
        return listing(rows(db,f'SELECT id,account_id,name,rup,address,active,timezone FROM farms f WHERE {VISIBLE_FARM_ENVIRONMENT} ORDER BY name',env=settings_env()))
    if user.base_role=='owner':
        return listing(rows(db,f'SELECT f.id,f.account_id,f.name,f.rup,f.address,f.active,f.timezone FROM farms f JOIN owner_accounts a ON a.id=f.account_id WHERE a.owner_user_id=:u AND a.active AND {VISIBLE_FARM_ENVIRONMENT} ORDER BY f.name',u=user.id,env=settings_env()))
    ids=[f['id'] for f in user.farms]
    if not ids:return listing([])
    return listing(rows(db,'SELECT id,account_id,name,rup,address,active,timezone FROM farms WHERE id=ANY(:ids) ORDER BY name',ids=ids))
@router.post('/farms',status_code=201)
def create_farm(body:FarmIn,user=Depends(owner),db=Depends(get_db,scope='function')):
    if user.base_role=='admin':raise HTTPException(422,'Crea predios desde el contexto de una cuenta dueña')
    account=owned_account(db,user)
    count=one(db,'SELECT count(*) AS n FROM farms WHERE account_id=:a AND active AND NOT is_demonstration_farm(id,environment)',a=account['id'])['n']
    if count>=account['max_farms']:raise HTTPException(409,'Se alcanzó el cupo de predios autorizado')
    farm=Farm(id=uuid4(),name=body.name,environment=settings_env(),account_id=account['id'],rup=body.rup,address=body.address,active=True)
    db.add(farm);db.flush();db.add(RuleSettings(farm_id=farm.id));execute(db,"INSERT INTO farm_features(farm_id,feature_code) SELECT :f,code FROM features WHERE code<>'fma'",f=farm.id);audit(db,user,'create','farm',farm.id,after=body.model_dump())
    return {'id':farm.id,**body.model_dump(),'active':True}
@router.patch('/farms/{ident}')
def update_farm(ident:UUID,body:FarmPatch,user=Depends(owner),db=Depends(get_db,scope='function')):
    farm=db.get(Farm,ident)
    permitted=farm and one(db,f'SELECT id FROM farms f WHERE id=:f AND {VISIBLE_FARM_ENVIRONMENT}',f=ident,env=settings_env()) and (user.base_role=='admin' or one(db,'SELECT id FROM owner_accounts WHERE id=:a AND owner_user_id=:u AND active',a=farm.account_id,u=user.id))
    if not permitted:raise HTTPException(403,'Predio no autorizado')
    changes=body.model_dump(exclude_unset=True)
    if changes.get('active') is False and one(db,'SELECT id FROM assignments WHERE farm_id=:f AND valid_to IS NULL LIMIT 1',f=ident):raise HTTPException(409,'Cierra las asignaciones antes de desactivar el predio')
    for k,v in changes.items():
        if k in ('name','active') and v is None:raise HTTPException(422,'Nombre y estado no pueden ser nulos')
        setattr(farm,k,v)
    audit(db,user,'update','farm',ident,after=changes)
    return {'id':farm.id,'name':farm.name,'rup':farm.rup,'address':farm.address,'active':farm.active}

def settings_env():
    return settings().visible_farm_environment

@router.get('/admin/owners')
def owners(user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    return listing(rows(db,'SELECT a.*,u.email,u.username,u.full_name,u.active AS user_active FROM owner_accounts a JOIN users u ON u.id=a.owner_user_id ORDER BY a.created_at DESC'))
@router.post('/admin/owners',status_code=201)
@mirror_write('admin_order', sealed=('password',))
def create_owner(body:OwnerIn,request:Request,user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    email=body.email.strip().lower()
    identity=User(id=uuid4(),username=email,email=email,full_name=body.full_name,password_hash=hash_password(body.password),role='owner',active=True,farm_id=None)
    db.add(identity);db.flush();ident=uuid4()
    execute(db,'INSERT INTO owner_accounts(id,owner_user_id,display_name,max_farms) VALUES(:i,:u,:n,:m)',i=ident,u=identity.id,n=body.full_name,m=body.max_farms)
    global_audit(db,user,'create_owner','owner_account',ident,after={'email':email,'max_farms':body.max_farms})
    return {'id':ident,'owner_user_id':identity.id,'email':email,'full_name':body.full_name,'max_farms':body.max_farms,'active':True}
@router.patch('/admin/owners/{ident}')
@mirror_write('admin_order')
def change_owner(ident:UUID,body:OwnerPatch,request:Request,user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    account=one(db,'SELECT * FROM owner_accounts WHERE id=:i FOR UPDATE',i=ident)
    if not account:raise HTTPException(404,'Cuenta no encontrada')
    if body.max_farms is not None:
        count=one(db,'SELECT count(*) n FROM farms WHERE account_id=:i AND active AND NOT is_demonstration_farm(id,environment)',i=ident)['n']
        if body.max_farms<count:raise HTTPException(409,'El cupo no puede ser menor que los predios activos')
        execute(db,'UPDATE owner_accounts SET max_farms=:m WHERE id=:i',m=body.max_farms,i=ident)
    if body.active is not None:
        execute(db,'UPDATE owner_accounts SET active=:v WHERE id=:i',v=body.active,i=ident)
        execute(db,'UPDATE users SET active=:v WHERE id=:u',v=body.active,u=account['owner_user_id'])
        if not body.active:execute(db,'UPDATE login_sessions SET revoked_at=now() WHERE user_id=:u',u=account['owner_user_id'])
    if body.full_name:
        execute(db,'UPDATE users SET full_name=:n WHERE id=:u',n=body.full_name,u=account['owner_user_id'])
        execute(db,'UPDATE owner_accounts SET display_name=:n WHERE id=:i',n=body.full_name,i=ident)
    global_audit(db,user,'update_owner','owner_account',ident,after=body.model_dump(exclude_unset=True))
    return one(db,'SELECT * FROM owner_accounts WHERE id=:i',i=ident)
@router.get('/admin/users')
def admin_users(user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    return listing(rows(db,'SELECT id,username,email,full_name,phone,role,active FROM users ORDER BY username LIMIT 500'))
@router.patch('/admin/users/{ident}')
@mirror_write('admin_order')
def change_user(ident:UUID,body:OwnerPatch,request:Request,user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    target=db.get(User,ident)
    if not target:raise HTTPException(404,'Usuario no encontrado')
    if target.role=='admin' or target.id==user.id:raise HTTPException(403,'Este formulario no modifica administradores')
    if body.full_name:target.full_name=body.full_name
    if body.active is not None:
        target.active=body.active
        if not body.active:execute(db,'UPDATE login_sessions SET revoked_at=now() WHERE user_id=:u',u=ident)
    global_audit(db,user,'update_user','user',ident,after=body.model_dump(exclude_unset=True))
    return {'id':ident,'active':target.active,'full_name':target.full_name}
@router.post('/admin/users/{ident}/owner')
@mirror_write('admin_order')
def convert_to_owner(ident:UUID,body:OwnerConversion,request:Request,user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    # Same identity, new base role: farm memberships and authored history stay untouched.
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    target=one(db,'SELECT id,role,active,full_name,username FROM users WHERE id=:i FOR UPDATE',i=ident)
    if not target:raise HTTPException(404,'Usuario no encontrado')
    if target['role'] in ('admin','owner'):raise HTTPException(409,'La cuenta ya es dueño o administrador')
    if not target['active']:raise HTTPException(409,'Reactiva la cuenta antes de convertirla en dueño')
    account=one(db,'SELECT id FROM owner_accounts WHERE owner_user_id=:u FOR UPDATE',u=ident)
    account_id=account['id'] if account else uuid4()
    if account:
        execute(db,'UPDATE owner_accounts SET active=true,max_farms=:m WHERE id=:i',m=body.max_farms,i=account_id)
    else:
        execute(db,'INSERT INTO owner_accounts(id,owner_user_id,display_name,max_farms) VALUES(:i,:u,:n,:m)',
                i=account_id,u=ident,n=target['full_name'] or target['username'],m=body.max_farms)
    # farm_id NULL: a legacy home farm must never be linked to the new owner account.
    execute(db,"UPDATE users SET role='owner',farm_id=NULL WHERE id=:u",u=ident)
    execute(db,'UPDATE login_sessions SET revoked_at=now() WHERE user_id=:u AND revoked_at IS NULL',u=ident)
    global_audit(db,user,'convert_to_owner','user',ident,before={'role':target['role']},
                 after={'role':'owner','owner_account_id':str(account_id),'max_farms':body.max_farms})
    return {'id':ident,'role':'owner','owner_account_id':account_id,'max_farms':body.max_farms}

@router.get('/admin/kpis')
def kpis(account_id:UUID|None=None,farm_id:UUID|None=None,start:datetime|None=None,end:datetime|None=None,user=Depends(platform_admin),db=Depends(get_db,scope='function')):
    now=utcnow()
    alert_start,alert_end=query_period(start,end,30,now)
    usage_start,usage_end=query_period(start,end,1,now)
    filt=(' AND f.account_id=:a' if account_id else '')+(' AND f.id=:f' if farm_id else ' AND NOT is_demonstration_farm(f.id,f.environment)')
    p={**({'a':account_id} if account_id else {}),**({'f':farm_id} if farm_id else {})}
    if farm_id and not one(db,'SELECT id FROM farms WHERE id=:f'+(' AND account_id=:a' if account_id else ''),**p):raise HTTPException(422,'El predio no pertenece a la cuenta seleccionada')
    count=lambda q:db.execute(text(q),p).scalar_one()
    alerts=rows(db,"SELECT (e.opened_at AT TIME ZONE f.timezone)::date AS day,count(*) AS count FROM events e JOIN farms f ON f.id=e.farm_id WHERE e.opened_at>=:start AND e.opened_at<:end"+filt+' GROUP BY 1 ORDER BY 1',start=alert_start,end=alert_end,**p)
    if account_id or farm_id:
        users_count=count("SELECT count(DISTINCT u.id) FROM users u WHERE u.active AND (EXISTS(SELECT 1 FROM owner_accounts a JOIN farms f ON f.account_id=a.id WHERE a.owner_user_id=u.id"+filt+") OR EXISTS(SELECT 1 FROM farm_memberships m JOIN farms f ON f.id=m.farm_id WHERE m.user_id=u.id AND m.valid_from<=now() AND (m.valid_to IS NULL OR m.valid_to>now())"+filt+"))")
    else:users_count=count('SELECT count(*) FROM users WHERE active')
    usage=one(db,"SELECT count(*) AS requests,count(*) FILTER(WHERE m.status_code>=400) AS error_requests,coalesce(sum(m.request_bytes),0) AS request_bytes,coalesce(sum(m.response_bytes),0) AS response_bytes,percentile_cont(0.95) WITHIN GROUP(ORDER BY m.duration_ms) AS p95_ms FROM request_metrics m LEFT JOIN farms f ON f.id=m.farm_id WHERE m.occurred_at>=:start AND m.occurred_at<:end"+filt,start=usage_start,end=usage_end,**p)
    disk=shutil.disk_usage('/app' if os.path.exists('/app') else '/')
    try:load_1m=os.getloadavg()[0]
    except (AttributeError,OSError,NotImplementedError):load_1m=None
    resources={'database_bytes':db.scalar(text('SELECT pg_database_size(current_database())')),'disk_free_bytes':disk.free,'load_1m':load_1m}
    try:resources['api_rss_bytes']=int(Path('/proc/self/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')
    except (OSError,ValueError,IndexError,AttributeError,NotImplementedError):resources['api_rss_bytes']=None
    return {'generated_at':now,'period':{'start':alert_start,'end':alert_end},'usage_period':{'start':usage_start,'end':usage_end},'usage_24h':usage,'instance_resources':resources,'users':users_count,
      'animals':count('SELECT count(*) FROM animals a JOIN farms f ON f.id=a.farm_id WHERE a.enabled AND EXISTS(SELECT 1 FROM animal_holdings h WHERE h.animal_id=a.id AND h.farm_id=f.id AND h.valid_from<=now() AND (h.valid_to IS NULL OR h.valid_to>now()))'+filt),
      'farms':count('SELECT count(*) FROM farms f WHERE f.active'+filt),'sectors':count('SELECT count(*) FROM sectors s JOIN farms f ON f.id=s.farm_id WHERE s.active'+filt),
      'installed_devices':count('SELECT count(DISTINCT x.device_id) FROM assignments x JOIN farms f ON f.id=x.farm_id WHERE x.valid_from<=now() AND (x.valid_to IS NULL OR x.valid_to>now())'+filt),
      'inventoried_devices':count('SELECT count(*) FROM devices d JOIN farms f ON f.id=d.farm_id WHERE true'+filt),
      'software_modules':count('SELECT count(DISTINCT x.feature_code) FROM farm_features x JOIN farms f ON f.id=x.farm_id WHERE x.enabled'+filt),
      'alerts_by_day':alerts,'requests':usage['requests'],'error_requests':usage['error_requests'],
      'farm_options':rows(db,f'SELECT id,name,account_id FROM farms f WHERE {VISIBLE_FARM_ENVIRONMENT} ORDER BY name,id',env=settings_env()),
      'accounts':rows(db,'SELECT id,display_name FROM owner_accounts ORDER BY display_name,id')}
AUDIT_EXPORT_COLUMNS=('Fecha','Actor','Usuario','Entidad','Identificador','Acción','Predio','Estado anterior','Estado posterior')
def audit_filters(user,q,actor_id,action,entity,farm_id,start,end):
    ensure(user,'audit.read')
    predicates=[];p={}
    if not can(user,'audit.platform'):
        if farm_id and farm_id!=farm_scope(user):raise HTTPException(403,'Predio no autorizado')
        farm_id=farm_scope(user)
        predicates.extend(["a.object_type<>'account_request'", "a.action<>'account_closure_requested'"])
    if farm_id:predicates.append('a.farm_id=:f');p['f']=farm_id
    for name,value,column in [('actor',actor_id,'a.actor_id'),('action',action,'a.action'),('entity',entity,'a.object_type')]:
        if value:predicates.append(column+'=:'+name);p[name]=value
    if start or end:
        period_start,period_end=query_period(start,end,30,utcnow())
        predicates.extend(['a.at>=:start','a.at<:end']);p.update(start=period_start,end=period_end)
    if q and q.strip():
        predicates.append("concat_ws(' ',a.action,a.object_type,a.actor_id::text,u.username,u.full_name) ILIKE :q")
        p['q']='%'+q.strip().replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
    where=' WHERE '+' AND '.join(predicates) if predicates else ''
    return ' FROM audit_log a LEFT JOIN users u ON u.id=a.actor_id'+where,p,farm_id
@router.get('/audit')
def audits(user=Depends(current_user),db=Depends(get_db,scope='function'),limit:int=Query(100,ge=1,le=100),offset:int=Query(0,ge=0),q:str|None=Query(None,max_length=200),actor_id:UUID|None=None,action:str|None=Query(None,max_length=100),entity:str|None=Query(None,max_length=100),farm_id:UUID|None=None,start:datetime|None=None,end:datetime|None=None):
    source,p,farm_id=audit_filters(user,q,actor_id,action,entity,farm_id,start,end)
    data=rows(db,'SELECT a.id,a.farm_id,a.actor_id,a.object_type,a.object_id,a.action,a.at,u.username AS actor_name,u.username AS username,a.before,a.after'+source+' ORDER BY a.at DESC,a.id LIMIT :n OFFSET :offset',n=limit,offset=offset,**p)
    total=one(db,'SELECT count(*) AS n'+source,**p)['n']
    audit(db,user,'read_audit','audit_log',after={'scope': 'farm' if farm_id else 'platform'})
    return {'items':data,'total':total}
@router.get('/audit/export')
def export_audits(format:ExportFormat='xlsx',delimiter:CsvDelimiter='comma',user=Depends(current_user),db=Depends(get_db,scope='function'),q:str|None=Query(None,max_length=200),actor_id:UUID|None=None,action:str|None=Query(None,max_length=100),entity:str|None=Query(None,max_length=100),farm_id:UUID|None=None,start:datetime|None=None,end:datetime|None=None):
    """Download the same audit selection shown on screen, newest first."""
    source,p,farm_id=audit_filters(user,q,actor_id,action,entity,farm_id,start,end)
    total=one(db,'SELECT count(*) AS n'+source,**p)['n']
    if total>EXPORT_LIMIT:raise HTTPException(422,'La auditoría supera las 50.000 filas. Acota el período o los filtros.')
    farm=one(db,'SELECT name,timezone FROM farms WHERE id=:f',f=farm_id) if farm_id else None
    zone=ZoneInfo(farm['timezone'] if farm else 'America/Santiago')
    statement=text("""SELECT a.at,coalesce(u.full_name,u.username,'Servicio del sistema') AS actor,u.username,a.object_type,a.object_id,a.action,
        f.name AS farm_name,a.before,a.after"""+source.replace(' FROM audit_log a',' FROM audit_log a LEFT JOIN farms f ON f.id=a.farm_id',1)+' ORDER BY a.at DESC,a.id').execution_options(yield_per=1000)
    def state(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,default=str) if value is not None else None
    filters=[('Búsqueda',q),('Actor',actor_id),('Acción',action),('Entidad',entity),('Desde',p.get('start')),('Hasta',p.get('end'))]
    metadata=[('Alcance',farm['name'] if farm else 'Plataforma completa'),('Zona horaria',zone.key),('Generado',utcnow()),('Registros',total),
              *[(label,value) for label,value in filters if value]]
    audit(db,user,'export_audit','audit_log',after={'scope':'farm' if farm_id else 'platform','format':format,'rows':total})
    with db.execute(statement,p) as results:
        return export_response(AUDIT_EXPORT_COLUMNS,([r.at,r.actor,r.username,r.object_type,r.object_id,r.action,r.farm_name,state(r.before),state(r.after)] for r in results),
                               format=format,filename='geocattle-auditoria',title='Auditoría',zone=zone,metadata=metadata,delimiter=delimiter)

@router.get('/invitations')
def invitations(view:Literal['main','expired']|None=None,user=Depends(team_manager),db=Depends(get_db,scope='function')):
    return listing(rows(db,"""WITH farm_invitations AS (
        SELECT i.id,i.email,i.role_code,i.expires_at,i.accepted_at,i.revoked_at,i.created_at,
          coalesce(sent.status,'manual') AS email_status, confirmation.status AS acceptance_email_status,
          CASE
            WHEN i.accepted_at IS NOT NULL THEN 'accepted'
            WHEN i.revoked_at IS NOT NULL THEN 'revoked'
            WHEN i.expires_at <= now() THEN 'expired'
            ELSE 'pending'
          END AS status,
          ARRAY(SELECT f.name FROM farms f WHERE f.id=ANY(i.farm_id||i.extra_farm_ids) ORDER BY f.name) AS farm_names
        FROM invitations i
        LEFT JOIN invitation_mail sent ON sent.invitation_id=i.id AND sent.kind='invitation'
        LEFT JOIN invitation_mail confirmation ON confirmation.invitation_id=i.id AND confirmation.kind='accepted'
        WHERE :farm_id=ANY(i.farm_id||i.extra_farm_ids)
      )
      SELECT * FROM farm_invitations
      WHERE CAST(:view AS text) IS NULL
         OR (:view = 'main' AND status <> 'expired')
         OR (:view = 'expired' AND status = 'expired')
      ORDER BY created_at DESC,id DESC LIMIT 100""",farm_id=farm_scope(user),view=view))
@router.post('/invitations',status_code=201)
def invite(body:InviteIn,request:Request,user=Depends(owner),db=Depends(get_db,scope='function')):
    ensure(user,'team.invite')
    require_operation(request,db,user,body.model_dump(mode='json',exclude_unset=True));farm_id=farm_scope(user);token=secrets.token_urlsafe(40);ident=uuid4()
    email = body.email.lower().strip()
    target = invited_account(db, email)
    owned = {farm['id']: farm['name'] for farm in user.farms if farm['role'] == 'owner'}
    farm_ids = list(dict.fromkeys(body.farm_ids or [farm_id]))
    if not owned.keys() >= set(farm_ids):
        raise HTTPException(403, 'Selecciona solo predios activos de tu cuenta')
    current = {farm['id'] for farm in farms_for(db, target)} if target else set()
    if repeated := [owned[i] for i in farm_ids if i in current]:
        raise HTTPException(409, f"Esta persona ya tiene acceso a {', '.join(repeated)}. Invítala solo a los demás predios o modifica su perfil en Colaboradores.")
    if farm_id not in farm_ids:
        farm_id = farm_ids[0]
    execute(db,"INSERT INTO invitations(id,farm_id,email,role_code,token_hash,invited_by,expires_at,extra_farm_ids) VALUES(:i,:f,:e,:r,:t,:u,now()+interval '48 hours',CAST(:x AS uuid[]))",i=ident,f=farm_id,x=[i for i in farm_ids if i!=farm_id],e=email,r=body.role_code,t=invitation_hash(token),u=user.id)
    result = {'id': ident, 'email': email, 'role_code': body.role_code, 'invitation_token': token,
              'delivery': 'manual', 'message': 'Copia el enlace para compartir la invitación.'}
    cfg = settings()
    if public := invitation_public_url(token, cfg):
        result['invitation_public_url'] = public
    if cfg.invitation_email_enabled:
        queue_invitation(db, ident, email, token)
        result.update(delivery='queued', invitation_url=invitation_url(token,cfg), message='Correo en cola de envío.')
    audit(db,user,'invite','invitation',ident,after={'email':email,'role':body.role_code,'delivery':result['delivery'],'farms':[owned[i] for i in farm_ids]})
    return result
def invited_account(db,email):
    target=db.scalar(select(User).where(User.username==email))
    if target and (not target.active or target.role=='admin'):
        raise HTTPException(403,'Este correo pertenece a una cuenta de administración o suspendida y no puede ser colaborador. Usa otro correo para la invitación.')
    return target
def enrol_context(db,token,lock=False):
    # Preview and acceptance share the same checks; only acceptance locks/consumes.
    item=one(db,"""SELECT i.*,f.account_id,a.active AS account_active
        FROM invitations i JOIN farms f ON f.id=i.farm_id
        JOIN owner_accounts a ON a.id=f.account_id WHERE i.token_hash IN (:t,:previous)"""+
        (' FOR UPDATE OF i' if lock else ''),t=invitation_hash(token),
        previous=token_hash(token))  # enlaces emitidos antes de la migración 017
    if not item or item['accepted_at'] or item['revoked_at'] or item['expires_at']<=utcnow():
        raise HTTPException(401,'Invitación inválida o vencida')
    # Solo los predios que siguen activos en la cuenta que invitó.
    item['farms']=rows(db,f"""SELECT f.id,f.name,f.environment FROM farms f WHERE f.id=ANY(CAST(:ids AS uuid[]))
        AND f.active AND f.account_id=:a AND {VISIBLE_FARM_ENVIRONMENT} ORDER BY f.name,f.id""",
        ids=[item['farm_id'],*item['extra_farm_ids']],a=item['account_id'],env=settings_env())
    if not item['account_active'] or not item['farms']:
        raise HTTPException(403,'La cuenta o el predio no están disponibles')
    if settings().mirror_mode == 'replica':
        # El envío usa el UUID de la invitación: una sola aceptación web por enlace.
        sent = one(db, """SELECT r.status FROM mirror_outbox o LEFT JOIN mirror_inbox_results r ON r.outbox_id=o.id
            WHERE o.id=:i""", i=item['id'])
        if sent:
            raise HTTPException(409, 'El PC del campo no pudo activar esta invitación. Pide una nueva al dueño.'
                if sent['status'] in ('rejected', 'failed') else
                'Tu aceptación ya se envió. Podrás iniciar sesión cuando el PC del campo la confirme.')
    return item,invited_account(db,item['email'])

@router.post('/enrol/preview')
@mirror_write('local')
def preview_enrol(body:EnrolTokenIn,request:Request,db=Depends(get_db,scope='function')):
    public_origin(request)
    host = request.client.host if request.client else 'unknown'
    inv_hash = invitation_hash(body.token)
    _enrol_preview_ip_limiter.check(host)
    _enrol_preview_token_limiter.check((host, inv_hash))
    try:
        item, target = enrol_context(db, body.token)
    except HTTPException as exc:
        if exc.status_code != 429:
            _enrol_preview_ip_limiter.record(host)
            _enrol_preview_token_limiter.record((host, inv_hash))
        raise
    return {'email':item['email'],'role_code':item['role_code'],'farm_names':[farm['name'] for farm in item['farms']],
        'expires_at':item['expires_at'],'account_exists':target is not None}

@router.post('/enrol',status_code=201)
@mirror_write('enrolment', sealed=('token', 'password'))
def enrol(body:EnrolIn,request:Request,db=Depends(get_db,scope='function')):
    public_origin(request)
    host = request.client.host if request.client else 'unknown'
    inv_hash = invitation_hash(body.token)
    _enrol_ip_limiter.check(host)
    _enrol_token_limiter.record((host, inv_hash))
    replica = settings().mirror_mode == 'replica'
    target = None
    try:
        item,target=enrol_context(db,body.token,lock=not replica);farms=item['farms']
        if target:
            _enrol_account_limiter.record((host, target.username))
            if not verify_password(target.password_hash,body.password):
                raise HTTPException(401,'Usa la contraseña actual de tu cuenta para aceptar esta invitación')
            existing={m['farm_id'] for m in rows(db,'SELECT farm_id FROM farm_memberships WHERE user_id=:u AND valid_to IS NULL',u=target.id)}
            farms=[farm for farm in farms if farm['id'] not in existing]
            if not farms:raise HTTPException(409,'Ya existe una membresía en este predio')
        else:
            if len(body.password)<12:raise HTTPException(422,'La contraseña nueva requiere al menos 12 caracteres')
            if not body.full_name or not body.full_name.strip():raise HTTPException(422,'Indica tu nombre completo para crear la cuenta')
    except HTTPException as exc:
        if exc.status_code != 429:
            _enrol_ip_limiter.record(host)
        raise
    _enrol_token_limiter.clear((host, inv_hash))
    if target:
        _enrol_account_limiter.clear((host, target.username))
    if replica:
        return queue_write(request, db, SimpleNamespace(id=None, farm_id=item['farm_id'], role=None), body, ident=item['id'])
    if not target:
        # El predio de inicio debe ser del entorno: el de demostración no permite iniciar sesión por sí solo.
        home=next((farm['id'] for farm in farms if farm['environment']==settings_env()),None)
        target=User(id=uuid4(),username=item['email'],email=item['email'],full_name=body.full_name.strip(),password_hash=hash_password(body.password),role=item['role_code'],farm_id=home,active=True)
        db.add(target);db.flush()
    for farm in farms:
        execute(db,'INSERT INTO farm_memberships(id,farm_id,user_id,role_code,granted_by,valid_from) VALUES(:i,:f,:u,:r,:g,now())',i=uuid4(),f=farm['id'],u=target.id,r=item['role_code'],g=item['invited_by'])
        audit(db,SimpleNamespace(id=target.id,farm_id=farm['id']),'accept_invitation','membership',target.id)
    execute(db,'UPDATE invitations SET accepted_at=now(),accepted_user_id=:u WHERE id=:i',u=target.id,i=item['id'])
    notify(db,item['farm_id'],item['invited_by'],f'{target.full_name} aceptó la invitación')
    if settings().invitation_email_enabled:
        queue_acceptance(db,item)
    return {'enrolled':True,'username':target.username}
@router.get('/memberships')
def members(user=Depends(team_manager),db=Depends(get_db,scope='function')):
    return listing(rows(db,"SELECT m.*,u.full_name,u.email,u.username,(m.valid_to IS NULL OR m.valid_to>now()) AND m.valid_from<=now() AS active FROM farm_memberships m JOIN users u ON u.id=m.user_id WHERE m.farm_id=:f ORDER BY m.valid_from DESC LIMIT 100",f=farm_scope(user)))
@router.patch('/memberships/{ident}')
def update_member(ident:UUID,body:MembershipPatch,request:Request,user=Depends(owner),db=Depends(get_db,scope='function')):
    require_operation(request,db,user,body.model_dump(mode='json',exclude_unset=True));member=access.record(db,'farm_memberships',ident,user,True)
    if member['role_code']=='owner' or member['user_id']==user.id:raise HTTPException(403,'Este formulario no modifica al dueño')
    if member['valid_to'] is not None:raise HTTPException(409,'Membresía cerrada; envía una nueva invitación')
    execute(db,'UPDATE farm_memberships SET valid_to=now() WHERE id=:i',i=ident)
    execute(db,'UPDATE trust_grants SET valid_to=now() WHERE membership_id=:i AND valid_to IS NULL',i=ident)
    if body.active is not False:
        new_id=uuid4()
        execute(db,'INSERT INTO farm_memberships(id,farm_id,user_id,role_code,granted_by,valid_from) VALUES(:i,:f,:u,:r,:g,now())',i=new_id,f=member['farm_id'],u=member['user_id'],r=body.role_code or member['role_code'],g=user.id)
    audit(db,user,'membership_update','membership',ident,after=body.model_dump(exclude_unset=True))
    return {'id':ident,'active':body.active is not False}
@router.get('/trust')
def trust(user=Depends(owner),db=Depends(get_db,scope='function')):
    return listing(rows(db,"SELECT t.*,u.full_name,u.email,t.valid_to AS revoked_at FROM trust_grants t JOIN farm_memberships m ON m.id=t.membership_id JOIN users u ON u.id=m.user_id WHERE t.farm_id=:f ORDER BY t.valid_from DESC LIMIT 100",f=farm_scope(user)))
@router.post('/trust',status_code=201)
def grant(body:TrustIn,request:Request,user=Depends(owner),db=Depends(get_db,scope='function')):
    require_operation(request,db,user,body.model_dump(mode='json',exclude_unset=True));member=access.record(db,'farm_memberships',body.membership_id,user,True)
    if member['role_code'] not in ('worker','operator') or member['valid_to'] is not None:raise HTTPException(422,'Selecciona un trabajador con membresía vigente')
    ident=uuid4();execute(db,'INSERT INTO trust_grants(id,farm_id,membership_id,action,granted_by) VALUES(:i,:f,:m,:a,:u)',i=ident,f=user.farm_id,m=body.membership_id,a=body.action,u=user.id)
    audit(db,user,'trust_granted','trust_grant',ident,after=body.model_dump(mode='json'))
    notify(db,user.farm_id,member['user_id'],'Se habilitó aplicación directa para '+body.action)
    return {'id':ident,**body.model_dump()}
@router.delete('/trust/{ident}',status_code=204)
def revoke(ident:UUID,request:Request,user=Depends(owner),db=Depends(get_db,scope='function')):
    require_operation(request,db,user,{});item=access.record(db,'trust_grants',ident,user,True)
    if item['valid_to'] is None:execute(db,'UPDATE trust_grants SET valid_to=now() WHERE id=:i',i=ident)
    audit(db,user,'trust_revoked','trust_grant',ident)


def change_rows(db,user,ident=None,status=None,limit=100,offset=0):
    where='r.farm_id=:f'
    args={'f':farm_scope(user)}
    if not can(user,'changes.review'):where+=' AND r.requested_by=:u';args['u']=user.id
    if ident is not None:
        where+=' AND r.id=:id'
        args['id']=ident
    if status == 'pending':
        where+=' AND d.request_id IS NULL'
    elif status == 'applied':
        where+=' AND x.request_id IS NOT NULL'
    elif status == 'rejected':
        where+=" AND d.decision='rejected'"
    source = """ FROM change_requests r JOIN users u ON u.id=r.requested_by
      LEFT JOIN change_decisions d ON d.request_id=r.id LEFT JOIN change_applications x ON x.request_id=r.id
      LEFT JOIN animals a ON a.id=r.animal_id WHERE """ + where
    items = rows(db,"""SELECT r.*,coalesce(nullif(u.full_name,''),u.username) AS requester_name,
      CASE WHEN d.decision='rejected' THEN 'rejected' WHEN x.request_id IS NOT NULL THEN 'applied' ELSE 'pending' END AS status,
      d.decision,d.reason,x.entity_type,x.entity_id,a.diio""" + source +
      ' ORDER BY r.created_at DESC,r.id DESC LIMIT :limit OFFSET :offset',limit=limit,offset=offset,**args)
    total = len(items) if ident is not None else one(db,'SELECT count(*) AS n' + source,**args)['n']
    return {'items': items, 'total': total}

@router.get('/changes')
def changes(status:Literal['pending','applied','rejected']|None=None,limit:int=Query(100,ge=1,le=100),
        offset:int=Query(0,ge=0),user=Depends(current_user),db=Depends(get_db,scope='function')):
    return change_rows(db,user,status=status,limit=limit,offset=offset)

@router.get('/changes/{ident}')
def change_detail(ident:UUID,user=Depends(current_user),db=Depends(get_db,scope='function')):
    items = change_rows(db,user,ident=ident)['items']
    if not items:
        raise HTTPException(404, 'Solicitud no disponible en este predio')
    return items[0]

def checked_change(result):
    if isinstance(result, change_rules.Rejection):
        raise HTTPException(result.status_code, result.detail)
    return result


def normalized_payload(action, payload):
    return checked_change(change_rules.normalized_payload(action, payload, now=utcnow()))


def lock_change(db,key):
    # Immutable workflow rows cannot be locked by the restricted application role.
    execute(db,'SELECT pg_advisory_xact_lock(hashtextextended(:key,0))',key=key)


@router.get('/health/product-policies')
def health_product_policies(_user=Depends(current_user)):
    return HEALTH_PRODUCT_POLICIES


def original_health_event(db, *, target, farm_id, holding_id):
    event = one(db, """SELECT e.event_type,e.recorded_by,e.operation,
            EXISTS (SELECT 1 FROM health_events n WHERE n.target_event_id=e.id) AS superseded
        FROM health_events e WHERE e.id=:target AND e.farm_id=:farm_id AND e.animal_holding_id=:holding_id""",
        target=target, farm_id=farm_id, holding_id=holding_id)
    return change_rules.OriginalEvent(**event) if event else None


def check_health_products(db, action, payload, farm_id, holding_id):
    if action != 'health_record':
        return
    target = change_rules.historical_target(payload)
    historical = rows(db, """SELECT t.product_name,t.route FROM health_treatments t
        JOIN health_events e ON t.health_event_id=e.id AND t.farm_id=e.farm_id
        WHERE e.id=:e AND e.farm_id=:f AND e.animal_holding_id=:h AND e.event_type=:kind""",
        e=target, f=farm_id, h=holding_id, kind=payload['event_type']) if target else []
    checked_change(change_rules.validate_health_products(payload, ((t['product_name'], t['route']) for t in historical)))


def validate_health_products(db, payload, farm_id, holding_id):
    return check_health_products(db, 'health_record', payload, farm_id, holding_id)


def application_facts(db, request_row):
    action, payload = request_row['action'], request_row['payload']
    scope = {'farm_id': request_row['farm_id'], 'holding_id': request_row['animal_holding_id']}
    if action == 'health_record' and (target := payload.get('target_event_id')):
        original = original_health_event(db, target=target, **scope)
        membership_id = request_row['membership_id']
        member = one(db, 'SELECT role_code FROM farm_memberships WHERE id=:i', i=membership_id) if membership_id else None
        return {'original': original, 'requester_id': request_row['requested_by'],
                'requester_role': member['role_code'] if member else None}
    if action == 'health_schedule':
        target = payload.get('target_schedule_id')
        schedule = one(db, """SELECT s.kind,s.operation,
                EXISTS (SELECT 1 FROM health_schedules n WHERE n.target_schedule_id=s.id) AS superseded
            FROM health_schedules s WHERE s.id=:target AND s.farm_id=:farm_id AND s.animal_holding_id=:holding_id""",
            target=target, **scope) if target else None
        completed = payload.get('completed_event_id')
        evidence = one(db, """SELECT event_type FROM effective_health_events
            WHERE id=:completed AND farm_id=:farm_id AND animal_holding_id=:holding_id""",
            completed=completed, **scope) if completed else None
        return {'schedule': change_rules.SchedulePlan(**schedule) if schedule else None,
                'evidence_type': evidence['event_type'] if evidence else None}
    return {}


def persist_application(db, r, actor, animal, plan):
    entity_id = animal.id if plan.entity_type == 'animals' else uuid4()
    common = {'id': entity_id, 'farm_id': r['farm_id'], 'holding_id': r['animal_holding_id'],
              'request_id': r['id'], 'author_id': r['requested_by']}
    match plan.entity_type:
        case 'animals':
            for name, value in plan.animal_updates.items():
                setattr(animal, name, value)
            if plan.measurements is not None:
                execute(db, """INSERT INTO animal_measurements
                    (id,farm_id,animal_holding_id,animal_id,request_id,weight_kg,height_cm)
                    VALUES(:measurement_id,:farm_id,:holding_id,:id,:request_id,:weight_kg,:height_cm)""",
                    **common, measurement_id=uuid4(), **plan.measurements)
            if plan.close_assignments:
                for device_id in db.scalars(select(Assignment.device_id).where(Assignment.animal_id == animal.id, Assignment.valid_to.is_(None))).all():
                    access.entity(db, Device, device_id, actor, True)
                at = utcnow()
                for assignment in db.scalars(select(Assignment).where(Assignment.animal_id == animal.id, Assignment.valid_to.is_(None)).with_for_update()).all():
                    end_collar_assignment(db, assignment, actor, at)
                for zone in db.scalars(select(PastureAssignment).where(PastureAssignment.animal_id == animal.id, PastureAssignment.valid_to.is_(None)).with_for_update()).all():
                    zone.valid_to = at
                    audit(db, actor, 'close', 'pasture_assignment', zone.id, after={'valid_to': at.isoformat()})
                clear_animal_monitoring(db, animal.id)
        case 'animal_reports':
            execute(db, """INSERT INTO animal_reports(id,farm_id,animal_holding_id,request_id,description)
                VALUES(:id,:farm_id,:holding_id,:request_id,:description)""", **common, **plan.values)
        case 'maintenance':
            access.record(db, 'devices', r['device_id'], actor, True)
            execute(db, """INSERT INTO maintenance
                (id,farm_id,device_id,request_id,responsible_id,kind,battery_id,result,at)
                VALUES(:id,:farm_id,:device_id,:request_id,:author_id,'replacement',:battery_id,:result,now())""",
                **common, device_id=r['device_id'], **plan.values)
        case 'health_events':
            execute(db, """INSERT INTO health_events
                (id,farm_id,animal_holding_id,request_id,event_type,operation,target_event_id,occurred_at,recorded_by,description,diagnosis)
                VALUES(:id,:farm_id,:holding_id,:request_id,:event_type,:operation,:target_event_id,:occurred_at,:author_id,:description,:diagnosis)""",
                **common, **plan.values)
            for treatment in plan.treatments:
                execute(db, """INSERT INTO health_treatments
                    (id,farm_id,health_event_id,product_name,product_registration,batch_number,dose_value,dose_unit,route,
                     administered_at,withdrawal_meat_until,withdrawal_milk_until,withdrawal_basis)
                    VALUES(:id,:farm_id,:event_id,:product_name,:product_registration,:batch_number,:dose_value,:dose_unit,:route,
                           :administered_at,:withdrawal_meat_until,:withdrawal_milk_until,:withdrawal_basis)""",
                    id=uuid4(), farm_id=r['farm_id'], event_id=entity_id, **treatment)
        case 'health_schedules':
            execute(db, """INSERT INTO health_schedules
                (id,farm_id,animal_holding_id,request_id,kind,description,due_at,operation,target_schedule_id,completed_event_id,created_by)
                VALUES(:id,:farm_id,:holding_id,:request_id,:kind,:description,:due_at,:operation,:target_schedule_id,:completed_event_id,:author_id)""",
                **common, **plan.values)
    if animal:
        animal.version += 1
        db.flush()
    return entity_id


def apply_change(db,r,actor,decision,reason=None,trust_id=None):
    # Parent animal lock serializes all clinical/profile updates and optimistic versions.
    animal = holding = None
    if r['animal_id']:
        animal = db.scalar(select(Animal).where(Animal.id == r['animal_id'], Animal.farm_id == r['farm_id']).with_for_update())
        if not animal:
            raise HTTPException(403, 'Animal fuera del predio')
        checked_change(change_rules.application_version_error(r['expected_version'], animal.version))
        holding = active_holding(db, animal.id, r['farm_id'])
        checked_change(change_rules.holding_error(r['animal_holding_id'], holding['id']))
    now = utcnow()
    plan = checked_change(change_rules.plan_application(
        r['action'], r['payload'], now=now, holding=holding, **application_facts(db, r),
    ))
    execute(db,'INSERT INTO change_decisions(request_id,decided_by,decision,trust_grant_id,reason) VALUES(:r,:u,:d,:t,:n)',r=r['id'],u=actor.id,d=decision,t=trust_id,n=reason)
    entity_id = persist_application(db, r, actor, animal, plan)
    entity_type = plan.entity_type
    execute(db,'INSERT INTO change_applications(request_id,entity_type,entity_id) VALUES(:r,:k,:i)',r=r['id'],k=entity_type,i=entity_id)
    audit(db,actor,'change_applied',entity_type,entity_id,after={'request_id':str(r['id']),'action':r['action'],'decision':decision})
    recipient=owner_id(db,r['farm_id'])
    if recipient:notify(db,r['farm_id'],recipient,'Cambio aplicado: '+r['action'],r['id'])
    if recipient!=r['requested_by']:notify(db,r['farm_id'],r['requested_by'],'Tu solicitud fue aplicada',r['id'])
    return {'id':r['id'],'status':'applied','decision':decision,'entity_id':entity_id,'entity_type':entity_type}

@router.post('/changes',status_code=201,name='submit')
@mirror_write('change')
def submit_change(body:ChangeIn,request:Request,user=Depends(current_user),db=Depends(get_db,scope='function')):
    if settings().mirror_mode == 'replica' and user.base_role == 'admin':
        farm_scope(user)
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    replay = replay_for(request)
    remote = replay is not None and replay.kind == 'remote_change'
    if remote:
        body = body.model_copy(update={'idempotency_key': replay.outbox_id})
    return submit(body, user, db, remote=remote)


def submit(body: ChangeIn, user, db, *, remote=False):
    farm_id=farm_scope(user)
    ensure(user,'changes.propose')
    checked_change(change_rules.action_error(user.role, body.action))
    p=normalized_payload(body.action,body.payload)
    checked_change(change_rules.worker_report_error(user.role, body.action, p))
    lock_change(db,f'geocattle:change-submission:{user.id}:{body.idempotency_key}')
    old=one(db,'SELECT * FROM change_requests WHERE requested_by=:u AND idempotency_key=:k',u=user.id,k=body.idempotency_key)
    if old:
        if old['farm_id']!=farm_id or old['action']!=body.action or old['payload']!=p or old['animal_id']!=body.animal_id or old['device_id']!=body.device_id:raise HTTPException(409,'La clave de idempotencia ya representa otra operación')
        item=one(db,'SELECT decision FROM change_decisions WHERE request_id=:r',r=old['id'])
        return {'id':old['id'],'status':'rejected' if item and item['decision']=='rejected' else 'applied' if item else 'pending'}
    holding=None;animal=None
    if body.action=='battery_replacement':
        if not body.device_id:raise HTTPException(422,'Selecciona módulo')
        access.record(db,'devices',body.device_id,user,True)
    else:
        if not body.animal_id:raise HTTPException(422,'Selecciona bovino')
        animal=db.scalar(select(Animal).where(Animal.id==body.animal_id,Animal.farm_id==farm_id).with_for_update())
        if not animal:raise HTTPException(403,'Animal no autorizado')
        holding=active_holding(db,body.animal_id,farm_id)
        checked_change(change_rules.submission_version_error(body.expected_version, animal.version))
    if user.role=='worker' and body.action=='health_record' and p.get('target_event_id'):
        original=original_health_event(db, target=p['target_event_id'], farm_id=farm_id, holding_id=holding['id'])
        checked_change(change_rules.worker_correction_error(user.role, user.id, original))
    needs_membership=not can(user,'farm.manage')
    m=membership(db,user) if needs_membership else None
    if needs_membership and not m:raise HTTPException(403,'Membresía no vigente')
    if body.action == 'health_record':
        check_health_products(db, body.action, p, farm_id, holding['id'])
    ident=uuid4()
    execute(db,'INSERT INTO change_requests(id,farm_id,requested_by,membership_id,action,animal_holding_id,animal_id,device_id,expected_version,payload,idempotency_key) VALUES(:i,:f,:u,:m,:a,:h,:animal,:d,:v,CAST(:p AS jsonb),:k)',i=ident,f=farm_id,u=user.id,m=m['id'] if m else None,a=body.action,h=holding['id'] if holding else None,animal=body.animal_id if holding else None,d=body.device_id,v=body.expected_version,p=json.dumps(p),k=body.idempotency_key)
    r=one(db,'SELECT * FROM change_requests WHERE id=:i',i=ident)
    trust=None
    if user.role=='worker':trust=one(db,'SELECT * FROM trust_grants WHERE membership_id=:m AND action=:a AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now()) FOR UPDATE',m=m['id'],a=body.action)
    if change_rules.submission_mode(user, remote=remote, trusted=bool(trust)) == 'direct':return apply_change(db,r,user,'direct',trust_id=trust['id'] if trust else None)
    recipient=owner_id(db,farm_id)
    if recipient:notify(db,farm_id,recipient,'Solicitud pendiente: '+body.action,ident)
    audit(db,user,'change_submitted','change_request',ident,after={'action':body.action})
    return {'id':ident,'status':'pending'}
@router.post('/changes/{ident}/decision')
@mirror_write('admin_order')
def decide(ident:UUID,body:DecisionIn,request:Request,user=Depends(current_user),db=Depends(get_db,scope='function')):
    if settings().mirror_mode == 'replica' and user.base_role != 'admin':
        raise HTTPException(403, WRITE_DENIED)
    ensure(user,'changes.review')
    r=access.record(db,'change_requests',ident,user)
    if ((settings().mirror_mode == 'replica' or replay_for(request) is not None)
            and r['action'] == 'battery_replacement'):
        raise HTTPException(403, WRITE_DENIED)
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    lock_change(db,f'geocattle:change-decision:{ident}')
    existing=one(db,'SELECT * FROM change_decisions WHERE request_id=:r',r=ident)
    if existing:
        if existing['decision']!=body.decision:raise HTTPException(409,'La solicitud ya tiene otra decisión')
        return {'id':ident,'status':'rejected' if existing['decision']=='rejected' else 'applied','decision':existing['decision']}
    if body.decision=='approved':
        author=one(db,'SELECT active FROM users WHERE id=:u',u=r['requested_by'])
        member_active = not r['membership_id'] or bool(one(db,'SELECT id FROM farm_memberships WHERE id=:i AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now())',i=r['membership_id']))
        checked_change(change_rules.approval_error(author_active=bool(author and author['active']), membership_active=member_active))
        if r['action'] == 'health_record':
            check_health_products(db, r['action'], r['payload'], r['farm_id'], r['animal_holding_id'])
        return apply_change(db,r,user,'approved',body.reason)
    checked_change(change_rules.rejection_reason_error(body.reason))
    execute(db,"INSERT INTO change_decisions(request_id,decided_by,decision,reason) VALUES(:r,:u,'rejected',:n)",r=ident,u=user.id,n=body.reason)
    notify(db,r['farm_id'],r['requested_by'],'Solicitud rechazada: '+body.reason,ident)
    audit(db,user,'change_rejected','change_request',ident,after={'reason':body.reason})
    return {'id':ident,'status':'rejected'}

@router.get('/animals/{ident}/record')
def record(ident:UUID,user=Depends(current_user),db=Depends(get_db,scope='function')):
    a=access.record(db,'animals',ident,user)
    h=rows(db,'SELECT id FROM animal_holdings WHERE animal_id=:a AND farm_id=:f',a=ident,f=user.farm_id)
    ids=[x['id'] for x in h]
    if not ids:return {'animal':a,'health_events':[],'treatments':[],'schedules':[],'measurements':[],'reports':[],'pending':[]}
    events=rows(db,"SELECT e.*,coalesce(nullif(u.full_name,''),u.username) AS author_name,NOT EXISTS(SELECT 1 FROM health_events n WHERE n.target_event_id=e.id) AND e.operation<>'void' AS effective FROM health_events e JOIN users u ON u.id=e.recorded_by WHERE e.animal_holding_id=ANY(:ids) ORDER BY e.occurred_at DESC LIMIT 100",ids=ids)
    treatments=rows(db,'SELECT * FROM health_treatments WHERE health_event_id=ANY(:ids) ORDER BY administered_at DESC,id',
        ids=[event['id'] for event in events]) if events else []
    treatments_by_event = {}
    for item in treatments:
        treatments_by_event.setdefault(item['health_event_id'], []).append(item)
    for event in events:
        event['treatments'] = treatments_by_event.get(event['id'], [])
    schedules=rows(db,'SELECT s.*,NOT EXISTS(SELECT 1 FROM health_schedules n WHERE n.target_schedule_id=s.id) AND s.operation IN (\'plan\',\'replace\') AS effective FROM health_schedules s WHERE s.animal_holding_id=ANY(:ids) ORDER BY effective DESC,due_at LIMIT 100',ids=ids)
    pending=rows(db,"SELECT r.id,r.action,r.payload,r.created_at FROM change_requests r WHERE r.animal_id=:a AND r.farm_id=:f AND NOT EXISTS(SELECT 1 FROM change_decisions d WHERE d.request_id=r.id) ORDER BY r.created_at DESC LIMIT 100",a=ident,f=user.farm_id)
    return {'animal':a,'health_events':events,'treatments':treatments,'schedules':schedules,
      'measurements':rows(db,'SELECT * FROM animal_measurements WHERE animal_holding_id=ANY(:ids) ORDER BY measured_at DESC LIMIT 100',ids=ids),
      'reports':rows(db,'SELECT * FROM animal_reports WHERE animal_holding_id=ANY(:ids) ORDER BY occurred_at DESC LIMIT 100',ids=ids),'pending':pending,
      'pending_health_warning':any(x['action']=='health_record' for x in pending)}
GATEWAY_FIELDS="g.id,g.farm_id,g.gateway_eui,g.node_id,g.name,g.status,g.installed_at,g.last_seen_at,g.archived_at,g.archived_by,g.version,ST_X(g.position) AS longitude,ST_Y(g.position) AS latitude"

def gateway_record(db,ident,user,lock=False):
    result=one(db,f'SELECT {GATEWAY_FIELDS} FROM gateways g WHERE g.id=:i AND g.farm_id=:f'+(' FOR UPDATE OF g' if lock else ''),i=ident,f=farm_scope(user))
    if not result:raise HTTPException(403,'Gateway no autorizado en este predio')
    return result

@router.get('/gateways')
def gateways(include_archived:bool=False,user=Depends(current_user),db=Depends(get_db,scope='function')):
    return listing(rows(db,f'SELECT {GATEWAY_FIELDS} FROM gateways g WHERE g.farm_id=:f AND (:include OR g.archived_at IS NULL) ORDER BY g.name,g.id',f=farm_scope(user),include=include_archived))

@router.get('/gateways/{ident}')
def gateway_detail(ident:UUID,user=Depends(current_user),db=Depends(get_db,scope='function')):
    result=gateway_record(db,ident,user)
    result['reception_count']=one(db,'SELECT count(*) AS count FROM telemetry_receptions WHERE farm_id=:f AND gateway_id=:i',f=farm_scope(user),i=ident)['count']
    return result

@router.get('/gateways/{ident}/receptions')
def gateway_receptions(ident:UUID,limit:int=Query(50,ge=1,le=200),offset:int=Query(0,ge=0),user=Depends(current_user),db=Depends(get_db,scope='function')):
    gateway_record(db,ident,user)
    params=dict(f=farm_scope(user),i=ident,limit=limit,offset=offset)
    total=one(db,'SELECT count(*) AS count FROM telemetry_receptions WHERE farm_id=:f AND gateway_id=:i',**params)['count']
    items=rows(db,"""SELECT r.telemetry_id,r.gateway_id,r.received_at AS reception_at,r.rssi_dbm,r.snr_db,
        t.observed_at,t.received_at AS server_received_at,t.device_id,t.animal_id,t.source,d.hardware_id
        FROM telemetry_receptions r JOIN telemetry t ON t.id=r.telemetry_id AND t.farm_id=r.farm_id
        JOIN devices d ON d.id=t.device_id AND d.farm_id=r.farm_id
        WHERE r.farm_id=:f AND r.gateway_id=:i ORDER BY r.received_at DESC,r.telemetry_id DESC LIMIT :limit OFFSET :offset""",**params)
    return {'items':items,'total':total}

@router.post('/gateways',status_code=201)
def create_gateway(body:GatewayIn,user=Depends(owner),db=Depends(get_db,scope='function')):
    return insert_gateway(db, user, body.gateway_eui, body.name, body.longitude, body.latitude)


def insert_gateway(db, user, gateway_eui, name, longitude, latitude, node_id=None, candidate_id=None):
    farm=farm_scope(user)
    lock_gateway_farm(db, farm)
    check_gateway_eui(db, gateway_eui)
    if node_id is not None:
        ensure_node_available(db, farm, node_id, candidate_id=candidate_id)
    inserted=one(db,"""INSERT INTO gateways(farm_id,gateway_eui,node_id,node_linked_at,name,position,status,installed_at)
        VALUES(:f,:e,:node,CASE WHEN CAST(:node AS smallint) IS NOT NULL THEN now() END,
          :n,ST_SetSRID(ST_Point(CAST(:lon AS double precision),CAST(:lat AS double precision)),4326),'installed',now())
        ON CONFLICT DO NOTHING RETURNING id""",f=farm,e=gateway_eui,node=node_id,n=name,lon=longitude,lat=latitude)
    if not inserted:
        check_gateway_eui(db, gateway_eui)
        raise HTTPException(409, 'El nodo de radio ya está ocupado en este predio')
    result=gateway_record(db,inserted['id'],user)
    audit(db,user,'create','gateway',result['id'],after=result)
    return result

@router.patch('/gateways/{ident}')
def update_gateway(ident:UUID,body:GatewayPatch,user=Depends(owner),db=Depends(get_db,scope='function')):
    farm=farm_scope(user)
    lock_gateway_farm(db,farm)
    before=gateway_record(db,ident,user,True)
    if before['archived_at']:raise HTTPException(409,'Un gateway archivado conserva su historial y no se puede editar')
    if before['version']!=body.expected_version:raise HTTPException(409,'El gateway cambió; recarga su versión antes de guardar')
    changes=body.model_dump(exclude_unset=True,exclude={'expected_version'})
    if not any(before[key]!=value for key,value in changes.items()):return before
    node=changes.get('node_id',before['node_id'])
    if node != before['node_id']:
        if before['node_id'] is not None:raise HTTPException(409,'El nodo de un gateway vinculado no se puede cambiar')
        ensure_node_available(db,farm,node,gateway_id=ident)
    execute(db,"""UPDATE gateways SET name=:name,status=:status,node_id=:node,
        node_linked_at=CASE WHEN node_id IS DISTINCT FROM CAST(:node AS smallint) THEN now() ELSE node_linked_at END,
        position=CASE WHEN :move THEN ST_SetSRID(ST_Point(CAST(:lon AS double precision),CAST(:lat AS double precision)),4326) ELSE position END,
        version=version+1 WHERE id=:i AND farm_id=:f""",
        name=changes.get('name',before['name']),status=changes.get('status',before['status']),move='latitude' in changes,
        lon=changes.get('longitude'),lat=changes.get('latitude'),i=ident,f=farm,node=node)
    result=gateway_record(db,ident,user)
    audit(db,user,'update','gateway',ident,before=before,after=result)
    if node != before['node_id']:
        candidate=one(db,"""UPDATE gateway_candidates SET status='approved', resolved_at=now(), resolved_by=:actor,
            gateway_id=:gateway WHERE farm_id=:farm AND node_id=:node AND status='pending' AND source='radio' RETURNING *""",
            actor=user.id,gateway=ident,farm=farm,node=node)
        if candidate:
            audit(db,user,'approve','gateway_candidate',candidate['id'],after=candidate)
    return result

@router.delete('/gateways/{ident}')
def archive_gateway(ident:UUID,body:GatewayArchiveIn,user=Depends(owner),db=Depends(get_db,scope='function')):
    lock_gateway_farm(db,farm_scope(user))
    before=gateway_record(db,ident,user,True)
    if before['archived_at']:return before
    if before['version']!=body.expected_version:raise HTTPException(409,'El gateway cambió; recarga antes de archivar')
    execute(db,'UPDATE gateways SET archived_at=now(),archived_by=:u,version=version+1 WHERE id=:i AND farm_id=:f',u=user.id,i=ident,f=farm_scope(user))
    result=gateway_record(db,ident,user)
    audit(db,user,'archive','gateway',ident,before=before,after=result)
    return result

@router.get('/notifications')
def notifications(unread:bool=False,limit:int=Query(100,ge=1,le=100),offset:int=Query(0,ge=0),
        user=Depends(current_user),db=Depends(get_db,scope='function')):
    source, read_at, status = notice_source()
    if unread:
        source += f' AND {read_at} IS NULL'
    params = {'u': user.id, 'f': farm_scope(user)}
    items = rows(db, f"""SELECT n.id,n.message,n.channel,{status} AS status,
        {read_at} AS read_at,n.created_at,n.request_id,n.schedule_id""" + source +
        ' ORDER BY n.created_at DESC,n.id DESC LIMIT :limit OFFSET :offset',limit=limit,offset=offset,**params)
    total = one(db,'SELECT count(*) AS n' + source,**params)['n']
    return {'items': items, 'total': total}
@router.post('/notifications/{ident}/read')
@mirror_write('local')
def read_notification(ident:UUID,user=Depends(current_user),db=Depends(get_db,scope='function')):
    mark_notice_read(db,ident,user.id,farm_scope(user))
    return {'read':True}


@router.get('/activity-counts')
def activity_counts(user=Depends(current_user),db=Depends(get_db,scope='function')):
    counts = {'unread_notices': 0, 'pending_changes': 0, 'unread_support': 0, 'pending_support': 0}
    if user.farm_id:
        source, read_at, _status = notice_source()
        counts['unread_notices'] = one(db, 'SELECT count(*) AS n' + source + f' AND {read_at} IS NULL',
                                      u=user.id, f=user.farm_id)['n']
        if can(user, 'changes.track'):
            owner_scope = '' if can(user, 'changes.review') else ' AND r.requested_by=:u'
            counts['pending_changes'] = one(db, """SELECT count(*) AS n FROM change_requests r
                WHERE r.farm_id=:f AND NOT EXISTS(SELECT 1 FROM change_decisions d WHERE d.request_id=r.id)"""
                + owner_scope, f=user.farm_id, u=user.id)['n']
    counts['unread_support'] = one(db, """SELECT count(*) AS n FROM support_requests
        WHERE requester_id=:u AND status<>'pending' AND read_at IS NULL""", u=user.id)['n']
    if is_platform_admin(user) and not user.farm_id:
        counts['pending_support'] = one(db, "SELECT count(*) AS n FROM support_requests WHERE status='pending'")['n']
    return counts


def queue_health_reminders(db):
    """Persist one reminder per owner and effective due plan, without fabricating administration."""
    if not db.scalar(text('SELECT pg_try_advisory_xact_lock(804193814)')):return
    execute(db,"""INSERT INTO notifications(id,farm_id,recipient_id,schedule_id,channel,status,message,next_attempt_at,created_at)
      SELECT gen_random_uuid(),s.farm_id,a.owner_user_id,s.id,'in_app','pending','Atención sanitaria próxima o vencida: '||s.description,now(),now()
      FROM effective_health_schedules s JOIN farms f ON f.id=s.farm_id JOIN owner_accounts a ON a.id=f.account_id
      WHERE f.active AND a.active AND s.due_at<=now()+interval '24 hours'
      AND NOT EXISTS(SELECT 1 FROM animal_holdings h JOIN animals b ON b.id=h.animal_id WHERE h.id=s.animal_holding_id AND b.status=ANY(:removed))
      AND NOT EXISTS(SELECT 1 FROM notifications n WHERE n.schedule_id=s.id AND n.recipient_id=a.owner_user_id AND n.channel='in_app')""",removed=list(change_rules.REMOVED_STATUSES))
