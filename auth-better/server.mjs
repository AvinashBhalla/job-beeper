import { createServer } from 'node:http';
import { auth, migrateAuthSchema, syncLegacyUsers } from './auth.mjs';
import { toNodeHandler } from 'better-auth/node';

const host = process.env.JOB_BEEPER_BETTER_AUTH_HOST || '127.0.0.1';
const port = Number(process.env.JOB_BEEPER_BETTER_AUTH_PORT || 8002);
const authHandler = toNodeHandler(auth);

await migrateAuthSchema();
await syncLegacyUsers();

const server = createServer(async (request, response) => {
  if (request.url === '/__health') {
    response.writeHead(200, { 'content-type': 'application/json', 'cache-control': 'no-store' });
    response.end('{"status":"ok"}');
    return;
  }

  const path = new URL(request.url || '/', 'http://127.0.0.1').pathname;
  if (request.method === 'POST' && [
    '/api/auth/better/sign-in/email',
    '/api/auth/better/sign-up/email',
    '/api/auth/better/request-password-reset',
  ].includes(path)) {
    await syncLegacyUsers();
  }

  try {
    await authHandler(request, response);
  } catch (error) {
    console.error('Better Auth request failed:', error?.name || 'Error');
    if (!response.headersSent) {
      response.writeHead(503, { 'content-type': 'application/json', 'cache-control': 'no-store' });
    }
    if (!response.writableEnded) response.end('{"message":"Authentication service unavailable."}');
  }
});

server.listen(port, host, () => {
  console.log(`Better Auth listening on http://${host}:${port}`);
});

function close() {
  server.close(() => process.exit(0));
}
process.on('SIGINT', close);
process.on('SIGTERM', close);
