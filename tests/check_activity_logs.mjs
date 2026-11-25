// Run against isolated PostgreSQL via PGlite, never against the project database.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
const { PGlite } = await import(pathToFileURL(process.argv[2]).href);
const db = new PGlite();
await db.exec('CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role BYPASSRLS;');
const migration = await readFile(new URL('../migrations/20261125_activity_logs.sql', import.meta.url), 'utf8');
await db.exec(migration);
await db.exec(migration);
const insert = `INSERT INTO activity_logs(id,occurred_at,actor_id,actor_username,action,method,route,status_code,outcome,duration_ms)
VALUES ('00000000-0000-0000-0000-000000000001',now(),'deleted-user','old_username','update_user','PUT','/api/users/{user_id}',200,'success',10)
ON CONFLICT(id) DO NOTHING`;
await db.exec('SET ROLE service_role');
await db.exec(insert);
await db.exec(insert);
assert.equal((await db.query('SELECT count(*) FROM activity_logs')).rows[0].count, 1);
for (const operation of ['DELETE FROM activity_logs', "UPDATE activity_logs SET actor_username='forged'", 'TRUNCATE activity_logs']) {
  await assert.rejects(db.exec(operation), /permission denied|append-only/);
}
for (const role of ['anon', 'authenticated']) {
  await db.exec(`RESET ROLE; SET ROLE ${role}`);
  await assert.rejects(db.query('SELECT * FROM activity_logs'), /permission denied/);
  await assert.rejects(db.exec(insert), /permission denied/);
}
await db.exec('RESET ROLE');
for (const operation of ['DELETE FROM activity_logs', "UPDATE activity_logs SET action='forged'", 'TRUNCATE activity_logs']) {
  await assert.rejects(db.exec(operation), /append-only/);
}
assert.equal((await db.query('SELECT actor_username FROM activity_logs')).rows[0].actor_username, 'old_username');
await db.close();
console.log('Activity log SQL checks passed: repeatability, insert/deduplication, role isolation, immutable history.');
