// Keep desktop IPC in the signed Node parent. Python handles offline data only.
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createInterface } from 'node:readline';
const project = fileURLToPath(new URL('../', import.meta.url));
const python = process.env.CODEX_BACKUP_PYTHON || '/opt/homebrew/opt/python@3.13/bin/python3.13';
const args = process.argv.slice(2);
// Cron/ordinary terminals cannot open the protected desktop bridge. Queue locally.
if (args.includes('run') && !process.env.CODEX_APP_TOOLS_PIPE_PATH) {
  args[args.indexOf('run')] = 'enqueue';
}
const child = spawn(python, [project + 'backup.py', ...args], {
  env: { ...process.env, CODEX_BACKUP_REQUEST_FD: '3', CODEX_BACKUP_RESPONSE_FD: '4' },
  stdio: ['inherit', 'inherit', 'inherit', 'pipe', 'pipe'],
});
let server;
function answer(message) {
  if (!child.stdio[4].destroyed) child.stdio[4].write(JSON.stringify(message) + '\n');
}
createInterface({ input: child.stdio[3] }).on('line', line => {
  try {
    const request = JSON.parse(line);
    if (request.method === '__bridge_open') {
      server?.kill();
      const env = { ...process.env, ...request.params.env };
      // Web-chat calls use the app's ChatGPT source; don't force a Codex host.
      delete env.CODEX_APP_TOOLS_CALLER_HOST_ID;
      server = spawn(process.execPath, [request.params.server], {
        env, stdio: ['pipe', 'pipe', 'inherit'],
      });
      const current = server;
      createInterface({ input: current.stdout }).on('line', response => {
        if (current !== server) return;
        try { answer(JSON.parse(response)); } catch {}
      });
      current.on('error', () => answer({ error: { code: -32000, message: 'MCP launch failed' } }));
      current.on('exit', () => {
        if (current === server) answer({ error: { code: -32000, message: 'MCP process exited' } });
      });
      answer({ id: request.id, result: { opened: true } });
    } else if (request.method === '__bridge_close') {
      const previous = server;
      server = undefined;
      previous?.kill();
      answer({ id: request.id, result: {} });
    } else {
      if (!server || server.stdin.destroyed) throw Error('No MCP process');
      server.stdin.write(JSON.stringify(request) + '\n');
    }
  } catch { answer({ error: { code: -32000, message: 'Bridge protocol failed' } }); }
});
child.on('error', () => { process.exitCode = 1; });
child.on('exit', code => { server?.kill(); process.exitCode = code ?? 1; });
process.on('SIGTERM', () => { server?.kill(); child.kill('SIGTERM'); });
process.on('SIGINT', () => { server?.kill(); child.kill('SIGINT'); });
