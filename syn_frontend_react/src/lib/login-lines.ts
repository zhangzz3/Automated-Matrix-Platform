/**
 * Server-side login line registry.
 *
 * Each line points at an independent account service. The browser only sends a
 * line id; the base URL always comes from this allow-list so a caller can never
 * redirect the BFF (and the user's password) to an arbitrary host.
 *
 * Add a line here (or via SYNAPSE_LOGIN_LINES JSON) and the login page picks it
 * up from GET /api/user-account/lines without any other code change.
 */

export type LoginLineProtocol = "legacy" | "sa-token";

export interface LoginLine {
  id: string;
  label: string;
  /** Base url including the service prefix, e.g. https://host/prod-api/auto/autoUserAccount */
  base: string;
  protocol: LoginLineProtocol;
}

const TIKTOK_BASE =
  process.env.SYNAPSE_LOGIN_TIKTOK_BASE ||
  process.env.NEXT_PUBLIC_LOGIN_TIKTOK_BASE ||
  "https://tk.hnyuce.com/api/tiktok/autoaccount";

const DEFAULT_LINES: LoginLine[] = [
  {
    id: "erp",
    label: "线路一",
    base:
      process.env.SYNAPSE_LOGIN_ERP_BASE ||
      "https://erp.zzhglm.cn/prod-api/auto/autoUserAccount",
    protocol: "legacy",
  },
  {
    id: "bfb",
    label: "线路二",
    base:
      process.env.SYNAPSE_LOGIN_BFB_BASE ||
      "https://zzbfb.cn/prod-api/auto/autoUserAccount",
    protocol: "legacy",
  },
  {
    id: "tiktok",
    label: "线路三",
    base: TIKTOK_BASE,
    protocol: "sa-token",
  },
];

function normalizeBase(raw: string): string {
  return String(raw || "").trim().replace(/\/+$/, "");
}

function parseEnvLines(): LoginLine[] | null {
  const raw = process.env.SYNAPSE_LOGIN_LINES;
  if (!raw || !raw.trim()) return null;
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return null;
    const lines = parsed
      .filter((item) => item && typeof item === "object")
      .map((item): LoginLine => ({
        id: String(item.id || "").trim(),
        label: String(item.label || item.id || "").trim(),
        base: normalizeBase(String(item.base || "")),
        protocol: item.protocol === "sa-token" ? "sa-token" : "legacy",
      }))
      .filter((item) => item.id && item.base);
    return lines.length ? lines : null;
  } catch {
    return null;
  }
}

function allLines(): LoginLine[] {
  const lines = parseEnvLines() || DEFAULT_LINES;
  return lines
    .map((line) => ({ ...line, base: normalizeBase(line.base) }))
    // A line without a configured base is intentionally hidden: we must never
    // guess a host for an endpoint that receives credentials.
    .filter((line) => Boolean(line.base));
}

export function listLoginLines(): LoginLine[] {
  return allLines();
}

export function getLoginLine(id: string | undefined | null): LoginLine | null {
  const wanted = String(id || "").trim().toLowerCase();
  const lines = allLines();
  if (!wanted) return lines[0] || null;
  return lines.find((line) => line.id.toLowerCase() === wanted) || null;
}

export function defaultLoginLineId(): string {
  const configured = String(process.env.SYNAPSE_LOGIN_DEFAULT_LINE || "").trim();
  if (configured && getLoginLine(configured)) return configured;
  const lines = allLines();
  return (lines[0] || { id: "" }).id;
}

export function publicLoginLines(): Array<{ id: string; label: string }> {
  return allLines().map((line) => ({ id: line.id, label: line.label }));
}
