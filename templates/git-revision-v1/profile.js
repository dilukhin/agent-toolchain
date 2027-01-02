// Separate read-only tool. No rewrite of shell calls or permission decisions.
import { createHash } from "node:crypto"
import { execFile } from "node:child_process"
import fs from "node:fs"
import { promisify } from "node:util"
import spec from "./binding.js"

const execute = promisify(execFile)
const failed = "Сверка недоступна. Проверьте revision-status. Не повторяйте через оболочку."
const oid = value => typeof value === "string" && value.length === 40 && /^[a-f0-9]{40}$/.test(value)
const repo = spec.record.repository
const dir = (process.platform === "win32" ? ".\\" : "./") + repo

function resource(input) {
  if (!input || Object.getPrototypeOf(input) !== Object.prototype) return
  const keys = Object.keys(input).sort().join(",")
  if (keys === "mode" && input.mode === "refs")
    return "git --no-optional-locks -C " + dir + " rev-parse HEAD origin/main"
  if (keys === "mode,oid" && input.mode === "verify" && oid(input.oid))
    return "git --no-optional-locks --no-lazy-fetch -C " + dir +
      " rev-parse --verify '" + input.oid + "^{commit}'"
}

function verify() {
  for (const [file, digest] of spec.files) {
    if (fs.realpathSync.native(file) !== file || !fs.lstatSync(file).isFile() ||
        fs.statSync(file).size > 64 * 1024 * 1024 ||
        createHash("sha256").update(fs.readFileSync(file)).digest("hex") !== digest)
      throw Error(failed)
  }
}

async function setup(ctx) {
  const {root, agent} = ctx.options
  if (root !== spec.record.root || ctx.location.directory !== root) return
  if (ctx.app.version !== "2.4.6" || agent !== "build" ||
      !["linux", "win32"].includes(process.platform) || !/^[A-Za-z][A-Za-z0-9_-]{0,62}$/.test(repo))
    throw Error(failed)
  verify()
  const env = {}
  for (const key of ["SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "XDG_STATE_HOME",
                     "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"]) {
    if (process.env[key]) env[key] = process.env[key]
  }
  const calls = new Map()
  const key = e => JSON.stringify([e.sessionID, e.messageID, e.id])
  await ctx.tool.hook("execute.before", e => {
    if (e.agent === agent && !e.codemode && !e.automation && e.tool === "git_revision")
      calls.set(key(e), resource(e.input))
  })
  await ctx.tool.hook("execute.after", e => { calls.delete(key(e)) })
  await ctx.tool.transform(tools => {
    if (tools.get("git_revision")) throw Error(failed)
    tools.add({
      name: "git_revision",
      description: "Только дочерняя копия " + repo +
        ". Без сети. refs — HEAD и origin/main по порядку. verify — локальный коммит по полному oid.",
      options: {codemode: false},
      input: {type: "object", properties: {mode: {type: "string", enum: ["verify", "refs"]},
        oid: {type: "string", pattern: "^[a-f0-9]{40}$"}}, required: ["mode"], additionalProperties: false},
      async execute(input, call) {
        const request = structuredClone(input)
        const command = resource(request)
        if (!command || calls.get(key(call)) !== command || ctx.location.directory !== root ||
            call.agent !== agent || call.codemode || call.automation || call.signal.aborted) throw Error(failed)
        calls.delete(key(call))
        const base = {agent, sessionID: call.sessionID, save: [],
          source: {type: "tool", messageID: call.messageID, id: call.id}}
        await ctx.permission.assert({...base, action: "git_revision", resources: [request.mode]})
        await ctx.permission.assert({...base, action: "shell", resources: [command]})
        try {
          verify()
          if (call.signal.aborted || ctx.location.directory !== root) throw Error()
          const child = execute(spec.python, ["-I", "-B", "-S", spec.bridge],
            {cwd: root, env, shell: false, windowsHide: true, timeout: 20000,
              signal: call.signal, maxBuffer: 4096, encoding: "utf8"})
          child.child.stdin.on("error", () => {})
          child.child.stdin.end(JSON.stringify({request, record: spec.record}))
          const {stdout, stderr} = await child
          verify()
          if (stderr || call.signal.aborted || ctx.location.directory !== root) throw Error()
          const values = JSON.parse(stdout)
          if (request.mode === "verify" && values?.status === "unconfirmed" &&
              values.git_exit === 1 && Object.keys(values).length === 2)
            return {content: "Коммит не подтверждён локально. Причина не установлена."}
          if (!Array.isArray(values) || !values.every(oid) ||
              (request.mode === "refs" ? values.length !== 2 :
                values.length !== 1 || values[0] !== request.oid)) throw Error()
          return {content: values.join("\n")}
        } catch {
          throw Error(failed)
        }
      },
    })
  })
}

export default {id: "agent-toolchain.trusted-project-v2", setup}
