import { DatabaseSync } from 'node:sqlite';
import { mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import argon2 from 'argon2';
import nodemailer from 'nodemailer';
import { betterAuth } from 'better-auth';
import { twoFactor } from 'better-auth/plugins';
import { APIError } from 'better-auth/api';
import { createAuthMiddleware } from 'better-auth/api';
import { getMigrations } from 'better-auth/db/migration';

const requiredSecret = process.env.BETTER_AUTH_SECRET;
if (!requiredSecret || Buffer.byteLength(requiredSecret) < 32) {
  throw new Error('BETTER_AUTH_SECRET must contain at least 32 bytes.');
}

const authDbPath = resolve(process.env.JOB_BEEPER_BETTER_AUTH_DB || './better-auth.db');
const appDbPath = resolve(process.env.JOB_RADAR_DB || './jobs.db');
const appBaseURL = process.env.JOB_BEEPER_BETTER_AUTH_BASE_URL || 'http://127.0.0.1:8001';
const appOrigin = new URL(appBaseURL).origin;
mkdirSync(dirname(authDbPath), { recursive: true });
mkdirSync(dirname(appDbPath), { recursive: true });

const authDatabase = new DatabaseSync(authDbPath);
authDatabase.exec('PRAGMA busy_timeout=5000; PRAGMA journal_mode=WAL;');
const appDatabase = new DatabaseSync(appDbPath);
appDatabase.exec('PRAGMA busy_timeout=5000; PRAGMA journal_mode=WAL;');
appDatabase.exec(`
  CREATE TABLE IF NOT EXISTS better_auth_account_links (
    app_user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    better_auth_user_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
  );
`);

const appUsersTableExists = () => Boolean(appDatabase.prepare(
  "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'",
).get());
const appUserByEmail = email => appUsersTableExists()
  ? appDatabase.prepare(
    'SELECT id,email,email_normalized,password_hash,role,status FROM users WHERE email_normalized=?',
  ).get(email)
  : null;
const appLinkByUserId = userId => appUsersTableExists()
  ? appDatabase.prepare(
    'SELECT better_auth_user_id FROM better_auth_account_links WHERE app_user_id=?',
  ).get(userId)
  : null;
const linkAppUser = (appUserId, betterAuthUserId, createdAt) => {
  if (!appUsersTableExists()) return;
  appDatabase.prepare(`
    INSERT INTO better_auth_account_links(app_user_id,better_auth_user_id,created_at)
    VALUES(?,?,?)
    ON CONFLICT(app_user_id) DO UPDATE SET better_auth_user_id=excluded.better_auth_user_id
  `).run(appUserId, betterAuthUserId, createdAt);
};

const auth = betterAuth({
  appName: 'Break-up',
  baseURL: appBaseURL,
  basePath: '/api/auth/better',
  secret: requiredSecret,
  trustedOrigins: [
    ...new Set([
      appOrigin,
      appOrigin.replace('127.0.0.1', 'localhost'),
      'http://127.0.0.1:8001',
      'http://localhost:8001',
    ]),
  ],
  database: authDatabase,
  advanced: {
    database: { joins: true },
  },
  user: {
    additionalFields: {
      role: { type: ['user', 'admin'], required: false, defaultValue: 'user', input: false },
      appUserId: { type: 'number', required: false, input: false },
    },
  },
  emailAndPassword: {
    enabled: true,
    minPasswordLength: 12,
    maxPasswordLength: 128,
    requireEmailVerification: false,
    revokeSessionsOnPasswordReset: true,
    resetPasswordTokenExpiresIn: 30 * 60,
    password: {
      hash: password => argon2.hash(password, {
        type: argon2.argon2id,
        timeCost: 2,
        memoryCost: 19456,
        parallelism: 1,
      }),
      verify: async ({ hash, password }) => {
        try { return await argon2.verify(hash, password); }
        catch { return false; }
      },
    },
    sendResetPassword: async ({ user, url }) => {
      const host = process.env.JOB_BEEPER_SMTP_HOST?.trim();
      const from = process.env.JOB_BEEPER_SMTP_FROM?.trim();
      if (!host || !from) throw new Error('Password reset email is not configured.');
      const port = Number(process.env.JOB_BEEPER_SMTP_PORT || 587);
      const username = process.env.JOB_BEEPER_SMTP_USERNAME || '';
      const password = process.env.JOB_BEEPER_SMTP_PASSWORD || '';
      const transport = nodemailer.createTransport({
        host,
        port,
        secure: port === 465,
        requireTLS: port === 587,
        ...(username ? { auth: { user: username, pass: password } } : {}),
        connectionTimeout: 8000,
        greetingTimeout: 8000,
        socketTimeout: 12000,
      });
      await transport.sendMail({
        from,
        to: user.email,
        subject: 'Reset your Break-up password',
        text: `Use this one-time link to reset your password. It expires in 30 minutes:\n\n${url}\n\nIf you did not request this, you can ignore this email.`,
      });
    },
    onPasswordReset: async ({ user }) => {
      const local = appUserByEmail(String(user.email || '').trim().toLowerCase());
      if (local) linkAppUser(Number(local.id), String(user.id), new Date().toISOString());
    },
  },
  session: {
    expiresIn: 7 * 24 * 60 * 60,
    updateAge: 24 * 60 * 60,
  },
  rateLimit: {
    enabled: true,
    storage: 'database',
    window: 60,
    max: 30,
    customRules: {
      '/sign-in/email': { window: 15 * 60, max: 5 },
      '/sign-up/email': { window: 60 * 60, max: 5 },
      '/request-password-reset': { window: 15 * 60, max: 5 },
      '/reset-password': { window: 15 * 60, max: 10 },
    },
  },
  verification: {
    storeIdentifier: 'hashed',
  },
  plugins: [twoFactor({ issuer: 'Break-up' })],
  hooks: {
    before: createAuthMiddleware(async context => {
      if (context.path !== '/sign-in/email') return;
      const email = String(context.body?.email || '').trim().toLowerCase();
      const local = appUserByEmail(email);
      if (local && local.status !== 'active') {
        throw new APIError('UNAUTHORIZED', { message: 'Invalid email or password.' });
      }
    }),
  },
});

function nowIso() { return new Date().toISOString(); }

export async function syncLegacyUsers() {
  let rows;
  try {
    rows = appDatabase.prepare(
      `SELECT id,email,email_normalized,password_hash,role,status FROM users WHERE status='active'`,
    ).all();
  } catch (error) {
    if (String(error.message).includes('no such table')) return;
    throw error;
  }

  const { internalAdapter } = await auth.$context;
  for (const row of rows) {
    const email = String(row.email_normalized || row.email || '').trim().toLowerCase();
    if (!email || !String(row.password_hash || '').startsWith('$argon2')) continue;
    const linked = appLinkByUserId(Number(row.id));
    const found = await internalAdapter.findUserByEmail(email, { includeAccounts: true });
    if (!found) {
      const created = await internalAdapter.createUser({
        email,
        name: String(row.email || email),
        emailVerified: true,
        role: row.role === 'admin' ? 'admin' : 'user',
        appUserId: Number(row.id),
      }, { method: 'admin' });
      await internalAdapter.createAccount({
        userId: created.id,
        providerId: 'credential',
        accountId: created.id,
        password: row.password_hash,
      });
      continue;
    }

    await internalAdapter.updateUser(found.user.id, {
      role: row.role === 'admin' ? 'admin' : 'user',
      appUserId: Number(row.id),
    });
    const credential = found.accounts.find(account => account.providerId === 'credential');
    if (credential && !linked && credential.password !== row.password_hash) {
      await internalAdapter.deleteUserSessions(found.user.id);
      await internalAdapter.updatePassword(found.user.id, row.password_hash);
    } else if (!credential && !linked) {
      await internalAdapter.createAccount({
        userId: found.user.id,
        providerId: 'credential',
        accountId: found.user.id,
        password: row.password_hash,
      });
    }
  }
}

export async function migrateAuthSchema() {
  const migrations = await getMigrations(auth.options);
  await migrations.runMigrations();
}

export { auth, authDbPath, appDbPath };
