import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";
import { mkdir, readFile, readdir, writeFile } from "node:fs/promises";
import { dirname, join, resolve, sep } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath } from "node:url";
import { parseEnv } from "node:util";

// This checker never creates a request ID or calls the provider with POST.
// preflight: check credential access using Files GET, without starting a Worker;
// inspect: local DB + GET only; verify: safe existing-ID POST controls;
// cleanup --execute-cleanup: preserve evidence, then close the existing runs.
const root = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const artifact = resolve(
  root,
  process.env.ACCOUNTING_E2E_ARTIFACT_DIR ??
    "experiments/llm-export/artifacts/e2e/2026-11-08",
);
assert(
  artifact.startsWith(join(root, "experiments/llm-export/artifacts") + sep),
  "All E2E artifacts must stay in the ignored experiments/llm-export/artifacts directory",
);
const runtime = join(artifact, "runtime");
const origin = "http://127.0.0.1:8796";
const sources = {
  hosei: "hosei.synthetic.reference.xlsx",
  gakushuin: "gakushuin.reference.xlsx",
  waseda: "waseda-2025.reference.xlsx",
};
const command = process.argv[2] ?? "inspect";
assert(
  ["preflight", "inspect", "verify", "cleanup"].includes(command),
  "Use preflight, inspect, verify, or cleanup --execute-cleanup",
);
if (command === "cleanup") {
  assert(
    process.argv.includes("--execute-cleanup"),
    "Cleanup requires the explicit --execute-cleanup flag",
  );
}
const stamp = new Date().toISOString().replaceAll(":", "-");
const output = join(artifact, "lifecycle", `${stamp}-${command}`);
const evidence = {
  command,
  startedAt: new Date().toISOString(),
  checks: [],
  provider: [],
};

async function save(name, value) {
  await mkdir(output, { recursive: true });
  await writeFile(join(output, name), JSON.stringify(value, null, 2) + "\n");
}

async function findDatabases(directory) {
  const found = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) found.push(...(await findDatabases(path)));
    else if (entry.isFile() && path.endsWith(".sqlite")) {
      const candidate = new DatabaseSync(path, { readOnly: true });
      try {
        if (
          candidate
            .prepare(
              "SELECT name FROM sqlite_master WHERE name='accounting_exports'",
            )
            .get()
        )
          found.push(path);
      } finally {
        candidate.close();
      }
    }
  }
  return found;
}

function university(row) {
  assert(
    row.circle_id.startsWith("e2e-circle-"),
    "Refuse a non-fixture circle",
  );
  const name = row.circle_id.slice("e2e-circle-".length);
  assert(sources[name], "Refuse an unknown fixture circle");
  assert.equal(row.actor_id, `e2e-user-${name}`, "Refuse a non-fixture actor");
  return name;
}

function resources(row, response) {
  const files = new Set(JSON.parse(row.input_ids));
  const containers = new Set(JSON.parse(row.container_ids));
  for (const file of JSON.parse(row.files)) containers.add(file.containerId);
  function visit(value) {
    if (!value || typeof value !== "object") return;
    if (typeof value.container_id === "string")
      containers.add(value.container_id);
    // Terminal app records clear input_ids; Responses retains the original
    // uploaded file IDs in tools[].container.file_ids.
    if (Array.isArray(value.file_ids)) {
      for (const id of value.file_ids)
        if (typeof id === "string" && id.startsWith("file-")) files.add(id);
    }
    for (const child of Object.values(value)) {
      if (Array.isArray(child)) child.forEach(visit);
      else if (child && typeof child === "object") visit(child);
    }
  }
  visit(response);
  return {
    files: [...files],
    containers: [...containers],
    responses: row.response_id ? [row.response_id] : [],
  };
}

function isCleanedFailure(row) {
  if (row.status !== "failed" || row.cleaned_at === null) return false;
  assert.equal(
    row.response_id,
    null,
    "Cleaned failure still has a response ID",
  );
  for (const column of ["input_ids", "container_ids", "files"])
    assert.deepEqual(
      JSON.parse(row[column]),
      [],
      "Cleaned failure still has resources",
    );
  assert.equal(row.message, "", "Cleaned failure still has a message");
  assert.notEqual(
    row.finished_at,
    null,
    "Cleaned failure has no completion time",
  );
  assert(row.error, "Failed run has no recorded error");
  return true;
}

function safeLabel(value) {
  return typeof value === "string" && /^[a-zA-Z0-9_-]{1,100}$/.test(value)
    ? value
    : null;
}

async function preflight() {
  const rootEnv = parseEnv(await readFile(join(root, ".env"), "utf8"));
  const key = rootEnv.OPENAI_API_KEY?.trim();
  assert(key, "No API key in root .env");
  let copiedKey;
  try {
    copiedKey = parseEnv(
      await readFile(join(runtime, ".dev.vars"), "utf8"),
    ).OPENAI_API_KEY?.trim();
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  if (copiedKey !== undefined)
    assert.equal(
      copiedKey === key,
      true,
      "Runtime credential differs from root .env; prepare a fresh runtime before generation",
    );
  const response = await fetch("https://api.openai.com/v1/files?limit=1", {
    headers: { Authorization: `Bearer ${key}` },
    signal: AbortSignal.timeout(60_000),
  });
  const body = await response.json();
  // Never persist provider error messages or the returned file list: messages can
  // echo key fragments, and file metadata may belong to unrelated workloads.
  const result = {
    method: "GET",
    path: "files?limit=1",
    status: response.status,
    errorCode: safeLabel(body.error?.code),
    errorType: safeLabel(body.error?.type),
    copiedRuntimeCredentialMatches: copiedKey === undefined ? null : true,
    limitations:
      "Files GET verifies credential access only; model availability, generation, and billing were not tested.",
  };
  evidence.provider.push(result);
  await save("checks.json", evidence);
  if (response.status !== 200)
    throw new Error(
      `Provider credential preflight failed: HTTP ${response.status}${result.errorCode ? ` (${result.errorCode})` : ""}`,
    );
  assert(
    Array.isArray(body.data),
    "Files GET returned an unexpected response shape",
  );
  evidence.passed = true;
  evidence.finishedAt = new Date().toISOString();
  await save("checks.json", evidence);
  console.log(
    `preflight: credential accepted by Files GET; evidence: ${output}`,
  );
}

let db;
try {
  if (command === "preflight") {
    await preflight();
  } else {
    const databases = await findDatabases(join(runtime, "state"));
    assert.equal(
      databases.length,
      1,
      "Expected exactly one isolated accounting D1 database",
    );
    db = new DatabaseSync(databases[0], { readOnly: true });
    const snapshot = () =>
      db.prepare("SELECT * FROM accounting_exports ORDER BY id").all();
    const before = snapshot();
    assert(
      before.length > 0,
      "Expected existing fixture runs; never create a replacement run",
    );
    const cleanedFailures = new Set();
    for (const row of before) {
      university(row);
      assert.match(row.id, /^[0-9a-f-]{36}$/i);
      if (isCleanedFailure(row)) {
        cleanedFailures.add(row.id);
        continue;
      }
      if (command !== "cleanup") {
        assert(
          ["generated", "incomplete", "failed"].includes(row.status),
          "Inspect only terminal runs; do not finalize a live run",
        );
        assert(
          row.expires_at > Date.now() + 60_000,
          "Refuse GETs that could trigger expiry cleanup",
        );
        assert.equal(row.cleaned_at, null, "This run was already cleaned");
      }
    }
    const eligible = before.filter((row) => !cleanedFailures.has(row.id));
    evidence.cohort = {
      total: before.length,
      resourceBearingRuns: eligible.length,
      alreadyCleanedFailures: [...cleanedFailures],
      skippedFailureChecks:
        "No own GET, duplicate POST, or DELETE for already-cleaned failures. Own GET can transition an expired failed run, and no registered resources remain to clean.",
    };
    await save("before.json", before);

    const fixtureEnv = parseEnv(
      await readFile(join(runtime, ".dev.vars"), "utf8"),
    );
    const { OPENAI_API_KEY: key } = parseEnv(
      await readFile(join(root, ".env"), "utf8"),
    );
    assert(
      fixtureEnv.BETTER_AUTH_SECRET && key,
      "Missing local fixture auth secret or provider key",
    );
    const config = JSON.parse(
      await readFile(join(runtime, "wrangler.json"), "utf8"),
    );
    assert.equal(
      config.vars.BETTER_AUTH_URL,
      origin,
      "Refuse a runtime on another origin",
    );

    function cookie(name) {
      const session = db
        .prepare(
          "SELECT token FROM session WHERE user_id=? AND expires_at>? ORDER BY expires_at DESC LIMIT 1",
        )
        .get(`e2e-user-${name}`, Date.now());
      assert(session, `No unexpired fixture session for ${name}`);
      const signature = createHmac("sha256", fixtureEnv.BETTER_AUTH_SECRET)
        .update(session.token)
        .digest("base64");
      return `better-auth.session_token=${encodeURIComponent(`${session.token}.${signature}`)}`;
    }

    async function api(path, name, init = {}) {
      assert(path.startsWith("/api/admin/accounting/"));
      assert(["GET", "POST", "DELETE"].includes(init.method ?? "GET"));
      if (command === "inspect")
        assert.equal(init.method ?? "GET", "GET", "inspect is read-only");
      if ((init.method ?? "GET") === "DELETE")
        assert.equal(command, "cleanup", "Deletion is restricted to cleanup");
      const response = await fetch(origin + path, {
        ...init,
        headers: {
          ...(name ? { Cookie: cookie(name) } : {}),
          Origin: origin,
          ...init.headers,
        },
        signal: AbortSignal.timeout(60_000),
      });
      const text = await response.text();
      let body;
      try {
        body = JSON.parse(text);
      } catch {
        body = text;
      }
      const result = {
        method: init.method ?? "GET",
        path,
        actor: name ?? "unauthenticated",
        status: response.status,
        body,
      };
      evidence.checks.push(result);
      await save("checks.json", evidence);
      return result;
    }

    async function providerGet(kind, id) {
      assert(["files", "containers", "responses"].includes(kind));
      const path = `${kind}/${encodeURIComponent(id)}`;
      const response = await fetch(`https://api.openai.com/v1/${path}`, {
        headers: { Authorization: `Bearer ${key}` },
        signal: AbortSignal.timeout(60_000),
      });
      const text = await response.text();
      let body;
      try {
        body = JSON.parse(text);
      } catch {
        body = text;
      }
      if (!response.ok)
        body = {
          error: {
            code: safeLabel(body?.error?.code),
            type: safeLabel(body?.error?.type),
          },
        };
      const result = { method: "GET", path, status: response.status, body };
      evidence.provider.push(result);
      await save("checks.json", evidence);
      return result;
    }

    // Capture the complete provider responses before any future cleanup can erase them.
    const known = {};
    for (const row of before) {
      if (cleanedFailures.has(row.id)) {
        known[row.id] = { files: [], containers: [], responses: [] };
        continue;
      }
      const trace = row.response_id
        ? await providerGet("responses", row.response_id)
        : null;
      if (trace)
        assert.equal(
          trace.status,
          200,
          "Could not preserve the provider response; stop before cleanup",
        );
      known[row.id] = resources(row, trace?.body);
      assert.equal(
        known[row.id].files.length,
        2,
        "Could not recover both original input file IDs",
      );
      for (const kind of ["files", "containers"]) {
        for (const id of known[row.id][kind]) {
          const result = await providerGet(kind, id);
          assert(
            [200, 404].includes(result.status),
            "Unexpected provider metadata failure",
          );
        }
      }
    }
    await save("provider-resources.json", known);

    const capabilities = "/api/admin/accounting/capabilities";
    assert.equal((await api(capabilities)).status, 401);
    assert.equal(
      (
        await api(capabilities, undefined, {
          headers: { Cookie: "better-auth.session_token=invalid-signature" },
        })
      ).status,
      401,
    );
    assert.equal((await api(capabilities, "no-circle")).status, 403);
    const allowed = await api(capabilities, "hosei");
    assert.equal(allowed.status, 200);
    assert.equal(allowed.body.available, true);
    assert.deepEqual(allowed.body.extensions, [
      "pdf",
      "xlsx",
      "doc",
      "docx",
      "pptx",
      "csv",
    ]);

    for (const row of before) {
      const path = `/api/admin/accounting/exports/${row.id}`;
      assert.equal((await api(path)).status, 401);
      assert.equal((await api(path, "other")).status, 404);
      if (cleanedFailures.has(row.id)) continue;
      const own = await api(path, university(row));
      assert.equal(own.status, 200);
      assert.equal(own.body.id, row.id);
      assert.equal(own.body.status, row.status);
      assert.deepEqual(
        own.body.files,
        JSON.parse(row.files).map(({ id, name }) => ({ id, name })),
      );
      for (const file of JSON.parse(row.files)) {
        const downloadPath = `${path}/files/${file.id}`;
        assert.equal((await api(downloadPath)).status, 401);
        assert.equal((await api(downloadPath, "other")).status, 404);
      }
      assert.equal(
        (await api(`${path}/files/unregistered-file`, university(row))).status,
        404,
      );
    }
    assert.deepEqual(
      snapshot(),
      before,
      "Read-only controls changed export state",
    );

    if (command === "verify" && eligible.length > 0) {
      // Confirm the production guard before sending POST controls. Every POST uses
      // an existing primary key, so even a bad upload validator cannot create a run.
      const service = await readFile(
        join(root, "apps/server/src/accounting/service.ts"),
        "utf8",
      );
      const start = service.slice(
        service.indexOf("  async function start("),
        service.indexOf("  async function refresh("),
      );
      const guardedSteps = [
        "validateTemplate(input.template)",
        "store.insert(draft)",
        "provider.upload(file)",
        "provider.generate(",
      ].map((step) => start.indexOf(step));
      assert(
        guardedSteps.every((index) => index >= 0),
        "Production request guard changed; review before POST",
      );
      assert(
        guardedSteps.every(
          (index, position) =>
            position === 0 || index > guardedSteps[position - 1],
        ),
      );
      assert.match(
        start,
        /if \(!\(await store\.insert\(draft\)\)\) return get\(draft\.id, draft\.circleId\);/,
      );
      const store = await readFile(
        join(root, "apps/server/src/accounting/storage.ts"),
        "utf8",
      );
      assert.match(store, /ON CONFLICT\(id\) DO NOTHING/);
      await save("post-safety.json", {
        existingIdsOnly: true,
        serviceSha256: createHash("sha256").update(service).digest("hex"),
        storageSha256: createHash("sha256").update(store).digest("hex"),
        evidence:
          "Template validation precedes insert; primary-key conflict returns the scoped existing draft before upload/generation. All tested IDs existed before this command.",
      });

      function form(row, template) {
        assert(
          before.some((existing) => existing.id === row.id),
          "Refuse a new request ID",
        );
        assert(
          db
            .prepare(
              "SELECT id FROM accounting_exports WHERE id=? AND circle_id=?",
            )
            .get(row.id, row.circle_id),
        );
        const body = new FormData();
        body.set("requestId", row.id);
        body.set("from", row.period_from);
        body.set("to", row.period_to);
        body.set("template", template);
        return body;
      }

      for (const row of eligible) {
        const source = sources[university(row)];
        const template = new File(
          [await readFile(join(root, "docs/references", source))],
          source,
        );
        const repeated = await api(
          "/api/admin/accounting/exports",
          university(row),
          { method: "POST", body: form(row, template) },
        );
        assert.equal(repeated.status, 202);
        assert.equal(repeated.body.id, row.id);
        assert.equal(repeated.body.status, row.status);
        assert.deepEqual(
          repeated.body.files,
          JSON.parse(row.files).map(({ id, name }) => ({ id, name })),
        );
        assert.deepEqual(
          snapshot(),
          before,
          "Same-ID POST changed export state or response IDs",
        );
      }

      const row = eligible[0];
      for (const name of [
        "rejected.png",
        "rejected.jpeg",
        "rejected.jpg",
        "rejected.zip",
        "rejected.json",
        "rejected.md",
        "rejected.xlsx.exe",
      ]) {
        const response = await api(
          "/api/admin/accounting/exports",
          university(row),
          {
            method: "POST",
            body: form(row, new File(["synthetic rejected upload"], name)),
          },
        );
        assert.equal(response.status, 400);
        assert.equal(response.body.error, "unsupported_template");
        assert.deepEqual(
          snapshot(),
          before,
          "Rejected upload changed export state",
        );
      }
      const empty = await api(
        "/api/admin/accounting/exports",
        university(row),
        {
          method: "POST",
          body: form(row, new File([], "empty.xlsx")),
        },
      );
      assert.equal(empty.status, 400);
      assert.equal(empty.body.error, "template_required");
      const template = new File(["idempotent control"], "control.csv");
      const wrongTenant = await api("/api/admin/accounting/exports", "other", {
        method: "POST",
        body: form(row, template),
      });
      assert.equal(wrongTenant.status, 404);
      assert.deepEqual(
        snapshot(),
        before,
        "Tenant control changed export state",
      );
      evidence.noNewGeneration = {
        requestIds: eligible.map((row) => row.id),
        unchangedFullExportRows: true,
        providerMethodsUsedByChecker: ["GET"],
        guardVerified: true,
        limitation:
          "Outbound calls inside Worker are not instrumented; evidence combines the unchanged full D1 rows with the production pre-provider primary-key guard.",
      };
    } else if (command === "verify") {
      evidence.skippedPostControls =
        "Not exercised: every run failed and was already cleaned. Auth/tenant checks and unchanged D1 state were verified; duplicate start and upload validation were not retested.";
    }

    if (command === "cleanup") {
      // All trace capture and read-only checks above must succeed before deletion.
      await save("pre-cleanup-complete.json", {
        at: new Date().toISOString(),
        rows: before,
        resources: known,
      });
      for (const row of eligible) {
        const path = `/api/admin/accounting/exports/${row.id}`;
        assert.equal(
          (await api(path, undefined, { method: "DELETE" })).status,
          401,
        );
        assert.equal(
          (await api(path, "other", { method: "DELETE" })).status,
          404,
        );
        assert.deepEqual(
          snapshot(),
          before,
          "Wrong-tenant DELETE changed an export",
        );
        break;
      }
      for (const row of eligible) {
        const path = `/api/admin/accounting/exports/${row.id}`;
        const closed = await api(path, university(row), { method: "DELETE" });
        assert.equal(closed.status, 200);
        assert.equal(closed.body.status, "closed");
        assert.deepEqual(closed.body.files, []);
        const persisted = db
          .prepare("SELECT * FROM accounting_exports WHERE id=?")
          .get(row.id);
        assert.equal(persisted.status, "closed");
        assert.notEqual(
          persisted.cleaned_at,
          null,
          "App did not mark cleanup complete",
        );
        assert.equal(persisted.response_id, null);
        assert.equal(persisted.message, "");
        for (const column of ["input_ids", "container_ids", "files"])
          assert.deepEqual(JSON.parse(persisted[column]), []);
        for (const file of JSON.parse(row.files)) {
          assert.equal(
            (await api(`${path}/files/${file.id}`, university(row))).status,
            410,
          );
        }
        for (const kind of ["files", "containers", "responses"]) {
          for (const id of known[row.id][kind]) {
            assert.equal(
              (await providerGet(kind, id)).status,
              404,
              `Provider ${kind} resource still exists after app DELETE`,
            );
          }
        }
      }
      const afterFirstClose = snapshot();
      assert.equal(
        afterFirstClose.length,
        before.length,
        "Cleanup changed the number of export records",
      );
      for (const row of eligible) {
        const again = await api(
          `/api/admin/accounting/exports/${row.id}`,
          university(row),
          { method: "DELETE" },
        );
        assert.equal(again.status, 200);
        assert.equal(again.body.status, "closed");
      }
      assert.deepEqual(
        snapshot(),
        afterFirstClose,
        "Repeated close changed already-cleaned runs",
      );
    }

    await save("after.json", snapshot());
    evidence.finishedAt = new Date().toISOString();
    evidence.passed = true;
    await save("checks.json", evidence);
    console.log(
      `${command}: passed for ${before.length} existing runs (${eligible.length} resource-bearing; ${cleanedFailures.size} already-cleaned failures); evidence: ${output}`,
    );
  }
} catch (error) {
  evidence.passed = false;
  evidence.failure = { name: error.name, message: error.message };
  await save("checks.json", evidence);
  console.error(`${command}: failed: ${error.message}; evidence: ${output}`);
  process.exitCode = 1;
} finally {
  db?.close();
}
