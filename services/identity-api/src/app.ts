import express from 'express';
import cors from 'cors';
import router, { healthz } from './routes/v1.js';
import { correlationMiddleware } from './middlewares/correlation.js';
import { errorHandler } from './middlewares/error.js';
import { isDraining } from './lifecycle/shutdown.js';

const app = express();
app.use(cors());
app.use(correlationMiddleware);
// Cierre ordenado (ADR 0038): mientras la réplica se drena, ninguna conexión se reutiliza.
app.use((_req, res, next) => {
  if (isDraining()) res.set('Connection', 'close');
  next();
});
app.use(express.json());
// Alias interno para la sonda del contenedor (ADR 0021). Caddy intercepta /healthz.
app.get('/healthz', healthz);
app.use('/api/v1', router);
app.use((_req, res) => {
  res.status(404).json({ error: 'Not found' });
});
app.use(errorHandler);

export default app;
