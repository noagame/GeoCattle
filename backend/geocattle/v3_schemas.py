"""Esquemas Pydantic y utilidades compartidas de los paneles V3."""
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .farm_access import farm_scope
from .settings import settings
from .v3_security import execute, one


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ProfileIn(Strict):
    full_name: str = Field(min_length=1, max_length=150)
    phone: str | None = Field(default=None, max_length=40)


class FarmIn(Strict):
    name: str = Field(min_length=1, max_length=150)
    rup: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=300)


class FarmPatch(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    rup: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=300)
    active: bool | None = None


class OwnerIn(Strict):
    email: str = Field(min_length=5, max_length=254, pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
    full_name: str = Field(min_length=1, max_length=150)
    password: str = Field(min_length=12, max_length=256)
    max_farms: int = Field(default=1, ge=1, le=1000)


class OwnerPatch(Strict):
    active: bool | None = None
    full_name: str | None = Field(default=None, min_length=1, max_length=150)
    max_farms: int | None = Field(default=None, ge=1, le=1000)


class OwnerConversion(Strict):
    max_farms: int = Field(default=1, ge=1, le=1000)


class InviteIn(Strict):
    email: str = Field(min_length=5, max_length=254, pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
    role_code: Literal['worker', 'veterinarian']
    farm_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=1000)


class EnrolTokenIn(Strict):
    token: str = Field(min_length=20, max_length=200)


class EnrolIn(EnrolTokenIn):
    password: str = Field(min_length=1, max_length=256)
    full_name: str | None = Field(default=None, min_length=1, max_length=150)


class MembershipPatch(Strict):
    role_code: Literal['worker', 'veterinarian'] | None = None
    active: bool | None = None


class TrustIn(Strict):
    membership_id: UUID
    action: Literal['animal_status', 'animal_report', 'health_record', 'battery_replacement']


class DecisionIn(Strict):
    decision: Literal['approved', 'rejected']
    reason: str | None = Field(default=None, max_length=2000)


class ChangeIn(Strict):
    action: Literal[
        'animal_profile',
        'animal_status',
        'animal_report',
        'health_record',
        'battery_replacement',
        'health_schedule',
    ]
    animal_id: UUID | None = None
    device_id: UUID | None = None
    expected_version: int | None = Field(default=None, ge=1)
    payload: dict
    idempotency_key: UUID


class GatewayIn(Strict):
    gateway_eui: str = Field(pattern=r'^[0-9a-fA-F]{16}$')
    name: str = Field(min_length=1, max_length=150)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False, strict=True)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False, strict=True)

    @field_validator('gateway_eui')
    @classmethod
    def normalize_eui(cls, value):
        return value.lower()

    @field_validator('name')
    @classmethod
    def nonblank_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('Nombre requerido')
        return value


class GatewayPatch(Strict):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=150)
    status: Literal['installed', 'maintenance', 'retired'] | None = None
    longitude: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False, strict=True)
    latitude: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False, strict=True)
    node_id: int | None = Field(default=None, strict=True, ge=1, le=2)

    @model_validator(mode='after')
    def valid_changes(self):
        changes = self.model_fields_set - {'expected_version'}
        if any(getattr(self, key) is None for key in changes):
            raise ValueError('Los campos enviados no pueden ser nulos')
        if ('latitude' in changes) != ('longitude' in changes):
            raise ValueError('Latitud y longitud se actualizan juntas')
        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                raise ValueError('Nombre requerido')
        return self


class GatewayArchiveIn(Strict):
    expected_version: int = Field(ge=1)
    confirm: Literal[True]


def listing(data):
    return {'items': data, 'total': len(data)}


def settings_env():
    return settings().visible_farm_environment


def owned_account(db, user):
    result = one(db, 'SELECT * FROM owner_accounts WHERE owner_user_id=:u AND active FOR UPDATE', u=user.id)
    if not result:
        raise HTTPException(403, 'Cuenta de dueño no disponible')
    return result


def membership(db, user):
    return one(
        db,
        'SELECT * FROM farm_memberships WHERE user_id=:u AND farm_id=:f AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now())',
        u=user.id,
        f=farm_scope(user),
    )


def active_holding(db, animal_id, farm_id):
    result = one(
        db,
        'SELECT * FROM animal_holdings WHERE animal_id=:a AND farm_id=:f AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now()) FOR UPDATE',
        a=animal_id,
        f=farm_id,
    )
    if not result:
        raise HTTPException(403, 'Animal sin permanencia vigente en este predio')
    return result


def notify(db, farm_id, recipient, message, request_id=None, schedule_id=None):
    execute(
        db,
        "INSERT INTO notifications(id,farm_id,recipient_id,request_id,schedule_id,channel,status,message,next_attempt_at,created_at) VALUES(:i,:f,:u,:r,:s,'in_app','pending',:m,now(),now())",
        i=uuid4(),
        f=farm_id,
        u=recipient,
        r=request_id,
        s=schedule_id,
        m=message,
    )


def owner_id(db, farm_id):
    result = one(
        db,
        'SELECT a.owner_user_id FROM farms f JOIN owner_accounts a ON a.id=f.account_id WHERE f.id=:f',
        f=farm_id,
    )
    return result['owner_user_id'] if result else None
