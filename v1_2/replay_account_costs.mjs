import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const source = pathToFileURL(process.argv[2]);
const { replayTrades } = await import(source.href);
const { trades, method } = JSON.parse(readFileSync(0, "utf8"));
const result = replayTrades(trades, method);
process.stdout.write(JSON.stringify({ method: result.method, realized: result.realized, issues: result.issues }));
