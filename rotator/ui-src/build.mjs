import fs from "node:fs";
import path from "node:path";
import { build } from "esbuild";

const srcDir = process.env.UI_SRC_DIR || path.resolve(".");
const outFile = process.env.UI_OUT_FILE || path.resolve("../ui/app.html");

const result = await build({
  entryPoints: [path.join(srcDir, "app.ts")],
  bundle: true,
  minify: true,
  format: "iife",
  target: ["es2020"],
  write: false,
  absWorkingDir: process.cwd(),
  nodePaths: [path.join(process.cwd(), "node_modules")],
});

const jsCode = result.outputFiles[0].text;
const cssCode = fs.readFileSync(path.join(srcDir, "styles.css"), "utf8");
const template = fs.readFileSync(path.join(srcDir, "template.html"), "utf8");

const finalHtml = template
  .replace("/*__INLINE_CSS__*/", () => cssCode)
  .replace("/*__INLINE_JS__*/", () => jsCode.replace(/<\/script>/gi, "<\\/script>"));

fs.mkdirSync(path.dirname(outFile), { recursive: true });
fs.writeFileSync(outFile, finalHtml, "utf8");
console.log(`Built ${outFile} (${(Buffer.byteLength(finalHtml, "utf8") / 1024).toFixed(1)} KiB)`);
