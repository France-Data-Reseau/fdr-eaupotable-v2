const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { setTimeout } = require('node:timers/promises');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const workflow = JSON.parse(readFileSync(
  join(__dirname, '../n8n/sync-acces-collectivite.json'), 'utf8',
));
const validation = workflow.nodes.find((node) => node.name === 'Valider avant remplacement');
const configuration = workflow.nodes.find((node) => node.name === 'Configuration');
const postgres = workflow.nodes.find((node) => node.type === 'n8n-nodes-base.postgres');

function validate(records, response = { records }) {
  const result = runInNewContext(`(function () { ${validation.parameters.jsCode} })()`, {
    $input: { all: () => [{ json: response }] },
    $: () => ({ first: () => ({
      json: { emailColumnId: 'Courriel', sirenColumnId: 'SIREN' },
    }) }),
  });
  return JSON.parse(result[0].json.rowsJson);
}

function configure(jeton, jetonAttendu = 'b'.repeat(40), body = {}) {
  const code = configuration.parameters.jsCode
    .replace("jetonDeclenchement: 'A_RENSEIGNER'", `jetonDeclenchement: '${jetonAttendu}'`)
    .replace('https://grist.example.invalid', 'https://grist.example.org')
    .replace("gristDocumentId: 'A_RENSEIGNER'", "gristDocumentId: 'doc'");
  return runInNewContext(`(function () { ${code} })()`, {
    $input: { first: () => ({ json: { query: jeton === undefined ? {} : { jeton }, body } }) },
  })[0].json;
}

test('Le lien ne declenche la synchronisation qu avec le bon jeton', () => {
  assert.equal(configure('b'.repeat(40)).recordsUrl,
    'https://grist.example.org/api/docs/doc/tables/Acces_collectivite/records');
  for (const jeton of [undefined, '', 'faux', 'b'.repeat(39), 'b'.repeat(41)]) {
    assert.throws(() => configure(jeton), /^Error: Acces refuse/);
  }
  assert.throws(() => configure('court', 'court'), /au moins 32 caracteres/);
});

test('Ouvrir le lien ne synchronise pas sans clic sur le bouton de confirmation', () => {
  const jeton = 'b'.repeat(40);
  assert.equal(configure(jeton).confirme, false);
  assert.equal(configure(jeton, jeton, { confirmation: 'non' }).confirme, false);
  assert.equal(configure(jeton, jeton, { confirmation: 'oui' }).confirme, true);
  assert.throws(() => configure('faux', jeton, { confirmation: 'oui' }), /^Error: Acces refuse/);
});

function record(id, email = 'test@example.org', siren = '012345678') {
  return { id, fields: { Courriel: email, SIREN: siren } };
}

test('La validation conserve la casse, les apostrophes et les zeros initiaux', () => {
  assert.deepEqual(validate([
    record(1, "  O'Neil@example.org  ", ' 012345678 '),
    record(2, 'autre@example.org', '012345678'),
    record(3, "O'Neil@example.org", '987654321'),
  ]), [
    { email: "O'Neil@example.org", siren: '012345678' },
    { email: 'autre@example.org', siren: '012345678' },
    { email: "O'Neil@example.org", siren: '987654321' },
  ]);
});

test('Une source vide, malformee ou invalide est refusee avant PostgreSQL', () => {
  assert.throws(() => validate([]), /table Grist est vide/);
  assert.throws(() => validate([], { error: 'Erreur API' }), /Reponse Grist invalide/);
  assert.throws(() => validate([null]), /fields est attendu/);
  assert.throws(() => validate([{ id: 8, fields: [] }]), /fields est attendu/);
  assert.throws(() => validate([{ id: 9, fields: {} }]), /doivent etre du texte/);
  assert.throws(() => validate([record(10, 'email-invalide')]), /Email invalide.*10/);
  assert.throws(() => validate([record(11, 'a@example.org', 123456789)]), /doivent etre du texte/);
  assert.throws(() => validate([record(12, 'a@example.org', '123')]), /SIREN invalide.*12/);
  assert.throws(() => validate([
    record(1), record(13, ' test@example.org ', '012345678'),
  ]), /doublon.*13/);
});

test('Le remplacement SQL est atomique et fonctionne avec les seuls droits FDR_SYNC', async () => {
  const container = `fdr-n8n-sync-test-${process.pid}`;
  const docker = (args, input) => execFileSync('docker', args, {
    input, encoding: 'utf8', stdio: ['pipe', 'pipe', 'pipe'],
  });
  const sql = (query, user = 'postgres', variables = []) => docker([
    'exec', '-i', container, 'psql', '-X', '-q', '-A', '-t',
    '-v', 'ON_ERROR_STOP=1', '-U', user, '-d', 'postgres', ...variables,
  ], query);
  // psql quote le parametre JSON comme le fait le pilote n8n, sans interpoler ses valeurs.
  const query = postgres.parameters.query.replace('$1', ":'rows_json'");
  const replace = (rows) => sql(
    query,
    'FDR_SYNC',
    ['-v', `rows_json=${JSON.stringify(rows)}`],
  );
  const contents = () => sql(
    'SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY email, siren), \'[]\'::jsonb) '
      + 'FROM public.acces_collectivite AS t;',
  ).trim();

  assert.equal(postgres.parameters.options.queryReplacement, '={{ [$json.rowsJson] }}');
  assert.equal(postgres.parameters.query.trim().split(';').filter((s) => s.trim()).length, 1,
    'Le noeud Postgres doit envoyer une seule instruction SQL parametree');
  docker([
    'run', '-d', '--name', container,
    '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', 'postgres:16-alpine',
  ]);
  try {
    let ready = false;
    for (let attempt = 0; attempt < 60; attempt++) {
      try {
        // TCP n'est ouvert qu'apres l'initialisation de l'image PostgreSQL.
        docker(['exec', container, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres']);
        ready = true;
        break;
      } catch (error) {
        if (attempt === 59) throw error;
        await setTimeout(500);
      }
    }
    assert.ok(ready, 'PostgreSQL doit etre pret');
    sql(`
      CREATE TABLE public.acces_collectivite (
        email text NOT NULL,
        siren text NOT NULL CHECK (siren ~ '^[0-9]{9}$'),
        PRIMARY KEY (email, siren)
      );
      CREATE ROLE "FDR_SYNC" LOGIN;
      GRANT USAGE ON SCHEMA public TO "FDR_SYNC";
      GRANT SELECT, INSERT, UPDATE, DELETE ON public.acces_collectivite TO "FDR_SYNC";
      INSERT INTO public.acces_collectivite VALUES
        ('ancien@example.org', '123456789'), ('o''neil@example.org', '012345678');
    `);
    const rows = validate([
      record(1, "o'neil@example.org"),
      record(2, "x');DELETE--@example.org", '987654321'),
    ]);
    const result = replace(rows);
    assert.match(result, /^t\|Synchronisation terminee\.\|2\|1\|1\|/);
    const expected = contents();
    assert.deepEqual(JSON.parse(expected), rows);
    assert.match(replace(rows), /^t\|Synchronisation terminee\.\|2\|0\|0\|/);
    assert.equal(contents(), expected, 'Une relance doit etre idempotente');

    for (const invalidRows of [
      [{ email: 'invalide@example.org', siren: '123' }],
      [{ email: null, siren: '123456789' }],
    ]) {
      assert.throws(() => replace(invalidRows));
      assert.equal(contents(), expected, 'Une insertion en echec doit annuler la suppression');
    }
    assert.match(replace([]), /^t\|Synchronisation terminee\.\|0\|0\|0\|/);
    assert.equal(contents(), expected, 'Une source vide ne doit rien supprimer');
  } finally {
    docker(['rm', '-fv', container]);
  }
});
