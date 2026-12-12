// P2 Competing Consumers: ~500 usuarios concurrentes sobre identity-api mientras media-worker transcodifica.
//
// Cada VU abre la invitación de la sala (GET /api/v1/invitations/:code: 3 lecturas en PostgreSQL,
// sin auth, lo mismo que hace cada invitado al entrar) y espera 1 s, como en el Laboratorio 6.
// Mide cuánto empeora la latencia del resto del sistema al sumar workers en el mismo host.
// Variables: BASE_URL, VUS (500), DURATION (150s), CODE.
import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE_URL = __ENV.BASE_URL || 'http://127.0.0.1:58081';
const CODE = __ENV.CODE || 'CCBENCH00001';

export const options = {
  scenarios: {
    usuarios: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: '5s', target: parseInt(__ENV.VUS || '500', 10) },
        { duration: __ENV.DURATION || '150s', target: parseInt(__ENV.VUS || '500', 10) },
      ],
      gracefulRampDown: '5s',
    },
  },
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
};

export default function () {
  const res = http.get(`${BASE_URL}/api/v1/invitations/${CODE}`);
  check(res, { 'status 200': (r) => r.status === 200 });
  sleep(1);
}
