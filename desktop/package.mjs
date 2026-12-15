import { copyFile, mkdir } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';

const source = new URL('./src-tauri/target/release/senvt-agent.exe', import.meta.url);
const output = new URL('./dist/senvt-agent.exe', import.meta.url);
await mkdir(new URL('.', output), { recursive: true });
await copyFile(source, output);
console.log(fileURLToPath(output));
