"""
V-GUARD — Backend (FastAPI + PostgreSQL).

Recebe o que o Sync da Raspberry Pi envia e serve o dashboard:

    Raspberry Pi (Sync)              Dashboard (navegador)
    POST /api/health                 GET /api/devices  (frota)
    POST /api/telemetry              GET /api/health, /api/telemetry  (?device=<id>, ?since=, ?until=)
                                     GET /api/telemetry/series  (o gráfico: média, mín. e máx. por intervalo)
    PUT  /api/events/{id}            GET /api/events (?device=<id>, ?since=, ?until=), /api/events/{id}
                                     GET /api/days  (os dias com dados, para o calendário)
    PUT  /api/events/{id}/photo      GET /api/events/{id}/photo
                                     GET /  (index.html do dashboard)

Contratos: integracao/events/sync.py (envio) e dashboard/README.md (consulta).
Documentação OpenAPI em /docs.

    uvicorn app:app                              # servidor
    python3 app.py novo-dispositivo vguard-01    # gera o token de um dispositivo
    python3 app.py carro vguard-01 Voyage ABC1D23 Branco   # placa do carro, para a frota
"""

import contextlib
import hashlib
import hmac
import os
import secrets
import sys
import time
import uuid
import zoneinfo
from typing import Optional

import psycopg2
import psycopg2.extras
import psycopg2.pool
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

HERE = os.path.dirname(os.path.abspath(__file__))

DATABASE_URL = os.environ.get("DATABASE_URL", "dbname=vguard")
PHOTOS_DIR = os.environ.get("PHOTOS_DIR", os.path.join(HERE, "fotos"))
DASHBOARD_DIR = os.environ.get("DASHBOARD_DIR", os.path.join(HERE, "..", "dashboard"))
# Sem senha definida, o dashboard fica fechado: o servidor expõe fotos de motoristas.
DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "vguard")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")

# Uma foto VGA em JPEG tem ~50 kB; acima disto é erro, não foto.
MAX_PHOTO_BYTES = 5 * 1024 * 1024
# Teto de linhas por consulta (1 linha/s = ~3 h).
TELEMETRY_LIMIT = 10000
# Pontos no máximo por período pedido (?since=): o gráfico de 7 dias não
# baixa 600 mil linhas a cada atualização.
TELEMETRY_POINTS = 3600
# Acima disto o carro está andando: o mesmo MOVING_KMH do sem rosto na Pi
# (integracao/events/event_manager.py) e do "Em movimento" do painel.
MOVING_KMH = 3.0
# Fusos que o /api/days aceita (a base do sistema; no Windows, só com o pacote tzdata).
TIMEZONES = zoneinfo.available_timezones()


# ============================================================
# BANCO
# ============================================================

pool = None


def connect():
    global pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 10, DATABASE_URL)
    with db() as cur, open(os.path.join(HERE, "schema.sql")) as f:
        cur.execute(f.read())


@contextlib.contextmanager
def db():
    """Cursor numa transação: commit ao sair, rollback se der erro."""
    conn = pool.getconn()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
    finally:
        pool.putconn(conn)


def hash_token(token):
    # Token aleatório de 256 bits: sha256 basta, não precisa de hash lento.
    return hashlib.sha256(token.encode()).hexdigest()


def new_device(device_id):
    """Cria (ou troca o token de) um dispositivo. Devolve o token, que só aparece aqui."""
    token = secrets.token_urlsafe(32)
    with db() as cur:
        cur.execute(
            "INSERT INTO devices (id, token_hash) VALUES (%s, %s)"
            " ON CONFLICT (id) DO UPDATE SET token_hash = EXCLUDED.token_hash",
            (device_id, hash_token(token))
        )
    return token


@contextlib.asynccontextmanager
async def lifespan(app):
    connect()
    yield
    pool.closeall()


app = FastAPI(title="V-GUARD", lifespan=lifespan)


@app.exception_handler(psycopg2.Error)
def database_down(request, error):
    # 503 = o Sync tenta de novo mais tarde; nada sai da fila da Pi.
    return JSONResponse({"detail": "banco indisponível"}, status_code=503)


# ============================================================
# AUTENTICAÇÃO
# ============================================================

def device(authorization: str = Header(""), x_device_id: str = Header("")):
    """Dispositivo dono do token. 401 faz o Sync tentar de novo, sem perder nada."""
    with db() as cur:
        cur.execute("SELECT token_hash FROM devices WHERE id = %s", (x_device_id,))
        row = cur.fetchone()

    token = authorization.removeprefix("Bearer ")
    if not row or not hmac.compare_digest(row["token_hash"], hash_token(token)):
        raise HTTPException(401, "dispositivo ou token inválido")
    return x_device_id


basic = HTTPBasic()


def viewer(credentials: HTTPBasicCredentials = Depends(basic)):
    if not DASHBOARD_PASSWORD:
        raise HTTPException(503, "defina DASHBOARD_PASSWORD para abrir o dashboard")
    ok = hmac.compare_digest(credentials.username.encode(), DASHBOARD_USER.encode())
    ok &= hmac.compare_digest(credentials.password.encode(), DASHBOARD_PASSWORD.encode())
    if not ok:
        raise HTTPException(401, "usuário ou senha inválidos", {"WWW-Authenticate": "Basic"})


# ============================================================
# RECEBIMENTO (Sync da Raspberry Pi)
# ============================================================

# Modelos tolerantes: campos extras são aceitos e ignorados. O Sync trata
# 400/413/422 como recusa definitiva (o item sai da fila e fica só no SD),
# então um campo novo na Pi não pode fazer o servidor recusar dados.

class TelemetryRow(BaseModel):
    ts: float
    data: dict


class TelemetryBatch(BaseModel):
    items: list[TelemetryRow]


class Event(BaseModel):
    type: str           # "fadiga", "distracao"; tipos novos (RF34, RF35) passam
    ts: float
    score: Optional[float] = None
    data: dict = {}
    has_photo: bool = False   # a foto existe na Pi, mesmo que ainda não tenha chegado
    window: list = []


@app.post("/api/health")
def receive_health(data: dict = Body(...), device_id: str = Depends(device)):
    with db() as cur:
        cur.execute(
            "INSERT INTO health VALUES (%s, %s, %s) ON CONFLICT (device_id)"
            " DO UPDATE SET received_at = EXCLUDED.received_at, data = EXCLUDED.data",
            (device_id, time.time(), psycopg2.extras.Json(data))
        )
    return {"ok": True}


@app.post("/api/telemetry")
def receive_telemetry(batch: TelemetryBatch, device_id: str = Depends(device)):
    # Reenvio de um lote já gravado (confirmação perdida) não duplica nada.
    with db() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO telemetry (device_id, ts, data) VALUES %s ON CONFLICT DO NOTHING",
            [(device_id, row.ts, psycopg2.extras.Json(row.data)) for row in batch.items]
        )
    return {"ok": True, "items": len(batch.items)}


@app.put("/api/events/{event_id}")
def receive_event(event_id: uuid.UUID, event: Event, device_id: str = Depends(device)):
    with db() as cur:
        cur.execute(
            "INSERT INTO events (id, device_id, type, ts, score, data, event_window, photo_expected)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
            (str(event_id), device_id, event.type, event.ts, event.score,
             psycopg2.extras.Json(event.data), psycopg2.extras.Json(event.window),
             event.has_photo)
        )
    return {"ok": True}


@app.put("/api/events/{event_id}/photo")
def receive_photo(
    event_id: uuid.UUID,
    jpeg: bytes = Body(..., media_type="image/jpeg"),
    device_id: str = Depends(device),
):
    if len(jpeg) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "foto grande demais")
    if not jpeg.startswith(b"\xff\xd8"):
        raise HTTPException(400, "não é um JPEG")

    with db() as cur:
        cur.execute(
            "SELECT 1 FROM events WHERE id = %s AND device_id = %s",
            (str(event_id), device_id)
        )
        if not cur.fetchone():
            # O Sync só manda a foto depois dos metadados; se chegou antes,
            # 409 faz ele tentar de novo no próximo ciclo.
            raise HTTPException(409, "evento ainda não recebido")

    # Arquivo antes da linha no banco: o banco nunca aponta para foto inexistente.
    name = "%s.jpg" % event_id
    os.makedirs(PHOTOS_DIR, exist_ok=True)
    tmp = os.path.join(PHOTOS_DIR, name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(jpeg)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, os.path.join(PHOTOS_DIR, name))

    with db() as cur:
        cur.execute("UPDATE events SET photo = %s WHERE id = %s", (name, str(event_id)))
    return {"ok": True}


# ============================================================
# CONSULTA (dashboard) — rotas descritas no README do dashboard
# ============================================================

# ?device=<id> filtra por dispositivo; sem ele, valem todos (como antes da frota).
DEVICE_FILTER = "(%(device)s IS NULL OR device_id = %(device)s)"

# O carro de teste da equipe: dispositivo real sem carro gravado aparece como ele.
# O `python3 app.py carro ...` grava a placa (ou outro carro) por cima.
REAL_CAR = {"model": "Voyage", "color": "Branco", "plate": None}


def event_json(row):
    return {
        "id": str(row["id"]),
        "type": row["type"],
        "ts": row["ts"],
        "score": row["score"],
        "data": row["data"],
        "has_photo": row["photo"] is not None,
        # foto tirada, mas ainda no cartão da Pi esperando o envio
        "photo_pending": row["photo_expected"] and row["photo"] is None,
    }


@app.get("/api/devices", dependencies=[Depends(viewer)])
def devices():
    """Resumo de cada carro para a tela da frota: carro, contato, posição, saúde da Pi e alertas."""
    with db() as cur:
        cur.execute(
            "SELECT d.id, d.model, d.plate, d.color, d.simulated,"
            " h.received_at AS last_contact, h.data AS health, t.ts AS telemetry_ts, t.data AS telemetry,"
            " (SELECT COUNT(*) FROM events e WHERE e.device_id = d.id AND e.ts > %s) AS events_24h"
            " FROM devices d LEFT JOIN health h ON h.device_id = d.id"
            # Só a última linha: GPS sem fix nela = posição atual desconhecida.
            " LEFT JOIN LATERAL (SELECT ts, data FROM telemetry WHERE device_id = d.id"
            "  ORDER BY ts DESC LIMIT 1) t ON true"
            " ORDER BY d.simulated, d.id",
            (time.time() - 86400,)
        )
        rows = cur.fetchall()

    for r in rows:
        data = r.pop("telemetry") or {}
        gps, obd = data.get("gps") or {}, data.get("obd") or {}
        r.update(lat=gps.get("lat"), lon=gps.get("lon"), speed=gps.get("speed", obd.get("speed")))
        saude = r.pop("health") or {}
        r.update(temperature=saude.get("temperature"),
                 storage_used=(saude.get("storage") or {}).get("used"))
        if not r["simulated"]:
            r.update({k: r[k] or v for k, v in REAL_CAR.items()})
    return rows


@app.get("/api/health", dependencies=[Depends(viewer)])
def health(device: Optional[str] = None):
    q = {"device": device}
    with db() as cur:
        cur.execute("SELECT received_at, data FROM health WHERE " + DEVICE_FILTER +
                    " ORDER BY received_at DESC LIMIT 1", q)
        row = cur.fetchone()
        cur.execute(
            "SELECT (SELECT MAX(ts) FROM events WHERE " + DEVICE_FILTER + ") AS event,"
            " (SELECT MAX(ts) FROM telemetry WHERE " + DEVICE_FILTER + ") AS telemetry,"
            # A mesma conta dos "alertas 24 h" da frota (/api/devices).
            " (SELECT COUNT(*) FROM events WHERE " + DEVICE_FILTER + " AND ts > %(day)s) AS events_24h",
            {**q, "day": time.time() - 86400}
        )
        last = cur.fetchone()

    h = row["data"] if row else {}
    return {
        "ts": time.time(),
        "pending": h.get("pending"),        # o que ainda está no cartão da Pi
        "storage": h.get("storage"),
        "last_event": last["event"],
        "events_24h": last["events_24h"],   # recebidos pelo servidor; os da Pi a enviar estão em pending
        "last_telemetry": last["telemetry"],
        "link": h.get("link"),
        "temperature": h.get("temperature"),
        "cellular_bytes": h.get("cellular_bytes"),
        "last_contact": row["received_at"] if row else None,
    }


@app.get("/api/events", dependencies=[Depends(viewer)])
def events(limit: int = 200, device: Optional[str] = None,
           since: Optional[float] = None, until: Optional[float] = None):
    """Do mais novo para o mais antigo. since/until (epoch, em s) como na telemetria: ts >= since e ts < until."""
    with db() as cur:
        cur.execute("SELECT * FROM events WHERE " + DEVICE_FILTER +
                    " AND (%(since)s IS NULL OR ts >= %(since)s) AND (%(until)s IS NULL OR ts < %(until)s)"
                    " ORDER BY ts DESC LIMIT %(limit)s",
                    {"device": device, "limit": limit, "since": since, "until": until})
        return [event_json(r) for r in cur.fetchall()]


@app.get("/api/days", dependencies=[Depends(viewer)])
def days(device: Optional[str] = None, tz: str = "America/Sao_Paulo"):
    """
    Os dias com dados, para o calendário do painel: eventos e linhas de
    telemetria (~1 por segundo) por dia no fuso tz (o do navegador), do mais antigo ao mais novo.
    """
    # Validado aqui: um fuso que o PostgreSQL recusa viraria o 503 de "banco indisponível".
    if tz not in TIMEZONES:
        raise HTTPException(400, "fuso horário desconhecido")
    # ponytail: lê o ts de toda a telemetria do carro; contar só os eventos, ou
    # guardar a contagem por dia, se os carros simulados deixarem isto lento.
    por_dia = ("SELECT (to_timestamp(ts) AT TIME ZONE %(tz)s)::date AS day, count(*) AS n"
               " FROM {} WHERE " + DEVICE_FILTER + " GROUP BY 1")
    with db() as cur:
        cur.execute(
            "SELECT to_char(day, 'YYYY-MM-DD') AS day, coalesce(e.n, 0) AS events, coalesce(t.n, 0) AS telemetry"
            " FROM (" + por_dia.format("events") + ") e"
            " FULL JOIN (" + por_dia.format("telemetry") + ") t USING (day) ORDER BY 1",
            {"device": device, "tz": tz}
        )
        return cur.fetchall()


@app.get("/api/events/{event_id}", dependencies=[Depends(viewer)])
def event(event_id: uuid.UUID):
    with db() as cur:
        cur.execute("SELECT * FROM events WHERE id = %s", (str(event_id),))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "evento inexistente")
    return {**event_json(row), "window": row["event_window"]}


@app.get("/api/events/{event_id}/photo", dependencies=[Depends(viewer)])
def photo(event_id: uuid.UUID):
    with db() as cur:
        cur.execute("SELECT photo FROM events WHERE id = %s", (str(event_id),))
        row = cur.fetchone()
    # O nome do arquivo vem do banco, nunca da URL.
    path = row and row["photo"] and os.path.join(PHOTOS_DIR, row["photo"])
    if not path or not os.path.exists(path):
        raise HTTPException(404, "foto ainda não recebida")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/telemetry", dependencies=[Depends(viewer)])
def telemetry(device: Optional[str] = None, since: Optional[float] = None,
              until: Optional[float] = None):
    """
    As linhas como chegaram, para o mapa e os mostradores (o gráfico usa a
    /api/telemetry/series). Sem since: as últimas TELEMETRY_LIMIT linhas. Com
    since (epoch, em s): de since até until (ou agora), 1 a cada
    floor(linhas / TELEMETRY_POINTS) linhas, no mínimo 1, a contar da mais
    nova: até 2 x TELEMETRY_POINTS pontos.
    """
    with db() as cur:
        if since is None:
            cur.execute(
                "SELECT ts, data FROM telemetry WHERE " + DEVICE_FILTER +
                " ORDER BY ts DESC LIMIT %(limit)s",
                {"device": device, "limit": TELEMETRY_LIMIT}
            )
            return list(reversed(cur.fetchall()))
        # Uma a cada k linhas basta para o trajeto no mapa; o gráfico, que precisa
        # dos picos, usa a média, o mínimo e o máximo da série. k vem das linhas
        # que existem, não do período: uma volta de 13 min em "7 dias" vem inteira.
        # floor, não ceil: "1 h" tem 3601 linhas e continua 1 por segundo.
        # shortcut: o count(*) OVER () lê o jsonb do período todo; contar só ts se 7 dias contínuos ficarem lentos.
        cur.execute(
            "SELECT ts, data FROM (SELECT ts, data,"
            " row_number() OVER (ORDER BY ts DESC) - 1 AS i, count(*) OVER () AS total"
            " FROM telemetry WHERE " + DEVICE_FILTER + " AND ts >= %(since)s"
            " AND (%(until)s IS NULL OR ts < %(until)s)) r"
            " WHERE mod(i, greatest(1, floor(total / %(points)s))::int) = 0"
            " ORDER BY ts LIMIT %(limit)s",
            {"device": device, "since": since, "until": until, "points": TELEMETRY_POINTS, "limit": TELEMETRY_LIMIT}
        )
        return cur.fetchall()


# Intervalos da série em s: horários redondos, para o rótulo dizer "média de 5 min".
SERIES_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)


def _number(path):
    """O valor do JSONB como número, ou NULL se não for número (um texto não derruba a consulta)."""
    return ("CASE WHEN jsonb_typeof(data #> '{%s}') = 'number'"
            " THEN (data #>> '{%s}')::float END" % (path, path))


@app.get("/api/telemetry/series", dependencies=[Depends(viewer)])
def telemetry_series(since: float, device: Optional[str] = None,
                     until: Optional[float] = None, buckets: int = 300):
    """
    O gráfico do painel: de since até until (ou agora), por intervalo de
    `step` s, a média, o mínimo e o máximo da velocidade (a do OBD-II ou, sem
    ela, a do GPS) e da rotação, e quanto tempo o carro andou. `step` é o
    menor de SERIES_STEPS que dá até `buckets` intervalos (o painel pede
    metade da largura do gráfico em pixels). Intervalo sem linha não vem.
    """
    until = time.time() if until is None else until
    buckets = min(max(buckets, 10), 1000)
    span = max(until - since, 1)
    step = next((s for s in SERIES_STEPS if span / s <= buckets), SERIES_STEPS[-1])
    with db() as cur:
        cur.execute(
            "WITH r AS (SELECT ts,"
            " coalesce(" + _number("obd,speed") + ", " + _number("gps,speed") + ") AS sp, "
            + _number("obd,rpm") + " AS rpm"
            " FROM telemetry WHERE " + DEVICE_FILTER + " AND ts >= %(since)s AND ts < %(until)s)"
            " SELECT floor(ts / %(step)s) * %(step)s AS t, count(*) AS n,"
            " avg(sp) AS speed_avg, min(sp) AS speed_min, max(sp) AS speed_max,"
            " avg(rpm) AS rpm_avg, min(rpm) AS rpm_min, max(rpm) AS rpm_max,"
            " count(*) FILTER (WHERE sp > %(moving)s) AS moving,"
            " coalesce(sum(sp) FILTER (WHERE sp > %(moving)s), 0) AS moving_speed_sum"
            " FROM r GROUP BY 1 ORDER BY 1",
            {"device": device, "since": since, "until": until, "step": step, "moving": MOVING_KMH}
        )
        return {"step": step, "series": cur.fetchall()}


@app.get("/", dependencies=[Depends(viewer)])
def dashboard():
    # no-store: uma versão nova do dashboard chega sem precisar limpar o cache.
    return FileResponse(os.path.join(DASHBOARD_DIR, "index.html"), headers={"Cache-Control": "no-store"})


# ============================================================

if __name__ == "__main__":
    if sys.argv[1:2] == ["carro"] and len(sys.argv) == 6:
        connect()
        with db() as cur:
            cur.execute("UPDATE devices SET model = %s, plate = %s, color = %s WHERE id = %s",
                        (*sys.argv[3:6], sys.argv[2]))
            if not cur.rowcount:
                sys.exit("dispositivo %s não cadastrado" % sys.argv[2])
        sys.exit("Carro do %s: %s %s, placa %s." % (sys.argv[2], sys.argv[3], sys.argv[5], sys.argv[4]))
    if sys.argv[1:2] != ["novo-dispositivo"] or len(sys.argv) != 3:
        sys.exit("uso: python3 app.py novo-dispositivo <id>\n"
                 "     python3 app.py carro <id> <modelo> <placa> <cor>")
    connect()
    token = new_device(sys.argv[2])
    print("Dispositivo %s cadastrado. Na Raspberry Pi:\n" % sys.argv[2])
    print("    export VGUARD_DEVICE=%s" % sys.argv[2])
    print("    export VGUARD_TOKEN=%s\n" % token)
    print("O token não fica guardado no servidor: anote agora.")
