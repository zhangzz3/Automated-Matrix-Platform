import { createCipheriv } from "node:crypto"

/**
 * Password encryption for the `sa-token` login line.
 *
 * Contract (from autoaccount-api.md):
 *   SM4 / ECB / PKCS5Padding with the 16-char ASCII key, hex lowercase output,
 *   then Base64 over the hex string's UTF-8 bytes.
 *
 * The local Node runtime (OpenSSL 3) ships SM4, so this stays server-side and
 * the plaintext never has to be encrypted in the browser.
 * Verified vector: "123456" -> "NzFlNWI2MjE5ODUyODAxOWM0OTI3ZDhkM2ZkNWY1ODY=".
 */
const SM4_KEY = "1024lab__1024lab"

export function encryptSm4Password(plainText: string): string {
  const key = Buffer.from(SM4_KEY, "utf8")
  const cipher = createCipheriv("sm4-ecb", key, null)
  const encrypted = Buffer.concat([
    cipher.update(String(plainText ?? ""), "utf8"),
    cipher.final(),
  ])
  const hex = encrypted.toString("hex").toLowerCase()
  return Buffer.from(hex, "utf8").toString("base64")
}
