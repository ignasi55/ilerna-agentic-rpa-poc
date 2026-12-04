// Texto del PDF reconstruido por líneas (equivalente a pdfplumber.extract_text en Python):
// pdf.js devuelve trozos sueltos con su posición; se agrupan por altura (y) y se ordenan por x.
import { getDocumentProxy } from "unpdf";

type Item = { str: string; transform: number[]; width: number };

export async function pdfText(data: Uint8Array): Promise<{ text: string; pages: number }> {
  const pdf = await getDocumentProxy(data);
  const out: string[] = [];
  for (let p = 1; p <= pdf.numPages; p++) {
    const page = await pdf.getPage(p);
    const content = await page.getTextContent();
    const items = (content.items as Item[]).filter((i) => typeof i.str === "string" && i.str.trim() !== "");
    const rows: { y: number; parts: { x: number; s: string; w: number }[] }[] = [];
    for (const it of items) {
      const x = it.transform[4];
      const y = it.transform[5];
      let row = rows.find((r) => Math.abs(r.y - y) < 2.5);
      if (!row) rows.push((row = { y, parts: [] }));
      row.parts.push({ x, s: it.str, w: it.width });
    }
    rows.sort((a, b) => b.y - a.y);
    for (const r of rows) {
      r.parts.sort((a, b) => a.x - b.x);
      let line = "";
      let end = -Infinity;
      for (const part of r.parts) {
        if (line && part.x - end > 1) line += " ";
        line += part.s;
        end = part.x + part.w;
      }
      out.push(line.replace(/\s+/g, " ").trim());
    }
  }
  return { text: out.join("\n"), pages: pdf.numPages };
}
