"""
Testa as rotas do backend contra um PostgreSQL de verdade, no banco
vguard_test (apagado e recriado a cada execução).

    createdb vguard_test      # uma vez
    python3 test_app.py
"""

import os
import tempfile
import time
import uuid

os.environ.setdefault("DATABASE_URL", "dbname=vguard_test")
os.environ["PHOTOS_DIR"] = tempfile.mkdtemp()
os.environ["DASHBOARD_PASSWORD"] = "senha-de-teste"

import psycopg2.extras
from fastapi.testclient import TestClient

import app

JPEG = b"\xff\xd8" + b"\x00" * 1000 + b"\xff\xd9"
VIEWER = ("vguard", "senha-de-teste")


def reset():
    with app.db() as cur:
        cur.execute("TRUNCATE health, telemetry, events, devices")
    return {"X-Device-Id": "vguard-01", "Authorization": "Bearer " + app.new_device("vguard-01")}


def event_body(ts, type="fadiga", **extra):
    return {"id": "ignorado", "type": type, "ts": ts, "score": 0.8,
            "data": {"obd": {"ts": ts, "speed": 60}},
            "window": [{"ts": ts - 1, "source": "obd", "data": {"speed": 58}}], **extra}


def count(table):
    with app.db() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM " + table)
        return cur.fetchone()["n"]


def test_device_auth(client, pi):
    bad = {**pi, "Authorization": "Bearer errado"}
    assert client.post("/api/health", json={}, headers=bad).status_code == 401
    assert client.post("/api/health", json={}, headers={"X-Device-Id": "vguard-01"}).status_code == 401
    other = {**pi, "X-Device-Id": "outro"}
    assert client.post("/api/health", json={}, headers=other).status_code == 401


def test_idempotent_ingestion(client, pi):
    # Telemetria: o mesmo lote duas vezes (confirmação perdida) não duplica.
    batch = {"items": [{"id": i, "ts": 1000.0 + i, "data": {"imu": {"ax": 0.1}}} for i in range(5)]}
    for _ in range(2):
        r = client.post("/api/telemetry", json=batch, headers=pi)
        assert r.status_code == 200, r.text
    assert count("telemetry") == 5

    # O SQLite da Pi reaproveita ids depois da limpeza: id repetido com ts novo é linha nova.
    reused = {"items": [{"id": 0, "ts": 2000.0, "data": {}}]}
    assert client.post("/api/telemetry", json=reused, headers=pi).status_code == 200
    assert count("telemetry") == 6

    # Evento: o mesmo UUID duas vezes vira um evento só.
    event_id = str(uuid.uuid4())
    for _ in range(2):
        r = client.put("/api/events/" + event_id, json=event_body(1002.5, has_photo=True), headers=pi)
        assert r.status_code == 200, r.text
    assert count("events") == 1

    # Tolerância: campo desconhecido e tipo novo não são recusados.
    r = client.put("/api/events/%s" % uuid.uuid4(), json=event_body(1003.0, "frenagem", novo=1), headers=pi)
    assert r.status_code == 200, r.text
    return event_id


def test_photo(client, pi, event_id):
    url = "/api/events/%s/photo" % event_id
    jpeg = {**pi, "Content-Type": "image/jpeg"}

    # Foto de evento que ainda não chegou: 409, o Sync tenta de novo.
    assert client.put("/api/events/%s/photo" % uuid.uuid4(), content=JPEG, headers=jpeg).status_code == 409
    # Recusas definitivas: não é JPEG, ou grande demais.
    assert client.put(url, content=b"GIF89a", headers=jpeg).status_code == 400
    big = b"\xff\xd8" + b"\x00" * app.MAX_PHOTO_BYTES
    assert client.put(url, content=big, headers=jpeg).status_code == 413

    # Antes da foto, o dashboard sabe que ela ainda está no cartão da Pi.
    assert client.get(url, auth=VIEWER).status_code == 404
    detail = client.get("/api/events/" + event_id, auth=VIEWER).json()
    assert detail["photo_pending"] and not detail["has_photo"]
    for _ in range(2):      # reenvio sobrescreve, sem erro
        assert client.put(url, content=JPEG, headers=jpeg).status_code == 200
    r = client.get(url, auth=VIEWER)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.content == JPEG
    assert not [n for n in os.listdir(app.PHOTOS_DIR) if n.endswith(".tmp")]


def test_dashboard(client, pi, event_id):
    # Sem login, ou com senha errada, nada do dashboard abre.
    for path in ["/", "/api/health", "/api/events", "/api/telemetry", "/api/events/" + event_id]:
        assert client.get(path).status_code == 401, path
        assert client.get(path, auth=("vguard", "errada")).status_code == 401, path

    r = client.get("/", auth=VIEWER)
    assert r.status_code == 200 and b"V-GUARD" in r.content

    # Antes de qualquer POST /health: campos do dispositivo vazios, sem quebrar.
    h = client.get("/api/health", auth=VIEWER).json()
    assert h["last_contact"] is None and h["pending"] is None and h["last_event"] == 1003.0

    health = {"ts": 1.0, "link": "wifi", "pending": {"telemetry": 0, "events": 0, "photos": 0},
              "storage": {"used": 0.4, "free_bytes": 10}, "temperature": 51.5,
              "cellular_bytes": 1234, "last_contact": None}
    assert client.post("/api/health", json=health, headers=pi).status_code == 200
    h = client.get("/api/health", auth=VIEWER).json()
    assert h["link"] == "wifi" and h["temperature"] == 51.5 and h["storage"]["used"] == 0.4
    assert h["last_contact"] > 1.0          # horário do servidor, não o do pacote

    events = client.get("/api/events", auth=VIEWER).json()
    assert [e["ts"] for e in events] == [1003.0, 1002.5]
    assert events[1]["has_photo"] and not events[1]["photo_pending"]
    assert not events[0]["has_photo"] and not events[0]["photo_pending"]   # evento sem foto
    assert client.get("/api/events?limit=1", auth=VIEWER).json() == events[:1]

    detail = client.get("/api/events/" + event_id, auth=VIEWER).json()
    assert detail["data"]["obd"]["speed"] == 60 and detail["window"][0]["source"] == "obd"
    assert client.get("/api/events/%s" % uuid.uuid4(), auth=VIEWER).status_code == 404

    telemetry = client.get("/api/telemetry", auth=VIEWER).json()
    assert [r["ts"] for r in telemetry] == sorted(r["ts"] for r in telemetry)
    assert len(telemetry) == 6


def test_fleet(client):
    # Segundo carro, com GPS e um evento recente; o vguard-01 segue sem GPS.
    other = {"X-Device-Id": "vguard-02", "Authorization": "Bearer " + app.new_device("vguard-02")}
    with app.db() as cur:
        cur.execute("UPDATE devices SET model = 'Onix', plate = 'ABC1D23', color = 'Prata'"
                    " WHERE id = 'vguard-02'")
    now = time.time()
    gps = {"gps": {"ts": now, "lat": -25.44, "lon": -49.27, "speed": 42.0}}
    assert client.post("/api/telemetry", json={"items": [{"ts": now, "data": gps}]}, headers=other).status_code == 200
    recent = str(uuid.uuid4())
    assert client.put("/api/events/" + recent, json=event_body(now), headers=other).status_code == 200

    assert client.get("/api/devices").status_code == 401
    fleet = {d["id"]: d for d in client.get("/api/devices", auth=VIEWER).json()}
    assert fleet["vguard-02"]["model"] == "Onix" and fleet["vguard-02"]["plate"] == "ABC1D23"
    assert (fleet["vguard-02"]["lat"], fleet["vguard-02"]["speed"]) == (-25.44, 42.0)
    assert fleet["vguard-02"]["events_24h"] == 1 and fleet["vguard-02"]["last_contact"] is None
    assert fleet["vguard-01"]["lat"] is None and fleet["vguard-01"]["events_24h"] == 0
    assert not fleet["vguard-01"]["simulated"]
    # Saúde da Pi na frota: vem do último POST /health; sem ele, fica vazia.
    assert (fleet["vguard-01"]["temperature"], fleet["vguard-01"]["storage_used"]) == (51.5, 0.4)
    assert (fleet["vguard-02"]["temperature"], fleet["vguard-02"]["storage_used"]) == (None, None)
    # Real e sem carro gravado: é o carro de teste da equipe.
    assert (fleet["vguard-01"]["model"], fleet["vguard-01"]["color"]) == ("Voyage", "Branco")

    # ?device= separa os carros; sem ele, valem todos.
    one = lambda path: client.get(path, auth=VIEWER).json()
    assert [e["id"] for e in one("/api/events?device=vguard-02")] == [recent]
    assert len(one("/api/events")) == 3
    assert [r["ts"] for r in one("/api/telemetry?device=vguard-02")] == [now]
    assert len(one("/api/telemetry?device=vguard-01")) == 6
    assert one("/api/health?device=vguard-02")["last_contact"] is None
    assert one("/api/health?device=vguard-01")["link"] == "wifi"
    assert one("/api/health?device=inexistente")["last_event"] is None


def test_telemetry_period(client):
    # 2 h de telemetria, 1 linha por segundo, terminando agora.
    app.new_device("vguard-03")
    # Ímpar e já passado: as 7200 linhas caem em exatamente 3600 grupos de 2 s.
    now = int(time.time()) // 2 * 2 - 1
    with app.db() as cur:
        psycopg2.extras.execute_values(cur, "INSERT INTO telemetry (device_id, ts, data) VALUES %s",
                                       [("vguard-03", float(now - s), '{"obd": {"speed": 1}}') for s in range(7200)])
    get = lambda since: client.get("/api/telemetry?device=vguard-03&since=%d" % since, auth=VIEWER).json()

    hour = get(now - 3600)                      # 1 h: tudo, 1 por segundo
    assert [r["ts"] for r in hour] == [float(t) for t in range(now - 3600, now + 1)]

    two = get(now - 7200)                       # 2 h: 1 a cada 2 s, no máximo 3600 pontos
    ts = [r["ts"] for r in two]
    assert ts == sorted(ts) and len(ts) == 3600
    assert all(b - a == 2 for a, b in zip(ts, ts[1:])) and ts[-1] == now
    assert two[0]["data"] == {"obd": {"speed": 1}}

    assert get(now + 60) == []                  # since no futuro: nada, sem erro


if __name__ == "__main__":
    with TestClient(app.app) as client:
        pi = reset()
        test_device_auth(client, pi)
        event_id = test_idempotent_ingestion(client, pi)
        test_photo(client, pi, event_id)
        test_dashboard(client, pi, event_id)
        test_fleet(client)
        test_telemetry_period(client)
    print("OK")
