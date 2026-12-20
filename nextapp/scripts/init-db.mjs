import { existsSync, readFileSync } from "node:fs";
import { neon } from "@neondatabase/serverless";

// Load DATABASE_URL from .env.local when not already in the environment.
const envLocalPath = new URL("../.env.local", import.meta.url);
if (!process.env.DATABASE_URL && existsSync(envLocalPath)) {
  for (const line of readFileSync(envLocalPath, "utf8").split("\n")) {
    const m = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$/);
    if (m && !(m[1] in process.env)) process.env[m[1]] = m[2].replace(/^"|"$/g, "");
  }
}

const url = process.env.DATABASE_URL;
if (!url) {
  console.error("DATABASE_URL не задан. Скопируй .env.local.example в .env.local и впиши строку Neon.");
  process.exit(1);
}

const sql = neon(url);
const schema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const statements = schema
  .split(";")
  .map((s) => s.trim())
  .filter(Boolean);

for (const statement of statements) {
  await sql.query(statement);
}
console.log(`OK: применено выражений: ${statements.length}`);
