import { mkdir, readFile, writeFile, readdir } from "node:fs/promises";
import { resolve, dirname, join, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { createRequire } from "node:module";
import { parseEnv } from "node:util";
import { createHmac, randomUUID } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import { spawnSync } from "node:child_process";
import assert from "node:assert/strict";
import { captureAccountingData } from "../../../apps/server/src/accounting/storage.ts";
import { parsePeriod } from "../../../apps/server/src/accounting/model.ts";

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
const secret = "isolated-local-e2e-secret-2026-11-08-only";
const password = "Local-e2e-only-1108!";
const cases = {
  hosei: {
    name: "法政",
    source: "hosei.synthetic.reference.xlsx",
    amounts: [1234, 2678, 4591, 5807],
    income: [],
    categories: ["消耗品費", "消耗品費", "印刷製本費", "機材用具費(購入･修理)"],
    descriptions: [
      "ホワイトボードマーカー",
      "付箋",
      "活動報告冊子の印刷",
      "外付けキーボード",
    ],
    prefix: "H",
    task: "2025年度の費目詳細シートに支出明細を記入してください。入力例シートは見本として維持してください。",
  },
  gakushuin: {
    name: "学習院",
    source: "gakushuin.reference.xlsx",
    amounts: [3451, 4567, 5671],
    income: [12347, 23459],
    categories: ["備品費", "消耗品費", "印刷費"],
    descriptions: ["収納棚", "マーカー", "活動資料"],
    prefix: "G",
    task: "2025年度の書式シートに年度会計報告を記入してください。見本シートは維持してください。",
  },
  waseda: {
    name: "早稲田",
    source: "waseda-2025.reference.xlsx",
    amounts: [2459, 1367, 3671],
    income: [22349, 5347],
    categories: ["印刷製本費", "消耗品費", "交通費"],
    descriptions: ["活動冊子", "筆記具", "会場までの交通費"],
    prefix: "W",
    task: "2025年度の会計報告書（必須）シートに記入してください。活動実績・補助金・領収書・リストのシートは維持してください。",
  },
};
const quote = (value) => `'${String(value).replaceAll("'", "''")}'`;
const uid = (university) => `e2e-user-${university}`;
const cid = (university) => `e2e-circle-${university}`;
const token = (university) => `synthetic-session-${university}-1108`;
function cookie(university) {
  const value = token(university);
  return `better-auth.session_token=${encodeURIComponent(value + "." + createHmac("sha256", secret).update(value).digest("base64"))}`;
}
function cli(args) {
  const result = spawnSync(
    "pnpm",
    [
      "--filter",
      "server",
      "exec",
      "wrangler",
      ...args,
      "--config",
      join(runtime, "wrangler.json"),
    ],
    { cwd: root, encoding: "utf8" },
  );
  if (result.status !== 0)
    throw new Error(
      "Wrangler command failed: " + result.stdout + result.stderr,
    );
  return result.stdout;
}
async function jsonSave(path, value) {
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, JSON.stringify(value, null, 2) + "\n");
}
async function prepare() {
  await mkdir(runtime, { recursive: true });
  const previous = await readdir(runtime);
  assert(
    !previous.includes("state"),
    "This artifact directory already contains D1 state. Use a fresh artifact directory instead of reseeding it.",
  );
  const env = parseEnv(await readFile(join(root, ".env"), "utf8"));
  assert(env.OPENAI_API_KEY?.trim(), "No API key in root .env");
  const config = {
    name: "accounting-app-isolated-e2e",
    main: join(root, "apps/server/src/index.ts"),
    compatibility_date: "2026-07-21",
    compatibility_flags: ["nodejs_compat"],
    vars: {
      APP_ENV: "local",
      EMAIL_MODE: "log",
      ACCOUNTING_MODEL: "gpt-6.1-sol",
      WEB_ORIGIN: origin,
      BETTER_AUTH_URL: origin,
      EMAIL_FROM_ADDRESS: "e2e@example.test",
    },
    d1_databases: [
      {
        binding: "DB",
        database_name: "accounting-e2e",
        database_id: "11111111-1111-4111-8111-111111111111",
      },
    ],
    r2_buckets: [{ binding: "R2", bucket_name: "accounting-e2e-receipts" }],
    send_email: [{ name: "EMAIL", remote: false }],
    assets: {
      directory: join(root, "apps/web/dist"),
      binding: "ASSETS",
      not_found_handling: "single-page-application",
      run_worker_first: ["/api/*"],
    },
  };
  await jsonSave(join(runtime, "wrangler.json"), config);
  await writeFile(
    join(runtime, ".dev.vars"),
    `BETTER_AUTH_SECRET=${secret}\nOPENAI_API_KEY=${env.OPENAI_API_KEY}\n`,
    { mode: 0o600 },
  );
  const sql = [];
  for (const name of (await readdir(join(root, "apps/server/drizzle")))
    .filter((name) => name.endsWith(".sql"))
    .sort())
    sql.push(await readFile(join(root, "apps/server/drizzle", name), "utf8"));
  const require = createRequire(join(root, "apps/server/package.json"));
  const { hashPassword } = await import(
    pathToFileURL(require.resolve("better-auth/crypto")).href
  );
  const hashed = await hashPassword(password);
  const now = Date.now();
  for (const university of [...Object.keys(cases), "other", "no-circle"]) {
    const id = uid(university),
      circle = cid(university);
    sql.push(
      `INSERT INTO user(id,name,email,email_verified) VALUES (${quote(id)},'E2E検証者',${quote(university + "@e2e.example.test")},1);`,
    );
    sql.push(
      `INSERT INTO account(id,issuer,account_id,provider_id,user_id,password,updated_at) VALUES (${quote("account-" + university)},'local:credential',${quote(id)},'credential',${quote(id)},${quote(hashed)},${now});`,
    );
    sql.push(
      `INSERT INTO session(id,token,user_id,expires_at,updated_at) VALUES (${quote("session-" + university)},${quote(token(university))},${quote(id)},${now + 86400000},${now});`,
    );
    if (university === "no-circle") continue;
    sql.push(
      `INSERT INTO circles(id,name,university_name,public_token) VALUES (${quote(circle)},${quote("会計E2E" + (cases[university]?.name ?? "別サークル"))},${quote(cases[university]?.name ?? "他大学")},${quote("public-" + university)});`,
    );
    sql.push(
      `INSERT INTO circle_members(id,circle_id,user_id,role) VALUES (${quote("member-" + university)},${quote(circle)},${quote(id)},'treasurer');`,
    );
    const entry = cases[university];
    if (entry) {
      const last = entry.amounts.length - 1;
      const title = `${entry.categories[last]} 検証${entry.prefix}${String(last + 1).padStart(2, "0")} ${entry.descriptions[last]}`;
      sql.push(
        `INSERT INTO reimbursement_requests(id,circle_id,payer_name,title,amount,memo,receipt_image_key,status,created_at,updated_at) VALUES (${quote("reimb-" + university)},${quote(circle)},${quote("検証支払者" + entry.prefix)},${quote(title)},${entry.amounts[last]},${quote("活動で使用するための購入。検証用途" + entry.prefix + "04")},'synthetic-unused-receipt','pending',${Date.parse("2025-06-13T00:00:00+09:00") / 1000},${now / 1000});`,
      );
      sql.push(
        `INSERT INTO reimbursement_requests(id,circle_id,payer_name,title,amount,receipt_image_key,status,created_at,updated_at) VALUES (${quote("pending-" + university)},${quote(circle)},'未承認検証者','除外PENDING',7777,'synthetic-unused-receipt','pending',${Date.parse("2025-05-01T00:00:00+09:00") / 1000},${now / 1000});`,
      );
    }
  }
  await writeFile(join(runtime, "bootstrap.sql"), sql.join("\n"));
  cli([
    "d1",
    "execute",
    "accounting-e2e",
    "--local",
    "--persist-to",
    join(runtime, "state"),
    "--file",
    join(runtime, "bootstrap.sql"),
  ]);
  console.log(
    "Prepared isolated local D1 and synthetic auth fixtures. Root .env key copied only to ignored runtime/.dev.vars.",
  );
}
async function api(path, university, init = {}) {
  return fetch(origin + path, {
    ...init,
    headers: {
      ...(university ? { Cookie: cookie(university) } : {}),
      Origin: origin,
      ...init.headers,
    },
  });
}
async function checked(path, university, init = {}) {
  const result = await api(path, university, init);
  if (!result.ok)
    throw new Error(
      `${init.method ?? "GET"} ${path}: ${result.status} ${await result.text()}`,
    );
  return result.json();
}
async function postJSON(path, university, body) {
  return checked(path, university, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
async function seed() {
  const existing = await database();
  assert.equal(
    existing.prepare("SELECT count(*) AS n FROM income_records").get().n,
    0,
    "Refusing to seed this database twice",
  );
  existing.close();
  assert.equal((await api("/api/admin/accounting/capabilities")).status, 401);
  assert.equal(
    (await api("/api/admin/accounting/capabilities", "no-circle")).status,
    403,
  );
  for (const university of Object.keys(cases)) {
    const c = cases[university];
    for (let i = 0; i < c.income.length; i++)
      await postJSON("/api/admin/income", university, {
        amount: c.income[i],
        description: `${i === 0 ? (university === "waseda" ? "サークル会費" : "部費") : university === "waseda" ? "OB・OG等寄付金" : "部費"} 検証${c.prefix}収入${i + 1}`,
        occurredOn: `2025-${i === 0 ? "04" : "10"}-10T00:00:00+09:00`,
      });
    for (let i = 0; i < c.amounts.length - 1; i++) {
      const body = new FormData();
      body.set("amount", String(c.amounts[i]));
      body.set(
        "description",
        `${c.categories[i]} 検証${c.prefix}${String(i + 1).padStart(2, "0")} ${c.descriptions[i]}`,
      );
      body.set(
        "occurredOn",
        `2025-05-${String(i + 1).padStart(2, "0")}T00:00:00+09:00`,
      );
      await checked("/api/admin/expenses", university, {
        method: "POST",
        body,
      });
    }
    await checked(
      `/api/admin/reimbursements/reimb-${university}/approve`,
      university,
      { method: "POST" },
    );
    await checked(
      `/api/admin/reimbursements/reimb-${university}/paid`,
      university,
      { method: "POST" },
    );
    await postJSON("/api/admin/income", university, {
      amount: 99991,
      description: "除外PERIOD収入",
      occurredOn: "2025-03-31T23:59:59+09:00",
    });
    const body = new FormData();
    body.set("amount", "99989");
    body.set("description", "除外PERIOD支出");
    body.set("occurredOn", "2026-04-01T00:00:00+09:00");
    await checked("/api/admin/expenses", university, { method: "POST", body });
    const incomes = await checked("/api/admin/income", university),
      expenses = await checked("/api/admin/expenses", university);
    await jsonSave(join(artifact, university, "stored-records.json"), {
      incomes,
      expenses,
    });
    console.log(
      `${university}: service API seeded ${incomes.length} incomes, ${expenses.length} expenses (incl period controls).`,
    );
  }
  await postJSON("/api/admin/income", "other", {
    amount: 99971,
    description: "除外TENANT収入",
    occurredOn: "2025-05-01",
  });
  const body = new FormData();
  body.set("amount", "99973");
  body.set("description", "除外TENANT支出");
  body.set("occurredOn", "2025-05-01");
  await checked("/api/admin/expenses", "other", { method: "POST", body });
  await jsonSave(join(artifact, "auth-controls.json"), {
    unauthenticated: 401,
    noMembership: 403,
  });
}
async function findDatabase(path) {
  for (const entry of await readdir(path, { withFileTypes: true })) {
    const file = join(path, entry.name);
    if (entry.isDirectory()) {
      const found = await findDatabase(file);
      if (found) return found;
    } else if (file.endsWith(".sqlite")) {
      const db = new DatabaseSync(file, { readOnly: true });
      const exists = db
        .prepare(
          "SELECT name FROM sqlite_master WHERE name='accounting_exports'",
        )
        .get();
      db.close();
      if (exists) return file;
    }
  }
}
async function database() {
  return new DatabaseSync(await findDatabase(join(runtime, "state")), {
    readOnly: true,
  });
}
function d1(db) {
  const prepare = (sql, values = []) => ({
    bind: (...args) => prepare(sql, args),
    first: async () => db.prepare(sql).get(...values) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...values) }),
  });
  return {
    prepare,
    batch: (items) => Promise.all(items.map((item) => item.all())),
  };
}
async function run(
  university,
  label = "baseline",
  from = "2025-04-01",
  to = "2026-03-31",
) {
  assert(Object.hasOwn(cases, university), "Unknown university");
  assert.match(label, /^[a-zA-Z0-9][a-zA-Z0-9_-]*$/, "Invalid run label");
  const c = cases[university];
  const output = join(artifact, university, label);
  await mkdir(output, { recursive: true });
  const requestPath = join(output, "request.json");
  // Resume only by inspecting a saved ID; never silently submit a paid request again.
  let request;
  try {
    request = JSON.parse(await readFile(requestPath, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  if (!request) {
    request = {
      id: randomUUID(),
      university,
      label,
      from,
      to,
      createdAt: new Date().toISOString(),
      instructions: c.task,
    };
    // Only one process may start a paid run for this label.
    await writeFile(requestPath, JSON.stringify(request, null, 2) + "\n", {
      flag: "wx",
    });
    const body = new FormData();
    body.set("requestId", request.id);
    body.set("from", from);
    body.set("to", to);
    body.set("instructions", c.task);
    body.set(
      "template",
      new File(
        [await readFile(join(root, "docs/references", c.source))],
        c.source,
      ),
    );
    const response = await api("/api/admin/accounting/exports", university, {
      method: "POST",
      body,
    });
    await jsonSave(join(output, "start.json"), {
      status: response.status,
      body: await response.json(),
    });
    if (response.status !== 202)
      throw new Error(
        `${university}: generation start failed; see ignored start.json. No automatic retry.`,
      );
    console.log(`${university}/${label}: accepted ${request.id}`);
  }
  const db = await database();
  const initial = db
    .prepare("SELECT * FROM accounting_exports WHERE id=?")
    .get(request.id);
  assert(initial, "No execution row; do not resend this request blindly.");
  const inputs = JSON.parse(initial.input_ids);
  const { OPENAI_API_KEY: key } = parseEnv(
    await readFile(join(root, ".env"), "utf8"),
  );
  if (inputs.length > 1) {
    const headers = { Authorization: `Bearer ${key}` };
    let content = await fetch(
      `https://api.openai.com/v1/files/${encodeURIComponent(inputs[1])}/content`,
      { headers },
    );
    let captureMethod = "files-content";
    if (!content.ok) {
      // user_data files cannot be downloaded through Files API. Read the unchanged copy inside the actual model container.
      let found;
      for (let attempt = 0; attempt < 180 && !found; attempt++) {
        const trace = await (
          await fetch(
            `https://api.openai.com/v1/responses/${encodeURIComponent(initial.response_id)}`,
            { headers },
          )
        ).json();
        for (const containerId of [
          ...new Set(
            (trace.output ?? [])
              .map((item) => item.container_id)
              .filter(Boolean),
          ),
        ]) {
          const listed = await (
            await fetch(
              `https://api.openai.com/v1/containers/${encodeURIComponent(containerId)}/files`,
              { headers },
            )
          ).json();
          const file = (listed.data ?? []).find(
            (file) =>
              file.source === "user" &&
              file.path.endsWith("accounting-data.json"),
          );
          if (file) {
            found = { containerId, fileId: file.id };
            break;
          }
        }
        if (!found) await new Promise((resolve) => setTimeout(resolve, 1000));
      }
      assert(
        found,
        "Cannot verify the actual uploaded input; do not claim data fidelity",
      );
      content = await fetch(
        `https://api.openai.com/v1/containers/${encodeURIComponent(found.containerId)}/files/${encodeURIComponent(found.fileId)}/content`,
        { headers },
      );
      captureMethod = "model-container-input-copy";
    }
    assert(content.ok, "Cannot capture uploaded data before it is deleted");
    const actual = await content.json();
    const captured = await captureAccountingData(
      d1(db),
      cid(university),
      parsePeriod(request.from, request.to),
    );
    assert.deepEqual(
      actual,
      JSON.parse(JSON.stringify(captured)),
      "Uploaded input differs from serialized service D1 capture",
    );
    assert(
      !actual.entries.some(
        (entry) =>
          [99991, 99989, 99971, 99973, 7777].includes(entry.amountYen) ||
          entry.description.includes("除外"),
      ),
      "Excluded data leaked into model input",
    );
    const stored = JSON.parse(
      await readFile(join(artifact, university, "stored-records.json"), "utf8"),
    );
    const period = parsePeriod(request.from, request.to);
    const include = (row) =>
      (period.since === null ||
        Date.parse(row.occurredOn) / 1000 >= period.since) &&
      (period.until === null ||
        Date.parse(row.occurredOn) / 1000 < period.until);
    const expectedEntries = [
      ...stored.incomes.filter(include).map((row) => ({
        id: row.id,
        direction: "income",
        amountYen: row.amount,
        description: row.description,
        recordedDate: new Date(row.occurredOn).toISOString(),
      })),
      ...stored.expenses.filter(include).map((row) => ({
        id: row.id,
        direction: "expense",
        amountYen: row.amount,
        description: row.description,
        recordedDate: new Date(row.occurredOn).toISOString(),
      })),
    ];
    const facts = (entries) =>
      entries
        .map(({ id, direction, amountYen, description, recordedDate }) => ({
          id,
          direction,
          amountYen,
          description,
          recordedDate,
        }))
        .sort((a, b) => a.id.localeCompare(b.id));
    assert.deepEqual(
      facts(actual.entries),
      facts(expectedEntries),
      "DB→JSON capture differs from records independently retrieved through service APIs",
    );
    if (label === "baseline") {
      assert.deepEqual(
        actual.entries
          .filter((e) => e.direction === "income")
          .map((e) => e.amountYen)
          .sort((a, b) => a - b),
        [...c.income].sort((a, b) => a - b),
      );
      assert.deepEqual(
        actual.entries
          .filter((e) => e.direction === "expense")
          .map((e) => e.amountYen)
          .sort((a, b) => a - b),
        [...c.amounts].sort((a, b) => a - b),
      );
    }
    const reimbursements = await checked(
      "/api/admin/reimbursements",
      university,
    );
    for (const entry of actual.entries.filter(
      (e) => e.source === "reimbursement",
    )) {
      const original = reimbursements.find(
        (row) => row.id === `reimb-${university}`,
      );
      assert.equal(original.status, "paid");
      assert.deepEqual(entry.reimbursement, {
        title: original.title,
        memo: original.memo,
        payerName: original.payerName,
      });
      assert.equal(entry.dateSource, "立替申請日（購入日は未保存）");
    }
    await jsonSave(join(output, "input.json"), actual);
    await jsonSave(join(output, "input-verification.json"), {
      matchesD1: true,
      matchesStoredHTTPRecords: true,
      captureMethod,
      seedAmountsChecked: label === "baseline",
      entries: actual.entries.length,
      excludedCanariesAbsent: true,
    });
  } else {
    const saved = JSON.parse(
      await readFile(join(output, "input-verification.json"), "utf8"),
    );
    assert(
      saved.matchesD1 &&
        saved.matchesStoredHTTPRecords &&
        saved.excludedCanariesAbsent,
      "Resumed run has no verified input capture",
    );
    await readFile(join(output, "input.json"));
  }
  assert.equal(
    (await api(`/api/admin/accounting/exports/${request.id}`, "other")).status,
    404,
  );
  assert.equal(
    (await api(`/api/admin/accounting/exports/${request.id}`)).status,
    401,
  );
  let state;
  for (let attempts = 0; attempts < 180; attempts++) {
    state = await checked(
      `/api/admin/accounting/exports/${request.id}`,
      university,
    );
    if (!["starting", "processing", "finalizing"].includes(state.status)) break;
    if (attempts % 10 === 0)
      console.log(`${university}/${label}: ${state.status} (${attempts * 3}s)`);
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
  await jsonSave(join(output, "state.json"), state);
  const record = db
    .prepare("SELECT * FROM accounting_exports WHERE id=?")
    .get(request.id);
  await jsonSave(join(output, "record.json"), record);
  if (record.response_id) {
    const response = await fetch(
      `https://api.openai.com/v1/responses/${encodeURIComponent(record.response_id)}`,
      { headers: { Authorization: `Bearer ${key}` } },
    );
    if (response.ok)
      await jsonSave(
        join(output, "provider-response.json"),
        await response.json(),
      );
  }
  for (const [index, file] of state.files.entries()) {
    const url = `/api/admin/accounting/exports/${request.id}/files/${file.id}`;
    assert.equal((await api(url, "other")).status, 404);
    assert.equal((await api(url)).status, 401);
    const response = await api(url, university);
    assert.equal(response.status, 200);
    assert.match(response.headers.get("Content-Disposition"), /attachment/);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
    const path = join(
      output,
      `${index}-${file.name.replaceAll(/[\\/]/g, "_")}`,
    );
    await writeFile(path, new Uint8Array(await response.arrayBuffer()));
    console.log(`${university}/${label}: downloaded ${path.split("/").pop()}`);
  }
  db.close();
  console.log(
    `${university}/${label}: ${state.status}; ${state.files.length} files.`,
  );
  assert.equal(
    state.status,
    "generated",
    `${university}/${label}: run did not complete successfully`,
  );
  assert(state.files.length > 0, "No files returned");
}
const command = process.argv[2];
if (command === "prepare") await prepare();
else if (command === "seed") await seed();
else if (command === "run")
  await run(process.argv[3], process.argv[4], process.argv[5], process.argv[6]);
else
  throw new Error(
    "Use prepare, seed, or run <university> [label from to]. Cleanup: check-lifecycle.mjs cleanup",
  );
