"""Temporizador y bandeja de salida de notificaciones independientes. No llama al proveedor si no está configurado."""
import logging
import signal
import threading
from datetime import timedelta
import httpx
from sqlalchemy import func, select, text
from .db import SessionLocal
from .models import Event, Notification, NotificationAttempt, utcnow
from .domain import check_timeouts
from .invitation_mail import process_invitation_mail
from .settings import settings
log=logging.getLogger("geocattle.worker")

def process_outbox(db,event_id=None):
    cfg=settings();now=utcnow()
    query=select(Notification).where(Notification.status=="pending",Notification.channel!="in_app",Notification.next_attempt_at<=now)
    if event_id is not None:query=query.where(Notification.event_id==event_id)
    rows=db.scalars(query.order_by(Notification.created_at).with_for_update(skip_locked=True).limit(20)).all()
    if not rows:
        return
    # Precarga eventos e intentos máximos por lote para evitar N+1 en la bandeja de salida.
    event_ids={n.event_id for n in rows if n.event_id is not None}
    events_by_id={e.id:e for e in db.scalars(select(Event).where(Event.id.in_(event_ids)))} if event_ids else {}
    notice_ids=[n.id for n in rows]
    last_attempts=dict(db.execute(select(NotificationAttempt.notification_id,func.max(NotificationAttempt.attempt)).where(NotificationAttempt.notification_id.in_(notice_ids)).group_by(NotificationAttempt.notification_id)).all())
    for n in rows:
        e=events_by_id.get(n.event_id)
        attempt=(last_attempts.get(n.id) or 0)+1
        error=None;provider_id=None
        if not cfg.notification_webhook_url:
            status="disabled";error="Canal externo sin configurar; alerta local disponible"
        elif now-n.created_at>timedelta(hours=cfg.notification_expiry_hours) or (e is not None and e.condition=="resolved"):
            status="expired";error="Ocurrencia resuelta o aviso vencido"
        else:
            try:
                headers={"Idempotency-Key":str(n.id)}
                if cfg.notification_webhook_token:headers["Authorization"]="Bearer "+cfg.notification_webhook_token
                response=httpx.post(cfg.notification_webhook_url,json={"event_id":str(e.id),"type":e.type,"severity":e.severity,"opened_at":e.opened_at.isoformat(),"condition":e.condition,"detail":e.detail,"meaning":"Entrega al proveedor; no prueba lectura humana"},headers=headers,timeout=5,follow_redirects=False)
                if response.is_success:status="accepted";provider_id=response.headers.get("X-Request-ID","")[:200] or None
                else:status="failed";error=f"Proveedor respondió HTTP {response.status_code}"
            except httpx.HTTPError as exc:status="failed";error=type(exc).__name__
        db.add(NotificationAttempt(notification_id=n.id,attempt=attempt,status=status,provider_id=provider_id,error=error))
        if status=="failed" and attempt<cfg.notification_max_attempts:
            n.next_attempt_at=now+timedelta(seconds=min(3600,60*2**(attempt-1)))
        else:n.status=status

def cleanup_auth_state(db):
    """Purga desafíos vencidos/consumidos y sesiones o tokens caducados preservando integridad referencial."""
    # Mantiene una ventana de gracia para presupuestos recientes y conserva sesiones referenciadas por auditoría.
    db.execute(text("""DELETE FROM auth_challenges
        WHERE created_at < now() - interval '1 hour'
          AND (expires_at < now() - interval '1 hour' OR consumed_at IS NOT NULL)"""))
    db.execute(text("""DELETE FROM account_tokens
        WHERE expires_at < now() - interval '1 day'
           OR (consumed_at IS NOT NULL AND consumed_at < now() - interval '1 day')"""))
    db.execute(text("""DELETE FROM login_sessions s
        WHERE (s.expires_at < now() - interval '1 day'
               OR (s.revoked_at IS NOT NULL AND s.revoked_at < now() - interval '1 day'))
          AND NOT EXISTS (SELECT 1 FROM auth_challenges c WHERE c.session_token_hash = s.token_hash)
          AND NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.session_token_hash = s.token_hash)"""))


def run_once():
    mode = settings().mirror_mode
    if mode == 'replica':
        return
    if mode == 'field':
        from .hardware_api import publish_usb_receiver_status
        from .mirror_sync import run_mirror_cycle
        try:
            with SessionLocal.begin() as db:
                publish_usb_receiver_status(db)
        except Exception:
            # El estado del receptor es informativo: nunca debe frenar la bandeja del espejo.
            log.exception("No se publicó el estado USB del receptor; se reintentará")
        run_mirror_cycle()
    with SessionLocal.begin() as db:
        # Prevent duplicate workers from competing for condition creation.
        if db.scalar(text("SELECT pg_try_advisory_xact_lock(804193812)")):check_timeouts(db)
    with SessionLocal.begin() as db:
        from .downlink import dispatch_configs
        dispatch_configs(db)
    with SessionLocal.begin() as db:
        from .v3_api import queue_health_reminders
        queue_health_reminders(db)
        process_outbox(db)
    with SessionLocal.begin() as db:
        process_invitation_mail(db)
    with SessionLocal.begin() as db:
        if db.scalar(text("SELECT pg_try_advisory_xact_lock(804193815)")):
            cleanup_auth_state(db)

def main():
    logging.basicConfig(level=logging.INFO)
    stop=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stop.set());signal.signal(signal.SIGINT,lambda *_:stop.set())
    while not stop.is_set():
        try:run_once()
        except Exception:log.exception("Falló ciclo; datos locales conservados, se reintentará")
        stop.wait(settings().worker_interval_seconds)
if __name__=="__main__":main()
