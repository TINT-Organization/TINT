// sync_failover.js (R3) a través del gateway del banco, sin modificarlo, como sync-gateway.js.
// Con P1 (ADR 0033) sync-core corre en réplicas sin puerto publicado: la única entrada es
// wss://localhost/ws/sync por nginx y Caddy, que además reparte entre réplicas y pasa por el
// forward_auth de identity-api. Acepta el certificado autofirmado del banco y resuelve `localhost`
// a la IP del servidor (el sitio de Caddy es https://localhost).
import { options as base, setup, default as failover } from './sync_failover.js';

export const options = {
  ...base,
  insecureSkipTLSVerify: true,
  hosts: __ENV.SERVER_IP ? { localhost: __ENV.SERVER_IP } : {},
};
export { setup };
export default failover;
