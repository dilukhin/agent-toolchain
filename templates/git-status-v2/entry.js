// Сборка для испытаний. binding.js создаётся запускателем вне рабочего дерева.
import { createHash } from "node:crypto"
import { execFile } from "node:child_process"
import fs from "node:fs"
import path from "node:path"
import { promisify } from "node:util"
import { createProfile } from "./profile.js"
import spec from "./binding.js"

const execute = promisify(execFile)
const readerHash = "1bda355050ac59eb947a3895b992f2dfdd2782252a684c8b50f961a16ff168a7"
const refused = "Чтение Git недоступно. Проверьте проект и разрешение git_read. Не повторяйте через оболочку."

function verified(file, digest, root) {
  const relative = path.relative(root, file)
  if (!path.isAbsolute(file) || (relative !== ".." && !relative.startsWith(".." + path.sep) &&
      !path.isAbsolute(relative)) || path.relative(file, fs.realpathSync.native(file))) return false
  const info = fs.lstatSync(file)
  return info.isFile() && info.size <= 64 * 1024 * 1024 &&
    createHash("sha256").update(fs.readFileSync(file)).digest("hex") === digest
}

async function install(ctx, root) {
  const {python, reader, binding, pythonDigest} = spec
  function valid() {
    return root === binding.workspace.requested_root && root === binding.workspace.resolved_root &&
      verified(python, pythonDigest, root) && verified(reader, readerHash, root)
  }
  if (root !== binding.workspace.requested_root || root !== binding.workspace.resolved_root)
    throw Error("Изменился рабочий каталог")
  if (!verified(python, pythonDigest, root)) throw Error("Не подтверждён интерпретатор")
  if (!verified(reader, readerHash, root)) throw Error("Не подтверждён модуль чтения Git")
  const env = {}
  for (const key of ["SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "XDG_STATE_HOME",
                     "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"]) {
    if (process.env[key]) env[key] = process.env[key]
  }
  await ctx.tool.transform(tools => {
    if (tools.get("git_status")) throw Error("Инструмент git_status уже зарегистрирован")
    tools.add({
      name: "git_status",
      description: "Локальные изменения доверенного проекта. short — кратко, branch — также текущая ветка. Без сравнения с сервером и подмодулей. При отказе остановитесь.",
      options: {codemode: false},
      input: {type: "object", properties: {mode: {type: "string", enum: ["short", "branch"]}},
        required: ["mode"], additionalProperties: false},
      async execute(input, call) {
        if (call.agent !== "build" || call.codemode || call.automation || call.signal.aborted ||
            !input || !["short", "branch"].includes(input.mode) || Object.keys(input).length !== 1)
          throw Error(refused)
        const mode = input.mode
        const base = {agent: call.agent, sessionID: call.sessionID, save: [],
          source: {type: "tool", messageID: call.messageID, id: call.id}}
        const command = mode === "branch" ? "git status --short --branch" : "git status --short"
        await ctx.permission.assert({...base, action: "git_status", resources: [mode]})
        await ctx.permission.assert({...base, action: "shell", resources: [command]})
        try {
          if (!valid() || call.signal.aborted) throw Error()
          const process = execute(python, ["-I", "-B", "-S", reader],
            {cwd: root, env, shell: false, windowsHide: true, timeout: 20000,
              signal: call.signal, maxBuffer: 512 * 1024, encoding: "utf8"})
          process.child.stdin.on("error", () => {})
          process.child.stdin.end(JSON.stringify({mode, binding}))
          const {stdout, stderr} = await process
          const result = JSON.parse(stdout)
          if (stderr || typeof result.text !== "string" || call.signal.aborted) throw Error()
          return {content: result.text || "В пределах проверки изменений нет."}
        } catch {
          throw Error(refused)
        }
      },
    })
  })
}

export default createProfile(install)
