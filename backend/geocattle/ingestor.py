"""Cola MQTT QoS1 → spool durable → transacción PostgreSQL → recibo de aplicación.

SQLite solo guarda la cola de entrega. No es un backend de datos de aplicación.
ChirpStack debe proveer el objeto decodificado versionado, incluyendo el reloj de
observación, session_id y secuencia; no se inventan a partir de la llegada MQTT.
"""
from datetime import datetime, timezone
import hashlib
import json
import logging
import signal
import sqlite3
import threading
import time
import paho.mqtt.client as mqtt
from fastapi import HTTPException
from sqlalchemy import select

from adapters.delivery_queue import DeliveryQueue, PERMANENT_CODES, canonical_json, retry_delay
from .db import SessionLocal
from .domain import ingest
from .models import Device
from .schemas import TelemetryIn
from .v3_receptions import chirpstack_receptions
from .settings import settings
log=logging.getLogger("geocattle.ingestor")

class Spool:
    """Bandeja de transporte y recibos de lecturas resueltas en el mismo archivo."""

    def __init__(self,path):
        self.path = path
        self.readings = DeliveryQueue(path)
        with self.readings.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                key TEXT PRIMARY KEY, topic TEXT NOT NULL, payload BLOB NOT NULL,
                mid INTEGER, qos INTEGER, generation INTEGER, received REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
            for name, kind in (("attempts", "INTEGER"), ("next_attempt", "REAL")):
                if name not in columns:
                    db.execute(f"ALTER TABLE messages ADD COLUMN {name} {kind} NOT NULL DEFAULT 0")
            db.execute("CREATE INDEX IF NOT EXISTS messages_pending ON messages(received) WHERE status='pending'")
            db.execute("""CREATE TABLE IF NOT EXISTS message_acks (
                key TEXT NOT NULL, generation INTEGER NOT NULL, mid INTEGER NOT NULL, qos INTEGER NOT NULL,
                PRIMARY KEY (key, generation, mid))""")
            db.execute("""INSERT OR IGNORE INTO message_acks(key,generation,mid,qos)
                SELECT key,generation,mid,qos FROM messages
                WHERE status='pending' AND qos>0 AND generation IS NOT NULL AND mid IS NOT NULL""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def put(self, topic, payload, mid, qos, generation):
        key, _ = self.receive(topic, payload, mid, qos, generation)
        return key

    def receive(self, topic, payload, mid, qos, generation):
        # La clave cruda agrupa reenvíos de transporte y conserva la cuarentena
        # de mensajes sin identidad decodificable, incluso durante una caída de PostgreSQL.
        key = hashlib.sha256(topic.encode() + b"\0" + payload).hexdigest()
        with self.readings.connection() as db:
            status = db.execute("""INSERT INTO messages(key,topic,payload,mid,qos,generation,received)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                mid=excluded.mid,qos=excluded.qos,generation=excluded.generation RETURNING status""",
                                (key, topic, payload, mid, qos, generation, time.time())).fetchone()[0]
            if status == "pending" and qos:
                db.execute("INSERT OR IGNORE INTO message_acks(key,generation,mid,qos) VALUES (?,?,?,?)",
                           (key, generation, mid, qos))
        return key, status == "rejected"

    def is_rejected(self, key):
        with self.readings.connection() as db:
            return db.execute("SELECT 1 FROM messages WHERE key=? AND status='rejected'", (key,)).fetchone() is not None

    def pending(self, *, ready=False):
        with self.readings.connection() as db:
            rows = db.execute("""SELECT key,topic,payload,mid,qos,generation,received FROM messages
                WHERE status='pending' AND NOT EXISTS (
                    SELECT 1 FROM messages WHERE ? AND status='pending' AND next_attempt>?
                ) ORDER BY received LIMIT 50""", (ready, time.time())).fetchall()
        return [tuple(row) for row in rows]

    def defer(self, key, reason):
        with self.readings.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT attempts FROM messages WHERE key=? AND status='pending'", (key,)).fetchone()
            if row is not None:
                now = time.time()
                delay = retry_delay(row["attempts"], now=now)
                db.execute("UPDATE messages SET attempts=attempts+1,next_attempt=?,error=? WHERE key=?",
                           (now + delay, reason[:2000], key))

    def done(self, key):
        return self._finish(key)

    def reject(self, key, error):
        return self._finish(key, error)

    def _finish(self, key, error=None):
        with self.readings.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if error is None:
                db.execute("DELETE FROM messages WHERE key=?", (key,))
            else:
                db.execute("UPDATE messages SET status='rejected',error=? WHERE key=?", (error[:2000], key))
            return db.execute("DELETE FROM message_acks WHERE key=? RETURNING generation,mid,qos", (key,)).fetchall()

def decode(db,topic,raw):
    if len(raw)>65536:raise ValueError("Payload excede 64 KiB")
    data=json.loads(raw)
    if not isinstance(data,dict):raise ValueError("Contrato requiere objeto JSON")
    if is_chirpstack(topic):
        decoded=data.get("object")
        if not isinstance(decoded,dict):raise ValueError("ChirpStack requiere object decodificado v1")
        info=data.get("deviceInfo",{})
        if not isinstance(info,dict):raise ValueError("ChirpStack requiere deviceInfo válido")
        dev_eui=info.get("devEui") or data.get("devEui")
        if not isinstance(dev_eui,str) or not dev_eui:raise ValueError("ChirpStack sin DevEUI autenticado")
        device=db.scalar(select(Device).where(Device.dev_eui==dev_eui.lower()))
        if not device:raise ValueError("DevEUI no registrado")
        rx_info=data.get("rxInfo",[])
        data=dict(decoded)
        data["hardware_id"]=device.hardware_id
        data["source"]="lorawan"
        quality=data.get("quality",{})
        if not isinstance(quality,dict):raise ValueError("ChirpStack requiere quality válido")
        quality={**quality,"transport":"chirpstack"}
        quality["rx_info"]=rx_info[:10] if isinstance(rx_info,list) else rx_info
        data["quality"]=quality
        data["receptions"]=chirpstack_receptions(rx_info)
    return TelemetryIn.model_validate(data)


def is_chirpstack(topic):
    return "/event/up" in topic


class Ingestor:
    def __init__(self,cfg=None):
        self.cfg=cfg or settings();self.spool=Spool(self.cfg.mqtt_spool_path);self.stop=threading.Event();self.generation=time.time_ns()
        self.client=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id=self.cfg.mqtt_client_id,clean_session=False,manual_ack=True)
        if self.cfg.mqtt_username:self.client.username_pw_set(self.cfg.mqtt_username,self.cfg.mqtt_password)
        if self.cfg.mqtt_tls:self.client.tls_set()
        self.client.on_connect=self.on_connect;self.client.on_message=self.on_message
        self.client.reconnect_delay_set(min_delay=1,max_delay=60)
    def on_connect(self,client,userdata,flags,reason_code,properties):
        if reason_code.is_failure:log.error("MQTT conexión rechazada: %s",reason_code);return
        self.generation+=1
        for topic in self.cfg.mqtt_topic.split(","):client.subscribe(topic.strip(),qos=1)
        log.info("MQTT conectado; cola persistente activa")
    def on_message(self,client,userdata,msg):
        try:
            _, rejected = self.spool.receive(msg.topic,msg.payload,msg.mid,msg.qos,self.generation)
            if rejected and msg.qos:
                # La cuarentena ya es durable; no se emitió recibo de aplicación comprometido.
                client.ack(msg.mid,msg.qos)
        except Exception:
            log.exception("No se pudo guardar cola; mensaje sin acuse para redelivery")
            client.disconnect()
    def _persist(self, topic, payload, received):
        readings = self.spool.readings
        with SessionLocal.begin() as db:
            body = decode(db, topic, payload)
            data = body.model_dump(mode="json")
            wire = None
            if is_chirpstack(topic):
                # El mismo paquete puede llegar con otra medición de radio.
                wire_data = {**data, "receptions": [], "quality": dict(data["quality"])}
                wire_data["quality"].pop("rx_info", None)
                wire = canonical_json(wire_data)
            row, _ = readings.save(data, wire=wire)
            if row["status"] == "delivered":
                return {**readings.receipt(row), "duplicate": True}
            if row["status"] == "failed":
                raise ValueError(row["last_error"])
            try:
                # Un reinicio conserva la hora de llegada de la lectura original.
                result = ingest(db, body, datetime.fromtimestamp(received, timezone.utc))
            except HTTPException as error:
                if error.status_code in PERMANENT_CODES:
                    readings.reject(row["id"], str(error.detail))
                raise
        receipt = {**result, "hardware_id": body.hardware_id, "session_id": body.session_id,
                   "seq": body.seq, "status": "committed"}
        readings.confirm(row["id"], receipt)
        return receipt

    def _ack(self, packets):
        for generation, mid, qos in packets:
            if generation == self.generation and self.client.is_connected():
                self.client.ack(mid, qos)

    def drain(self):
        for key, topic, payload, _, _, _, received in self.spool.pending(ready=True):
            try:
                try:
                    receipt = self._persist(topic, payload, received)
                except (ValueError, RecursionError, HTTPException) as error:
                    if isinstance(error, HTTPException) and error.status_code not in PERMANENT_CODES:
                        raise
                    message = str(error.detail) if isinstance(error, HTTPException) else str(error)
                    self._ack(self.spool.reject(key, message))
                    log.warning("Payload en cuarentena: %s", message[:200])
                    continue
                publish = self.client.publish(self.cfg.mqtt_ack_topic, json.dumps(receipt), qos=1)
                if publish.rc != mqtt.MQTT_ERR_SUCCESS:
                    raise ConnectionError("No se pudo publicar el recibo")
                publish.wait_for_publish(timeout=5)
                if not publish.is_published():
                    raise TimeoutError("El broker no confirmó el recibo")
                self._ack(self.spool.done(key))
            except Exception as error:
                self.spool.defer(key, type(error).__name__)
                log.exception("PostgreSQL o transporte no disponible; cola conservada")
                break
    def run(self):
        self.client.connect_async(self.cfg.mqtt_host,self.cfg.mqtt_port,keepalive=60)
        self.client.loop_start()
        try:
            while not self.stop.wait(1):self.drain()
        finally:self.client.disconnect();self.client.loop_stop()

def main():
    logging.basicConfig(level=logging.INFO)
    runner=Ingestor()
    signal.signal(signal.SIGTERM,lambda *_:runner.stop.set());signal.signal(signal.SIGINT,lambda *_:runner.stop.set())
    runner.run()
if __name__=="__main__":main()
