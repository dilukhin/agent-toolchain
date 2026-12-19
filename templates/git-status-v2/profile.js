// Project permissions for the exact native OpenCode versions exercised in CI.
import fs from "node:fs"
import path from "node:path"

const versions = new Set(["2.4.2", "2.4.6"])
const extensions = new Set([".c", ".cc", ".cpp", ".css", ".go", ".h", ".hpp", ".html",
  ".java", ".js", ".jsx", ".md", ".py", ".rs", ".sh", ".ts", ".tsx", ".txt"])
const protectedName = /(^\.|^agents\.md$|^claude\.md$|^opencode\.|credential|password|secret|token|^(id_rsa|id_ed25519)|\.(env|key|pem|p12|pfx)(\.|$))/i
const destructive = /^(?:git\s+(?:reset\s+--hard|clean\s+-[^ ]*f)|rm(?:\s|$)|rmdir(?:\s|$)|remove-item(?:\s|$)|del(?:\s|$)|erase(?:\s|$))/i

function ordinaryFile(root, name) {
  if (typeof name !== "string" || !name || path.isAbsolute(name) || /[\\:*?\x00-\x1f]/.test(name)) return false
  const parts = name.split("/")
  if (parts.some(p => !p || protectedName.test(p)) || !extensions.has(path.extname(name).toLowerCase())) return false
  try {
    let current = root
    for (const part of parts) {
      current = path.join(current, part)
      if (fs.lstatSync(current).isSymbolicLink()) return false
    }
    const stat = fs.lstatSync(current)
    return stat.isFile() && stat.nlink === 1 && path.relative(root, fs.realpathSync.native(current)) === parts.join(path.sep)
  } catch {
    return false
  }
}

function key(session, message, id) { return JSON.stringify([session, message, id]) }

// В отдельном режиме Git имя реестра и его блокировки зарезервированы в любом каталоге.
// Совпадение имени может только ограничить действие. Оно не подтверждает безопасность команды.
const trustFile = /(?:^|[\\/])workspace-trust\.json(?:\.lock)?[ .]*(?::[^\\/]*)?$/i
const writeActions = new Set(["edit", "write", "apply_patch", "apply-patch"])
function guardTrust(e, call) {
  const resources = Array.isArray(e.resources) ? e.resources : []
  const shell = e.action === "shell"
  if (!shell && !writeActions.has(e.action)) return false
  const input = call?.input
  const paths = shell ? [input?.command] : [input?.path, input?.filePath, e.metadata?.path]
  const values = [...resources, ...paths].filter(v => typeof v === "string")
  if (values.some(v => shell ? /workspace-trust\.json/i.test(v) : trustFile.test(v))) {
    e.effect = "deny"
    return true
  }
  if ((shell && values.some(v => destructive.test(v))) ||
      (e.action === "edit" && values.some(v => v.split(/[\\/]/).some(part => protectedName.test(part))))) {
    e.effect = "deny"
    return true
  }
  if ((shell && values.some(v => /\bworkspace-trust\b/i.test(v))) ||
      !resources.length || resources.some(v => typeof v !== "string" || !v)) {
    e.effect = "ask"
    return true
  }
  return false
}

// Второй режим собирается только доверенным запускателем. Параметры проекта его не включают.
export function createProfile(installStatus) {
  async function setup(ctx) {
    const {root, agent, preview} = ctx.options
    if (!versions.has(ctx.app.version) || !["linux", "win32"].includes(process.platform) ||
        typeof root !== "string" || typeof agent !== "string" || !agent ||
        path.relative(root, ctx.location.directory) || path.relative(root, ctx.location.project.directory)) return
    const structured = Boolean(installStatus)
    if (structured) {
      if (agent !== "build" || ctx.app.version !== "2.4.6" || preview) throw Error("Несовместимый профиль Git")
      await installStatus(ctx, root)
    }
    const calls = new Map()
    await ctx.tool.hook("execute.before", e => {
      if (e.agent !== agent || e.codemode || (structured && e.automation)) return
      if (!["edit", "grep", "shell"].includes(e.tool) &&
          !(structured && (e.tool === "git_status" || writeActions.has(e.tool)))) return
      const input = structured && writeActions.has(e.tool)
        ? {path: e.input?.path, filePath: e.input?.filePath} : structuredClone(e.input)
      calls.set(key(e.sessionID, e.messageID, e.id), {tool: e.tool, input})
    })
    await ctx.tool.hook("execute.after", e => { calls.delete(key(e.sessionID, e.messageID, e.id)) })
    await ctx.permission.hook("evaluate", async e => {
      if (e.effect === "deny") return
      const call = e.source ? calls.get(key(e.sessionID, e.source.messageID, e.source.id)) :
        preview === true ? e.metadata?.previewCall : undefined
      if (structured && guardTrust(e, call)) return
      if (e.agent !== agent) return
      const only = e.resources.length === 1 ? e.resources[0] : undefined
      if (e.action === "external_directory") { e.effect = "ask"; return }
      if (e.action === "read" || e.action === "edit") {
        if (e.resources.some(value => value.split(/[\\/]/).some(p => protectedName.test(p)))) {
          e.effect = "deny"; return
        }
      }
      if (e.action === "shell") {
        if (e.resources.some(resource => destructive.test(resource))) { e.effect = "deny"; return }
        if (structured) {
          // Только собственный запрос инструмента сохраняет исходное решение, включая ask.
          const active = e.source && call?.tool === "git_status" && !e.metadata?.reason
          const mode = call?.input?.mode
          const command = mode === "branch" ? "git status --short --branch" : "git status --short"
          if (!(active && ["branch", "short"].includes(mode) && only === command &&
                Object.keys(call.input).length === 1)) e.effect = "ask"
          return
        }
        const raw = call?.input
        e.effect = call?.tool === "shell" && raw?.command === "git status --short" &&
          !raw.workdir && !raw.background && only === raw.command && !e.metadata?.reason ? "allow" : "ask"
        return
      }
      if (e.action !== "edit" && e.action !== "grep") return
      const file = call?.input?.path
      if (typeof file === "string" && file.split(/[\\/]/).some(p => protectedName.test(p))) {
        e.effect = "deny"; return
      }
      const matches = e.action === "edit" ? only === file :
        only === call?.input?.pattern && e.metadata?.path === file
      if (call?.tool !== e.action || !matches || !ordinaryFile(root, file)) { e.effect = "ask"; return }
      // A grep permission resource is the expression, not the file. Ask the
      // native authority about this exact read before allowing the leaf tool.
      // No saved approval is minted here. A denial or failure stops the tool.
      try {
        await ctx.permission.assert({sessionID: e.sessionID, agent, action: "read", resources: [file], save: []})
        e.effect = ordinaryFile(root, file) ? "allow" : "ask"
      } catch {
        e.effect = "deny"
      }
    })
  }
  return {id: "agent-toolchain.trusted-project-v2", setup}
}

export default createProfile()
