// The only way this plugin gets data: read the precheck's latest.json, or run the installed engine
// with --json, which changes no state. It never passes --precheck or --ack and never writes a file.
import { execFile } from 'node:child_process'
import { readFile, stat } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'

export const LATEST = join(homedir(), '.local/state/tibo-forecast/latest.json')
/** The path the Orca automation runs, so the panel and the trigger share one engine. */
export const ENGINE = join(homedir(), '.agents/skills/tibo-forecast/scripts/tibo_forecast.py')
export const PYTHON = '/usr/bin/python3'
export const ENGINE_ARGS: readonly string[] = ['-I', '-B', ENGINE, '--json']
const ORCA = '/Applications/Orca.app/Contents/Resources/bin/orca'
const OPEN_ARGS: readonly string[] = ['plugin', 'open', 'local.tibo-forecast', '--panel', 'forecast', '--json']
const MAX_BYTES = 4 * 1024 * 1024

export type EngineIo = {
  /** latest.json parsed, or null when it is missing or unreadable. */
  readLatest(): Promise<unknown>
  runJson(): Promise<unknown>
  openPanel(): Promise<void>
  now(): number
}

function run(file: string, args: readonly string[], timeout: number): Promise<string> {
  return new Promise((resolve, reject) => {
    execFile(
      file,
      [...args],
      {
        shell: false,
        cwd: '/',
        timeout,
        killSignal: 'SIGKILL',
        maxBuffer: MAX_BYTES,
        env: { HOME: homedir(), PATH: '/usr/bin:/bin', LANG: 'en_US.UTF-8' }
      },
      (error, stdout) => (error ? reject(error) : resolve(stdout))
    )
  })
}

export const realIo: EngineIo = {
  async readLatest() {
    try {
      if ((await stat(LATEST)).size > MAX_BYTES) return null
      return JSON.parse(await readFile(LATEST, 'utf8'))
    } catch {
      return null
    }
  },
  async runJson() {
    // The engine gives its fetches 30 s in all, then scans local session files.
    return JSON.parse(await run(PYTHON, ENGINE_ARGS, 50_000))
  },
  async openPanel() {
    await run(ORCA, OPEN_ARGS, 15_000)
  },
  now: () => Date.now()
}
