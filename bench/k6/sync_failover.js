// Bench de conmutación por error de Redis para el Canal Sync (R3, escenario 3, patrón Cluster).
//
// A diferencia del loadtest de carga (services/sync-core/loadtest/sync.js, que abre la conexión una
// sola vez por VU y no reconecta), este script mide la RECUPERACIÓN cuando el primario de Redis cae
// y Sentinel promueve la réplica, usando la única señal que el servidor emite de forma continua
// pase lo que pase: el HEARTBEAT (1/s por conexión).
//
//   - VU 1 = Host: manda PLAY al conectar y SEEK cada CMD_EVERY; cada ACK se registra en
//     `sync_ack_latency_ms`. Mide que el host recupera el control.
//   - VUs 2..N = participantes: responden cada HEARTBEAT con SYNC_CHECK.
//   - TODAS las VUs marcan `sync_hb` (Trend con timestamp) en cada HEARTBEAT recibido: su hueco por
//     segundo es la ventana en que sync-core deja de servir durante la conmutación.
//   - Reconectan al cerrarse (1008/1011), como el navegador real. `sync_room_alive` cuenta las
//     salas conectadas al final (sobreviven a la caída).
//
// bench/failover.py --target sync-redis lo lanza, mata el primario y resume con la lógica pura
// (sync_recovery_window sobre los epochs de HEARTBEAT: segundos a recuperar).
//
// Uso directo:
//   k6 run -e ROOM_ID=r3 -e JWT_SECRET=$JWT_SECRET -e VUS=50 -e DURATION=90s \
//          --out csv=salida.csv bench/k6/sync_failover.js

import ws from 'k6/ws';
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
import { Counter, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'ws://localhost:8083';
const ROOM_ID = __ENV.ROOM_ID || `r3-${Date.now()}`;
const VUS = parseInt(__ENV.VUS || '50', 10);
const DURATION = __ENV.DURATION || '90s';
const CMD_EVERY = __ENV.CMD_EVERY || '1s';
const JWT_SECRET = __ENV.JWT_SECRET || '';
if (JWT_SECRET.trim().length < 32) {
  throw new Error('JWT_SECRET es obligatorio (>= 32 bytes, el mismo de sync-core)');
}
const JWT_ISSUER = __ENV.JWT_ISSUER || 'tint-identity';
const JWT_AUDIENCE = __ENV.JWT_AUDIENCE || 'tint:sync';

const HOLD_MS = durationMs(DURATION);
const CMD_MS = durationMs(CMD_EVERY);

export const options = {
  scenarios: {
    failover: {
      executor: 'per-vu-iterations',
      vus: VUS,
      iterations: 1,
      maxDuration: `${Math.ceil(HOLD_MS / 1000) + 60}s`,
    },
  },
  // Sin umbrales: la medición vive en el resumen de bench/failover.py (ventana de recuperación).
};

const heartbeat = new Trend('sync_hb', true);         // timestamp por HEARTBEAT recibido
const ackLatency = new Trend('sync_ack_latency_ms', true);
const cmdOk = new Counter('sync_cmd_ok');
const roomAlive = new Counter('sync_room_alive');

export function setup() {
  const exp = Math.floor(Date.now() / 1000) + Math.ceil(HOLD_MS / 1000) + 3600;
  const tokens = [];
  for (let vu = 1; vu <= VUS; vu++) {
    const host = vu === 1;
    tokens.push(
      signJWT({
        sub: host ? 'r3-host' : `r3-user-${vu}`,
        room_id: ROOM_ID,
        role: host ? 'host' : 'participant',
        nick: host ? 'Host' : `Espectador ${vu}`,
        iss: JWT_ISSUER,
        aud: JWT_AUDIENCE,
        exp,
      }),
    );
  }
  return { tokens };
}

export default function (data) {
  const isHost = __VU === 1;
  const token = data.tokens[(__VU - 1) % data.tokens.length];
  const url = `${BASE_URL}/ws/sync?room_id=${encodeURIComponent(ROOM_ID)}&token=${token}`;
  const deadline = Date.now() + HOLD_MS;
  let connectedAtEnd = false;

  // Reconecta hasta agotar HOLD_MS: una sesión puede cerrarse (1008 por SYNC_CHECK perdido durante
  // la caída, o 1011 si Redis no está al conectar). El navegador real también reconecta.
  while (Date.now() < deadline) {
    connectedAtEnd = session(url, deadline, isHost);
  }
  if (connectedAtEnd) roomAlive.add(1);
}

// Una sesión WS. Devuelve true si seguía abierta al llegar al deadline (no la cerró el servidor).
function session(url, deadline, isHost) {
  let openAtClose = false;

  ws.connect(url, null, (socket) => {
    let anchor = null;
    const inflight = {};  // comandos del host en vuelo: event_id -> sentMs

    const expectedPosition = () => {
      if (!anchor) return 0;
      if (anchor.status !== 'playing') return anchor.positionMs;
      const elapsed = Date.now() - anchor.localRecvMs + anchor.serverOffsetMs;
      return anchor.positionMs + elapsed * anchor.rate;
    };
    const applyAnchor = (msg) => {
      if (anchor && msg.version < anchor.version) return;
      anchor = {
        version: msg.version,
        status: msg.status,
        positionMs: msg.position_ms,
        rate: msg.rate || 1,
        localRecvMs: Date.now(),
        serverOffsetMs: (msg.server_time_ms || 0) - (msg.updated_at_ms || 0),
      };
    };
    const sendSeek = () => {
      const id = uuidv4();
      inflight[id] = Date.now();
      socket.send(JSON.stringify({
        event_id: id, type: 'SEEK', room_id: ROOM_ID,
        position_ms: Math.max(0, Math.round(expectedPosition() + 5000)),
        occurred_at: new Date().toISOString(),
      }));
    };

    socket.on('message', (raw) => {
      let msg;
      try { msg = JSON.parse(raw); } catch (_) { return; }
      switch (msg.type) {
        case 'STATE':
          applyAnchor(msg);
          if (isHost) {
            socket.send(JSON.stringify({
              event_id: uuidv4(), type: 'PLAY', room_id: ROOM_ID,
              position_ms: 0, occurred_at: new Date().toISOString(),
            }));
            socket.setInterval(sendSeek, CMD_MS);
          }
          break;
        case 'PLAY':
        case 'PAUSE':
        case 'SEEK':
          applyAnchor(msg);
          break;
        case 'HEARTBEAT':
          // Señal continua del servidor: su hueco por segundo = ventana de la conmutación.
          heartbeat.add(1);
          socket.send(JSON.stringify({
            event_id: uuidv4(), type: 'SYNC_CHECK', room_id: ROOM_ID,
            position_ms: Math.max(0, Math.round(expectedPosition())),
            echo_server_ts: msg.server_time_ms, occurred_at: new Date().toISOString(),
          }));
          break;
        case 'ACK': {
          const sentMs = inflight[msg.ref_event_id];
          if (sentMs !== undefined) {
            cmdOk.add(1);
            ackLatency.add(Date.now() - sentMs);
            delete inflight[msg.ref_event_id];
          }
          break;
        }
        default:
          break;
      }
    });

    socket.on('error', () => {});

    // Cierra al llegar al deadline; si el servidor no lo cerró antes, la sesión sobrevivió.
    socket.setTimeout(() => { openAtClose = true; socket.close(); },
      Math.max(0, deadline - Date.now()));
  });

  return openAtClose;
}

// ---------------------------------------------------------------------------

function signJWT(claims) {
  const header = encoding.b64encode(JSON.stringify({ alg: 'HS256', typ: 'JWT' }), 'rawurl');
  const payload = encoding.b64encode(JSON.stringify(claims), 'rawurl');
  const signature = crypto.hmac('sha256', JWT_SECRET, `${header}.${payload}`, 'base64rawurl');
  return `${header}.${payload}.${signature}`;
}

function uuidv4() {
  const b = new Uint8Array(crypto.randomBytes(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const h = Array.from(b, (x) => (x < 16 ? '0' : '') + x.toString(16)).join('');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

function durationMs(s) {
  const m = /^(\d+(?:\.\d+)?)(ms|s|m|h)$/.exec(String(s).trim());
  if (!m) throw new Error(`duración inválida: ${s}`);
  const mult = { ms: 1, s: 1000, m: 60000, h: 3600000 }[m[2]];
  return Math.round(parseFloat(m[1]) * mult);
}
